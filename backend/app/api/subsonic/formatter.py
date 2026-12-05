import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from fastapi import Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from ...models import Track
from ...services.cover_resolver import sanitize_cover_url


_LRC_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_CALLBACK_SAFE_RE = re.compile(r"^[A-Za-z0-9_.$]+$")

_EXT_MIME_MAP: Dict[str, Tuple[str, str]] = {
    ".mp3": ("audio/mpeg", "mp3"),
    ".flac": ("audio/flac", "flac"),
    ".ogg": ("audio/ogg", "ogg"),
    ".opus": ("audio/opus", "opus"),
    ".wav": ("audio/wav", "wav"),
    ".aac": ("audio/aac", "aac"),
    ".m4a": ("audio/mp4", "m4a"),
    ".mp4": ("audio/mp4", "m4a"),
    ".webm": ("audio/webm", "webm"),
}


def iso_utc(dt: Optional[datetime]) -> str:
    if not dt:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if dt.tzinfo is None:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _dict_to_xml(elem: ET.Element, payload: Any) -> None:
    if not isinstance(payload, dict):
        if payload is not None:
            elem.text = _scalar_to_str(payload)
        return

    for key, val in payload.items():
        if val is None:
            continue
        if key == "value" and not isinstance(val, (dict, list)):
            elem.text = _scalar_to_str(val)
        elif isinstance(val, dict):
            child = ET.SubElement(elem, key)
            _dict_to_xml(child, val)
        elif isinstance(val, list):
            for item in val:
                child = ET.SubElement(elem, key)
                _dict_to_xml(child, item)
        else:
            elem.set(key, _scalar_to_str(val))


