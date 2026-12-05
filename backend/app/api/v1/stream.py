import os
import json
import asyncio
import logging
from typing import Optional, List, Dict, Any
from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response, HTTPException, Header, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ... import database as app_db
from ...database import get_db
from ...models import Track, ListeningHistory, User, UserActivityLog, utc_now
from ...services.audio_streamer import audio_streamer, guess_audio_mime
from ...services.diagnostic_logger import diagnostic_logger

logger = logging.getLogger(__name__)
router = APIRouter()

class PrefetchReq(BaseModel):
    track_ids: Optional[List[str]] = None
    tracks: Optional[List[Dict[str, Any]]] = None

@router.post("/prefetch")
async def prefetch_queue_tracks(
    data: PrefetchReq,
    db: Session = Depends(get_db)
):
    """
    Preemptively ensure metadata and resolve audio stream URLs in the background for upcoming tracks in queue.
    Enables instant (0ms delay) song switching and proactive disk caching.
    """
    if data.tracks:
        for t_data in data.tracks:
            tid = t_data.get("id")
            if not tid:
                continue
            existing = db.query(Track).filter(Track.id == tid).first()
            if not existing:
                clean_source_id = t_data.get("source_id") or tid.replace("yt_", "").replace("dz_", "")
                from ...services.cover_resolver import sanitize_cover_url
                clean_cover = sanitize_cover_url(t_data.get("cover_url"), track_id=tid, source_id=clean_source_id)
                new_track = Track(
                    id=tid,
                    title=t_data.get("title") or "Unknown Track",
                    artist=t_data.get("artist") or "Unknown Artist",
                    album=t_data.get("album"),
                    duration_seconds=t_data.get("duration_seconds", 0),
                    cover_url=clean_cover or None,
                    source_type=t_data.get("source_type", "youtube"),
                    source_id=clean_source_id,
                    is_cached=False
                )
                try:
                    db.add(new_track)
                    db.commit()
                except Exception:
                    db.rollback()

    ids = [t["id"] for t in data.tracks if t.get("id")] if data.tracks else (data.track_ids or [])
    if ids:
        asyncio.create_task(audio_streamer.prefetch_tracks(ids[:3], app_db.SessionLocal))
    return {"status": "prefetching", "count": len(ids[:3]) if ids else 0}

