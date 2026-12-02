import asyncio
import json
import logging
import os
import socket
import time
import urllib.parse
import uuid
from typing import Dict, List, Optional, Any
import httpx

try:
    import pychromecast
    from pychromecast.controllers.dashcast import DashCastController
    PYCHROMECAST_AVAILABLE = True
except ImportError:
    PYCHROMECAST_AVAILABLE = False

logger = logging.getLogger(__name__)

SCREEN_KEYWORDS = [
    "hub", "display", "clock", "tv", "oled", "chromecast", "smart display",
    "screen", "desk", "kitchen clock", "aftkm", "airreceiver", "nest hub"
]


class CastDevice:
    def __init__(
        self,
        device_id: str,
        name: str,
        ip: str,
        port: int = 8009,
        model_name: Optional[str] = None,
        has_screen: bool = False,
    ):
        self.id = device_id
        self.name = name
        self.ip = ip
        self.port = port
        self.model_name = model_name or "Google Cast Device"
        self.has_screen = has_screen
        self.device_type = "tv" if has_screen else "speaker"
        self.is_playing = False
        self.current_track: Optional[Dict[str, Any]] = None
        self.position_seconds: float = 0.0
        self.duration_seconds: float = 0.0
        self.volume: float = 0.8
        self.last_seen: float = time.time()
        self.queue: List[Dict[str, Any]] = []
        self.queue_index: int = 0
        self.user_id: Optional[str] = None
        self.started_at: float = 0.0
        self.base_position: float = 0.0
        self.last_advance_at: float = 0.0
        self.is_loading: bool = False
        self.manually_stopped: bool = False

    def to_dict(self) -> Dict[str, Any]:
        dur = self.duration_seconds
        if not dur and self.current_track:
            dur = float(self.current_track.get("duration_seconds") or 0)
        return {
            "id": self.id,
            "name": self.name,
            "device_type": self.device_type,
            "is_active": self.is_playing or bool(self.current_track),
            "is_current_device": False,
            "volume": self.volume,
            "current_track": self.current_track,
            "is_playing": self.is_playing,
            "position_seconds": round(self.position_seconds, 1),
            "duration_seconds": round(dur, 1),
            "queue_index": self.queue_index,
            "queue_length": len(self.queue),
            "last_seen": self.last_seen,
            "is_cast": True,
            "has_screen": self.has_screen,
            "ip": self.ip,
            "model": self.model_name,
        }


class CastMediaListener:
    def __init__(self, service: "CastService", dev_id: str):
        self.service = service
        self.dev_id = dev_id
        self._last_state = None

    def new_media_status(self, status):
        dev = self.service.devices.get(self.dev_id)
        if not dev:
            return

        state = getattr(status, "player_state", None)
        idle_reason = getattr(status, "idle_reason", None)
        current_time = getattr(status, "current_time", None)
        duration = getattr(status, "duration", None)

        if duration and float(duration) > 0:
            dev.duration_seconds = float(duration)
            if dev.current_track and not dev.current_track.get("duration_seconds"):
                dev.current_track["duration_seconds"] = int(float(duration))

        if current_time is not None and float(current_time) >= 0:
            # Avoid resetting position to 0 right as IDLE/FINISHED fires
            if state != "IDLE":
                dev.base_position = float(current_time)
                dev.position_seconds = float(current_time)
                dev.started_at = time.time()

        if state == "PLAYING":
            dev.is_playing = True
            dev.is_loading = False
            dev.manually_stopped = False
            if dev.started_at == 0.0:
                dev.started_at = time.time()
        elif state == "BUFFERING":
            dev.is_playing = True
        elif state == "PAUSED":
            if dev.is_playing and dev.started_at > 0:
                dev.base_position = dev.position_seconds
            dev.is_playing = False
        elif state == "IDLE":
            # Ignore initial IDLE statuses while a new track is actively being loaded
            if dev.is_loading and (time.time() - dev.started_at) < 6.0:
                return

            was_playing = self._last_state in ("PLAYING", "BUFFERING") or dev.is_playing
            dev.is_playing = False

            played_elapsed = (time.time() - dev.started_at) if dev.started_at > 0 else 0.0
            finished_naturally = (
                idle_reason == "FINISHED"
                or (
                    was_playing
                    and not dev.manually_stopped
                    and idle_reason not in ("INTERRUPTED", "CANCELLED", "ERROR")
                    and played_elapsed > 5.0
                )
            )
            if finished_naturally:
                logger.info(
                    f"Cast device {dev.name} ({self.dev_id}) finished track playback "
                    f"(reason: {idle_reason}, elapsed: {played_elapsed:.1f}s)."
                )
                self.service.schedule_track_finished(self.dev_id)

        self._last_state = state

    def load_media_failed(self, queue_item_id, error_code):
        logger.warning(f"Cast device {self.dev_id} load media failed: code {error_code}")
        dev = self.service.devices.get(self.dev_id)
        if dev:
            dev.is_loading = False
            # If a track failed to load on Cast, automatically skip to the next track in queue
            self.service.schedule_track_finished(self.dev_id)


