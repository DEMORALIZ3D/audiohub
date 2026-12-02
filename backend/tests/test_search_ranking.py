import asyncio
import pytest
from app.services.metadata import rank_artists, _artist_name_similarity
from app.services.cache_service import CacheService


def test_anastasia_ranks_anastacia_first():
    """
    Searching 'Anastasia' must rank the globally famous 'Anastacia' above obscure exact
    name collisions with negligible fan counts.
    """
    candidates = [
        {"id": "dz_artist_1", "name": "Anastasia", "fan_count": 42, "picture_url": ""},
        {"id": "dz_artist_2", "name": "Anastasia Taylor", "fan_count": 15, "picture_url": ""},
        {"id": "dz_artist_3", "name": "Anastacia", "fan_count": 1_250_000, "picture_url": "https://img/a.jpg"},
        {"id": "dz_artist_4", "name": "Anastasia Steele", "fan_count": 8, "picture_url": ""},
    ]
    ranked = rank_artists(candidates, "Anastasia")
    assert ranked[0]["name"] == "Anastacia"


def test_exact_popular_artist_beats_unrelated_huge_artist():
    """
    An irrelevant huge artist should never beat a genuinely matching popular artist.
    """
    candidates = [
        {"id": "dz_1", "name": "Taylor Swift", "fan_count": 30_000_000},
        {"id": "dz_2", "name": "The Weeknd", "fan_count": 25_000_000},
        {"id": "dz_3", "name": "Weeknd Tribute", "fan_count": 120},
    ]
    ranked = rank_artists(candidates, "The Weeknd")
    assert ranked[0]["name"] == "The Weeknd"


def test_accent_insensitive_artist_ranking():
    candidates = [
        {"id": "dz_1", "name": "Beyonce Cover Band", "fan_count": 200},
        {"id": "dz_2", "name": "Beyoncé", "fan_count": 28_000_000},
    ]
    ranked = rank_artists(candidates, "Beyonce")
    assert ranked[0]["name"] == "Beyoncé"
    assert _artist_name_similarity("beyonce", "Beyoncé") >= 0.99


def test_youtube_zero_fan_dedup_preserves_deezer_popularity():
    candidates = [
        {"id": "yt_artist_abc", "name": "Anastacia", "fan_count": 0, "picture_url": ""},
        {"id": "dz_artist_3", "name": "Anastacia", "fan_count": 1_250_000, "picture_url": "https://img/a.jpg"},
    ]
    ranked = rank_artists(candidates, "Anastacia")
    assert len(ranked) == 1
    assert ranked[0]["fan_count"] == 1_250_000


@pytest.mark.asyncio
async def test_singleflight_coalesces_concurrent_misses():
    cache = CacheService()
    calls = 0

    async def _slow_fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {"ok": True, "calls": calls}

    res1, res2, res3 = await asyncio.gather(
        cache.get_or_fetch("sf_test_key_1", ttl_seconds=60, fetcher=_slow_fetch),
        cache.get_or_fetch("sf_test_key_1", ttl_seconds=60, fetcher=_slow_fetch),
        cache.get_or_fetch("sf_test_key_1", ttl_seconds=60, fetcher=_slow_fetch),
    )
    assert calls == 1
    assert res1 == res2 == res3
