import asyncio
import logging
import random
import re
import urllib.parse
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional, Set, Tuple
from sqlalchemy.orm import Session, joinedload
from ..models import LikedSong, ListeningHistory, Track
from .http_client import get_http_client
from .yt_client import get_ytmusic
from .cache_service import cache_service
from .audio_streamer import _score_yt_candidate

logger = logging.getLogger(__name__)

_JUNK_KEYWORDS = (
    "karaoke",
    "tribute",
    "made famous by",
    "in the style of",
    "ringtone",
    "8d audio",
    "slowed",
    "sped up",
    "nightcore",
    "parody",
    "reaction",
    "instrumental version",
    "backing track",
)


def _extract_primary_artist(artist_str: str) -> str:
    if not artist_str:
        return "Unknown Artist"
    cleaned = artist_str.replace(";", ",").replace("\xa0", " ").strip()
    parts = re.split(r"[,&/]|(?:\bfeat\.?\b)|(?:\bft\.?\b)|(?:\bwith\b)", cleaned, flags=re.IGNORECASE)
    primary = parts[0].strip() if parts else cleaned
    return primary or cleaned


def _normalize_artist_key(artist_str: str) -> str:
    primary = _extract_primary_artist(artist_str).lower()
    return re.sub(r"[^\w\s]", "", primary).strip()


