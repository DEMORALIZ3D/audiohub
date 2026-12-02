import asyncio
import html
import logging
import os
import re
import socket
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Any
import httpx

logger = logging.getLogger(__name__)


class DlnaDevice:
    def __init__(
        self,
        device_id: str,
        name: str,
        ip: str,
        control_url: str,
        rendering_control_url: Optional[str] = None,
        model_name: Optional[str] = None,
        device_type: str = "tv"
    ):
        self.id = device_id
        self.name = name
        self.ip = ip
        self.control_url = control_url
        self.rendering_control_url = rendering_control_url
        self.model_name = model_name
        self.device_type = device_type
        self.is_playing = False
        self.current_track: Optional[Dict[str, Any]] = None
        self.position_seconds: float = 0.0
        self.duration_seconds: float = 0.0
        self.volume: float = 0.5
        self.last_seen: float = time.time()
        self.queue: List[Dict[str, Any]] = []
        self.queue_index: int = 0
        self.user_id: Optional[str] = None
        self.started_at: float = 0.0
        self.base_position: float = 0.0
        self.last_advance_at: float = 0.0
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
            "is_dlna": True,
            "ip": self.ip,
            "model": self.model_name
        }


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


class DlnaService:
    def __init__(self):
        self.devices: Dict[str, DlnaDevice] = {}
        self.last_scan_time = 0.0
        self._scan_lock = asyncio.Lock()
        self.lan_host = _detect_lan_host()
        self.lan_port = int(os.getenv("PORT", "4533"))
        self.on_track_ended_callback: Optional[Any] = None
        self.on_track_changed_callback: Optional[Any] = None
        self._monitor_task: Optional[asyncio.Task] = None

    def _ensure_monitor_running(self):
        try:
            loop = asyncio.get_running_loop()
            if self._monitor_task is None or self._monitor_task.done():
                self._monitor_task = loop.create_task(self._monitor_loop())
        except Exception:
            pass

    async def _monitor_loop(self):
        while True:
            await asyncio.sleep(2.0)
            try:
                any_active = False
                now = time.time()
                for dev_id, dev in list(self.devices.items()):
                    if not dev.is_playing or not dev.current_track:
                        continue
                    any_active = True
                    if dev.started_at > 0:
                        elapsed = max(0.0, now - dev.started_at)
                        est_pos = dev.base_position + elapsed
                        dur = dev.duration_seconds or float(dev.current_track.get("duration_seconds") or 0)
                        if dur > 0:
                            dev.position_seconds = min(est_pos, dur)
                        else:
                            dev.position_seconds = est_pos

                        if dur > 10 and est_pos >= dur + 1.5 and not dev.manually_stopped:
                            logger.info(f"DLNA monitor advancing {dev.name} ({dev_id}) after {dur:.1f}s.")
                            await self.handle_track_finished(dev_id)

                if not any_active:
                    return
            except Exception as e:
                logger.debug(f"DLNA monitor loop warning: {e}")

    async def handle_track_finished(self, dev_id: str):
        dev = self.devices.get(dev_id)
        if not dev:
            return
        now = time.time()
        if (now - dev.last_advance_at) < 4.0:
            return
        dev.last_advance_at = now
        dev.is_playing = False

        if dev.queue and (dev.queue_index + 1) < len(dev.queue):
            dev.queue_index += 1
            next_track = dev.queue[dev.queue_index]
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
                    await self.on_track_changed_callback(dev_id, next_track, dev.queue_index, dev.queue)
                except Exception:
                    pass
            return

        if self.on_track_ended_callback:
            try:
                await self.on_track_ended_callback(dev_id)
            except Exception:
                pass

    async def play_next(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False
        dev.last_advance_at = 0.0
        await self.handle_track_finished(device_id)
        return True

    async def play_prev(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False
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
                    await self.on_track_changed_callback(device_id, prev_track, dev.queue_index, dev.queue)
                except Exception:
                    pass
            return ok
        return False

    def get_cached_devices(self) -> List[Dict[str, Any]]:
        return [d.to_dict() for d in self.devices.values()]

    async def scan_devices(self, force: bool = False) -> List[Dict[str, Any]]:
        """
        Asynchronously scan the home subnet for DLNA / UPnP MediaRenderers.
        Caches results for 45 seconds to keep device picker lightning fast.
        """
        now = time.time()
        if not force and (now - self.last_scan_time) < 45.0 and self.devices:
            return [d.to_dict() for d in self.devices.values()]

        async with self._scan_lock:
            if not force and (time.time() - self.last_scan_time) < 45.0 and self.devices:
                return [d.to_dict() for d in self.devices.values()]

            limits = httpx.Limits(max_connections=150, max_keepalive_connections=30)
            async with httpx.AsyncClient(limits=limits, timeout=1.2) as client:
                priority_ips_env = os.getenv("DLNA_PRIORITY_IPS") or os.getenv("CAST_PRIORITY_IPS", "")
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
                    if isinstance(r, DlnaDevice):
                        existing = self.devices.get(r.id)
                        if existing:
                            existing.name = r.name
                            existing.ip = r.ip
                            existing.control_url = r.control_url
                            existing.rendering_control_url = r.rendering_control_url
                            existing.model_name = r.model_name
                            existing.device_type = r.device_type
                            existing.last_seen = time.time()
                        else:
                            self.devices[r.id] = r

            self.last_scan_time = time.time()
            return [d.to_dict() for d in self.devices.values()]

    async def _probe_candidate(self, ip: str, client: httpx.AsyncClient) -> Optional[DlnaDevice]:
        """Probes a specific LAN IP for DLNA MediaRenderer description XML."""
        endpoints = [
            (f"http://{ip}:9197/dmr", 9197),
            (f"http://{ip}:7676/rcr/", 7676),
            (f"http://{ip}:3600/ssdp/device-desc.xml", 3600)
        ]

        for url, port in endpoints:
            try:
                resp = await client.get(url)
                if resp.status_code == 200 and ("MediaRenderer" in resp.text or "AVTransport" in resp.text):
                    root = ET.fromstring(resp.text)
                    fn = root.find(".//{urn:schemas-upnp-org:device-1-0}friendlyName")
                    mn = root.find(".//{urn:schemas-upnp-org:device-1-0}modelName")
                    ctrl = root.find(".//{urn:schemas-upnp-org:device-1-0}service[{urn:schemas-upnp-org:device-1-0}serviceType='urn:schemas-upnp-org:service:AVTransport:1']/{urn:schemas-upnp-org:device-1-0}controlURL")
                    rend = root.find(".//{urn:schemas-upnp-org:device-1-0}service[{urn:schemas-upnp-org:device-1-0}serviceType='urn:schemas-upnp-org:service:RenderingControl:1']/{urn:schemas-upnp-org:device-1-0}controlURL")

                    if ctrl is not None and ctrl.text:
                        name = fn.text.replace("&quot;", '"') if fn is not None and fn.text else f"Speaker ({ip})"
                        model = mn.text if mn is not None else "DLNA DMR"
                        
                        ctrl_path = ctrl.text
                        if not ctrl_path.startswith("http"):
                            ctrl_url = f"http://{ip}:{port}{ctrl_path if ctrl_path.startswith('/') else '/' + ctrl_path}"
                        else:
                            ctrl_url = ctrl_path

                        rend_url = None
                        if rend is not None and rend.text:
                            rend_path = rend.text
                            if not rend_path.startswith("http"):
                                rend_url = f"http://{ip}:{port}{rend_path if rend_path.startswith('/') else '/' + rend_path}"
                            else:
                                rend_url = rend_path

                        clean_name = name.lower()
                        is_tv = "tv" in clean_name or "oled" in clean_name or "display" in clean_name or "screen" in clean_name
                        dev_type = "tv" if is_tv else "speaker"

                        dev_id = f"dlna_{ip.replace('.', '_')}"
                        return DlnaDevice(
                            device_id=dev_id,
                            name=name,
                            ip=ip,
                            control_url=ctrl_url,
                            rendering_control_url=rend_url,
                            model_name=model,
                            device_type=dev_type
                        )
            except Exception:
                continue

        return None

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
        """Sends SetAVTransportURI and Play commands to the target DLNA device."""
        dev = self.devices.get(device_id)
        if not dev:
            await self.scan_devices()
            dev = self.devices.get(device_id)
            if not dev:
                logger.error(f"DLNA device not found: {device_id}")
                return False

        if user_id:
            dev.user_id = user_id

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

        resolved_duration = duration_seconds
        try:
            from ..database import SessionLocal
            from ..models import Track
            from .cover_resolver import cover_resolver, sanitize_cover_url

            db = SessionLocal()
            try:
                db_track = db.query(Track).filter(Track.id == track_id).first()
                source_id_hint = db_track.source_id if db_track else None
                if db_track:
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
                        if db_track and cover_url:
                            db_track.cover_url = cover_url
                            db.commit()
            finally:
                db.close()
        except Exception as e:
            logger.debug(f"DLNA DB track ensure warning: {e}")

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

        dev.current_track = {
            "id": track_id,
            "title": title or "Unknown Track",
            "artist": artist or "Unknown Artist",
            "album": album,
            "cover_url": cover_url,
            "duration_seconds": resolved_duration,
        }
        dev.is_playing = True
        dev.manually_stopped = False
        dev.started_at = time.time()
        dev.base_position = float(position_seconds or 0)
        dev.position_seconds = float(position_seconds or 0)
        dev.duration_seconds = float(resolved_duration or 0)
        dev.last_seen = time.time()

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

        full_cover = cover_url
        if full_cover and full_cover.startswith("/"):
            full_cover = f"http://{self.lan_host}:{self.lan_port}{full_cover}"
        elif not full_cover:
            full_cover = f"http://{self.lan_host}:{self.lan_port}/api/v1/tracks/{urllib.parse.quote(track_id)}/cover"

        clean_title = html.escape(title or "Unknown Track")
        clean_artist = html.escape(artist or "Unknown Artist")
        clean_album = html.escape(album or "AudioHub")
        album_art_xml = f"<upnp:albumArtURI>{html.escape(full_cover)}</upnp:albumArtURI>" if full_cover else ""

        didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="http://purl.org/dc/elements/1.1/" '
            'xmlns:dlna="urn:schemas-dlna-org:metadata-1-0/">'
            '<item id="0" parentID="-1" restricted="1">'
            f'<dc:title>{clean_title}</dc:title>'
            f'<dc:creator>{clean_artist}</dc:creator>'
            f'<upnp:artist>{clean_artist}</upnp:artist>'
            f'<upnp:album>{clean_album}</upnp:album>'
            f'{album_art_xml}'
            '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
            f'<res protocolInfo="http-get:*:audio/mp4:DLNA.ORG_PN=AAC_ISO;DLNA.ORG_OP=01;DLNA.ORG_FLAGS=01500000000000000000000000000000">{html.escape(stream_url)}</res>'
            f'<res protocolInfo="http-get:*:audio/mpeg:DLNA.ORG_PN=MP3;DLNA.ORG_OP=01;DLNA.ORG_FLAGS=01500000000000000000000000000000">{html.escape(stream_url)}</res>'
            f'<res protocolInfo="http-get:*:*:*">{html.escape(stream_url)}</res>'
            '</item>'
            '</DIDL-Lite>'
        )

        set_uri_body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:SetAVTransportURI xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <CurrentURI>{html.escape(stream_url)}</CurrentURI>
      <CurrentURIMetaData>{html.escape(didl)}</CurrentURIMetaData>
    </u:SetAVTransportURI>
  </s:Body>
</s:Envelope>"""

        play_body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <Speed>1</Speed>
    </u:Play>
  </s:Body>
</s:Envelope>"""

        async with httpx.AsyncClient(timeout=4.0) as client:
            try:
                r1 = await client.post(
                    dev.control_url,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#SetAVTransportURI"'
                    },
                    content=set_uri_body.encode('utf-8')
                )
                if r1.status_code != 200:
                    logger.warning(f"DLNA SetAVTransportURI failed for {dev.name}: {r1.status_code} {r1.text}")
                    return False

                r2 = await client.post(
                    dev.control_url,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#Play"'
                    },
                    content=play_body.encode('utf-8')
                )
                if r2.status_code == 200:
                    dev.is_playing = True
                    dev.manually_stopped = False
                    dev.started_at = time.time()
                    dev.base_position = float(position_seconds or 0)
                    dev.position_seconds = float(position_seconds or 0)
                    dev.duration_seconds = float(duration_seconds or 0)
                    dev.current_track = {
                        "id": track_id,
                        "title": title,
                        "artist": artist,
                        "album": album,
                        "cover_url": cover_url,
                        "duration_seconds": duration_seconds,
                    }
                    dev.last_seen = time.time()
                    self._ensure_monitor_running()
                    return True
                else:
                    logger.warning(f"DLNA Play failed for {dev.name}: {r2.status_code} {r2.text}")
                    return False
            except Exception as e:
                logger.error(f"DLNA play_track error on {dev.name}: {e}")
                return False

    async def pause(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False
        body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Pause xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
    </u:Pause>
  </s:Body>
</s:Envelope>"""
        async with httpx.AsyncClient(timeout=3.0) as client:
            try:
                r = await client.post(
                    dev.control_url,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#Pause"'
                    },
                    content=body.encode('utf-8')
                )
                if r.status_code == 200:
                    if dev.is_playing and dev.started_at > 0:
                        dev.base_position = dev.position_seconds
                    dev.is_playing = False
                    return True
            except Exception as e:
                logger.error(f"DLNA pause error: {e}")
        return False

    async def resume(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False
        body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Play xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
      <Speed>1</Speed>
    </u:Play>
  </s:Body>
</s:Envelope>"""
        async with httpx.AsyncClient(timeout=3.0) as client:
            try:
                r = await client.post(
                    dev.control_url,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#Play"'
                    },
                    content=body.encode('utf-8')
                )
                if r.status_code == 200:
                    dev.is_playing = True
                    dev.manually_stopped = False
                    dev.started_at = time.time()
                    self._ensure_monitor_running()
                    return True
            except Exception as e:
                logger.error(f"DLNA resume error: {e}")
        return False

    async def stop(self, device_id: str) -> bool:
        dev = self.devices.get(device_id)
        if not dev:
            return False
        dev.manually_stopped = True
        dev.is_playing = False
        body = """<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:Stop xmlns:u="urn:schemas-upnp-org:service:AVTransport:1">
      <InstanceID>0</InstanceID>
    </u:Stop>
  </s:Body>
</s:Envelope>"""
        async with httpx.AsyncClient(timeout=3.0) as client:
            try:
                r = await client.post(
                    dev.control_url,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPACTION": '"urn:schemas-upnp-org:service:AVTransport:1#Stop"'
                    },
                    content=body.encode('utf-8')
                )
                if r.status_code == 200:
                    dev.current_track = None
                    return True
            except Exception as e:
                logger.error(f"DLNA stop error: {e}")
        return False

    async def set_volume(self, device_id: str, volume_percent: int) -> bool:
        dev = self.devices.get(device_id)
        if not dev or not dev.rendering_control_url:
            return False
        clamped = max(0, min(100, int(volume_percent)))
        body = f"""<?xml version="1.0" encoding="utf-8"?>
<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" s:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">
  <s:Body>
    <u:SetVolume xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">
      <InstanceID>0</InstanceID>
      <Channel>Master</Channel>
      <DesiredVolume>{clamped}</DesiredVolume>
    </u:SetVolume>
  </s:Body>
</s:Envelope>"""
        async with httpx.AsyncClient(timeout=3.0) as client:
            try:
                r = await client.post(
                    dev.rendering_control_url,
                    headers={
                        "Content-Type": 'text/xml; charset="utf-8"',
                        "SOAPACTION": '"urn:schemas-upnp-org:service:RenderingControl:1#SetVolume"'
                    },
                    content=body.encode('utf-8')
                )
                if r.status_code == 200:
                    dev.volume = clamped / 100.0
                    return True
            except Exception as e:
                logger.error(f"DLNA set_volume error: {e}")
        return False


dlna_service = DlnaService()
