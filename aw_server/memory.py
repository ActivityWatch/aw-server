"""Give memory back to the system after a slow request.

A query over a long period needs several hundred MB for a moment. Python frees
them when the request ends, but glibc keeps most of the freed memory for later,
so the server would stay that large until it is restarted.
"""

import ctypes
import os
import sys
import threading
import time
from typing import Callable, Optional

from flask import Response, after_this_request

SLOW = 1.0  # seconds; a quick request leaves little behind
MAX_ARENAS = 1  # with 2, the packaged server keeps 30 MB more after a long query
DELAY = 1.0  # seconds after the response, when the request has let go of its data


_M_ARENA_MAX = -8  # from glibc's malloc.h


def _glibc(name: str) -> Optional[Callable[..., int]]:
    """A function of glibc's malloc; other systems and C libraries lack them."""
    if sys.platform != "linux":
        return None
    return getattr(ctypes.CDLL(None), name, None)


_malloc_trim = _glibc("malloc_trim")
_lock = threading.Lock()
_timer: Optional[threading.Timer] = None


def limit_arenas() -> None:
    """Call at startup, before there are threads.

    glibc gives threads their own heaps, up to 8 per processor core, and every
    one keeps some freed memory. Python runs one thread at a time, so sharing one
    heap costs the server no measurable speed. A limit set in the environment stays.
    """
    if "MALLOC_ARENA_MAX" in os.environ or "arena_max" in os.environ.get(
        "GLIBC_TUNABLES", ""
    ):
        return
    mallopt = _glibc("mallopt")
    if mallopt and hasattr(ctypes.CDLL(None), "gnu_get_libc_version"):
        mallopt(_M_ARENA_MAX, MAX_ARENAS)


def _trim() -> None:
    if _malloc_trim:
        _malloc_trim(0)


def _trim_soon() -> None:
    """Trim once after the last of several slow requests."""
    global _timer
    with _lock:
        if _timer:
            _timer.cancel()
        _timer = threading.Timer(DELAY, _trim)
        _timer.daemon = True  # don't hold up a shutdown
        _timer.start()


def trim_after_slow_request() -> None:
    """Call at the start of a request that may need a lot of memory."""
    if _malloc_trim is None:
        return
    started = time.monotonic()

    def on_close() -> None:
        if time.monotonic() - started >= SLOW:
            _trim_soon()

    @after_this_request
    def register(response: Response) -> Response:
        # Runs when the response is sent, also if the client has gone away.
        response.call_on_close(on_close)
        return response