@router.get("/{track_id}/info")
async def get_track_audio_info(
    track_id: str,
    db: Session = Depends(get_db)
):
    """
    Returns audio source metadata, YouTube video match details, and stream status.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        # Fallback: Resolve external track details directly for shared link previews
        try:
            from ...services.metadata import get_http_client
            if track_id.startswith("dz_"):
                clean_id = track_id.replace("dz_", "")
                client = get_http_client()
                resp = await client.get(f"https://api.deezer.com/track/{clean_id}")
                if resp.status_code == 200:
                    d = resp.json()
                    if d.get("title"):
                        return {
                            "id": track_id,
                            "title": d.get("title"),
                            "artist": d.get("artist", {}).get("name", "Unknown Artist"),
                            "album": d.get("album", {}).get("title", ""),
                            "cover_url": d.get("album", {}).get("cover_xl") or d.get("album", {}).get("cover_big") or d.get("album", {}).get("cover_medium"),
                            "duration_seconds": d.get("duration", 0),
                            "source_type": "deezer",
                            "source_id": clean_id,
                            "is_cached": False,
                            "is_uploaded": False,
                            "youtube_id": None,
                            "youtube_url": None
                        }
        except Exception as e:
            logger.warning(f"Failed to resolve shared track {track_id}: {e}")

        raise HTTPException(status_code=404, detail="Track not found")

    yt_id = track.source_id if track.source_type == "youtube" else None
    return {
        "id": track.id,
        "title": track.title,
        "artist": track.artist,
        "album": track.album,
        "cover_url": track.cover_url,
        "duration_seconds": track.duration_seconds,
        "source_type": track.source_type,
        "source_id": track.source_id,
        "is_cached": track.is_cached,
        "is_uploaded": track.is_uploaded,
        "youtube_id": yt_id,
        "youtube_url": f"https://www.youtube.com/watch?v={yt_id}" if yt_id else None
    }

@router.api_route("/{track_id}", methods=["GET", "HEAD"])
async def stream_audio(
    track_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    title: Optional[str] = None,
    artist: Optional[str] = None,
    album: Optional[str] = None,
    cover_url: Optional[str] = None,
    retry: Optional[int] = None,
    force_refresh: bool = False,
    quality: Optional[str] = Query(None, description="Audio quality: 'normal' or 'low'"),
    user_id: Optional[str] = Query(None),
    token: Optional[str] = Query(None),
    x_user_id: Optional[str] = Header(None, alias="X-User-Id"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db)
):
    """
    Direct audio streaming endpoint with full HTTP 206 Range Request support.
    """
    track = db.query(Track).filter(Track.id == track_id).first()
    from ...services.cover_resolver import sanitize_cover_url
    source_id = track_id.replace("yt_", "").replace("dz_", "")
    clean_cover = sanitize_cover_url(cover_url, track_id=track_id, source_id=source_id)

    if not track:
        # Create virtual track record from id and incoming metadata
        source_type = "youtube" if track_id.startswith("yt_") else "deezer"
        clean_title = title.strip() if (title and title.strip() and title != "Unknown Track") else "Unknown Track"
        clean_artist = artist.strip() if (artist and artist.strip() and artist != "Unknown Artist") else "Unknown Artist"
        track = Track(
            id=track_id,
            title=clean_title,
            artist=clean_artist,
            album=album,
            cover_url=clean_cover or None,
            source_type=source_type,
            source_id=source_id,
            is_cached=False
        )
        try:
            db.add(track)
            db.commit()
            db.refresh(track)
        except Exception:
            db.rollback()
            track = db.query(Track).filter(Track.id == track_id).first()
    else:
        # If existing track has missing metadata or cover_url, repair it with incoming parameters!
        changed = False
        needs_repair = not track.title or track.title == "Unknown Track" or not track.artist or track.artist == "Unknown Artist"
        if needs_repair and title and title.strip() and title != "Unknown Track":
            track.title = title.strip()
            if artist and artist.strip() and artist != "Unknown Artist":
                track.artist = artist.strip()
            if album:
                track.album = album.strip()
            if track.source_id in ["QQp0uV11d1g", "PzsCRfat_QQ"]:
                track.source_type = "deezer" if track.id.startswith("dz_") else "youtube"
                track.source_id = source_id
            changed = True
        if clean_cover and (not track.cover_url or "?sqp=" in (track.cover_url or "")):
            track.cover_url = clean_cover
            changed = True
        elif not track.cover_url:
            fallback_cov = sanitize_cover_url("", track_id=track.id, source_id=track.source_id)
            if fallback_cov:
                track.cover_url = fallback_cov
                changed = True
        if changed:
            db.commit()
            db.refresh(track)

    if request.method == "HEAD":
        file_size = track.file_size_bytes or 0
        if not file_size and track.local_path and os.path.exists(track.local_path):
            file_size = os.path.getsize(track.local_path)
        content_length = str(file_size) if file_size > 0 else "5242880"

        # Determine accurate MIME container type
        if track.local_path:
            mime_type = guess_audio_mime(track.local_path)
        elif getattr(track, "source_type", None) == "local":
            mime_type = "audio/mpeg"
        else:
            mime_type = "audio/mp4"

        is_mp4 = any(x in mime_type.lower() for x in ["mp4", "m4a", "aac"])
        dlna_pn = "AAC_ISO" if is_mp4 else "MP3"

        return Response(
            status_code=200,
            headers={
                "Content-Type": mime_type,
                "Accept-Ranges": "bytes",
                "Content-Length": content_length,
                "contentFeatures.dlna.org": f"DLNA.ORG_PN={dlna_pn};DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01500000000000000000000000000000",
                "transferMode.dlna.org": "Streaming"
            }
        )

    range_header = (request.headers.get("Range") or "").strip()
    # Skip Safari/iOS 2-byte initial probe ("bytes=0-1") so we don't double-log or block stream start
    is_probe_range = range_header == "bytes=0-1"
    is_initial_start = (not range_header or range_header.startswith("bytes=0-")) and not is_probe_range

    # Offload stream activity & listening history writes to BackgroundTasks so stream TTFB is never blocked
    if is_initial_start:
        client_ip = request.client.host if request.client else "unknown"
        user_agent = request.headers.get("user-agent", "unknown")[:250]

        effective_id = user_id or token or x_user_id
        if not effective_id:
            effective_id = request.query_params.get("user_id") or request.query_params.get("token")
        if not effective_id and authorization:
            parts = authorization.split()
            if len(parts) == 2 and parts[0].lower() == "bearer":
                effective_id = parts[1]
            elif authorization:
                effective_id = authorization.strip()
        if not effective_id:
            effective_id = request.cookies.get("audiohub_user_id") or request.cookies.get("user_id")

        track_id_val = track.id
        track_artist_val = track.artist
        track_title_val = track.title

        def _record_stream_activity():
            bg_db = app_db.SessionLocal()
            try:
                t_row = bg_db.query(Track).filter(Track.id == track_id_val).first()
                user = None
                if effective_id:
                    user = bg_db.query(User).filter(User.id == effective_id, User.is_active == True).first()
                if not user:
                    active_users = bg_db.query(User).filter(User.last_playback_state.isnot(None)).all()
                    for u in active_users:
                        try:
                            state = json.loads(u.last_playback_state)
                            cur_t = state.get("current_track") or {}
                            if cur_t.get("id") == track_id_val:
                                user = u
                                break
                        except Exception:
                            pass
                if not user and client_ip and client_ip != "unknown":
                    recent_act = bg_db.query(UserActivityLog).filter(
                        UserActivityLog.ip_address == client_ip,
                        UserActivityLog.user_id.isnot(None),
                        UserActivityLog.action != "stream"
                    ).order_by(UserActivityLog.created_at.desc()).first()
                    if recent_act and recent_act.user_id:
                        user = bg_db.query(User).filter(User.id == recent_act.user_id, User.is_active == True).first()

                if t_row:
                    t_row.play_count = (t_row.play_count or 0) + 1
                    t_row.last_played_at = utc_now()
                if user:
                    bg_db.add(ListeningHistory(
                        user_id=user.id,
                        track_id=track_id_val,
                        played_at=utc_now()
                    ))
                username_display = (user.display_name or user.username or user.email or user.id) if user else "Anonymous"
                bg_db.add(UserActivityLog(
                    user_id=user.id if user else None,
                    username=username_display,
                    action="stream",
                    details=f"{track_artist_val} - {track_title_val}",
                    ip_address=client_ip,
                    user_agent=user_agent
                ))
                bg_db.commit()
            except Exception as e:
                logger.warning(f"Could not record stream activity: {e}")
                bg_db.rollback()
            finally:
                bg_db.close()

        background_tasks.add_task(_record_stream_activity)

    eff_quality = "low" if (quality or "").strip().lower() == "low" else "normal"
    try:
        return await audio_streamer.stream_track(
            track,
            request,
            db,
            force_refresh=bool(force_refresh or retry),
            quality=eff_quality,
        )
    except Exception as e:
        diagnostic_logger.log_event(
            source="stream",
            message=f"Stream error on '{track.artist} - {track.title}' ({track.id}): {str(e)}",
            level="ERROR",
            details=str(e),
            db=db
        )
        raise
