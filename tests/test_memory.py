"""Memory goes back to the system after a slow query, and only then."""

import os
import subprocess
import sys
import threading
import time

import pytest

from aw_server import memory

QUERY = {"query": ["RETURN = 1;"], "timeperiods": ["2024-01-01/2024-01-02"]}


@pytest.fixture
def trims(monkeypatch):
    """Set when a trim ran; the wait before it is short."""
    if memory._timer:  # left by a slow query in another test
        memory._timer.cancel()
        memory._timer.join()
    done = threading.Event()
    monkeypatch.setattr(memory, "_malloc_trim", lambda pad: done.set())
    monkeypatch.setattr(memory, "DELAY", 0.01)
    return done


@pytest.mark.parametrize(
    "query, status", [("RETURN = 1;", 200), ("RETURN = nope;", 400)]
)
def test_trims_after_a_slow_query_also_if_it_failed(
    flask_client, trims, monkeypatch, query, status
):
    monkeypatch.setattr(memory, "SLOW", 0)
    response = flask_client.post("/api/0/query/", json={**QUERY, "query": [query]})
    assert response.status_code == status
    response.close()
    assert trims.wait(5)


def test_leaves_a_quick_query_alone(flask_client, trims):
    flask_client.post("/api/0/query/", json=QUERY).close()
    assert not trims.wait(0.2)


def test_a_system_without_malloc_trim_still_answers(flask_client, monkeypatch):
    monkeypatch.setattr(memory, "_malloc_trim", None)
    monkeypatch.setattr(memory, "SLOW", 0)
    assert flask_client.post("/api/0/query/", json=QUERY).status_code == 200


def test_several_slow_requests_share_one_trim(monkeypatch):
    calls = []
    done = threading.Event()
    monkeypatch.setattr(memory, "DELAY", 0.1)
    monkeypatch.setattr(
        memory, "_malloc_trim", lambda pad: (calls.append(1), done.set())
    )
    for _ in range(3):
        memory._trim_soon()
    assert done.wait(5)
    time.sleep(0.3)  # the others would have run by now
    assert calls == [1]


@pytest.mark.skipif(memory._malloc_trim is None, reason="needs glibc")
@pytest.mark.parametrize("env, arenas", [({}, 1), ({"MALLOC_ARENA_MAX": "4"}, 4)])
def test_threads_share_one_arena_unless_the_environment_says_otherwise(env, arenas):
    """In a process of its own: the limit holds for the whole process."""
    code = """
import ctypes, threading
from aw_server.memory import limit_arenas
limit_arenas()
libc, ready, stop = ctypes.CDLL(None), threading.Barrier(9), threading.Event()
def work():
    libc.malloc(1000); ready.wait(); stop.wait()
threads = [threading.Thread(target=work) for _ in range(8)]
[t.start() for t in threads]
ready.wait(); libc.malloc_stats(); stop.set()
"""
    unset = ("MALLOC_ARENA_MAX", "GLIBC_TUNABLES")
    env = {**{k: v for k, v in os.environ.items() if k not in unset}, **env}
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("Arena ") == arenas
