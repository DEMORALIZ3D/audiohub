import asyncio
import logging
import re
from typing import Optional, Dict, Any
import httpx
from ..models import Track

from .http_client import get_http_client

logger = logging.getLogger("audiohub.cover_resolver")


def sanitize_cover_url(
    cover_url: Optional[str],
    track_id: Optional[str] = None,
    source_id: Optional[str] = None,
) -> str:
    """
    Normalizes and repairs cover URLs:
    - Strips expiring '?sqp=...' WebP query strings from YouTube i.ytimg.com URLs
      so Chromecast and browsers always receive a permanent baseline JPEG.
    - Upgrades low-res w60/w120 yt3.googleusercontent.com thumbnails to w544-h544.
    - Synthesizes a guaranteed YouTube thumbnail if cover_url is empty and a YouTube video ID is known.
    """
    url = (cover_url or "").strip()
    if url:
        if "i.ytimg.com/vi/" in url and "?" in url:
            url = url.split("?", 1)[0]
        elif "googleusercontent.com/" in url:
            url = re.sub(r"=w\d+-h\d+([^&\s]*)", r"=w544-h544\1", url)
        return url

    yt_id = None
    if track_id and track_id.startswith("yt_") and len(track_id) > 3:
        yt_id = track_id[3:]
    elif (
        source_id
        and len(source_id) == 11
        and not source_id.isdigit()
        and source_id not in ("QQp0uV11d1g", "PzsCRfat_QQ")
    ):
        yt_id = source_id

    if yt_id:
        return f"https://i.ytimg.com/vi/{yt_id}/hqdefault.jpg"

    return ""


