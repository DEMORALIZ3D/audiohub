import asyncio
import json
import time
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple
from sqlalchemy.orm import Session
from ..models import MetadataCache, utc_now
from ..database import SessionLocal

logger = logging.getLogger(__name__)

from collections import OrderedDict

# Bounded in-memory LRU cache to prevent RAM growth on low-spec systems:
# Max 1024 lightweight JSON entries (~8-12MB RAM maximum)
MAX_MEM_ENTRIES = 1024
_mem_cache: OrderedDict[str, Tuple[Any, float, float]] = OrderedDict()  # key -> (data, fresh_exp, stale_exp)
_inflight: Dict[str, asyncio.Future] = {}
_bg_refresh_keys: set[str] = set()

class CacheService:
    def _evict_excess(self):
        now = time.time()
        # Remove entries whose stale window also expired
        expired = [k for k, (_, _, stale_exp) in _mem_cache.items() if now >= stale_exp]
        for k in expired:
            _mem_cache.pop(k, None)
        # Pop oldest if still over capacity
        while len(_mem_cache) > MAX_MEM_ENTRIES:
            _mem_cache.popitem(last=False)

    def get(self, key: str, db: Optional[Session] = None) -> Optional[Any]:
        """
        Retrieve fresh cached value from memory or SQLite database.
        """
        data, is_fresh = self.get_with_stale(key, max_stale_seconds=0, db=db)
        return data if is_fresh else None

    def get_with_stale(
        self,
        key: str,
        max_stale_seconds: int = 86400,
        db: Optional[Session] = None,
    ) -> Tuple[Optional[Any], bool]:
        """
        Retrieve cached value along with freshness flag `(data, is_fresh)`.
        Allows serving slightly expired entries within `max_stale_seconds` for stale-while-revalidate.
        """
        now = time.time()
        # 1. Check in-memory cache first (sub-millisecond)
        if key in _mem_cache:
            data, fresh_exp, stale_exp = _mem_cache[key]
            if now < fresh_exp:
                _mem_cache.move_to_end(key)
                return data, True
            if max_stale_seconds > 0 and now < stale_exp:
                _mem_cache.move_to_end(key)
                return data, False
            if now >= stale_exp:
                _mem_cache.pop(key, None)

        # 2. Check persistent database cache
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            min_allowed_dt = utc_now() - timedelta(seconds=max(0, max_stale_seconds))
            entry = db.query(MetadataCache).filter(
                MetadataCache.key == key,
                MetadataCache.expires_at > min_allowed_dt
            ).first()

            if entry:
                try:
                    data = json.loads(entry.value)
                    exp_dt = entry.expires_at
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    remaining = (exp_dt - utc_now()).total_seconds()
                    is_fresh = remaining > 0
                    fresh_exp = now + max(0.0, remaining)
                    stale_exp = max(fresh_exp, now + max(60.0, float(max_stale_seconds)))
                    self._evict_excess()
                    _mem_cache[key] = (data, fresh_exp, stale_exp)
                    _mem_cache.move_to_end(key)
                    return data, is_fresh
                except Exception as e:
                    logger.warning(f"Error deserializing cached data for {key}: {e}")
            return None, False
        finally:
            if close_db:
                db.close()

    def set(self, key: str, value: Any, ttl_seconds: int = 3600, db: Optional[Session] = None) -> None:
        """
        Store value in both in-memory cache and SQLite database.
        """
        now = time.time()
        # Update memory with bounded eviction (keep stale window up to 7d for fast SWR fallback)
        self._evict_excess()
        _mem_cache[key] = (value, now + ttl_seconds, now + ttl_seconds + 86400 * 7)
        _mem_cache.move_to_end(key)

        # Update persistent SQLite
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True

        try:
            expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)
            json_str = json.dumps(value)

            entry = db.query(MetadataCache).filter(MetadataCache.key == key).first()
            if entry:
                entry.value = json_str
                entry.expires_at = expires_at
            else:
                entry = MetadataCache(
                    key=key,
                    value=json_str,
                    expires_at=expires_at
                )
                db.add(entry)
            db.commit()
        except Exception as e:
            logger.warning(f"Failed to persist cache key {key}: {e}")
            if db:
                db.rollback()
        finally:
            if close_db:
                db.close()

    async def get_or_fetch(
        self,
        key: str,
        ttl_seconds: int,
        fetcher: Callable[[], Awaitable[Any]],
        stale_ok: bool = False,
        max_stale_seconds: int = 86400 * 7,
        validator: Optional[Callable[[Any], bool]] = None,
    ) -> Any:
        """
        Async singleflight + optional stale-while-revalidate cache lookup.
        Deduplicates concurrent cache misses for the same key so upstream APIs are hit once.
        """
        cached, is_fresh = self.get_with_stale(
            key, max_stale_seconds=max_stale_seconds if stale_ok else 0
        )
        if cached is not None and (validator is None or validator(cached)):
            if is_fresh:
                return cached
            if stale_ok:
                if key not in _bg_refresh_keys and key not in _inflight:
                    _bg_refresh_keys.add(key)

                    async def _bg_refresh():
                        try:
                            val = await fetcher()
                            if val is not None and (validator is None or validator(val)):
                                self.set(key, val, ttl_seconds=ttl_seconds)
                        except Exception as e:
                            logger.debug(f"Background SWR refresh failed for {key}: {e}")
                        finally:
                            _bg_refresh_keys.discard(key)

                    asyncio.create_task(_bg_refresh())
                return cached

        # Singleflight deduplication for concurrent cold misses
        if key in _inflight:
            return await _inflight[key]

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        _inflight[key] = fut
        try:
            val = await fetcher()
            if val is not None and (validator is None or validator(val)):
                self.set(key, val, ttl_seconds=ttl_seconds)
            if not fut.done():
                fut.set_result(val)
            return val
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise
        finally:
            if _inflight.get(key) is fut:
                _inflight.pop(key, None)

    def delete(self, key: str, db: Optional[Session] = None) -> None:
        _mem_cache.pop(key, None)
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            db.query(MetadataCache).filter(MetadataCache.key == key).delete()
            db.commit()
        finally:
            if close_db:
                db.close()

    def clear_expired(self, db: Optional[Session] = None) -> int:
        close_db = False
        if db is None:
            db = SessionLocal()
            close_db = True
        try:
            count = db.query(MetadataCache).filter(MetadataCache.expires_at <= utc_now()).delete()
            db.commit()
            return count
        finally:
            if close_db:
                db.close()

cache_service = CacheService()
