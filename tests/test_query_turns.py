"""Only a few queries work at a time, and the others wait in line."""

import threading
import time
from datetime import datetime, timedelta, timezone

import aw_datastore
import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.datastore import Bucket

from aw_server.api import ServerAPI
from aw_server.exceptions import QueryAbandoned
from aw_server.query_turns import QUERIES_AT_ONCE, Line

START = datetime(2024, 1, 1, tzinfo=timezone.utc)


def nobody_leaves() -> None:
    pass


def wait_until(condition) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_turns_go_in_order_of_arrival():
    turns = Line(at_once=1)
    order = []

    def work(n):
        with turns.turn(nobody_leaves):
            order.append(n)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(5)]
    with turns.turn(nobody_leaves):
        for n, thread in enumerate(threads):
            thread.start()
            wait_until(lambda: len(turns._waiting) == n + 1)
        assert order == []
    # Asking again right after giving a turn back doesn't jump the line.
    with turns.turn(nobody_leaves):
        assert order == [0, 1, 2, 3, 4]
    for thread in threads:
        thread.join()
    assert turns._free == 1


def test_leaving_the_line_passes_the_turn_on():
    turns = Line(at_once=1)
    gone = threading.Event()
    done = []

    def leave():
        if gone.is_set():
            raise QueryAbandoned("left")

    def leaver():
        with pytest.raises(QueryAbandoned):
            with turns.turn(leave):
                done.append("leaver")

    def stayer():
        with turns.turn(nobody_leaves):
            done.append("stayer")

    threads = [threading.Thread(target=f) for f in (leaver, stayer)]
    with turns.turn(nobody_leaves):
        for n, thread in enumerate(threads):
            thread.start()
            wait_until(lambda: len(turns._waiting) == n + 1)
        gone.set()
        threads[0].join(timeout=30)
        assert len(turns._waiting) == 1
    threads[1].join(timeout=30)
    assert done == ["stayer"]
    assert turns._free == 1


def test_a_failing_query_gives_its_turn_back():
    turns = Line(at_once=1)

    def fail():
        with turns.turn(nobody_leaves):
            raise ValueError

    with pytest.raises(ValueError):
        fail()
    with turns.turn(nobody_leaves):
        pass


@pytest.mark.parametrize("cache", [True, False])
def test_queries_beyond_the_limit_load_no_events(monkeypatch, cache):
    db = Datastore(aw_datastore.get_storage_methods()["memory"], testing=True)
    api = ServerAPI(db=db, testing=True, query_cache=cache)
    api.create_bucket("a", "test", "test", "testhost")
    api.create_events("a", [Event(timestamp=START, duration=60, data={})])
    resume = threading.Event()
    loading = []
    get = Bucket.get

    def blocking_get(self, *args, **kwargs):
        loading.append(1)
        assert resume.wait(timeout=30)
        return get(self, *args, **kwargs)

    monkeypatch.setattr(Bucket, "get", blocking_get)
    period = f"{START.isoformat()}/{(START + timedelta(days=1)).isoformat()}"
    results = []

    def ask(n):
        q = f'n = {n}; RETURN = query_bucket("a");'
        results.append(api.query2("t", q, [period]))

    count = QUERIES_AT_ONCE + 5
    threads = [threading.Thread(target=ask, args=(n,)) for n in range(count)]
    for thread in threads:
        thread.start()
    try:
        wait_until(lambda: len(api._query_turns._all._waiting) == 5)
        wait_until(lambda: len(loading) == QUERIES_AT_ONCE)
    finally:
        resume.set()
        for thread in threads:
            thread.join(timeout=30)
    assert [len(r[0]) for r in results] == [1] * count


def test_the_same_query_waiting_twice_is_answered_from_the_cache(monkeypatch):
    db = Datastore(aw_datastore.get_storage_methods()["memory"], testing=True)
    api = ServerAPI(db=db, testing=True)
    api.create_bucket("a", "test", "test", "testhost")
    api._query_turns._all = line = Line(at_once=1)
    loads = []
    get = Bucket.get
    monkeypatch.setattr(
        Bucket, "get", lambda self, *a, **k: loads.append(1) or get(self, *a, **k)
    )
    period = f"{START.isoformat()}/{(START + timedelta(days=1)).isoformat()}"
    threads = [
        threading.Thread(
            target=api.query2, args=("t", 'RETURN = query_bucket("a");', [period])
        )
        for _ in range(4)
    ]
    with line.turn(nobody_leaves):
        for thread in threads:
            thread.start()
        wait_until(lambda: len(line._waiting) == 4)
    for thread in threads:
        thread.join(timeout=30)
    assert len(loads) == 1


def test_long_periods_leave_room_for_a_single_day(monkeypatch):
    db = Datastore(aw_datastore.get_storage_methods()["memory"], testing=True)
    api = ServerAPI(db=db, testing=True)
    api.create_bucket("a", "test", "test", "testhost")
    resume = threading.Event()
    loading = []
    get = Bucket.get

    def blocking_get(self, limit=-1, starttime=None, endtime=None):
        if endtime - starttime > timedelta(days=1):
            loading.append(1)
            assert resume.wait(timeout=30)
        return get(self, limit, starttime, endtime)

    monkeypatch.setattr(Bucket, "get", blocking_get)

    def ask(days, n=0):
        period = f"{START.isoformat()}/{(START + timedelta(days=days)).isoformat()}"
        q = f'n = {n}; RETURN = query_bucket("a");'
        return api.query2("t", q, [period])

    threads = [threading.Thread(target=ask, args=(365, n)) for n in range(3)]
    for thread in threads:
        thread.start()
    try:
        wait_until(lambda: len(api._query_turns._long._waiting) == 2)
        wait_until(lambda: loading == [1])
        assert ask(1) == [[]]
        assert loading == [1]
    finally:
        resume.set()
        for thread in threads:
            thread.join(timeout=30)
    assert len(loading) == 3