def _detect_lan_host() -> str:
    env_host = os.getenv("LAN_HOST")
    if env_host:
        return env_host
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


class CastService:
    def __init__(self):
        self.devices: Dict[str, CastDevice] = {}
        self.last_scan_time = 0.0
        self._scan_lock = asyncio.Lock()
        self.lan_host = _detect_lan_host()
        self.lan_port = int(os.getenv("PORT", "4533"))
        self._cast_clients: Dict[str, Any] = {}
        self._listeners_attached: set = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.on_track_ended_callback: Optional[Any] = None
        self.on_track_changed_callback: Optional[Any] = None
        self._monitor_task: Optional[asyncio.Task] = None

    def _determine_has_screen(self, name: str, model_name: str) -> bool:
        combined = f"{name} {model_name}".lower()
        return any(k in combined for k in SCREEN_KEYWORDS)

    def _ensure_monitor_running(self):
        try:
            loop = asyncio.get_running_loop()
            self.loop = loop
            if self._monitor_task is None or self._monitor_task.done():
                self._monitor_task = loop.create_task(self._monitor_loop())
        except Exception:
            pass

    async def _monitor_loop(self):
        """
        Background loop that tracks playback progress on active Cast devices,
        keeps position_seconds accurate for connected PWA remotes, and guarantees
        next-track advancement even if a Cast socket drops an IDLE event.
        """
        while True:
            await asyncio.sleep(1.5)
            try:
                any_active = False
                now = time.time()
                for dev_id, dev in list(self.devices.items()):
                    if not dev.is_playing or not dev.current_track:
                        continue
                    any_active = True

                    if dev.is_loading and (now - dev.started_at) > 6.0:
                        dev.is_loading = False

                    if dev.started_at > 0 and not dev.is_loading:
                        elapsed = max(0.0, now - dev.started_at)
                        est_pos = dev.base_position + elapsed
                        dur = dev.duration_seconds or float(dev.current_track.get("duration_seconds") or 0)
                        if dur > 0:
                            dev.position_seconds = min(est_pos, dur)
                        else:
                            dev.position_seconds = est_pos

                        # Check live pychromecast media_controller status if available
                        cast = self._cast_clients.get(dev_id)
                        if cast and getattr(cast, "media_controller", None):
                            st = cast.media_controller.status
                            if st:
                                st_dur = getattr(st, "duration", None)
                                if st_dur and float(st_dur) > 0:
                                    dev.duration_seconds = float(st_dur)
                                    dur = dev.duration_seconds
                                st_state = getattr(st, "player_state", None)
                                st_idle = getattr(st, "idle_reason", None)
                                if (
                                    st_state == "IDLE"
                                    and not dev.is_loading
                                    and not dev.manually_stopped
                                    and elapsed > 6.0
                                    and (
                                        st_idle == "FINISHED"
                                        or (dur > 10 and est_pos >= dur - 4.0)
                                    )
                                ):
                                    logger.info(f"Cast monitor detected track completion on {dev.name} ({dev_id}).")
                                    await self.handle_track_finished(dev_id)
                                    continue

                        # Duration watchdog fallback if Chromecast never emitted IDLE packet
                        if dur > 15 and est_pos >= dur + 2.5 and not dev.manually_stopped:
                            logger.info(
                                f"Cast duration watchdog advancing {dev.name} ({dev_id}) "
                                f"at {est_pos:.1f}s / {dur:.1f}s."
                            )
                            await self.handle_track_finished(dev_id)

                if not any_active:
                    return
            except Exception as e:
                logger.debug(f"Cast monitor loop warning: {e}")

    def schedule_track_finished(self, dev_id: str):
        if self.loop and not self.loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(self.handle_track_finished(dev_id), self.loop)
            except Exception as e:
                logger.warning(f"Error scheduling handle_track_finished: {e}")

    async def _fetch_autoplay_tracks(self, seed_track: Dict[str, Any], existing_ids: set) -> List[Dict[str, Any]]:
        """Fetches related tracks on the server when a Cast device reaches the end of its queue."""
        try:
            from .recommender import recommender_service
            from .metadata import metadata_service

            artist = (seed_track.get("artist") or "").strip()
            title = (seed_track.get("title") or "").strip()
            candidates: List[Dict[str, Any]] = []

            try:
                radio = await recommender_service.get_track_radio(
                    track_title=title,
                    artist_name=artist,
                    track_id=seed_track.get("id", ""),
                    source_type=seed_track.get("source_type", ""),
                    source_id=seed_track.get("source_id", ""),
                    limit=15,
                )
                if radio:
                    candidates.extend(radio)
            except Exception:
                pass

            if len(candidates) < 5 and artist:
                try:
                    res = await metadata_service.search(artist, limit=12)
                    candidates.extend(res.get("tracks", []))
                except Exception:
                    pass

            added = []
            for t in candidates:
                tid = t.get("id")
                if tid and tid not in existing_ids:
                    existing_ids.add(tid)
                    added.append(t)
                if len(added) >= 8:
                    break
            return added
        except Exception as e:
            logger.warning(f"Cast autoplay fetch failed: {e}")
            return []
            return []

    async def _prefetch_upcoming(self, dev: CastDevice):
        """Pre-resolves and caches the next 2 tracks in the Cast device's queue for instant transitions."""
        try:
            from ..database import SessionLocal
            from ..models import Track
            from .audio_streamer import audio_streamer

            if not dev.queue:
                return

            upcoming = dev.queue[dev.queue_index + 1 : dev.queue_index + 3]
            if not upcoming:
                return

            upcoming_ids = []
            db = SessionLocal()
            try:
                for item in upcoming:
                    tid = item.get("id")
                    if not tid:
                        continue
                    upcoming_ids.append(tid)
                    existing = db.query(Track).filter(Track.id == tid).first()
                    if not existing:
                        stype = item.get("source_type") or ("youtube" if tid.startswith("yt_") else "deezer")
                        sid = item.get("source_id") or tid.replace("yt_", "").replace("dz_", "")
                        db.add(
                            Track(
                                id=tid,
                                title=item.get("title") or "Unknown Track",
                                artist=item.get("artist") or "Unknown Artist",
                                album=item.get("album"),
                                cover_url=item.get("cover_url"),
                                duration_seconds=int(item.get("duration_seconds") or 0),
                                source_type=stype,
                                source_id=sid,
                            )
                        )
                db.commit()
            except Exception:
                db.rollback()
            finally:
                db.close()

            if upcoming_ids:
                await audio_streamer.prefetch_tracks(upcoming_ids, SessionLocal)
        except Exception as e:
            logger.debug(f"Cast prefetch warning: {e}")

    async def handle_track_finished(self, dev_id: str):
        """
        Server-autonomous track advancement for Google Cast speakers.
        Advances the device queue immediately on the server even if the user's phone PWA is asleep.
        """
        dev = self.devices.get(dev_id)
        if not dev:
            return

        now = time.time()
        if (now - dev.last_advance_at) < 4.0:
            return
        dev.last_advance_at = now
        dev.is_playing = False

        # Auto-fill radio tracks if at or near the end of the queue
        if dev.current_track and (not dev.queue or dev.queue_index + 1 >= len(dev.queue)):
            existing_ids = {t.get("id") for t in dev.queue if t.get("id")}
            if dev.current_track.get("id"):
                existing_ids.add(dev.current_track["id"])
            auto_tracks = await self._fetch_autoplay_tracks(dev.current_track, existing_ids)
            if auto_tracks:
                if not dev.queue:
                    dev.queue = [dev.current_track] + auto_tracks
                    dev.queue_index = 0
                else:
                    dev.queue.extend(auto_tracks)

        if dev.queue and (dev.queue_index + 1) < len(dev.queue):
            dev.queue_index += 1
            next_track = dev.queue[dev.queue_index]
            logger.info(
                f"Auto-advancing Cast device {dev.name} ({dev_id}) to queue[{dev.queue_index}]: "
                f"{next_track.get('title')} - {next_track.get('artist')}"
            )
            ok = await self.play_track(
                device_id=dev_id,
                track_id=next_track["id"],
                title=next_track.get("title", "Unknown Track"),
                artist=next_track.get("artist", "Unknown Artist"),
                album=next_track.get("album"),
                cover_url=next_track.get("cover_url"),
                position_seconds=0,
                duration_seconds=int(next_track.get("duration_seconds") or 0),
                user_id=dev.user_id,
            )
            if ok and self.on_track_changed_callback:
                try:
                    await self.on_track_changed_callback(
                        dev_id, dev.current_track or next_track, dev.queue_index, dev.queue
                    )
                except Exception as e:
                    logger.warning(f"Error in on_track_changed_callback: {e}")
            return

        # Fallback: notify connected clients if no queue could be resolved
        if self.on_track_ended_callback:
            try:
                await self.on_track_ended_callback(dev_id)
            except Exception as e:
                logger.warning(f"Error calling on_track_ended_callback: {e}")

    async def play_next(self, device_id: str) -> bool:
        """Advances to the next track in the Cast device's queue."""
        dev = self.devices.get(device_id)
        if not dev:
            return False
        dev.last_advance_at = 0.0  # allow immediate manual skip
        await self.handle_track_finished(device_id)
        return True

    async def play_prev(self, device_id: str) -> bool:
        """Steps back to the previous track (or restarts current track) on the Cast device."""
        dev = self.devices.get(device_id)
        if not dev:
            return False

        if dev.position_seconds > 5.0 and dev.current_track:
            return await self.seek(device_id, 0.0)

        if dev.queue and dev.queue_index > 0:
            dev.queue_index -= 1
            prev_track = dev.queue[dev.queue_index]
            ok = await self.play_track(
                device_id=device_id,
                track_id=prev_track["id"],
                title=prev_track.get("title", "Unknown Track"),
                artist=prev_track.get("artist", "Unknown Artist"),
                album=prev_track.get("album"),
                cover_url=prev_track.get("cover_url"),
                position_seconds=0,
                duration_seconds=int(prev_track.get("duration_seconds") or 0),
                user_id=dev.user_id,
            )
            if ok and self.on_track_changed_callback:
                try:
                    await self.on_track_changed_callback(
                        device_id, dev.current_track or prev_track, dev.queue_index, dev.queue
                    )
                except Exception:
                    pass
            return ok
        elif dev.current_track:
            return await self.seek(device_id, 0.0)
        return False

    def get_cached_devices(self) -> List[Dict[str, Any]]:
        return [d.to_dict() for d in self.devices.values()]

    async def scan_devices(self, force: bool = False) -> List[Dict[str, Any]]:
        """
        Discovers Google Cast devices on the LAN using mDNS/Zeroconf (via pychromecast)
        first, supplemented by fast Eureka port-8008 probes on the local subnet.
        Results are cached for 45s for instant snappy UI rendering.
        """
        try:
            self.loop = asyncio.get_running_loop()
        except Exception:
            pass

        now = time.time()
        if not force and (now - self.last_scan_time) < 45.0 and self.devices:
            return [d.to_dict() for d in self.devices.values()]

        async with self._scan_lock:
            if not force and (time.time() - self.last_scan_time) < 45.0 and self.devices:
                return [d.to_dict() for d in self.devices.values()]

            # 1. Fast Zeroconf/mDNS Cast discovery (non-blocking, works across all LAN speakers when host-networked)
            if PYCHROMECAST_AVAILABLE:
                try:
                    def _mdns_discover():
                        found, browser = pychromecast.get_chromecasts(timeout=1.5, tries=1)
                        try:
                            browser.stop_discovery()
                        except Exception:
                            pass
                        out = []
                        for c in found:
                            ci = getattr(c, "cast_info", None)
                            host = getattr(ci, "host", None) or getattr(c, "host", None)
                            port = getattr(ci, "port", 8009) or 8009
                            name = getattr(ci, "friendly_name", None) or getattr(c, "name", None)
                            model = getattr(ci, "model_name", None) or "Google Cast Device"
                            if host and name:
                                out.append((host, port, name, model))
                        return out

                    mdns_devs = await asyncio.to_thread(_mdns_discover)
                    for ip, port, name, model in mdns_devs:
                        dev_id = f"cast_{ip.replace('.', '_')}"
                        has_screen = self._determine_has_screen(name, model)
                        existing = self.devices.get(dev_id)
                        if existing:
                            existing.name = name
                            existing.ip = ip
                            existing.port = port
                            existing.model_name = model
                            existing.has_screen = has_screen
                            existing.last_seen = time.time()
                        else:
                            self.devices[dev_id] = CastDevice(
                                device_id=dev_id,
                                name=name,
                                ip=ip,
                                port=port,
                                model_name=model,
                                has_screen=has_screen,
                            )
                except Exception as mdns_err:
                    logger.debug(f"mDNS Cast discovery skipped: {mdns_err}")

            # 2. HTTP Eureka port-8008 probe fallback (catches devices when Docker is bridged + LAN_HOST is set)
            limits = httpx.Limits(max_connections=120, max_keepalive_connections=20)
            async with httpx.AsyncClient(limits=limits, timeout=1.2) as client:
                priority_ips_env = os.getenv("CAST_PRIORITY_IPS", "")
                priority_ips = [ip.strip() for ip in priority_ips_env.split(",") if ip.strip()]

                parts = self.lan_host.split(".")
                if len(parts) == 4 and parts[0] != "127":
                    subnet_prefix = ".".join(parts[:3])
                    candidate_ips = [
                        f"{subnet_prefix}.{i}" for i in range(1, 255) if f"{subnet_prefix}.{i}" not in priority_ips
                    ]
                else:
                    candidate_ips = []

                all_ips = priority_ips + candidate_ips

                tasks = [self._probe_candidate(ip, client) for ip in all_ips]
                results = await asyncio.gather(*tasks, return_exceptions=True)

                for r in results:
                    if isinstance(r, CastDevice):
                        existing = self.devices.get(r.id)
                        if existing:
                            # Preserve active playback state, queue, and position across scans!
                            existing.name = r.name
                            existing.ip = r.ip
                            existing.model_name = r.model_name
                            existing.has_screen = r.has_screen
                            existing.device_type = r.device_type
                            existing.last_seen = time.time()
                        else:
                            self.devices[r.id] = r

            self.last_scan_time = time.time()
            return [d.to_dict() for d in self.devices.values()]

    async def _probe_candidate(self, ip: str, client: httpx.AsyncClient) -> Optional[CastDevice]:
        """Probes port 8008 eureka_info for Google Cast device metadata."""
        url = f"http://{ip}:8008/setup/eureka_info?params=name,device_info"
        try:
            res = await client.get(url, headers={"User-Agent": "AudioHub-Scanner/1.0"})
            if res.status_code == 200:
                data = res.json()
                name = data.get("name") or data.get("device_info", {}).get("name")
                if not name:
                    return None
                model = data.get("device_info", {}).get("model_name") or "Google Cast Device"
                has_screen = self._determine_has_screen(name, model)
                dev_id = f"cast_{ip.replace('.', '_')}"
                return CastDevice(
                    device_id=dev_id,
                    name=name,
                    ip=ip,
                    port=8009,
                    model_name=model,
                    has_screen=has_screen,
                )
        except Exception:
            pass
        return None

    def _sync_get_chromecast(self, dev: CastDevice) -> Any:
        """Internal synchronous helper to instantiate and connect to a Chromecast device."""
        if not PYCHROMECAST_AVAILABLE:
            raise RuntimeError("pychromecast is not installed")

        client = self._cast_clients.get(dev.id)
        if client and client.socket_client and client.socket_client.is_connected:
            return client

        host_tuple = (dev.ip, dev.port, uuid.uuid4(), dev.model_name, dev.name)
        cast = pychromecast.get_chromecast_from_host(host_tuple, tries=2, timeout=3.5)
        cast.wait(timeout=3.5)

        listener = CastMediaListener(self, dev.id)
        cast.media_controller.register_status_listener(listener)

        self._cast_clients[dev.id] = cast
        return cast

    async def get_cast_client(self, dev: CastDevice) -> Any:
        return await asyncio.to_thread(self._sync_get_chromecast, dev)

    async def play_track(
        self,
        device_id: str,
        track_id: str,
        title: str,
        artist: str,
        album: Optional[str] = None,
        cover_url: Optional[str] = None,
        position_seconds: int = 0,
        duration_seconds: int = 0,
        queue: Optional[List[Dict[str, Any]]] = None,
        user_id: Optional[str] = None,
    ) -> bool:
        """Streams audio to Google Cast device using native CastV2 protocol and manages server-side queue."""
        try:
            self.loop = asyncio.get_running_loop()
        except Exception:
            pass

        dev = self.devices.get(device_id)
        if not dev:
            await self.scan_devices()
            dev = self.devices.get(device_id)
            if not dev:
                logger.error(f"Google Cast device not found: {device_id}")
                return False

        if user_id:
            dev.user_id = user_id

        # Update server-side queue if provided or sync queue_index to track_id
        if queue and isinstance(queue, list) and len(queue) > 0:
            dev.queue = queue
            found_idx = next((i for i, t in enumerate(queue) if t.get("id") == track_id), 0)
            dev.queue_index = found_idx
        elif dev.queue:
            found_idx = next((i for i, t in enumerate(dev.queue) if t.get("id") == track_id), -1)
            if found_idx >= 0:
                dev.queue_index = found_idx
            else:
                dev.queue.append({
                    "id": track_id,
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "cover_url": cover_url,
                    "duration_seconds": duration_seconds,
                })
                dev.queue_index = len(dev.queue) - 1
        else:
            dev.queue = [{
                "id": track_id,
                "title": title,
                "artist": artist,
                "album": album,
                "cover_url": cover_url,
                "duration_seconds": duration_seconds,
            }]
            dev.queue_index = 0

        # Ensure track metadata & cover art are resolved in SQLite before Chromecast requests /api/v1/stream/{track_id}
        resolved_duration = duration_seconds
        source_id_hint = None
        try:
            from ..database import SessionLocal
            from ..models import Track
            from .cover_resolver import cover_resolver, sanitize_cover_url

            db = SessionLocal()
            try:
                db_track = db.query(Track).filter(Track.id == track_id).first()
                if db_track:
                    source_id_hint = db_track.source_id
                    if (not title or title in ("Unknown Track", "Music")) and db_track.title:
                        title = db_track.title
                    if (not artist or artist in ("Unknown Artist", "AudioHub")) and db_track.artist:
                        artist = db_track.artist
                    if not album and db_track.album:
                        album = db_track.album
                    if not cover_url and db_track.cover_url:
                        cover_url = db_track.cover_url
                    if not resolved_duration and db_track.duration_seconds:
                        resolved_duration = int(db_track.duration_seconds)

                cover_url = sanitize_cover_url(cover_url, track_id=track_id, source_id=source_id_hint)

                if not cover_url:
                    cov_res = await cover_resolver.fetch_cover(
                        artist, title, track_id=track_id, source_id=source_id_hint
                    )
                    if cov_res and cov_res.get("cover_url"):
                        cover_url = sanitize_cover_url(
                            cov_res["cover_url"], track_id=track_id, source_id=source_id_hint
                        )
                        if not album and cov_res.get("album"):
                            album = cov_res["album"]
                        if cov_res.get("video_id") and not source_id_hint:
                            source_id_hint = cov_res["video_id"]

                if not db_track:
                    stype = "youtube" if track_id.startswith("yt_") else "deezer"
                    sid = source_id_hint or track_id.replace("yt_", "").replace("dz_", "")
                    db_track = Track(
                        id=track_id,
                        title=title or "Unknown Track",
                        artist=artist or "Unknown Artist",
                        album=album,
                        cover_url=cover_url or None,
                        duration_seconds=int(resolved_duration or 0),
                        source_type=stype,
                        source_id=sid,
                    )
                    db.add(db_track)
                    db.commit()
                else:
                    changed = False
                    if cover_url and db_track.cover_url != cover_url:
                        db_track.cover_url = cover_url
                        changed = True
                    if album and not db_track.album:
                        db_track.album = album
                        changed = True
                    if resolved_duration and not db_track.duration_seconds:
                        db_track.duration_seconds = int(resolved_duration)
                        changed = True
                    if changed:
                        db.commit()
            finally:
                db.close()
        except Exception as e:
            logger.debug(f"Cast DB track ensure warning: {e}")

        # Keep active queue item updated with resolved metadata & cover_url
        if dev.queue and 0 <= dev.queue_index < len(dev.queue):
            q_item = dev.queue[dev.queue_index]
            if q_item.get("id") == track_id:
                q_item["title"] = title
                q_item["artist"] = artist
                if album:
                    q_item["album"] = album
                if cover_url:
                    q_item["cover_url"] = cover_url
                if resolved_duration:
                    q_item["duration_seconds"] = resolved_duration

        # Set active track state IMMEDIATELY before blocking on _do_play so polling clients never see null/stale track
        dev.current_track = {
            "id": track_id,
            "title": title or "Unknown Track",
            "artist": artist or "Unknown Artist",
            "album": album,
            "cover_url": cover_url,
            "duration_seconds": resolved_duration,
        }
        dev.is_playing = True
        dev.is_loading = True
        dev.manually_stopped = False
        dev.started_at = time.time()
        dev.base_position = float(position_seconds or 0)
        dev.position_seconds = float(position_seconds or 0)
        dev.duration_seconds = float(resolved_duration or 0)
        dev.last_seen = time.time()

        # Build stream URL with metadata query parameters and user_id attribution
        q_params = []
        if title:
            q_params.append(f"title={urllib.parse.quote(title)}")
        if artist:
            q_params.append(f"artist={urllib.parse.quote(artist)}")
        if album:
            q_params.append(f"album={urllib.parse.quote(album)}")
        if cover_url:
            q_params.append(f"cover_url={urllib.parse.quote(cover_url)}")
        if dev.user_id:
            q_params.append(f"user_id={urllib.parse.quote(dev.user_id)}")
        qs = f"?{'&'.join(q_params)}" if q_params else ""
        stream_url = f"http://{self.lan_host}:{self.lan_port}/api/v1/stream/{track_id}{qs}"

        # Determine accurate audio MIME type (avoid hardcoding audio/mp4 for uploaded MP3/FLAC/WAV)
        from .audio_streamer import guess_audio_mime
        cast_content_type = "audio/mp4"
        try:
            from ..database import SessionLocal
            from ..models import Track
            t_db = SessionLocal()
            try:
                t_row = t_db.query(Track).filter(Track.id == track_id).first()
                if t_row and t_row.local_path:
                    cast_content_type = guess_audio_mime(t_row.local_path)
                elif t_row and t_row.source_type == "local":
                    cast_content_type = "audio/mpeg"
            finally:
                t_db.close()
        except Exception:
            pass

        def _do_play():
            cast = self._sync_get_chromecast(dev)
            full_cover = cover_url
            if full_cover and full_cover.startswith("/"):
                full_cover = f"http://{self.lan_host}:{self.lan_port}{full_cover}"
            elif not full_cover:
                full_cover = f"http://{self.lan_host}:{self.lan_port}/api/v1/tracks/{urllib.parse.quote(track_id)}/cover"

            metadata = {
                "metadataType": 3,  # MusicTrackMediaMetadata
                "title": title or "Unknown Track",
                "artist": artist or "Unknown Artist",
                "albumName": album or "AudioHub",
                "songName": title or "Unknown Track",
            }

            mc = cast.media_controller
            mc.play_media(
                url=stream_url,
                content_type=cast_content_type,
                title=title or "AudioHub Track",
                thumb=full_cover,
                current_time=float(position_seconds) if position_seconds else 0.0,
                autoplay=True,
                stream_type="BUFFERED",
                metadata=metadata,
            )
            try:
                mc.block_until_active(timeout=5.0)
            except Exception as block_err:
                logger.debug(f"Cast block_until_active non-fatal warning on {dev.name}: {block_err}")
            return True

        try:
            ok = await asyncio.to_thread(_do_play)
            if ok:
                dev.is_playing = True
                dev.started_at = time.time()
                dev.last_seen = time.time()
                self._ensure_monitor_running()
                asyncio.create_task(self._prefetch_upcoming(dev))
                return True
        except Exception as e:
            logger.error(f"Error streaming to Google Cast device {dev.name}: {e}")
            dev.is_loading = False
            self._cast_clients.pop(dev.id, None)

        return False

    async def pause(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False

        def _do_pause():
            cast = self._sync_get_chromecast(dev)
            cast.media_controller.pause()
            return True

        try:
            await asyncio.to_thread(_do_pause)
            if dev.is_playing and dev.started_at > 0:
                dev.base_position = dev.position_seconds
            dev.is_playing = False
            return True
        except Exception as e:
            logger.error(f"Cast pause error: {e}")
            return False

    async def resume(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False

        def _do_play():
            cast = self._sync_get_chromecast(dev)
            cast.media_controller.play()
            return True

        try:
            await asyncio.to_thread(_do_play)
            dev.is_playing = True
            dev.manually_stopped = False
            dev.started_at = time.time()
            self._ensure_monitor_running()
            return True
        except Exception as e:
            logger.error(f"Cast resume error: {e}")
            return False

    async def stop(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False

        dev.manually_stopped = True
        dev.is_playing = False

        def _do_stop():
            cast = self._sync_get_chromecast(dev)
            cast.media_controller.stop()
            return True

        try:
            await asyncio.to_thread(_do_stop)
            dev.current_track = None
            return True
        except Exception as e:
            logger.error(f"Cast stop error: {e}")
            return False

    async def seek(self, device_id: str, position_seconds: float) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False

        def _do_seek():
            cast = self._sync_get_chromecast(dev)
            cast.media_controller.seek(position_seconds)
            return True

        try:
            await asyncio.to_thread(_do_seek)
            dev.base_position = float(position_seconds)
            dev.position_seconds = float(position_seconds)
            dev.started_at = time.time()
            return True
        except Exception as e:
            logger.error(f"Cast seek error: {e}")
            return False

    async def set_volume(self, device_id: str, volume: float) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False

        def _do_volume():
            cast = self._sync_get_chromecast(dev)
            vol_clamp = max(0.0, min(1.0, float(volume)))
            cast.set_volume(vol_clamp)
            return True

        try:
            await asyncio.to_thread(_do_volume)
            dev.volume = volume
            return True
        except Exception as e:
            logger.error(f"Cast set_volume error: {e}")
            return False

    async def launch_custom_view(self, device_id: str) -> bool:
        """
        Launches the full AudioHub TV Leanback Player on Google Cast smart displays & TVs.
        Uses DashCast web receiver to render the live synced player, lyrics, and vinyl animations.
        """
        dev = self.devices.get(device_id)
        if not dev:
            await self.scan_devices()
            dev = self.devices.get(device_id)
            if not dev:
                logger.error(f"Cast device not found: {device_id}")
                return False

        def _do_launch():
            cast = self._sync_get_chromecast(dev)
            dashcast = DashCastController()
            cast.register_handler(dashcast)
            tv_url = f"http://{self.lan_host}:{self.lan_port}/?tab=tv"
            dashcast.load_url(tv_url, force=True)
            return True

        try:
            ok = await asyncio.to_thread(_do_launch)
            if ok:
                dev.is_playing = True
                dev.last_seen = time.time()
                return True
        except Exception as e:
            logger.error(f"Error launching TV view on Google Cast device {dev.name}: {e}")

        return False


cast_service = CastService()
