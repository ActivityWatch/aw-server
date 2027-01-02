"""Lets a few queries work at a time, while the others wait without using memory.

Python runs one thread at a time, so queries that run side by side don't finish
sooner, but each holds all its events meanwhile. Clients with a time limit make
that a trap: once the queries of all of them together take longer than the
limit, nobody gets an answer, everybody asks again, and the server fills up
with queries that nobody waits for. One Mac had 316 of them, in 9.8 GB.
"""

import threading
from collections import deque
from contextlib import contextmanager, nullcontext
from datetime import timedelta
from typing import Callable, ContextManager, Deque, Iterator

# Measured with 24 clients that give up after 4 s: with 4 at once, each took so
# long that a quarter fewer were answered than with 2.
QUERIES_AT_ONCE = 2

# Only one query over a longer period works at a time, so that two of them (say
# "All time") never keep a view of a single day waiting. 25 hours: a day on which
# summer time ends.
LONG_PERIOD = timedelta(hours=25)

# How often a waiting query looks whether its client is still there.
_POLL_SECONDS = 0.25


class Line:
    """Hands out turns in the order they were asked for.

    Not a ``threading.Semaphore``: with that, a query that gives its turn back
    and wants the next one at once gets it before those that wait.
    """

    def __init__(self, at_once: int) -> None:
        self._free = at_once
        self._waiting: Deque[threading.Event] = deque()
        self._lock = threading.Lock()

    @contextmanager
    def turn(self, check_abandoned: Callable[[], None]) -> Iterator[None]:
        """Wait for a turn and hold it. ``check_abandoned`` is called while
        waiting, and raises to leave the queue."""
        self._take(check_abandoned)
        try:
            yield
        finally:
            with self._lock:
                self._pass_on()

    def _take(self, check_abandoned: Callable[[], None]) -> None:
        with self._lock:
            if self._free > 0:
                self._free -= 1
                return
            mine = threading.Event()
            self._waiting.append(mine)
        try:
            while not mine.wait(_POLL_SECONDS):
                check_abandoned()
            check_abandoned()
        except BaseException:
            with self._lock:
                if mine.is_set():
                    self._pass_on()
                else:
                    self._waiting.remove(mine)
            raise

    def _pass_on(self) -> None:
        # Straight to the next in line, so _free is only above 0 when nobody waits.
        if self._waiting:
            self._waiting.popleft().set()
        else:
            self._free += 1


class QueryTurns:
    def __init__(self) -> None:
        self._all = Line(QUERIES_AT_ONCE)
        self._long = Line(1)

    @contextmanager
    def turn(
        self, length: timedelta, check_abandoned: Callable[[], None]
    ) -> Iterator[None]:
        """Wait for a turn to query a period of this length, and hold it."""
        first: ContextManager[None] = nullcontext()
        if length > LONG_PERIOD:
            first = self._long.turn(check_abandoned)
        with first, self._all.turn(check_abandoned):
            yield
