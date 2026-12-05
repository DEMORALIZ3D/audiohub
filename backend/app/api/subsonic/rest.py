import hashlib
import io
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request, Response
from PIL import Image
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, joinedload

from ...config import settings
from ...database import get_db
from ...models import (
    FollowedArtist,
    LikedSong,
    ListeningHistory,
    Playlist,
    PlaylistTrack,
    SavedAlbum,
    Track,
    User,
    UserActivityLog,
    utc_now,
)
from ...services.audio_streamer import audio_streamer
from ...services.cache_service import cache_service
from ...services.cover_resolver import sanitize_cover_url
from ...services.http_client import get_http_client
from ...services.lyrics import lyrics_service
from ...services.metadata import metadata_service
from ...services.recommender import recommender_service
from .auth import (
    SubsonicAuthError,
    authenticate_subsonic_user,
    extract_subsonic_params,
    param_first,
    param_list,
)
from .formatter import (
    album_to_id3,
    artist_to_id3,
    infer_audio_format,
    iso_utc,
    lrc_to_structured_lyrics,
    playlist_to_subsonic,
    subsonic_response,
    track_to_child,
    upsert_tracks_bulk,
)

logger = logging.getLogger("audiohub.subsonic")
router = APIRouter()


def subsonic_route(name: str):
    """Register an endpoint on both /rest/<name>.view and /rest/<name> for GET and POST."""
    def decorator(fn):
        router.add_api_route(f"/{name}.view", fn, methods=["GET", "POST"])
        router.add_api_route(f"/{name}", fn, methods=["GET", "POST"])
        return fn
    return decorator


def _int_param(params: Dict[str, List[str]], key: str, default: int, min_val: int = 0, max_val: int = 500) -> int:
    raw = param_first(params, key)
    if raw is None:
        return default
    try:
        val = int(raw)
        return max(min_val, min(max_val, val))
    except ValueError:
        return default


def _visible_track_filter(user: Optional[User]):
    if user is None:
        return or_(Track.is_private == False, Track.is_private.is_(None))
    return or_(Track.is_private == False, Track.is_private.is_(None), Track.uploader_id == user.id)


async def _auth_context(
    request: Request,
    db: Session,
    allow_anonymous_probe: bool = False,
) -> Tuple[Dict[str, List[str]], str, Optional[str], Optional[User], Optional[Response]]:
    params = await extract_subsonic_params(request)
    fmt = param_first(params, "f", "xml") or "xml"
    cb = param_first(params, "callback")
    try:
        user = authenticate_subsonic_user(params, db, allow_anonymous_probe=allow_anonymous_probe)
        return params, fmt, cb, user, None
    except SubsonicAuthError as err:
        err_resp = subsonic_response(
            f=fmt,
            callback=cb,
            status="failed",
            error_code=err.code,
            error_message=err.message,
        )
        return params, fmt, cb, None, err_resp


def _get_starred_maps(user: User, db: Session) -> Tuple[Dict[str, datetime], Dict[str, datetime], Dict[str, datetime]]:
    song_rows = db.query(LikedSong.track_id, LikedSong.liked_at).filter(LikedSong.user_id == user.id).all()
    album_rows = db.query(SavedAlbum.album_id, SavedAlbum.saved_at).filter(SavedAlbum.user_id == user.id).all()
    artist_rows = db.query(FollowedArtist.artist_id, FollowedArtist.followed_at).filter(FollowedArtist.user_id == user.id).all()
    return (
        {r[0]: r[1] for r in song_rows},
        {r[0]: r[1] for r in album_rows},
        {r[0]: r[1] for r in artist_rows},
    )


def _norm_album_id(album_name: str) -> str:
    if not album_name or album_name == "Uploaded Music":
        return "upl_library"
    digest = hashlib.md5(album_name.lower().strip().encode("utf-8")).hexdigest()[:12]
    return f"alb_{digest}"


def _norm_artist_id(artist_name: str) -> str:
    clean = (artist_name or "Unknown Artist").split(",")[0].strip().lower()
    digest = hashlib.md5(clean.encode("utf-8")).hexdigest()[:12]
    return f"art_{digest}"


def _parse_mix_index(raw_id: str) -> Optional[int]:
    if raw_id.startswith("daily_mix_"):
        tail = raw_id[len("daily_mix_"):]
        if tail.isdigit():
            return max(0, int(tail) - 1)
    elif raw_id.startswith("mix_"):
        tail = raw_id[len("mix_"):]
        if tail.isdigit():
            # Accept mix_1..mix_6 or mix_0
            idx = int(tail)
            return idx - 1 if idx >= 1 else 0
    return None


async def _get_daily_mix_playlist(raw_id: str, user: User, db: Session) -> Optional[Dict[str, Any]]:
    idx = _parse_mix_index(raw_id)
    if idx is None:
        return None
    mixes = await recommender_service.generate_daily_mixes(user.id, db)
    if 0 <= idx < len(mixes):
        m = mixes[idx]
        return {
            "id": raw_id,
            "name": m.get("title") or f"Daily Mix {idx + 1}",
            "description": m.get("description") or "Personalized Daily Mix",
            "cover_url": m.get("cover_url") or "",
            "owner": "Daily Mix",
            "tracks": m.get("tracks") or [],
        }
    return None


def _get_uploaded_tracks(user: User, db: Session, limit: int = 250) -> List[Track]:
    return (
        db.query(Track)
        .filter(Track.is_uploaded == True, _visible_track_filter(user))
        .order_by(Track.created_at.desc())
        .limit(limit)
        .all()
    )


def _virtual_albums_for_user(user: User, db: Session) -> List[Dict[str, Any]]:
    """Build local albums (Uploaded Music + grouped local/cached albums + saved albums)."""
    albums_by_id: Dict[str, Dict[str, Any]] = {}

    uploads = _get_uploaded_tracks(user, db, limit=300)
    if uploads:
        albums_by_id["upl_library"] = {
            "id": "upl_library",
            "title": "Uploaded Music",
            "artist": user.display_name or user.username,
            "artist_id": _norm_artist_id(user.display_name or user.username),
            "track_count": len(uploads),
            "duration": sum(int(t.duration_seconds or 0) for t in uploads),
            "created_at": uploads[0].created_at,
            "songs": uploads,
        }

    # Group local / uploaded tracks that have explicit album names
    local_tracks = (
        db.query(Track)
        .filter(
            _visible_track_filter(user),
            Track.album.isnot(None),
            Track.album != "",
            Track.album != "Single",
            Track.album != "YouTube",
        )
        .order_by(Track.created_at.desc())
        .limit(400)
        .all()
    )
    for t in local_tracks:
        alb_name = (t.album or "").strip()
        if not alb_name:
            continue
        alb_id = _norm_album_id(alb_name)
        entry = albums_by_id.get(alb_id)
        if not entry:
            entry = {
                "id": alb_id,
                "title": alb_name,
                "artist": t.artist or "Various Artists",
                "artist_id": _norm_artist_id(t.artist or "Various Artists"),
                "track_count": 0,
                "duration": 0,
                "created_at": t.created_at,
                "songs": [],
            }
            albums_by_id[alb_id] = entry
        entry["track_count"] += 1
        entry["duration"] += int(t.duration_seconds or 0)
        entry["songs"].append(t)

    # Saved external albums
    saved = db.query(SavedAlbum).filter(SavedAlbum.user_id == user.id).order_by(SavedAlbum.saved_at.desc()).all()
    for sa in saved:
        if sa.album_id not in albums_by_id:
            albums_by_id[sa.album_id] = {
                "id": sa.album_id,
                "title": sa.title,
                "artist": sa.artist,
                "artist_id": _norm_artist_id(sa.artist),
                "track_count": sa.track_count or 0,
                "duration": 0,
                "created_at": sa.saved_at,
                "songs": [],
            }

    return list(albums_by_id.values())


# ---------------------------------------------------------------------------
# 1. System & OpenSubsonic Capabilities
# ---------------------------------------------------------------------------

