"""The server must listen at once, also where looking up a host name takes long."""

import http.client
import json
import socket
import time
from threading import Thread

import pytest
from aw_datastore import get_storage_methods

from aw_server import server


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_start_does_not_wait_for_a_name_lookup(monkeypatch, host):
    asked = []

    def slow_lookup(name=""):
        # On a Mac whose DNS doesn't answer, this takes 35 seconds.
        asked.append(name)
        time.sleep(10)
        return name

    monkeypatch.setattr(socket, "getfqdn", slow_lookup)
    port = free_port()
    Thread(
        target=server._start,
        args=(get_storage_methods()["memory"], host, port, True),
        daemon=True,
    ).start()

    deadline = time.monotonic() + 5
    while True:
        try:
            connection = http.client.HTTPConnection(host, port, timeout=5)
            connection.request("GET", "/api/0/info")
            info = json.loads(connection.getresponse().read())
            break
        except ConnectionRefusedError:
            assert time.monotonic() < deadline, "the server doesn't listen yet"
            time.sleep(0.05)
    assert info["testing"] is True
    assert asked == []