class CoverResolver:
    def __init__(self):
        self.is_running = False
        self.processed = 0
        self.total = 0
        self.updated = 0

    async def fetch_cover(
        self,
        artist: str,
        title: str,
        track_id: Optional[str] = None,
        source_id: Optional[str] = None,
    ) -> Optional[Dict[str, str]]:
        """
        Attempt to resolve high-res album cover and album title using:
        1. Direct Deezer Track ID lookup (if real dz_ track)
        2. Deezer Search (artist + title, or title alone if 'Artist - Title' formatted)
        3. iTunes Search API
        4. YouTube Music search fallback (for remixes, dubplates, and YouTube-exclusive tracks)
        5. Direct YouTube video ID thumbnail synthesis
        """
        clean_artist = (artist or "").replace(";", ", ").replace("\xa0", " ").strip()
        clean_title = (title or "").replace("\xa0", " ").strip()

        client = get_http_client()

        # 0. Try direct Deezer track lookup if ID is numeric and not an MD5 hash import
        dz_num = None
        if track_id and track_id.startswith("dz_"):
            cand = track_id[3:]
            if cand.isdigit():
                dz_num = cand
        elif source_id and source_id.isdigit():
            dz_num = source_id

        if dz_num:
            try:
                resp = await client.get(f"https://api.deezer.com/track/{dz_num}")
                if resp.status_code == 200:
                    d = resp.json()
                    if d and not d.get("error"):
                        album_data = d.get("album") or {}
                        cover = (
                            album_data.get("cover_xl")
                            or album_data.get("cover_big")
                            or album_data.get("cover_medium")
                            or ""
                        )
                        if cover:
                            return {
                                "cover_url": cover,
                                "album": album_data.get("title", ""),
                                "title": d.get("title") or clean_title,
                                "artist": (d.get("artist") or {}).get("name") or clean_artist,
                            }
            except Exception as e:
                logger.debug(f"Deezer direct ID lookup error for {dz_num}: {e}")

        if not clean_title or clean_title.lower() in ["unknown track", "audio", "music"]:
            fallback_yt = sanitize_cover_url("", track_id=track_id, source_id=source_id)
            if fallback_yt:
                return {"cover_url": fallback_yt, "album": "YouTube Music"}
            return None

        primary_artist = re.split(r"[,;&]|(\bfeat\.?\b)", clean_artist)[0].strip() if clean_artist else ""
        if primary_artist.lower() in ("unknown artist", "various artists", "audiohub", "youtube artist"):
            primary_artist = ""

        search_queries = []
        if primary_artist and primary_artist.lower() not in clean_title.lower():
            search_queries.append(f"{primary_artist} {clean_title}".strip())
        search_queries.append(clean_title)

        # 1. Try Deezer Search
        for q in search_queries:
            try:
                resp = await client.get("https://api.deezer.com/search", params={"q": q, "limit": "1"})
                if resp.status_code == 200:
                    data = resp.json().get("data", [])
                    if data:
                        top = data[0]
                        album_data = top.get("album", {})
                        cover = (
                            album_data.get("cover_big")
                            or album_data.get("cover_xl")
                            or album_data.get("cover_medium")
                            or ""
                        )
                        album_name = album_data.get("title", "")
                        if cover:
                            return {"cover_url": cover, "album": album_name}
            except Exception as e:
                logger.debug(f"Deezer search error for '{q}': {e}")

        # 2. Try iTunes Search API as fallback
        for q in search_queries:
            try:
                resp = await client.get(
                    "https://itunes.apple.com/search",
                    params={"term": q, "entity": "song", "limit": "1"},
                )
                if resp.status_code == 200:
                    results = resp.json().get("results", [])
                    if results:
                        top = results[0]
                        art = top.get("artworkUrl100", "")
                        if art:
                            cover = art.replace("100x100bb", "600x600bb")
                            album_name = top.get("collectionName", "")
                            return {"cover_url": cover, "album": album_name}
            except Exception as e:
                logger.debug(f"iTunes search error for '{q}': {e}")

        # 3. Try YouTube Music Search (handles remixes, dubplates, DEEPROT, Makina, etc.)
        try:
            from .audio_streamer import get_ytmusic
            ytm = get_ytmusic()
            if ytm:
                yt_query = search_queries[0]
                yt_results = await asyncio.to_thread(ytm.search, yt_query, limit=3)
                for item in yt_results or []:
                    vid = item.get("videoId")
                    thumbs = item.get("thumbnails") or []
                    if vid:
                        return {
                            "cover_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                            "album": (item.get("album") or {}).get("name") or "",
                            "video_id": vid,
                        }
                    if thumbs:
                        t_url = sanitize_cover_url(thumbs[-1].get("url"))
                        if t_url:
                            return {"cover_url": t_url, "album": ""}
        except Exception as e:
            logger.debug(f"YTMusic cover search error for '{clean_title}': {e}")

        # 4. Direct YouTube ID thumbnail synthesis
        fallback_yt = sanitize_cover_url("", track_id=track_id, source_id=source_id)
        if fallback_yt:
            return {"cover_url": fallback_yt, "album": "YouTube Music"}

        return None

    async def run_enrichment(self, session_factory, limit: int = 1000):
        if self.is_running:
            logger.info("Cover enrichment task is already running.")
            return

        self.is_running = True
        self.processed = 0
        self.updated = 0
        logger.info("Starting background cover art enrichment task...")

        try:
            db = session_factory()
            try:
                tracks = (
                    db.query(Track)
                    .filter(
                        (Track.cover_url == None)
                        | (Track.cover_url == "")
                        | (Track.cover_url.like("%?sqp=%"))
                    )
                    .limit(limit)
                    .all()
                )
                self.total = len(tracks)
                logger.info(f"Found {self.total} tracks needing cover art or URL normalization.")

                for track in tracks:
                    self.processed += 1
                    try:
                        if track.cover_url and "?sqp=" in track.cover_url:
                            track.cover_url = sanitize_cover_url(
                                track.cover_url, track_id=track.id, source_id=track.source_id
                            )
                            db.commit()
                            self.updated += 1
                            continue

                        res = await self.fetch_cover(
                            track.artist,
                            track.title,
                            track_id=track.id,
                            source_id=track.source_id,
                        )
                        if res and res.get("cover_url"):
                            track.cover_url = sanitize_cover_url(
                                res["cover_url"], track_id=track.id, source_id=track.source_id
                            )
                            if (
                                not track.album
                                or track.album in ["Liked Songs", "Single", "Unknown Album"]
                            ) and res.get("album"):
                                track.album = res["album"]
                            if (
                                res.get("video_id")
                                and track.source_type == "import"
                                and (not track.source_id or track.source_id.isdigit())
                            ):
                                track.source_id = res["video_id"]
                            db.commit()
                            self.updated += 1
                    except Exception as e:
                        logger.warning(f"Error enriching track {track.id} ({track.title}): {e}")

                    # Slight throttle to be polite to external APIs
                    await asyncio.sleep(0.1)

            finally:
                db.close()

            logger.info(f"Cover enrichment completed. Updated {self.updated}/{self.total} tracks.")
        except Exception as e:
            logger.error(f"Error in cover enrichment task: {e}")
        finally:
            self.is_running = False

    def get_status(self) -> Dict[str, Any]:
        return {
            "is_running": self.is_running,
            "processed": self.processed,
            "total": self.total,
            "updated": self.updated,
        }


cover_resolver = CoverResolver()