@subsonic_route("ping")
async def ping(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, _, err = await _auth_context(request, db, allow_anonymous_probe=True)
    if err:
        return err
    return subsonic_response({}, f=fmt, callback=cb)


@subsonic_route("getLicense")
async def get_license(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=True)
    if err:
        return err
    email = (user.email if user and user.email else "user@audiohub.local")
    return subsonic_response(
        {
            "license": {
                "valid": True,
                "email": email,
                "licenseExpires": "2099-01-01T00:00:00.000Z",
            }
        },
        f=fmt,
        callback=cb,
    )


@subsonic_route("getOpenSubsonicExtensions")
async def get_open_subsonic_extensions(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, _, err = await _auth_context(request, db, allow_anonymous_probe=True)
    if err:
        return err
    return subsonic_response(
        {
            "openSubsonicExtensions": [
                {"name": "apiKeyAuthentication", "versions": [1]},
                {"name": "formPost", "versions": [1]},
                {"name": "songLyrics", "versions": [1]},
                {"name": "transcodeOffset", "versions": [1]},
            ]
        },
        f=fmt,
        callback=cb,
    )


@subsonic_route("tokenInfo")
async def token_info(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err
    return subsonic_response(
        {"tokenInfo": {"username": user.username}},
        f=fmt,
        callback=cb,
    )


@subsonic_route("getUser")
async def get_user(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err
    target_username = param_first(params, "username")
    target = user
    if target_username and target_username.lower() != user.username.lower():
        if user.is_admin or user.role in ("admin", "super_admin"):
            found = db.query(User).filter(func.lower(User.username) == target_username.lower()).first()
            if found:
                target = found
    is_admin = bool(target.is_admin or target.role in ("admin", "super_admin"))
    return subsonic_response(
        {
            "user": {
                "username": target.username,
                "email": target.email or f"{target.username}@audiohub.local",
                "scrobblingEnabled": True,
                "adminRole": is_admin,
                "settingsRole": True,
                "downloadRole": True,
                "uploadRole": True,
                "playlistRole": True,
                "coverArtRole": True,
                "commentRole": False,
                "podcastRole": False,
                "streamRole": True,
                "jukeboxRole": False,
                "shareRole": True,
                "folder": [1, 2, 3, 4, 5],
            }
        },
        f=fmt,
        callback=cb,
    )


# ---------------------------------------------------------------------------
# 2. Music Folders, Genres & Discovery
# ---------------------------------------------------------------------------

@subsonic_route("getMusicFolders")
async def get_music_folders(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, _, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err
    return subsonic_response(
        {
            "musicFolders": {
                "musicFolder": [
                    {"id": 1, "name": "Library"},
                    {"id": 2, "name": "Charts & Trending"},
                    {"id": 3, "name": "Daily Mixes"},
                    {"id": 4, "name": "Genres"},
                    {"id": 5, "name": "Moods & Activities"},
                ]
            }
        },
        f=fmt,
        callback=cb,
    )


@subsonic_route("getGenres")
async def get_genres(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, _, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    genres_map: Dict[str, Dict[str, Any]] = {}

    for item in await metadata_service.get_genre_playlists():
        title = (item.get("title") or "").strip()
        if title:
            genres_map[title.lower()] = {
                "value": title,
                "songCount": int(item.get("track_count") or 50),
                "albumCount": 1,
            }

    try:
        yt_cats = await metadata_service.get_yt_mood_categories()
        for cat in yt_cats:
            title = (cat.get("title") or "").strip()
            if title and title.lower() not in genres_map:
                genres_map[title.lower()] = {
                    "value": title,
                    "songCount": 40,
                    "albumCount": 1,
                }
    except Exception:
        pass

    return subsonic_response(
        {"genres": {"genre": list(genres_map.values())}},
        f=fmt,
        callback=cb,
    )


@subsonic_route("getSongsByGenre")
async def get_songs_by_genre(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    genre_query = (param_first(params, "genre") or "").strip()
    count = _int_param(params, "count", 50, 1, 200)
    offset = _int_param(params, "offset", 0, 0, 5000)

    raw_tracks: List[Dict[str, Any]] = []
    q_low = genre_query.lower()

    # 1. Match curated genre/mood playlists first
    curated = await metadata_service.get_genre_playlists()
    matched_curated = next(
        (
            g
            for g in curated
            if q_low
            and (
                q_low == g.get("title", "").lower()
                or q_low == g.get("id", "").lower()
                or q_low in g.get("title", "").lower()
            )
        ),
        None,
    )
    if matched_curated:
        pl_data = await metadata_service.get_playlist_details(matched_curated["id"])
        raw_tracks = pl_data.get("tracks") or []

    # 2. Match YTM mood categories
    if not raw_tracks and q_low:
        yt_cats = await metadata_service.get_yt_mood_categories()
        matched_cat = next(
            (c for c in yt_cats if q_low == c["title"].lower() or q_low in c["title"].lower()),
            None,
        )
        if matched_cat:
            pls = await metadata_service.get_yt_mood_playlists(matched_cat["params"])
            if pls:
                pl_data = await metadata_service.get_playlist_details(pls[0]["id"])
                raw_tracks = pl_data.get("tracks") or []

    # 3. Fallback search
    if not raw_tracks and genre_query:
        sr = await metadata_service.search(f"{genre_query} hits", limit=min(count + offset, 50), include_yt=True)
        raw_tracks = sr.get("tracks") or []

    if raw_tracks:
        upsert_tracks_bulk(db, raw_tracks)

    starred_songs, _, _ = _get_starred_maps(user, db)
    sliced = raw_tracks[offset : offset + count]
    songs = [track_to_child(t, starred_map=starred_songs, index=offset + idx + 1) for idx, t in enumerate(sliced)]
    return subsonic_response({"songsByGenre": {"song": songs}}, f=fmt, callback=cb)


@subsonic_route("getAlbumList2")
@subsonic_route("getAlbumList")
async def get_album_list(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    list_type = (param_first(params, "type") or "newest").strip()
    size = _int_param(params, "size", 20, 1, 200)
    offset = _int_param(params, "offset", 0, 0, 5000)
    folder_id = param_first(params, "musicFolderId")
    genre_filter = (param_first(params, "genre") or "").strip().lower()

    is_v1 = request.url.path.endswith("getAlbumList") or request.url.path.endswith("getAlbumList.view")
    wrapper_key = "albumList" if is_v1 else "albumList2"

    _, starred_albums, _ = _get_starred_maps(user, db)
    albums: List[Dict[str, Any]] = []

    if folder_id in (None, "", "1"):
        for va in _virtual_albums_for_user(user, db):
            songs = [track_to_child(s, album_id_override=va["id"]) for s in va.get("songs", [])]
            albums.append(
                album_to_id3(va, songs=songs, starred_at=starred_albums.get(va["id"]))
            )

    if folder_id in (None, "", "2"):
        for ch in await metadata_service.get_featured_charts():
            albums.append(
                album_to_id3(
                    {
                        "id": ch["id"],
                        "title": ch["title"],
                        "artist": ch.get("curator") or "Official Charts",
                        "track_count": ch.get("track_count") or 50,
                    },
                    starred_at=starred_albums.get(ch["id"]),
                )
            )

    if folder_id in (None, "", "3"):
        mixes = await recommender_service.generate_daily_mixes(user.id, db)
        for idx, m in enumerate(mixes):
            mid = m.get("id") or f"daily_mix_{idx + 1}"
            m_tracks = m.get("tracks") or []
            albums.append(
                album_to_id3(
                    {
                        "id": mid,
                        "title": m.get("title") or f"Daily Mix {idx + 1}",
                        "artist": "Daily Mix",
                        "track_count": len(m_tracks),
                    },
                    songs=[track_to_child(t, album_id_override=mid) for t in m_tracks[:3]],
                    starred_at=starred_albums.get(mid),
                )
            )

    if folder_id in ("4", "5") or (folder_id in (None, "") and list_type == "byGenre"):
        want_moods = folder_id == "5"
        for g in await metadata_service.get_genre_playlists():
            cat = g.get("category", "genres")
            if folder_id == "4" and cat == "moods":
                continue
            if folder_id == "5" and cat != "moods":
                continue
            if list_type == "byGenre" and genre_filter and genre_filter not in g.get("title", "").lower():
                continue
            albums.append(
                album_to_id3(
                    {
                        "id": g["id"],
                        "title": g["title"],
                        "artist": g.get("curator") or ("Moods" if want_moods else "Genres"),
                        "track_count": g.get("track_count") or 50,
                        "genre": g["title"],
                    },
                    starred_at=starred_albums.get(g["id"]),
                )
            )

    if list_type == "starred":
        albums = [a for a in albums if a.get("starred")]
    elif list_type == "alphabeticalByName":
        albums.sort(key=lambda a: (a.get("name") or "").lower())
    elif list_type == "alphabeticalByArtist":
        albums.sort(key=lambda a: (a.get("artist") or "").lower())
    elif list_type == "frequent":
        albums.sort(key=lambda a: int(a.get("songCount") or 0), reverse=True)

    sliced = albums[offset : offset + size]
    return subsonic_response({wrapper_key: {"album": sliced}}, f=fmt, callback=cb)


@subsonic_route("getRandomSongs")
async def get_random_songs(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    size = _int_param(params, "size", 25, 1, 200)
    genre_filter = (param_first(params, "genre") or "").strip().lower()

    if genre_filter:
        sr = await metadata_service.search(f"{genre_filter}", limit=size, include_yt=True)
        tracks_raw = sr.get("tracks") or []
        if tracks_raw:
            upsert_tracks_bulk(db, tracks_raw)
        starred_songs, _, _ = _get_starred_maps(user, db)
        return subsonic_response(
            {"randomSongs": {"song": [track_to_child(t, starred_map=starred_songs) for t in tracks_raw[:size]]}},
            f=fmt,
            callback=cb,
        )

    local_rows = (
        db.query(Track)
        .filter(_visible_track_filter(user))
        .order_by(func.random())
        .limit(size)
        .all()
    )
    items: List[Any] = list(local_rows)
    if len(items) < size:
        trending = await metadata_service.get_trending_charts(limit=size - len(items))
        if trending:
            upsert_tracks_bulk(db, trending)
            seen = {getattr(x, "id", None) or x.get("id") for x in items}
            for t in trending:
                if t.get("id") not in seen:
                    items.append(t)

    starred_songs, _, _ = _get_starred_maps(user, db)
    return subsonic_response(
        {"randomSongs": {"song": [track_to_child(t, starred_map=starred_songs) for t in items[:size]]}},
        f=fmt,
        callback=cb,
    )


@subsonic_route("getSimilarSongs2")
@subsonic_route("getSimilarSongs")
async def get_similar_songs(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    item_id = param_first(params, "id")
    if not item_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id parameter")

    count = _int_param(params, "count", 30, 1, 100)
    is_v1 = request.url.path.endswith("getSimilarSongs") or request.url.path.endswith("getSimilarSongs.view")
    wrapper_key = "similarSongs" if is_v1 else "similarSongs2"

    track = db.query(Track).filter(Track.id == item_id, _visible_track_filter(user)).first()
    seed_title = track.title if track else ""
    seed_artist = track.artist if track else ""
    source_type = track.source_type if track else ""
    source_id = track.source_id if track else ""

    if not track and (item_id.startswith("art_") or item_id.startswith("dz_artist_") or item_id.startswith("yt_artist_")):
        details = await metadata_service.get_artist_details(item_id)
        seed_artist = details.get("name", "")
        seed_title = ""

    radio = await recommender_service.get_track_radio(
        track_title=seed_title,
        artist_name=seed_artist,
        track_id=item_id,
        source_type=source_type or "",
        source_id=source_id or "",
        limit=count,
    )
    if radio:
        upsert_tracks_bulk(db, radio)

    starred_songs, _, _ = _get_starred_maps(user, db)
    songs = [track_to_child(t, starred_map=starred_songs, index=idx + 1) for idx, t in enumerate(radio[:count])]
    return subsonic_response({wrapper_key: {"song": songs}}, f=fmt, callback=cb)


# ---------------------------------------------------------------------------
# 3. Catalog, Search & Browsing
# ---------------------------------------------------------------------------

def _collect_user_artists(user: User, db: Session) -> List[Dict[str, Any]]:
    artists_map: Dict[str, Dict[str, Any]] = {}

    followed = db.query(FollowedArtist).filter(FollowedArtist.user_id == user.id).all()
    for fa in followed:
        artists_map[fa.artist_id] = {
            "id": fa.artist_id,
            "name": fa.name,
            "album_count": 1,
            "starred_at": fa.followed_at,
        }

    tracks = (
        db.query(Track.artist)
        .filter(_visible_track_filter(user), or_(Track.is_uploaded == True, Track.is_cached == True))
        .distinct()
        .limit(300)
        .all()
    )
    for (art_name,) in tracks:
        if not art_name:
            continue
        aid = _norm_artist_id(art_name)
        if aid not in artists_map:
            artists_map[aid] = {
                "id": aid,
                "name": art_name,
                "album_count": 1,
                "starred_at": None,
            }
    return list(artists_map.values())


@subsonic_route("getArtists")
async def get_artists(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    raw_artists = _collect_user_artists(user, db)
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for a in raw_artists:
        first_ch = (a["name"][:1] or "#").upper()
        key = first_ch if "A" <= first_ch <= "Z" else "#"
        buckets.setdefault(key, []).append(
            artist_to_id3(a, starred_at=a.get("starred_at"))
        )

    indexes = []
    for letter in sorted(buckets.keys()):
        buckets[letter].sort(key=lambda x: x["name"].lower())
        indexes.append({"name": letter, "artist": buckets[letter]})

    return subsonic_response(
        {
            "artists": {
                "ignoredArticles": "The El La Los Las Le Les",
                "index": indexes,
            }
        },
        f=fmt,
        callback=cb,
    )


@subsonic_route("getIndexes")
async def get_indexes(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    raw_artists = _collect_user_artists(user, db)
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for a in raw_artists:
        first_ch = (a["name"][:1] or "#").upper()
        key = first_ch if "A" <= first_ch <= "Z" else "#"
        buckets.setdefault(key, []).append(
            {"id": a["id"], "name": a["name"]}
        )

    indexes = [
        {"name": letter, "artist": sorted(buckets[letter], key=lambda x: x["name"].lower())}
        for letter in sorted(buckets.keys())
    ]
    return subsonic_response(
        {
            "indexes": {
                "lastModified": 0,
                "ignoredArticles": "The El La Los Las Le Les",
                "index": indexes,
            }
        },
        f=fmt,
        callback=cb,
    )


@subsonic_route("getArtist")
async def get_artist(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    art_id = param_first(params, "id")
    if not art_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id parameter")

    _, _, starred_artists = _get_starred_maps(user, db)

    if art_id.startswith(("dz_artist_", "yt_artist_", "dz_")):
        details = await metadata_service.get_artist_details(art_id)
        if details.get("top_tracks"):
            upsert_tracks_bulk(db, details["top_tracks"])
        albums = [
            album_to_id3(
                {
                    "id": alb["id"],
                    "title": alb["title"],
                    "artist": details.get("name", "Unknown Artist"),
                    "artist_id": details.get("id", art_id),
                    "track_count": alb.get("track_count") or 0,
                    "release_date": alb.get("release_date") or "",
                }
            )
            for alb in (details.get("albums") or []) + (details.get("singles") or [])
        ]
        return subsonic_response(
            {
                "artist": artist_to_id3(
                    {"id": details.get("id", art_id), "name": details.get("name", "Unknown Artist")},
                    albums=albums,
                    starred_at=starred_artists.get(art_id),
                )
            },
            f=fmt,
            callback=cb,
        )

    # Local artist by hash ID or FollowedArtist
    local_artists = _collect_user_artists(user, db)
    matched = next((a for a in local_artists if a["id"] == art_id), None)
    if not matched:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Artist not found")

    artist_tracks = (
        db.query(Track)
        .filter(_visible_track_filter(user), Track.artist == matched["name"])
        .all()
    )
    albums_grouped: Dict[str, List[Track]] = {}
    for t in artist_tracks:
        aname = t.album or ("Uploaded Music" if t.is_uploaded else "Single")
        albums_grouped.setdefault(aname, []).append(t)

    alb_list = [
        album_to_id3(
            {
                "id": _norm_album_id(aname),
                "title": aname,
                "artist": matched["name"],
                "artist_id": art_id,
                "track_count": len(ts),
            },
            songs=[track_to_child(s) for s in ts],
        )
        for aname, ts in albums_grouped.items()
    ]
    return subsonic_response(
        {"artist": artist_to_id3(matched, albums=alb_list, starred_at=matched.get("starred_at"))},
        f=fmt,
        callback=cb,
    )


@subsonic_route("getArtistInfo2")
@subsonic_route("getArtistInfo")
async def get_artist_info2(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    art_id = param_first(params, "id")
    if not art_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id parameter")

    is_v1 = request.url.path.endswith("getArtistInfo") or request.url.path.endswith("getArtistInfo.view")
    wrapper_key = "artistInfo" if is_v1 else "artistInfo2"

    details: Dict[str, Any] = {}
    if art_id.startswith(("dz_artist_", "yt_artist_")):
        details = await metadata_service.get_artist_details(art_id)
    else:
        local = next((a for a in _collect_user_artists(user, db) if a["id"] == art_id), None)
        if local:
            details = await metadata_service.get_artist_details(local["name"])

    pic = details.get("picture_url") or ""
    similar = [
        artist_to_id3({"id": r["id"], "name": r["name"], "album_count": 0})
        for r in (details.get("related_artists") or [])[:8]
    ]
    info: Dict[str, Any] = {
        "biography": {"value": f"{details.get('name', 'Artist')} on AudioHub."},
        "similarArtist": similar,
    }
    if pic:
        info["smallImageUrl"] = {"value": pic}
        info["mediumImageUrl"] = {"value": pic}
        info["largeImageUrl"] = {"value": pic}
    return subsonic_response({wrapper_key: info}, f=fmt, callback=cb)


@subsonic_route("getTopSongs")
async def get_top_songs(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    artist_name = (param_first(params, "artist") or "").strip()
    count = _int_param(params, "count", 25, 1, 100)
    if not artist_name:
        return subsonic_response({"topSongs": {"song": []}}, f=fmt, callback=cb)

    details = await metadata_service.get_artist_details(artist_name)
    tracks = details.get("top_tracks") or []
    if not tracks:
        sr = await metadata_service.search(artist_name, limit=count, include_yt=True)
        tracks = sr.get("tracks") or []
    if tracks:
        upsert_tracks_bulk(db, tracks)

    starred_songs, _, _ = _get_starred_maps(user, db)
    songs = [track_to_child(t, starred_map=starred_songs, index=idx + 1) for idx, t in enumerate(tracks[:count])]
    return subsonic_response({"topSongs": {"song": songs}}, f=fmt, callback=cb)


@subsonic_route("getAlbum")
async def get_album(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    alb_id = param_first(params, "id")
    if not alb_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id parameter")

    starred_songs, starred_albums, _ = _get_starred_maps(user, db)

    # 1. Uploaded Music virtual album
    if alb_id == "upl_library":
        uploads = _get_uploaded_tracks(user, db, limit=500)
        songs = [
            track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id="upl_library", album_id_override="upl_library")
            for idx, t in enumerate(uploads)
        ]
        return subsonic_response(
            {
                "album": album_to_id3(
                    {
                        "id": "upl_library",
                        "title": "Uploaded Music",
                        "artist": user.display_name or user.username,
                        "artist_id": _norm_artist_id(user.display_name or user.username),
                    },
                    songs=songs,
                    starred_at=starred_albums.get("upl_library"),
                )
            },
            f=fmt,
            callback=cb,
        )

    # 2. Daily Mixes
    mix_data = await _get_daily_mix_playlist(alb_id, user, db)
    if mix_data:
        tracks = mix_data["tracks"]
        if tracks:
            upsert_tracks_bulk(db, tracks)
        songs = [
            track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=alb_id, album_id_override=alb_id)
            for idx, t in enumerate(tracks)
        ]
        return subsonic_response(
            {
                "album": album_to_id3(
                    {"id": alb_id, "title": mix_data["name"], "artist": "Daily Mix"},
                    songs=songs,
                    starred_at=starred_albums.get(alb_id),
                )
            },
            f=fmt,
            callback=cb,
        )

    # 3. External Deezer Album
    if alb_id.startswith("dz_album_"):
        alb_data = await metadata_service.get_album_details(alb_id)
        tracks = alb_data.get("tracks") or []
        if tracks:
            upsert_tracks_bulk(db, tracks)
        songs = [
            track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=alb_id, album_id_override=alb_id, artist_id_override=alb_data.get("artist_id"))
            for idx, t in enumerate(tracks)
        ]
        return subsonic_response(
            {
                "album": album_to_id3(
                    {
                        "id": alb_id,
                        "title": alb_data.get("title") or "Unknown Album",
                        "artist": alb_data.get("artist") or "Unknown Artist",
                        "artist_id": alb_data.get("artist_id") or "",
                        "release_date": alb_data.get("release_date") or "",
                    },
                    songs=songs,
                    starred_at=starred_albums.get(alb_id),
                )
            },
            f=fmt,
            callback=cb,
        )

    # 4. Curated Charts / Genres / Moods / YT Playlists exposed as albums
    if alb_id.startswith(("chart_", "genre_", "mood_", "event_", "kids_", "season_", "yt_playlist_", "dz_playlist_")):
        pl_data = await metadata_service.get_playlist_details(alb_id)
        tracks = pl_data.get("tracks") or []
        if tracks:
            upsert_tracks_bulk(db, tracks)
        songs = [
            track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=alb_id, album_id_override=alb_id)
            for idx, t in enumerate(tracks)
        ]
        return subsonic_response(
            {
                "album": album_to_id3(
                    {
                        "id": alb_id,
                        "title": pl_data.get("name") or "Playlist Album",
                        "artist": pl_data.get("curator") or "AudioHub",
                    },
                    songs=songs,
                    starred_at=starred_albums.get(alb_id),
                )
            },
            f=fmt,
            callback=cb,
        )

    # 5. Local DB grouped album (alb_<hash>)
    for va in _virtual_albums_for_user(user, db):
        if va["id"] == alb_id:
            songs = [
                track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=alb_id, album_id_override=alb_id)
                for idx, t in enumerate(va.get("songs", []))
            ]
            return subsonic_response(
                {"album": album_to_id3(va, songs=songs, starred_at=starred_albums.get(alb_id))},
                f=fmt,
                callback=cb,
            )

    return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Album not found")


@subsonic_route("getSong")
async def get_song(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    song_id = param_first(params, "id")
    if not song_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id parameter")

    starred_songs, _, _ = _get_starred_maps(user, db)
    track = db.query(Track).filter(Track.id == song_id, _visible_track_filter(user)).first()
    if not track:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Song not found")

    return subsonic_response({"song": track_to_child(track, starred_map=starred_songs)}, f=fmt, callback=cb)


@subsonic_route("search3")
@subsonic_route("search2")
async def search3(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    query = (param_first(params, "query") or "").strip().strip('"').strip("'")
    artist_count = _int_param(params, "artistCount", 15, 0, 100)
    artist_offset = _int_param(params, "artistOffset", 0, 0, 5000)
    album_count = _int_param(params, "albumCount", 15, 0, 100)
    album_offset = _int_param(params, "albumOffset", 0, 0, 5000)
    song_count = _int_param(params, "songCount", 25, 0, 200)
    song_offset = _int_param(params, "songOffset", 0, 0, 5000)

    is_v2 = request.url.path.endswith("search2") or request.url.path.endswith("search2.view")
    wrapper_key = "searchResult2" if is_v2 else "searchResult3"

    starred_songs, starred_albums, starred_artists = _get_starred_maps(user, db)

    # Empty query or '*' returns local library snapshot (used by Subsonic clients during full sync)
    if not query or query == "*":
        local_tracks = (
            db.query(Track)
            .filter(_visible_track_filter(user), or_(Track.is_uploaded == True, Track.is_cached == True))
            .order_by(Track.created_at.desc())
            .offset(song_offset)
            .limit(song_count)
            .all()
        )
        local_albums = _virtual_albums_for_user(user, db)[album_offset : album_offset + album_count]
        local_artists = _collect_user_artists(user, db)[artist_offset : artist_offset + artist_count]
        return subsonic_response(
            {
                wrapper_key: {
                    "artist": [artist_to_id3(a, starred_at=a.get("starred_at")) for a in local_artists],
                    "album": [album_to_id3(va, starred_at=starred_albums.get(va["id"])) for va in local_albums],
                    "song": [track_to_child(t, starred_map=starred_songs) for t in local_tracks],
                }
            },
            f=fmt,
            callback=cb,
        )

    # Local matching uploaded/cached songs first
    like_pat = f"%{query}%"
    local_matches = (
        db.query(Track)
        .filter(
            _visible_track_filter(user),
            Track.is_uploaded == True,
            or_(Track.title.ilike(like_pat), Track.artist.ilike(like_pat), Track.album.ilike(like_pat)),
        )
        .limit(20)
        .all()
    )

    # External discovery search (Deezer + YouTube Music)
    ext = await metadata_service.search(query=query, limit=max(song_count, 25), include_yt=True)
    ext_tracks = ext.get("tracks") or []
    if ext_tracks:
        upsert_tracks_bulk(db, ext_tracks)

    combined_songs: List[Dict[str, Any]] = []
    seen_song_ids = set()
    for lt in local_matches:
        if lt.id not in seen_song_ids:
            seen_song_ids.add(lt.id)
            combined_songs.append(track_to_child(lt, starred_map=starred_songs))
    for et in ext_tracks:
        et_id = et.get("id")
        if et_id and et_id not in seen_song_ids:
            seen_song_ids.add(et_id)
            combined_songs.append(track_to_child(et, starred_map=starred_songs))

    artists_out = [
        artist_to_id3(
            {"id": a["id"], "name": a["name"], "album_count": 1},
            starred_at=starred_artists.get(a["id"]),
        )
        for a in (ext.get("artists") or [])[artist_offset : artist_offset + artist_count]
    ]
    albums_out = [
        album_to_id3(
            {
                "id": alb["id"],
                "title": alb.get("title") or "Album",
                "artist": alb.get("artist") or "Artist",
                "track_count": alb.get("track_count") or 0,
                "release_date": alb.get("release_date") or "",
            },
            starred_at=starred_albums.get(alb["id"]),
        )
        for alb in (ext.get("albums") or [])[album_offset : album_offset + album_count]
    ]

    return subsonic_response(
        {
            wrapper_key: {
                "artist": artists_out,
                "album": albums_out,
                "song": combined_songs[song_offset : song_offset + song_count],
            }
        },
        f=fmt,
        callback=cb,
    )


# ---------------------------------------------------------------------------
# 4. Playlists (SQLite CRUD + Daily Mixes + Charts + Genres)
# ---------------------------------------------------------------------------

@subsonic_route("getPlaylists")
async def get_playlists(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    out: List[Dict[str, Any]] = []

    # 1. User's SQLite playlists
    user_pls = (
        db.query(Playlist)
        .options(joinedload(Playlist.tracks).joinedload(PlaylistTrack.track))
        .filter(Playlist.user_id == user.id)
        .order_by(Playlist.updated_at.desc())
        .all()
    )
    for p in user_pls:
        visible_pts = [pt for pt in p.tracks if pt.track is not None and (not pt.track.is_private or pt.track.uploader_id == user.id)]
        dur = sum(int(pt.track.duration_seconds or 0) for pt in visible_pts)
        out.append(
            playlist_to_subsonic(
                {
                    "id": p.id,
                    "name": p.name,
                    "description": p.description or "",
                    "owner": user.username,
                    "public": bool(p.is_public),
                    "song_count": len(visible_pts),
                    "duration": dur,
                    "created": p.created_at,
                    "changed": p.updated_at or p.created_at,
                }
            )
        )

    # 2. Personalized Daily Mixes
    try:
        mixes = await recommender_service.generate_daily_mixes(user.id, db)
        for idx, m in enumerate(mixes):
            mid = m.get("id") or f"daily_mix_{idx + 1}"
            tracks = m.get("tracks") or []
            out.append(
                playlist_to_subsonic(
                    {
                        "id": mid,
                        "name": m.get("title") or f"Daily Mix {idx + 1}",
                        "description": m.get("description") or "",
                        "owner": "Daily Mix",
                        "public": True,
                        "song_count": len(tracks),
                        "duration": sum(int(t.get("duration_seconds") or 0) for t in tracks),
                    }
                )
            )
    except Exception as e:
        logger.debug(f"Skipping daily mixes in getPlaylists: {e}")

    # 3. Featured Charts & Genre/Mood playlists
    for ch in await metadata_service.get_featured_charts():
        out.append(
            playlist_to_subsonic(
                {
                    "id": ch["id"],
                    "name": ch["title"],
                    "description": ch.get("description") or "",
                    "owner": "Charts",
                    "public": True,
                    "song_count": int(ch.get("track_count") or 50),
                    "duration": int(ch.get("track_count") or 50) * 195,
                }
            )
        )

    for gp in await metadata_service.get_genre_playlists():
        cat = "Moods" if gp.get("category") == "moods" else "Genres"
        out.append(
            playlist_to_subsonic(
                {
                    "id": gp["id"],
                    "name": gp["title"],
                    "description": gp.get("description") or "",
                    "owner": cat,
                    "public": True,
                    "song_count": int(gp.get("track_count") or 50),
                    "duration": int(gp.get("track_count") or 50) * 195,
                }
            )
        )

    return subsonic_response({"playlists": {"playlist": out}}, f=fmt, callback=cb)


@subsonic_route("getPlaylist")
async def get_playlist(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    pl_id = param_first(params, "id")
    if not pl_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id parameter")

    starred_songs, _, _ = _get_starred_maps(user, db)

    # 1. SQLite playlist
    pl = (
        db.query(Playlist)
        .options(joinedload(Playlist.tracks).joinedload(PlaylistTrack.track))
        .filter(Playlist.id == pl_id, or_(Playlist.user_id == user.id, Playlist.is_public == True))
        .first()
    )
    if pl:
        entries = []
        for idx, pt in enumerate(pl.tracks):
            t = pt.track
            if not t:
                continue
            if t.is_private and t.uploader_id != user.id:
                continue
            entries.append(track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=pl.id))
        return subsonic_response(
            {
                "playlist": playlist_to_subsonic(
                    {
                        "id": pl.id,
                        "name": pl.name,
                        "description": pl.description or "",
                        "owner": user.username if pl.user_id == user.id else "audiohub",
                        "public": bool(pl.is_public),
                        "created": pl.created_at,
                        "changed": pl.updated_at or pl.created_at,
                    },
                    entries=entries,
                )
            },
            f=fmt,
            callback=cb,
        )

    # 2. Personalized Daily Mix
    mix_data = await _get_daily_mix_playlist(pl_id, user, db)
    if mix_data:
        tracks = mix_data["tracks"]
        if tracks:
            upsert_tracks_bulk(db, tracks)
        entries = [track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=pl_id) for idx, t in enumerate(tracks)]
        return subsonic_response(
            {
                "playlist": playlist_to_subsonic(
                    {
                        "id": pl_id,
                        "name": mix_data["name"],
                        "description": mix_data["description"],
                        "owner": "Daily Mix",
                        "public": True,
                    },
                    entries=entries,
                )
            },
            f=fmt,
            callback=cb,
        )

    # 3. Chart / Genre / Mood / External YT or Deezer playlist
    if pl_id.startswith(("chart_", "genre_", "mood_", "event_", "kids_", "season_", "yt_playlist_", "dz_playlist_")):
        pl_data = await metadata_service.get_playlist_details(pl_id)
        tracks = pl_data.get("tracks") or []
        if tracks:
            upsert_tracks_bulk(db, tracks)
        entries = [track_to_child(t, starred_map=starred_songs, index=idx + 1, parent_id=pl_id) for idx, t in enumerate(tracks)]
        return subsonic_response(
            {
                "playlist": playlist_to_subsonic(
                    {
                        "id": pl_id,
                        "name": pl_data.get("name") or "Curated Playlist",
                        "description": pl_data.get("description") or "",
                        "owner": pl_data.get("curator") or "AudioHub",
                        "public": True,
                    },
                    entries=entries,
                )
            },
            f=fmt,
            callback=cb,
        )

    return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Playlist not found")


@subsonic_route("createPlaylist")
async def create_playlist(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    pl_id = param_first(params, "playlistId")
    name = (param_first(params, "name") or "").strip()
    song_ids = param_list(params, "songId")

    if pl_id:
        pl = db.query(Playlist).filter(Playlist.id == pl_id, Playlist.user_id == user.id).first()
        if not pl:
            return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Playlist not found")
        if name:
            pl.name = name
        db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pl.id).delete()
    else:
        if not name:
            return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Playlist name required")
        pl = Playlist(user_id=user.id, name=name, is_public=True, source_type="local")
        db.add(pl)
        db.flush()

    pos = 0
    for sid in song_ids:
        tr = db.query(Track).filter(Track.id == sid, _visible_track_filter(user)).first()
        if tr:
            db.add(PlaylistTrack(playlist_id=pl.id, track_id=tr.id, position=pos))
            pos += 1

    db.commit()
    db.refresh(pl)

    starred_songs, _, _ = _get_starred_maps(user, db)
    entries = [track_to_child(pt.track, starred_map=starred_songs, index=idx + 1, parent_id=pl.id) for idx, pt in enumerate(pl.tracks) if pt.track]
    return subsonic_response(
        {
            "playlist": playlist_to_subsonic(
                {"id": pl.id, "name": pl.name, "owner": user.username, "public": bool(pl.is_public), "created": pl.created_at, "changed": pl.updated_at or pl.created_at},
                entries=entries,
            )
        },
        f=fmt,
        callback=cb,
    )


@subsonic_route("updatePlaylist")
async def update_playlist(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    pl_id = param_first(params, "playlistId")
    if not pl_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing playlistId")

    pl = db.query(Playlist).filter(Playlist.id == pl_id, Playlist.user_id == user.id).first()
    if not pl:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Playlist not found")

    name = param_first(params, "name")
    comment = param_first(params, "comment")
    public_raw = param_first(params, "public")
    if name is not None and name.strip():
        pl.name = name.strip()
    if comment is not None:
        pl.description = comment
    if public_raw is not None:
        pl.is_public = public_raw.lower() == "true"

    # Remove tracks by zero-based index (highest index first so shifts don't misalign)
    remove_indexes = []
    for raw_idx in param_list(params, "songIndexToRemove"):
        if raw_idx.isdigit():
            remove_indexes.append(int(raw_idx))
    if remove_indexes:
        existing_pts = db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pl.id).order_by(PlaylistTrack.position.asc()).all()
        for ridx in sorted(set(remove_indexes), reverse=True):
            if 0 <= ridx < len(existing_pts):
                db.delete(existing_pts[ridx])
        db.flush()

    # Re-index remaining
    remaining = db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pl.id).order_by(PlaylistTrack.position.asc()).all()
    for pos, pt in enumerate(remaining):
        pt.position = pos

    next_pos = len(remaining)
    for sid in param_list(params, "songIdToAdd"):
        tr = db.query(Track).filter(Track.id == sid, _visible_track_filter(user)).first()
        if tr:
            db.add(PlaylistTrack(playlist_id=pl.id, track_id=tr.id, position=next_pos))
            next_pos += 1

    pl.updated_at = utc_now()
    db.commit()
    return subsonic_response({}, f=fmt, callback=cb)


@subsonic_route("deletePlaylist")
async def delete_playlist(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    pl_id = param_first(params, "id")
    if not pl_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id")

    pl = db.query(Playlist).filter(Playlist.id == pl_id, Playlist.user_id == user.id).first()
    if not pl:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Playlist not found")

    db.delete(pl)
    db.commit()
    return subsonic_response({}, f=fmt, callback=cb)


# ---------------------------------------------------------------------------
# 5. Favorites, Lyrics, Scrobble & Play Queue Continuity
# ---------------------------------------------------------------------------

@subsonic_route("getStarred2")
@subsonic_route("getStarred")
async def get_starred(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    is_v1 = request.url.path.endswith("getStarred") or request.url.path.endswith("getStarred.view")
    wrapper_key = "starred" if is_v1 else "starred2"

    liked_rows = (
        db.query(LikedSong, Track)
        .join(Track, LikedSong.track_id == Track.id)
        .filter(LikedSong.user_id == user.id, _visible_track_filter(user))
        .order_by(LikedSong.liked_at.desc())
        .all()
    )
    starred_song_map = {t.id: l.liked_at for l, t in liked_rows}
    songs = [track_to_child(t, starred_map=starred_song_map) for _, t in liked_rows]

    saved_albums = db.query(SavedAlbum).filter(SavedAlbum.user_id == user.id).order_by(SavedAlbum.saved_at.desc()).all()
    albums = [
        album_to_id3(
            {
                "id": sa.album_id,
                "title": sa.title,
                "artist": sa.artist,
                "track_count": sa.track_count or 0,
            },
            starred_at=sa.saved_at,
        )
        for sa in saved_albums
    ]

    followed = db.query(FollowedArtist).filter(FollowedArtist.user_id == user.id).order_by(FollowedArtist.followed_at.desc()).all()
    artists = [
        artist_to_id3(
            {"id": fa.artist_id, "name": fa.name, "album_count": 1},
            starred_at=fa.followed_at,
        )
        for fa in followed
    ]

    return subsonic_response(
        {wrapper_key: {"artist": artists, "album": albums, "song": songs}},
        f=fmt,
        callback=cb,
    )


@subsonic_route("star")
async def star(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    song_ids = param_list(params, "id")
    album_ids = param_list(params, "albumId")
    artist_ids = param_list(params, "artistId")

    for sid in song_ids:
        if not db.query(LikedSong).filter(LikedSong.user_id == user.id, LikedSong.track_id == sid).first():
            # Ensure Track row exists if referencing external yt_/dz_ ID
            if not db.query(Track.id).filter(Track.id == sid).first() and sid.startswith(("yt_", "dz_")):
                st = "deezer" if sid.startswith("dz_") else "youtube"
                db.add(Track(id=sid, title="Starred Track", artist="Unknown Artist", source_type=st, source_id=sid[3:], is_cached=False))
                db.flush()
            db.add(LikedSong(user_id=user.id, track_id=sid))

    for aid in album_ids:
        if not db.query(SavedAlbum).filter(SavedAlbum.user_id == user.id, SavedAlbum.album_id == aid).first():
            alb_title = aid
            alb_artist = "Various Artists"
            if aid.startswith("dz_album_"):
                details = await metadata_service.get_album_details(aid)
                alb_title = details.get("title") or aid
                alb_artist = details.get("artist") or "Artist"
            db.add(SavedAlbum(user_id=user.id, album_id=aid, title=alb_title[:256], artist=alb_artist[:256]))

    for arid in artist_ids:
        if not db.query(FollowedArtist).filter(FollowedArtist.user_id == user.id, FollowedArtist.artist_id == arid).first():
            art_name = arid
            if arid.startswith(("dz_artist_", "yt_artist_")):
                details = await metadata_service.get_artist_details(arid)
                art_name = details.get("name") or arid
            db.add(FollowedArtist(user_id=user.id, artist_id=arid, name=art_name[:256]))

    db.commit()
    return subsonic_response({}, f=fmt, callback=cb)


@subsonic_route("unstar")
async def unstar(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    song_ids = param_list(params, "id")
    album_ids = param_list(params, "albumId")
    artist_ids = param_list(params, "artistId")

    if song_ids:
        db.query(LikedSong).filter(LikedSong.user_id == user.id, LikedSong.track_id.in_(song_ids)).delete(synchronize_session=False)
    if album_ids:
        db.query(SavedAlbum).filter(SavedAlbum.user_id == user.id, SavedAlbum.album_id.in_(album_ids)).delete(synchronize_session=False)
    if artist_ids:
        db.query(FollowedArtist).filter(FollowedArtist.user_id == user.id, FollowedArtist.artist_id.in_(artist_ids)).delete(synchronize_session=False)

    db.commit()
    return subsonic_response({}, f=fmt, callback=cb)


@subsonic_route("getLyricsBySongId")
async def get_lyrics_by_song_id(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    song_id = param_first(params, "id")
    if not song_id:
        return subsonic_response({"lyricsList": {"structuredLyrics": []}}, f=fmt, callback=cb)

    track = db.query(Track).filter(Track.id == song_id, _visible_track_filter(user)).first()
    if not track:
        return subsonic_response({"lyricsList": {"structuredLyrics": []}}, f=fmt, callback=cb)

    res = await lyrics_service.get_lyrics(
        track_name=track.title,
        artist_name=track.artist,
        duration_seconds=track.duration_seconds,
    )
    structured = lrc_to_structured_lyrics(
        lrc_text=res.get("synced_lyrics"),
        plain_text=res.get("plain_lyrics"),
        title=track.title,
        artist=track.artist,
    )
    return subsonic_response({"lyricsList": {"structuredLyrics": structured}}, f=fmt, callback=cb)


@subsonic_route("getLyrics")
async def get_lyrics_legacy(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, _, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    artist = param_first(params, "artist") or ""
    title = param_first(params, "title") or ""
    if not title:
        return subsonic_response({"lyrics": {"artist": artist, "title": title, "value": ""}}, f=fmt, callback=cb)

    res = await lyrics_service.get_lyrics(track_name=title, artist_name=artist)
    body = res.get("plain_lyrics") or re.sub(r"\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]", "", res.get("synced_lyrics") or "").strip()
    return subsonic_response({"lyrics": {"artist": artist, "title": title, "value": body}}, f=fmt, callback=cb)


@subsonic_route("scrobble")
async def scrobble(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    song_ids = param_list(params, "id")
    submission = (param_first(params, "submission") or "true").lower() != "false"
    now = utc_now()

    if submission and song_ids:
        for sid in song_ids:
            track = db.query(Track).filter(Track.id == sid, _visible_track_filter(user)).first()
            if not track:
                continue
            track.play_count = int(track.play_count or 0) + 1
            track.last_played_at = now
            dur = float(track.duration_seconds or 0)
            db.add(
                ListeningHistory(
                    user_id=user.id,
                    track_id=track.id,
                    played_at=now,
                    duration_listened_seconds=dur,
                    track_duration_seconds=dur,
                    completion_rate=1.0 if dur > 0 else 0.0,
                    completed=True,
                    skipped=False,
                    playback_context="subsonic",
                    hour_of_day=now.hour,
                    day_of_week=now.weekday(),
                )
            )
        db.commit()

    return subsonic_response({}, f=fmt, callback=cb)


@subsonic_route("savePlayQueue")
async def save_play_queue(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    ids = param_list(params, "id")
    current = param_first(params, "current")
    position = _int_param(params, "position", 0, 0, 86400000)
    client_name = param_first(params, "c") or "OpenSubsonic"

    state: Dict[str, Any] = {}
    if user.last_playback_state:
        try:
            parsed = json.loads(user.last_playback_state)
            if isinstance(parsed, dict):
                state = parsed
        except Exception:
            pass

    state["subsonic_queue"] = {
        "ids": ids,
        "current": current or (ids[0] if ids else None),
        "position": position,
        "changed": iso_utc(utc_now()),
        "changedBy": client_name,
    }
    user.last_playback_state = json.dumps(state)
    db.commit()
    return subsonic_response({}, f=fmt, callback=cb)


@subsonic_route("getPlayQueue")
async def get_play_queue(request: Request, db: Session = Depends(get_db)):
    _, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    sq: Dict[str, Any] = {}
    if user.last_playback_state:
        try:
            parsed = json.loads(user.last_playback_state)
            if isinstance(parsed, dict) and isinstance(parsed.get("subsonic_queue"), dict):
                sq = parsed["subsonic_queue"]
        except Exception:
            pass

    ids = sq.get("ids") or []
    if not ids:
        return subsonic_response({}, f=fmt, callback=cb)

    tracks_by_id = {
        t.id: t
        for t in db.query(Track).filter(Track.id.in_(ids), _visible_track_filter(user)).all()
    }
    starred_songs, _, _ = _get_starred_maps(user, db)
    entries = [
        track_to_child(tracks_by_id[tid], starred_map=starred_songs, index=idx + 1)
        for idx, tid in enumerate(ids)
        if tid in tracks_by_id
    ]
    queue_obj: Dict[str, Any] = {
        "current": sq.get("current") or (entries[0]["id"] if entries else ""),
        "position": int(sq.get("position") or 0),
        "username": user.username,
        "changed": sq.get("changed") or iso_utc(utc_now()),
        "changedBy": sq.get("changedBy") or "OpenSubsonic",
        "entry": entries,
    }
    return subsonic_response({"playQueue": queue_obj}, f=fmt, callback=cb)


# ---------------------------------------------------------------------------
# 6. Media Streaming, Downloads & Cover Art Proxy Cache
# ---------------------------------------------------------------------------

@subsonic_route("stream")
@subsonic_route("download")
async def stream_subsonic(request: Request, db: Session = Depends(get_db)):
    params, fmt, cb, user, err = await _auth_context(request, db, allow_anonymous_probe=False)
    if err:
        return err

    track_id = param_first(params, "id")
    if not track_id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=10, error_message="Missing id")

    is_download = request.url.path.endswith("download") or request.url.path.endswith("download.view")

    track = db.query(Track).filter(Track.id == track_id).first()
    if not track:
        if track_id.startswith(("yt_", "dz_")):
            source_type = "deezer" if track_id.startswith("dz_") else "youtube"
            source_id = track_id[3:]
            track = Track(
                id=track_id,
                title="Unknown Track",
                artist="Unknown Artist",
                source_type=source_type,
                source_id=source_id,
                cover_url=sanitize_cover_url("", track_id=track_id, source_id=source_id) or None,
                is_cached=False,
            )
            db.add(track)
            db.commit()
            db.refresh(track)
        else:
            return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Track not found")

    if track.is_private and track.uploader_id != user.id:
        return subsonic_response(f=fmt, callback=cb, status="failed", error_code=70, error_message="Track not found")

    # Log play start (only once on initial fetch / range start 0 to avoid spamming logs on 206 chunks)
    range_hdr = request.headers.get("range", "")
    is_initial_chunk = (not range_hdr) or range_hdr.startswith("bytes=0-")
    if is_initial_chunk:
        try:
            now = utc_now()
            track.play_count = int(track.play_count or 0) + 1
            track.last_played_at = now
            db.add(
                ListeningHistory(
                    user_id=user.id,
                    track_id=track.id,
                    played_at=now,
                    track_duration_seconds=float(track.duration_seconds or 0),
                    playback_context="subsonic",
                    hour_of_day=now.hour,
                    day_of_week=now.weekday(),
                )
            )
            db.add(
                UserActivityLog(
                    user_id=user.id,
                    username=user.username,
                    action="subsonic_download" if is_download else "subsonic_stream",
                    details=f"{track.artist} - {track.title}",
                    ip_address=request.client.host if request.client else "unknown",
                    user_agent=(request.headers.get("user-agent") or "OpenSubsonic")[:250],
                )
            )
            db.commit()
        except Exception:
            db.rollback()

    resp = await audio_streamer.stream_track(track, request, db)
    if is_download and resp.status_code in (200, 206) and "content-disposition" not in resp.headers:
        _, suffix = infer_audio_format(track)
        safe_name = re.sub(r'[\\/*?:"<>|]', "", f"{track.artist} - {track.title}").strip() or track.id
        resp.headers["Content-Disposition"] = f'attachment; filename="{safe_name}.{suffix}"'
    return resp


def _covers_cache_dir() -> Path:
    d = settings.CACHE_DIR / "covers"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _get_placeholder_png_bytes(size: Optional[int] = None) -> bytes:
    cache_dir = _covers_cache_dir()
    base_path = cache_dir / "_placeholder_300.png"
    if not base_path.exists():
        img = Image.new("RGB", (300, 300), color=(24, 24, 24))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        base_path.write_bytes(buf.getvalue())

    if size and 32 <= size <= 2048 and size != 300:
        with Image.open(base_path) as im:
            resized = im.resize((size, size), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            resized.save(buf, format="PNG")
            return buf.getvalue()
    return base_path.read_bytes()


async def _resolve_cover_url(item_id: str, user: Optional[User], db: Session) -> str:
    # 1. Track cover
    track = db.query(Track).filter(Track.id == item_id).first()
    if track:
        if track.is_private and (user is None or track.uploader_id != user.id):
            return ""
        return sanitize_cover_url(track.cover_url, track_id=track.id, source_id=track.source_id)

    # 2. Uploaded Music album cover
    if item_id == "upl_library":
        q = db.query(Track).filter(Track.is_uploaded == True, Track.cover_url.isnot(None), _visible_track_filter(user))
        t = q.order_by(Track.created_at.desc()).first()
        return sanitize_cover_url(t.cover_url, track_id=t.id, source_id=t.source_id) if t else ""

    # 3. SQLite Playlist cover
    pl = db.query(Playlist).filter(Playlist.id == item_id).first()
    if pl:
        if pl.cover_url:
            return sanitize_cover_url(pl.cover_url)
        first_pt = db.query(PlaylistTrack).filter(PlaylistTrack.playlist_id == pl.id).order_by(PlaylistTrack.position.asc()).first()
        if first_pt and first_pt.track and (not first_pt.track.is_private or (user and first_pt.track.uploader_id == user.id)):
            return sanitize_cover_url(first_pt.track.cover_url, track_id=first_pt.track.id, source_id=first_pt.track.source_id)

    # 4. Daily Mixes
    mix_idx = _parse_mix_index(item_id)
    if mix_idx is not None and user:
        mixes = cache_service.get(f"daily_mixes_v3_{user.id}_latest", db)
        if isinstance(mixes, list) and 0 <= mix_idx < len(mixes):
            return sanitize_cover_url(mixes[mix_idx].get("cover_url"))

    # 5. Featured charts & genres
    if item_id.startswith(("chart_", "genre_", "mood_", "event_", "kids_", "season_")):
        for item in (await metadata_service.get_featured_charts()) + (await metadata_service.get_genre_playlists()):
            if item.get("id") == item_id and item.get("cover_url"):
                return sanitize_cover_url(item["cover_url"])

    # 6. Saved album / Followed artist
    if user:
        sa = db.query(SavedAlbum).filter(SavedAlbum.user_id == user.id, SavedAlbum.album_id == item_id).first()
        if sa and sa.cover_url:
            return sanitize_cover_url(sa.cover_url)
        fa = db.query(FollowedArtist).filter(FollowedArtist.user_id == user.id, FollowedArtist.artist_id == item_id).first()
        if fa and fa.picture_url:
            return sanitize_cover_url(fa.picture_url)

    # 7. External ID prefixes
    if item_id.startswith(("yt_", "dz_")) and not item_id.startswith(("dz_album_", "dz_artist_", "dz_playlist_", "yt_artist_", "yt_playlist_")):
        return sanitize_cover_url("", track_id=item_id)
    if item_id.startswith("dz_album_"):
        alb = await metadata_service.get_album_details(item_id)
        return sanitize_cover_url(alb.get("cover_url"))
    if item_id.startswith(("dz_artist_", "yt_artist_")):
        art = await metadata_service.get_artist_details(item_id)
        return sanitize_cover_url(art.get("picture_url"))

    # 8. Local album/artist hash fallback
    if item_id.startswith("alb_"):
        candidates = db.query(Track).filter(_visible_track_filter(user), Track.album.isnot(None), Track.cover_url.isnot(None)).limit(300).all()
        for t in candidates:
            if _norm_album_id(t.album or "") == item_id:
                return sanitize_cover_url(t.cover_url, track_id=t.id, source_id=t.source_id)
    if item_id.startswith("art_"):
        candidates = db.query(Track).filter(_visible_track_filter(user), Track.cover_url.isnot(None)).limit(300).all()
        for t in candidates:
            if _norm_artist_id(t.artist or "") == item_id:
                return sanitize_cover_url(t.cover_url, track_id=t.id, source_id=t.source_id)

    return ""


@subsonic_route("getCoverArt")
async def get_cover_art(request: Request, db: Session = Depends(get_db)):
    params, _, _, user, err = await _auth_context(request, db, allow_anonymous_probe=True)
    if err:
        return err

    item_id = param_first(params, "id") or ""
    raw_size = param_first(params, "size")
    size: Optional[int] = None
    if raw_size and raw_size.isdigit():
        size = max(32, min(2048, int(raw_size)))

    cache_headers = {"Cache-Control": "public, max-age=604800"}
    if not item_id:
        return Response(content=_get_placeholder_png_bytes(size), media_type="image/png", headers={"Cache-Control": "public, max-age=300"})

    target_url = await _resolve_cover_url(item_id, user, db)
    if not target_url or not target_url.startswith(("http://", "https://")):
        return Response(content=_get_placeholder_png_bytes(size), media_type="image/png", headers={"Cache-Control": "public, max-age=300"})

    covers_dir = _covers_cache_dir()
    url_hash = hashlib.md5(target_url.encode("utf-8")).hexdigest()
    raw_path = covers_dir / f"{url_hash}.img"

    if size:
        resized_path = covers_dir / f"{url_hash}_{size}.jpg"
        if resized_path.exists():
            return Response(content=resized_path.read_bytes(), media_type="image/jpeg", headers=cache_headers)

    if not raw_path.exists():
        try:
            client = get_http_client()
            resp = await client.get(target_url, timeout=8.0, follow_redirects=True)
            ct = (resp.headers.get("content-type") or "").lower()
            if resp.status_code == 200 and len(resp.content) > 100 and (ct.startswith("image/") or ct == ""):
                raw_path.write_bytes(resp.content)
        except Exception as e:
            logger.debug(f"Cover art fetch failed for {item_id}: {e}")

    if not raw_path.exists():
        return Response(content=_get_placeholder_png_bytes(size), media_type="image/png", headers={"Cache-Control": "public, max-age=300"})

    raw_bytes = raw_path.read_bytes()
    if size:
        try:
            resized_path = covers_dir / f"{url_hash}_{size}.jpg"
            with Image.open(io.BytesIO(raw_bytes)) as im:
                im = im.convert("RGB")
                im.thumbnail((size, size), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=88)
                out_bytes = buf.getvalue()
            resized_path.write_bytes(out_bytes)
            return Response(content=out_bytes, media_type="image/jpeg", headers=cache_headers)
        except Exception as e:
            logger.debug(f"Cover resize failed for {item_id}: {e}")

    media_type = "image/png" if raw_bytes[:4] == b"\x89PNG" else "image/jpeg"
    return Response(content=raw_bytes, media_type=media_type, headers=cache_headers)