def _normalize_title_key(title_str: str) -> str:
    if not title_str:
        return ""
    t = title_str.lower().replace("\xa0", " ")
    # Strip parenthetical/bracketed metadata noise like (Official Audio), [Remastered 2021], (feat. X)
    t = re.sub(
        r"[\(\[][^)\]]*(?:official|video|audio|lyric|remaster|explicit|clean|version|edit|feat\.?|ft\.?|visualizer|hd|hq)[^)\]]*[\)\]]",
        "",
        t,
    )
    t = re.sub(r"-\s*(?:remastered|single version|album version|explicit|clean).*", "", t)
    t = re.sub(r"[^\w\s]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _is_junk_variation(candidate_title: str, seed_title: str = "") -> bool:
    cand_lower = (candidate_title or "").lower()
    seed_lower = (seed_title or "").lower()
    for kw in _JUNK_KEYWORDS:
        if kw in cand_lower and kw not in seed_lower:
            return True
    return False


def _interleave_tracks_with_spacing(
    tracks: List[Dict[str, Any]],
    limit: int = 30,
    max_per_artist: int = 4,
    seed_Key: str = "default",
) -> List[Dict[str, Any]]:
    """
    Spotify-style artist spacing interleaver:
    - Deduplicates by normalized (title, primary_artist)
    - Caps tracks per primary artist at `max_per_artist`
    - Ensures the same artist never plays twice in a row (and maximizes spacing between repeats)
    """
    deduped: List[Dict[str, Any]] = []
    seen_song_keys: Set[Tuple[str, str]] = set()
    artist_buckets: Dict[str, List[Dict[str, Any]]] = {}

    for t in tracks:
        title_k = _normalize_title_key(t.get("title", ""))
        artist_k = _normalize_artist_key(t.get("artist", ""))
        if not title_k or not artist_k:
            continue
        song_key = (title_k, artist_k)
        if song_key in seen_song_keys:
            continue
        bucket = artist_buckets.setdefault(artist_k, [])
        if len(bucket) >= max_per_artist:
            continue
        seen_song_keys.add(song_key)
        bucket.append(t)
        deduped.append(t)

    if len(artist_buckets) <= 1:
        return deduped[:limit]

    # Interleave across artist buckets so no artist plays back-to-back
    result: List[Dict[str, Any]] = []
    recent_artists: List[str] = []
    rng = random.Random(seed_Key)

    # Order artists by bucket size descending with slight deterministic tie-breaking
    active_artists = list(artist_buckets.keys())

    while len(result) < limit and any(artist_buckets.values()):
        # Sort available artists by remaining count descending
        available = [a for a in active_artists if artist_buckets.get(a)]
        if not available:
            break

        # Prefer artists not in the last 2 played positions
        non_recent = [a for a in available if a not in recent_artists[-2:]]
        if not non_recent:
            non_recent = [a for a in available if a not in recent_artists[-1:]]
        if not non_recent:
            non_recent = available

        # Weight selection toward buckets with more remaining tracks while preserving variety
        non_recent.sort(key=lambda a: len(artist_buckets[a]), reverse=True)
        top_slice = non_recent[: min(3, len(non_recent))]
        chosen_artist = rng.choice(top_slice)

        next_track = artist_buckets[chosen_artist].pop(0)
        result.append(next_track)
        recent_artists.append(chosen_artist)

    return result[:limit]


class RecommenderService:
    async def _fetch_deezer_artist_graph(
        self, artist_name: str, track_title: str = "", sub_limit: int = 20
    ) -> Tuple[List[str], List[Dict[str, Any]]]:
        """
        Queries Deezer for the seed artist, fetches their top related artists,
        and pulls a blend of artist radio & top tracks from the artist + related artists.
        Returns (related_artist_names, candidate_tracks).
        """
        related_names: List[str] = []
        candidate_tracks: List[Dict[str, Any]] = []
        try:
            client = get_http_client()
            primary_artist = _extract_primary_artist(artist_name)
            search_q = urllib.parse.quote(f"{primary_artist} {track_title}".strip() if track_title else primary_artist)
            search_resp = await client.get(f"https://api.deezer.com/search?q={search_q}&limit=5", timeout=6.0)
            artist_id = None

            if search_resp.status_code == 200:
                items = search_resp.json().get("data", [])
                target_norm = _normalize_artist_key(primary_artist)
                for item in items:
                    cand_art = item.get("artist", {})
                    if _normalize_artist_key(cand_art.get("name", "")) == target_norm:
                        artist_id = cand_art.get("id")
                        break
                if not artist_id and items:
                    artist_id = items[0].get("artist", {}).get("id")

            if not artist_id:
                art_q = urllib.parse.quote(primary_artist)
                art_resp = await client.get(f"https://api.deezer.com/search/artist?q={art_q}&limit=3", timeout=6.0)
                if art_resp.status_code == 200:
                    art_items = art_resp.json().get("data", [])
                    if art_items:
                        artist_id = art_items[0].get("id")

            if not artist_id:
                return related_names, candidate_tracks

            # Fetch related artists and artist radio concurrently
            rel_task = client.get(f"https://api.deezer.com/artist/{artist_id}/related?limit=8", timeout=6.0)
            radio_task = client.get(f"https://api.deezer.com/artist/{artist_id}/radio?limit={sub_limit}", timeout=6.0)
            rel_resp, radio_resp = await asyncio.gather(rel_task, radio_task, return_exceptions=True)

            related_ids = []
            if not isinstance(rel_resp, Exception) and rel_resp.status_code == 200:
                for rel in rel_resp.json().get("data", []):
                    r_name = rel.get("name")
                    r_id = rel.get("id")
                    if r_name:
                        related_names.append(r_name)
                    if r_id:
                        related_ids.append(r_id)

            def _parse_dz_tracks(raw_list: List[Dict[str, Any]]):
                for t in raw_list:
                    if not t.get("id") or not t.get("title"):
                        continue
                    t_title = t.get("title", "")
                    if _is_junk_variation(t_title, track_title):
                        continue
                    candidate_tracks.append({
                        "id": f"dz_{t['id']}",
                        "title": t_title,
                        "artist": t.get("artist", {}).get("name", primary_artist),
                        "album": t.get("album", {}).get("title", ""),
                        "duration_seconds": t.get("duration", 0),
                        "cover_url": (
                            t.get("album", {}).get("cover_xl")
                            or t.get("album", {}).get("cover_big")
                            or t.get("album", {}).get("cover_medium")
                            or ""
                        ),
                        "source_type": "deezer",
                        "source_id": str(t["id"]),
                    })

            if not isinstance(radio_resp, Exception) and radio_resp.status_code == 200:
                _parse_dz_tracks(radio_resp.json().get("data", []))

            # Also pull top tracks from top 4 related artists if radio was sparse or needed deeper variety
            if len(candidate_tracks) < sub_limit and related_ids:
                top_tasks = [
                    client.get(f"https://api.deezer.com/artist/{rid}/top?limit=5", timeout=5.0)
                    for rid in related_ids[:4]
                ]
                top_resps = await asyncio.gather(*top_tasks, return_exceptions=True)
                for tr in top_resps:
                    if not isinstance(tr, Exception) and tr.status_code == 200:
                        _parse_dz_tracks(tr.json().get("data", []))

        except Exception as e:
            logger.debug(f"Deezer artist graph lookup failed for {artist_name}: {e}")

        return related_names, candidate_tracks

    async def get_track_radio(
        self,
        track_title: str,
        artist_name: str,
        track_id: str = "",
        source_type: str = "",
        source_id: str = "",
        limit: int = 30,
    ) -> List[Dict[str, Any]]:
        """
        Generate a Spotify-grade dynamic radio queue seeded from a track and artist.
        Combines:
        1. Validated YouTube Music algorithmic radio (`RDAMVM` watch playlist) with candidate scoring
           so covers/karaoke/wrong songs never poison the seed.
        2. Deezer's related-artist affinity graph & artist radio for collaborative genre accuracy.
        3. Deduplication, junk filtering, per-artist frequency caps, and artist-spaced interleaving.
        """
        yt_tracks: List[Dict[str, Any]] = []
        seed_video_id = None

        if source_type == "youtube" and source_id and len(source_id) == 11 and not source_id.isdigit():
            seed_video_id = source_id
        elif track_id and track_id.startswith("yt_"):
            cand_id = track_id.replace("yt_", "")
            if len(cand_id) == 11 and not cand_id.isdigit():
                seed_video_id = cand_id

        primary_artist = _extract_primary_artist(artist_name)

        async def _fetch_yt_radio() -> List[Dict[str, Any]]:
            nonlocal seed_video_id
            results: List[Dict[str, Any]] = []
            yt = get_ytmusic()
            if not yt:
                return results
            try:
                if not seed_video_id and (track_title or artist_name):
                    query = f"{primary_artist} - {track_title}".strip(" -")
                    search_res = await asyncio.to_thread(yt.search, query, filter="songs", limit=8)
                    if search_res and isinstance(search_res, list):
                        scored = []
                        for item in search_res:
                            if item.get("videoId"):
                                sc = _score_yt_candidate(item, artist_name or primary_artist, track_title or "")
                                scored.append((sc, item))
                        scored.sort(key=lambda x: x[0], reverse=True)
                        if scored and scored[0][0] > 0:
                            seed_video_id = scored[0][1].get("videoId")
                        elif search_res[0].get("videoId"):
                            seed_video_id = search_res[0].get("videoId")

                if seed_video_id:
                    watch_data = await asyncio.to_thread(
                        yt.get_watch_playlist,
                        videoId=seed_video_id,
                        radio=True,
                        limit=limit + 12,
                    )
                    raw_tracks = watch_data.get("tracks", []) if isinstance(watch_data, dict) else []
                    norm_seed_title = _normalize_title_key(track_title)
                    norm_seed_artist = _normalize_artist_key(artist_name)

                    for t in raw_tracks:
                        vid = t.get("videoId")
                        if not vid or vid == seed_video_id:
                            continue

                        t_title = t.get("title", "Unknown")
                        if _is_junk_variation(t_title, track_title):
                            continue

                        t_artists = t.get("artists") or []
                        t_artist = ", ".join([a["name"] for a in t_artists if "name" in a]) or "Unknown Artist"

                        if (
                            norm_seed_title
                            and norm_seed_artist
                            and _normalize_title_key(t_title) == norm_seed_title
                            and _normalize_artist_key(t_artist) == norm_seed_artist
                        ):
                            continue

                        thumbs = t.get("thumbnails") or []
                        cover = thumbs[-1]["url"] if thumbs else ""

                        dur = t.get("duration_seconds")
                        if not dur and t.get("length"):
                            parts = str(t.get("length")).split(":")
                            try:
                                if len(parts) == 2:
                                    dur = int(parts[0]) * 60 + int(parts[1])
                                elif len(parts) == 3:
                                    dur = int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
                            except Exception:
                                dur = 0
                        dur = dur or 0

                        results.append({
                            "id": f"yt_{vid}",
                            "title": t_title,
                            "artist": t_artist,
                            "album": t.get("album", {}).get("name", "") if isinstance(t.get("album"), dict) else "",
                            "duration_seconds": dur,
                            "cover_url": cover,
                            "source_type": "youtube",
                            "source_id": vid,
                        })
            except Exception as yt_err:
                logger.warning(f"YouTube Music radio generation failed: {yt_err}")
            return results

        # Run YouTube Music algorithmic radio and Deezer artist affinity radio in parallel
        yt_res, dz_res = await asyncio.gather(
            _fetch_yt_radio(),
            self._fetch_deezer_artist_graph(artist_name, track_title, sub_limit=limit),
            return_exceptions=True,
        )

        if not isinstance(yt_res, Exception):
            yt_tracks = yt_res
        dz_tracks = dz_res[1] if not isinstance(dz_res, Exception) and isinstance(dz_res, tuple) else []

        # Zip/blend YouTube Music algorithmic matches with Deezer affinity tracks
        blended: List[Dict[str, Any]] = []
        norm_seed_title = _normalize_title_key(track_title)
        norm_seed_artist = _normalize_artist_key(artist_name)

        max_len = max(len(yt_tracks), len(dz_tracks))
        for i in range(max_len):
            if i < len(yt_tracks):
                blended.append(yt_tracks[i])
            if i < len(dz_tracks):
                dt = dz_tracks[i]
                if not (
                    norm_seed_title
                    and _normalize_title_key(dt.get("title", "")) == norm_seed_title
                    and _normalize_artist_key(dt.get("artist", "")) == norm_seed_artist
                ):
                    blended.append(dt)

        # Interleave with artist spacing so no artist repeats back-to-back and max 3 per artist
        spaced = _interleave_tracks_with_spacing(
            blended,
            limit=limit,
            max_per_artist=max(3, limit // 8),
            seed_Key=f"radio_{norm_seed_artist}_{norm_seed_title}",
        )
        return spaced

    def get_user_implicit_feedback(self, user_id: str, db: Session) -> Dict[str, Any]:
        """
        Extracts implicit telemetry signals:
        - Penalized artists (frequently skipped with low completion)
        - Completed artists (rewarded/boosted)
        - Dayparting hours distribution
        """
        try:
            recent_events = (
                db.query(ListeningHistory)
                .options(joinedload(ListeningHistory.track))
                .filter(ListeningHistory.user_id == user_id)
                .order_by(ListeningHistory.played_at.desc())
                .limit(120)
                .all()
            )
            skipped_counts: Dict[str, int] = {}
            completed_artists: Set[str] = set()
            hour_counts: Dict[int, Dict[str, int]] = {}

            for h in recent_events:
                if not h.track:
                    continue
                art = _normalize_artist_key(h.track.artist or "")
                if not art:
                    continue
                if h.skipped or (h.completion_rate is not None and h.completion_rate < 0.25):
                    skipped_counts[art] = skipped_counts.get(art, 0) + 1
                elif h.completed or (h.completion_rate is not None and h.completion_rate >= 0.70):
                    completed_artists.add(art)
                if h.hour_of_day is not None:
                    hour_counts.setdefault(h.hour_of_day, {}).setdefault(art, 0)
                    hour_counts[h.hour_of_day][art] += 1

            penalized = {a for a, count in skipped_counts.items() if count >= 2 and a not in completed_artists}
            return {
                "penalized_artists": penalized,
                "completed_artists": completed_artists,
                "hour_counts": hour_counts,
            }
        except Exception as e:
            logger.warning(f"Error fetching user implicit feedback: {e}")
            return {"penalized_artists": set(), "completed_artists": set(), "hour_counts": {}}

    async def generate_daily_mixes(
        self,
        user_id: str,
        db: Session,
        client_hour: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Generate 6 Spotify-style Personalized Daily Mixes based on the user's Liked Songs and Listening History:
        - Clusters the user's artists by related-artist affinity graphs so related artists (e.g., Kanye West,
          KIDS SEE GHOSTS, JAY-Z, Pusha T, Kid Cudi) share a cohesive genre/vibe mix instead of splitting into
          duplicate single-artist playlists.
        - Blends ~60% familiar tracks from the user's library with ~40% high-affinity discovery tracks.
        - Enforces artist spacing so the same artist never plays back-to-back.
        - Expands sparse libraries into adjacent discovery clusters from the user's related-artist graph
          instead of dumping unrelated genre charts.
        """
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        cache_key = f"daily_mixes_v3_{user_id}_{date_str}"
        latest_key = f"daily_mixes_v3_{user_id}_latest"
        cached = cache_service.get(cache_key, db)
        if cached and isinstance(cached, list) and len(cached) >= 3:
            return cached

        # Stale-while-revalidate: if yesterday/recent daily mixes exist, serve immediately in <5ms
        # and regenerate today's mixes in a deduplicated background task.
        stale_latest, _ = cache_service.get_with_stale(latest_key, max_stale_seconds=7 * 86400, db=db)
        if stale_latest and isinstance(stale_latest, list) and len(stale_latest) >= 3:
            async def _bg_regen():
                try:
                    from .. import database as app_db
                    bg_db = app_db.SessionLocal()
                    try:
                        await self._compute_daily_mixes(user_id, bg_db, date_str, cache_key, latest_key, client_hour)
                    finally:
                        bg_db.close()
                except Exception as e:
                    logger.debug(f"Background daily mix regen failed for {user_id}: {e}")

            asyncio.create_task(_bg_regen())
            return stale_latest

        return await cache_service.get_or_fetch(
            cache_key,
            ttl_seconds=86400,
            fetcher=lambda: self._compute_daily_mixes(user_id, db, date_str, cache_key, latest_key, client_hour),
            validator=lambda v: isinstance(v, list) and len(v) >= 3,
        )

    async def _compute_daily_mixes(
        self,
        user_id: str,
        db: Session,
        date_str: str,
        cache_key: str,
        latest_key: str,
        client_hour: Optional[int] = None,
    ) -> List[Dict[str, Any]]:

        telemetry = self.get_user_implicit_feedback(user_id, db)
        penalized_artists = telemetry["penalized_artists"]
        completed_artists = telemetry["completed_artists"]

        liked = (
            db.query(LikedSong)
            .options(joinedload(LikedSong.track))
            .filter(LikedSong.user_id == user_id)
            .order_by(LikedSong.liked_at.desc())
            .limit(100)
            .all()
        )
        history = (
            db.query(ListeningHistory)
            .options(joinedload(ListeningHistory.track))
            .filter(ListeningHistory.user_id == user_id)
            .order_by(ListeningHistory.played_at.desc())
            .limit(100)
            .all()
        )

        # Score artists and collect user's familiar tracks per normalized artist key
        artist_scores: Dict[str, float] = {}
        artist_display_names: Dict[str, str] = {}
        artist_tracks_map: Dict[str, List[Track]] = {}
        seen_track_ids_per_artist: Dict[str, Set[str]] = {}

        def _add_user_track(track_obj: Track, weight: float):
            if not track_obj or not track_obj.artist or not track_obj.title:
                return
            if track_obj.title == "Unknown Track" or track_obj.artist == "Unknown Artist":
                return
            primary = _extract_primary_artist(track_obj.artist)
            art_key = _normalize_artist_key(primary)
            if not art_key or art_key in penalized_artists:
                return
            if art_key in completed_artists:
                weight *= 1.25
            artist_scores[art_key] = artist_scores.get(art_key, 0.0) + weight
            artist_display_names.setdefault(art_key, primary)
            seen_set = seen_track_ids_per_artist.setdefault(art_key, set())
            t_norm = _normalize_title_key(track_obj.title)
            if t_norm not in seen_set:
                seen_set.add(t_norm)
                artist_tracks_map.setdefault(art_key, []).append(track_obj)

        for l in liked:
            if l.track:
                _add_user_track(l.track, 3.0)
        for h in history:
            if h.track and not h.skipped:
                w = 2.0 if h.completed else 1.0
                _add_user_track(h.track, w)

        # Fallback if all tracks were filtered out by penalized_artists
        if not artist_scores:
            penalized_artists = set()
            for l in liked:
                if l.track:
                    _add_user_track(l.track, 3.0)
            for h in history:
                if h.track:
                    _add_user_track(h.track, 1.0)

        now_hour = client_hour if client_hour is not None else datetime.now(timezone.utc).hour
        if 5 <= now_hour < 12:
            daypart_title = "Morning Flow"
        elif 12 <= now_hour < 18:
            daypart_title = "Afternoon Energy"
        elif 18 <= now_hour < 23:
            daypart_title = "Evening Wind Down"
        else:
            daypart_title = "Night Owl Chill"

        from .metadata import metadata_service

        curated_defaults = [
            ("Daily Mix 1", "genre_hiphop", "Heavy hitters in hip-hop, rap, and R&B"),
            ("Daily Mix 2", "genre_dance", "Club bangers, house, and electronic heaters"),
            ("Daily Mix 3", "chart_global", "The biggest streaming hits worldwide"),
            ("Daily Mix 4", "genre_rock", "Alternative, indie, classic and modern rock anthems"),
            ("Daily Mix 5", "mood_focus", "Mellow beats, instrumental chillhop, and focus flow"),
            ("Daily Mix 6", "genre_reggae", "Roots, dub, dancehall and weekly reggae vibes"),
        ]

        if not artist_scores:
            chart_results = await asyncio.gather(
                *[metadata_service.get_playlist_details(ck) for _, ck, _ in curated_defaults],
                return_exceptions=True,
            )
            mixes = []
            for i, (_, chart_key, fallback_desc) in enumerate(curated_defaults):
                mix_num = i + 1
                chart_data = chart_results[i] if not isinstance(chart_results[i], Exception) else {}
                tracks = chart_data.get("tracks", []) if isinstance(chart_data, dict) else []
                rng = random.Random(f"default_{date_str}_{mix_num}")
                rotated_tracks = list(tracks)
                rng.shuffle(rotated_tracks)
                mix_title = f"Daily Mix {mix_num}" if mix_num > 1 else f"Daily Mix 1 • {daypart_title}"
                mixes.append({
                    "id": f"daily_mix_{mix_num}",
                    "title": mix_title,
                    "description": fallback_desc,
                    "cover_url": rotated_tracks[0]["cover_url"] if rotated_tracks else "",
                    "tracks": rotated_tracks[:30],
                })
            cache_service.set(cache_key, mixes, ttl_seconds=86400, db=db)
            cache_service.set(latest_key, mixes, ttl_seconds=86400 * 7, db=db)
            return mixes

        # Sort user's top artists (up to 12) so we can cluster related artists together
        top_artist_keys = sorted(artist_scores.keys(), key=lambda k: artist_scores[k], reverse=True)[:12]

        # Fetch related artist graphs + candidate tracks concurrently with bounded semaphore
        sem = asyncio.Semaphore(6)

        async def _bounded_graph(ak: str):
            async with sem:
                return await self._fetch_deezer_artist_graph(
                    artist_display_names[ak],
                    artist_tracks_map[ak][0].title if artist_tracks_map.get(ak) else "",
                    sub_limit=25,
                )

        graph_tasks = [_bounded_graph(ak) for ak in top_artist_keys]
        graph_results = await asyncio.gather(*graph_tasks, return_exceptions=True)

        artist_related_keys: Dict[str, Set[str]] = {}
        artist_related_display: Dict[str, List[str]] = {}
        artist_discovery_pool: Dict[str, List[Dict[str, Any]]] = {}

        for idx, ak in enumerate(top_artist_keys):
            res = graph_results[idx]
            if not isinstance(res, Exception) and isinstance(res, tuple):
                rel_names, disc_tracks = res
            else:
                rel_names, disc_tracks = [], []
            artist_related_Display_list = [r for r in rel_names if _normalize_artist_key(r) not in penalized_artists]
            artist_related_display[ak] = artist_related_Display_list
            artist_related_keys[ak] = {_normalize_artist_key(r) for r in artist_related_Display_list if r} | {ak}
            artist_discovery_pool[ak] = [
                t for t in disc_tracks if _normalize_artist_key(t.get("artist", "")) not in penalized_artists
            ]

        # Also check collaborative album/track co-occurrence in user's own library (e.g. Kanye West & KIDS SEE GHOSTS)
        for ak in top_artist_keys:
            for t in artist_tracks_map.get(ak, []):
                full_art = (t.artist or "").lower()
                for other_ak in top_artist_keys:
                    if other_ak != ak and artist_display_names[other_ak].lower() in full_art:
                        artist_related_keys[ak].add(other_ak)
                        artist_related_keys[other_ak].add(ak)

        # Greedy Affinity Clustering: group related user artists into cohesive clusters (up to 6 clusters)
        clusters: List[List[str]] = []
        assigned: Set[str] = set()

        for ak in top_artist_keys:
            if ak in assigned:
                continue
            cluster = [ak]
            assigned.add(ak)
            ak_rel = artist_related_keys.get(ak, {ak})

            # Find other user artists that directly relate or share >= 2 related artists
            for candidate_ak in top_artist_keys:
                if candidate_ak in assigned or len(cluster) >= 4:
                    continue
                cand_rel = artist_related_keys.get(candidate_ak, {candidate_ak})
                overlap = len(ak_rel & cand_rel)
                if candidate_ak in ak_rel or ak in cand_rel or overlap >= 2:
                    cluster.append(candidate_ak)
                    assigned.add(candidate_ak)
                    ak_rel = ak_rel | cand_rel

            clusters.append(cluster)
            if len(clusters) >= 6:
                break

        mixes: List[Dict[str, Any]] = []

        # Build Daily Mixes for each user artist cluster
        for idx, cluster_keys in enumerate(clusters[:6]):
            lead_key = cluster_keys[0]
            lead_display = artist_display_names[lead_key]

            # Gather familiar tracks from all user artists in this cluster
            familiar_dicts: List[Dict[str, Any]] = []
            for ck in cluster_keys:
                for t in artist_tracks_map.get(ck, []):
                    familiar_dicts.append({
                        "id": t.id,
                        "title": t.title,
                        "artist": t.artist,
                        "album": t.album,
                        "duration_seconds": t.duration_seconds,
                        "cover_url": t.cover_url,
                        "source_type": t.source_type,
                        "source_id": t.source_id,
                    })

            # Gather discovery tracks from Deezer graph + YouTube Music radio for the lead track
            discovery_dicts: List[Dict[str, Any]] = []
            for ck in cluster_keys:
                discovery_dicts.extend(artist_discovery_pool.get(ck, []))

            if len(discovery_dicts) < 20:
                lead_tracks = artist_tracks_map.get(lead_key, [])
                seed_t = lead_tracks[0] if lead_tracks else None
                yt_more = await self.get_track_radio(
                    seed_t.title if seed_t else "",
                    lead_display,
                    track_id=seed_t.id if seed_t else "",
                    source_type=seed_t.source_type if seed_t else "",
                    source_id=seed_t.source_id if seed_t else "",
                    limit=25,
                )
                discovery_dicts.extend([
                    r for r in yt_more if _normalize_artist_key(r.get("artist", "")) not in penalized_artists
                ])

            rng = random.Random(f"mix_v3_{user_id}_{date_str}_{idx}")
            rng.shuffle(familiar_dicts)
            rng.shuffle(discovery_dicts)

            # Target ~60% familiar (up to 18 tracks) and ~40% discovery (or fill to 30 tracks)
            selected_familiar = familiar_dicts[:18]
            combined_pool: List[Dict[str, Any]] = []
            # Weave 2 familiar tracks then 1-2 discovery tracks before running the spacing interleaver
            f_idx, d_idx = 0, 0
            while f_idx < len(selected_familiar) or d_idx < len(discovery_dicts):
                for _ in range(2):
                    if f_idx < len(selected_familiar):
                        combined_pool.append(selected_familiar[f_idx])
                        f_idx += 1
                for _ in range(2):
                    if d_idx < len(discovery_dicts):
                        combined_pool.append(discovery_dicts[d_idx])
                        d_idx += 1

            final_tracks = _interleave_tracks_with_spacing(
                combined_pool,
                limit=30,
                max_per_artist=5,
                seed_Key=f"daily_{user_id}_{date_str}_{idx}",
            )

            # Build accurate Spotify-style featured artist list
            featured_names: List[str] = [artist_display_names[ck] for ck in cluster_keys]
            for ft in final_tracks:
                p_name = _extract_primary_artist(ft.get("artist", ""))
                if p_name and all(_normalize_artist_key(p_name) != _normalize_artist_key(x) for x in featured_names):
                    featured_names.append(p_name)
                if len(featured_names) >= 3:
                    break

            mix_num = len(mixes) + 1
            mix_title = f"Daily Mix {mix_num}" if mix_num > 1 else f"Daily Mix 1 • {daypart_title}"
            desc_artists = ", ".join(featured_names[:3])
            cover = (
                (familiar_dicts[0].get("cover_url") if familiar_dicts else "")
                or (final_tracks[0].get("cover_url") if final_tracks else "")
            )

            if final_tracks:
                mixes.append({
                    "id": f"daily_mix_{mix_num}",
                    "title": mix_title,
                    "description": f"Featuring {desc_artists} and more",
                    "cover_url": cover,
                    "tracks": final_tracks,
                })

        # If user has fewer than 6 clusters, create adjacent Discovery Mixes from their related artists
        # so Daily Mixes 2..6 still match the user's actual music taste instead of random Reggae/Rock!
        used_seed_norms: Set[str] = set(assigned)
        adjacent_candidates: List[str] = []
        for ak in top_artist_keys:
            for rel_name in artist_related_display.get(ak, []):
                rel_norm = _normalize_artist_key(rel_name)
                if rel_norm and rel_norm not in used_seed_norms and rel_norm not in penalized_artists:
                    used_seed_norms.add(rel_norm)
                    adjacent_candidates.append(rel_name)

        adj_idx = 0
        while len(mixes) < 6 and adj_idx < len(adjacent_candidates):
            seed_adj_artist = adjacent_candidates[adj_idx]
            adj_idx += 1
            try:
                adj_tracks = await self.get_track_radio("", seed_adj_artist, limit=30)
                adj_tracks = [
                    r for r in adj_tracks if _normalize_artist_key(r.get("artist", "")) not in penalized_artists
                ]
                if len(adj_tracks) >= 10:
                    mix_num = len(mixes) + 1
                    featured = [seed_adj_artist]
                    for t in adj_tracks:
                        pa = _extract_primary_artist(t.get("artist", ""))
                        if pa and all(_normalize_artist_key(pa) != _normalize_artist_key(x) for x in featured):
                            featured.append(pa)
                        if len(featured) >= 3:
                            break
                    mixes.append({
                        "id": f"daily_mix_{mix_num}",
                        "title": f"Daily Mix {mix_num}",
                        "description": f"Featuring {', '.join(featured[:3])} and more",
                        "cover_url": adj_tracks[0].get("cover_url", ""),
                        "tracks": adj_tracks[:30],
                    })
            except Exception as e:
                logger.debug(f"Adjacent discovery mix generation skipped for {seed_adj_artist}: {e}")

        # Final fallback only if still fewer than 6 mixes
        if len(mixes) < 6:
            for fallback_idx in range(len(mixes), 6):
                mix_num = fallback_idx + 1
                _, chart_key, fallback_desc = curated_defaults[fallback_idx]
                try:
                    chart_data = await metadata_service.get_playlist_details(chart_key)
                    tracks = chart_data.get("tracks", []) if chart_data else []
                    rng = random.Random(f"{user_id}_{date_str}_{mix_num}")
                    rotated_tracks = list(tracks)
                    rng.shuffle(rotated_tracks)
                    mixes.append({
                        "id": f"daily_mix_{mix_num}",
                        "title": f"Daily Mix {mix_num}",
                        "description": fallback_desc,
                        "cover_url": rotated_tracks[0]["cover_url"] if rotated_tracks else "",
                        "tracks": rotated_tracks[:30],
                    })
                except Exception as e:
                    logger.warning(f"Failed to generate fallback Daily Mix {mix_num}: {e}")

        cache_service.set(cache_key, mixes, ttl_seconds=86400, db=db)
        cache_service.set(latest_key, mixes, ttl_seconds=86400 * 7, db=db)
        return mixes


recommender_service = RecommenderService()