def _scalar_to_str(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def subsonic_response(
    data: Optional[Dict[str, Any]] = None,
    f: Optional[str] = "xml",
    callback: Optional[str] = None,
    status: str = "ok",
    error_code: Optional[int] = None,
    error_message: Optional[str] = None,
    http_status: int = 200,
) -> Response:
    """
    Build an OpenSubsonic 1.16.1 response serialized as XML (default), JSON, or JSONP.
    """
    envelope: Dict[str, Any] = {
        "status": status,
        "version": "1.16.1",
        "type": "audiohub",
        "serverVersion": "1.0.0",
        "openSubsonic": True,
    }
    if status == "failed":
        envelope["error"] = {
            "code": error_code if error_code is not None else 0,
            "message": error_message or "Unknown error",
        }
    elif data:
        envelope.update(data)

    fmt = (f or "xml").strip().lower()
    if fmt == "json":
        return JSONResponse(content={"subsonic-response": envelope}, status_code=http_status)

    if fmt == "jsonp":
        cb = (callback or "callback").strip()
        if not _CALLBACK_SAFE_RE.match(cb):
            cb = "callback"
        js = f"{cb}({json.dumps({'subsonic-response': envelope})});"
        return Response(
            content=js,
            media_type="application/javascript; charset=utf-8",
            status_code=http_status,
        )

    root = ET.Element("subsonic-response", {"xmlns": "http://subsonic.org/restapi"})
    _dict_to_xml(root, envelope)
    xml_body = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return Response(
        content=xml_body,
        media_type="application/xml; charset=utf-8",
        status_code=http_status,
    )


def infer_audio_format(track_or_dict: Any) -> Tuple[str, str]:
    local_path = (
        track_or_dict.get("local_path")
        if isinstance(track_or_dict, dict)
        else getattr(track_or_dict, "local_path", None)
    )
    if local_path:
        _, ext = os.path.splitext(str(local_path).lower())
        if ext in _EXT_MIME_MAP:
            return _EXT_MIME_MAP[ext]
    return ("audio/mp4", "m4a")


def _stable_album_id(track_id: str, album_name: str, album_id: Optional[str] = None) -> str:
    if album_id:
        return album_id
    if album_name and album_name not in ("Single", "YouTube", "Uploaded Music"):
        digest = hashlib.md5(album_name.lower().strip().encode("utf-8")).hexdigest()[:12]
        return f"alb_{digest}"
    if album_name == "Uploaded Music":
        return "upl_library"
    return f"alb_{track_id}"


def _stable_artist_id(artist_name: str, artist_id: Optional[str] = None) -> str:
    if artist_id:
        return artist_id
    clean = (artist_name or "Unknown Artist").split(",")[0].strip().lower()
    digest = hashlib.md5(clean.encode("utf-8")).hexdigest()[:12]
    return f"art_{digest}"


def track_to_child(
    track: Any,
    starred_map: Optional[Dict[str, datetime]] = None,
    index: Optional[int] = None,
    parent_id: Optional[str] = None,
    album_id_override: Optional[str] = None,
    artist_id_override: Optional[str] = None,
) -> Dict[str, Any]:
    """Convert an ORM Track or track dictionary into an OpenSubsonic Child song object."""
    is_dict = isinstance(track, dict)
    tid = str(track.get("id", "") if is_dict else getattr(track, "id", ""))
    title = (track.get("title") if is_dict else getattr(track, "title", None)) or "Unknown Track"
    artist = (track.get("artist") if is_dict else getattr(track, "artist", None)) or "Unknown Artist"
    album = (track.get("album") if is_dict else getattr(track, "album", None)) or "Single"
    duration = int((track.get("duration_seconds") if is_dict else getattr(track, "duration_seconds", 0)) or 0)
    play_count = int((track.get("play_count") if is_dict else getattr(track, "play_count", 0)) or 0)
    file_size = int((track.get("file_size_bytes") if is_dict else getattr(track, "file_size_bytes", 0)) or 0)
    is_uploaded = bool(track.get("is_uploaded") if is_dict else getattr(track, "is_uploaded", False))
    created_at = track.get("created_at") if is_dict else getattr(track, "created_at", None)

    if is_uploaded and album in ("Single", "", None):
        album = "Uploaded Music"

    alb_id = album_id_override or (
        track.get("album_id") if is_dict else None
    ) or _stable_album_id(tid, album)
    art_id = artist_id_override or (
        track.get("artist_id") if is_dict else None
    ) or _stable_artist_id(artist)

    content_type, suffix = infer_audio_format(track)
    track_num = index if index is not None else (
        track.get("track_position") or track.get("position") if is_dict else None
    )

    child: Dict[str, Any] = {
        "id": tid,
        "parent": parent_id or alb_id,
        "isDir": False,
        "isVideo": False,
        "title": title,
        "album": album,
        "artist": artist,
        "duration": duration,
        "coverArt": tid,
        "contentType": content_type,
        "suffix": suffix,
        "bitRate": 320,
        "type": "music",
        "mediaType": "song",
        "albumId": alb_id,
        "artistId": art_id,
        "playCount": play_count,
    }
    if file_size > 0:
        child["size"] = file_size
    if track_num is not None:
        child["track"] = int(track_num)
    if created_at and isinstance(created_at, datetime):
        child["created"] = iso_utc(created_at)
    if starred_map and tid in starred_map:
        child["starred"] = iso_utc(starred_map[tid])
    return child


def album_to_id3(
    album_dict: Dict[str, Any],
    songs: Optional[List[Dict[str, Any]]] = None,
    starred_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    alb_id = str(album_dict.get("id") or "")
    title = album_dict.get("title") or album_dict.get("name") or "Unknown Album"
    artist = album_dict.get("artist") or "Various Artists"
    artist_id = album_dict.get("artist_id") or _stable_artist_id(artist)
    song_list = songs if songs is not None else []
    song_count = int(album_dict.get("track_count") or len(song_list) or 0)
    total_dur = sum(int(s.get("duration", 0) or 0) for s in song_list)

    out: Dict[str, Any] = {
        "id": alb_id,
        "name": title,
        "artist": artist,
        "artistId": artist_id,
        "coverArt": alb_id,
        "songCount": song_count,
        "duration": total_dur,
        "created": iso_utc(album_dict.get("created_at") if isinstance(album_dict.get("created_at"), datetime) else None),
    }
    release_date = str(album_dict.get("release_date") or "")
    if len(release_date) >= 4 and release_date[:4].isdigit():
        out["year"] = int(release_date[:4])
    if album_dict.get("genre"):
        out["genre"] = album_dict["genre"]
    if starred_at:
        out["starred"] = iso_utc(starred_at)
    if songs is not None:
        out["song"] = song_list
    return out


def artist_to_id3(
    artist_dict: Dict[str, Any],
    albums: Optional[List[Dict[str, Any]]] = None,
    starred_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    art_id = str(artist_dict.get("id") or "")
    name = artist_dict.get("name") or "Unknown Artist"
    alb_count = int(artist_dict.get("album_count") or (len(albums) if albums is not None else 0))
    out: Dict[str, Any] = {
        "id": art_id,
        "name": name,
        "coverArt": art_id,
        "albumCount": alb_count,
    }
    if starred_at:
        out["starred"] = iso_utc(starred_at)
    if albums is not None:
        out["album"] = albums
    return out


def playlist_to_subsonic(
    pl_dict: Dict[str, Any],
    entries: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    pl_id = str(pl_dict.get("id") or "")
    song_count = int(pl_dict.get("song_count") if pl_dict.get("song_count") is not None else (len(entries) if entries is not None else 0))
    duration = int(pl_dict.get("duration") or (sum(int(e.get("duration", 0) or 0) for e in (entries or []))))
    out: Dict[str, Any] = {
        "id": pl_id,
        "name": pl_dict.get("name") or pl_dict.get("title") or "Untitled Playlist",
        "comment": pl_dict.get("description") or "",
        "owner": pl_dict.get("owner") or "audiohub",
        "public": bool(pl_dict.get("public", True)),
        "songCount": song_count,
        "duration": duration,
        "coverArt": pl_dict.get("coverArt") or pl_id,
        "created": iso_utc(pl_dict.get("created") if isinstance(pl_dict.get("created"), datetime) else None),
        "changed": iso_utc(pl_dict.get("changed") if isinstance(pl_dict.get("changed"), datetime) else None),
    }
    if entries is not None:
        out["entry"] = entries
    return out


def lrc_to_structured_lyrics(
    lrc_text: Optional[str],
    plain_text: Optional[str] = None,
    title: str = "",
    artist: str = "",
    lang: str = "und",
) -> List[Dict[str, Any]]:
    """
    Convert LRC timestamped lyrics or plain lyrics into OpenSubsonic structuredLyrics objects.
    """
    if lrc_text and lrc_text.strip():
        lines: List[Dict[str, Any]] = []
        for raw_line in lrc_text.splitlines():
            matches = list(_LRC_TS_RE.finditer(raw_line))
            if not matches:
                continue
            lyric_body = _LRC_TS_RE.sub("", raw_line).strip()
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac = m.group(3) or "0"
                # Convert 1/2/3 digit subseconds to milliseconds (.5 -> 500ms, .55 -> 550ms, .555 -> 555ms)
                ms_frac = int(frac.ljust(3, "0")[:3])
                start_ms = (mins * 60 + secs) * 1000 + ms_frac
                lines.append({"start": start_ms, "value": lyric_body})
        if lines:
            lines.sort(key=lambda x: x["start"])
            return [{
                "displayArtist": artist,
                "displayTitle": title,
                "lang": lang,
                "offset": 0,
                "synced": True,
                "line": lines,
            }]

    if plain_text and plain_text.strip():
        plain_lines = [{"value": ln.strip()} for ln in plain_text.splitlines() if ln.strip()]
        if plain_lines:
            return [{
                "displayArtist": artist,
                "displayTitle": title,
                "lang": lang,
                "offset": 0,
                "synced": False,
                "line": plain_lines,
            }]

    return []


def upsert_tracks_bulk(db: Session, track_dicts: List[Dict[str, Any]]) -> None:
    """
    Bulk-insert virtual yt_* / dz_* tracks into SQLite in a single round-trip
    so subsequent /rest/stream or /rest/getCoverArt calls resolve immediately.
    """
    deduped: Dict[str, Dict[str, Any]] = {}
    for td in track_dicts:
        tid = td.get("id")
        if tid and tid not in deduped:
            deduped[str(tid)] = td

    if not deduped:
        return

    ids = list(deduped.keys())
    existing_ids = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows = db.query(Track.id).filter(Track.id.in_(chunk)).all()
        existing_ids.update(r[0] for r in rows)

    to_insert: List[Track] = []
    for tid, td in deduped.items():
        if tid in existing_ids:
            continue
        raw_sid = td.get("source_id")
        if not raw_sid:
            if tid.startswith("yt_"):
                raw_sid = tid[3:]
            elif tid.startswith("dz_"):
                raw_sid = tid[3:]
            else:
                raw_sid = tid
        clean_cover = sanitize_cover_url(td.get("cover_url"), track_id=tid, source_id=str(raw_sid))
        source_type = td.get("source_type") or ("deezer" if tid.startswith("dz_") else "youtube")
        to_insert.append(
            Track(
                id=tid,
                title=str(td.get("title") or "Unknown Track")[:256],
                artist=str(td.get("artist") or "Unknown Artist")[:256],
                album=str(td.get("album") or "")[:256] or None,
                duration_seconds=int(td.get("duration_seconds") or 0),
                cover_url=clean_cover[:512] if clean_cover else None,
                source_type=str(source_type)[:32],
                source_id=str(raw_sid)[:128],
                is_cached=False,
            )
        )

    if to_insert:
        try:
            db.add_all(to_insert)
            db.commit()
        except Exception:
            db.rollback()
