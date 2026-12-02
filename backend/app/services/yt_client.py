import asyncio
import logging
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

_ytmusic_instance = None
_ytmusic_init_failed = False
_ytmusic_lock = threading.Lock()

def get_ytmusic():
    """
    Thread-safe cached singleton for YTMusic client.
    Avoids expensive repeated instantiation, header parsing, and connection recreation.
    """
    global _ytmusic_instance, _ytmusic_init_failed
    if _ytmusic_instance is not None:
        return _ytmusic_instance
    if _ytmusic_init_failed:
        return None

    with _ytmusic_lock:
        if _ytmusic_instance is not None:
            return _ytmusic_instance
        if _ytmusic_init_failed:
            return None
        try:
            from ytmusicapi import YTMusic
            _ytmusic_instance = YTMusic()
            return _ytmusic_instance
        except Exception as e:
            logger.error(f"Failed to initialize shared YTMusic singleton: {e}")
            _ytmusic_init_failed = True
            return None


async def run_ytm(method_name: str, *args, timeout: float = 8.0, **kwargs) -> Optional[Any]:
    """
    Initialize YTMusic (if needed) and run a synchronous YTMusic method off the asyncio event loop.
    """
    def _call():
        ytm = get_ytmusic()
        if not ytm:
            return None
        fn: Callable[..., Any] = getattr(ytm, method_name)
        return fn(*args, **kwargs)

    return await asyncio.wait_for(asyncio.to_thread(_call), timeout=timeout)
