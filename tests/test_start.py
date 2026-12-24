import http.client
import json
import socket
from queue import Queue
from threading import Thread

import pytest
from aw_datastore import get_storage_methods
from werkzeug.serving import BaseWSGIServer

from aw_server.server import _start


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1"])
def test_start_asks_for_no_name(monkeypatch, host):
    """Nothing uses the name, and macOS can take 35 seconds to answer."""
    asked = []
    monkeypatch.setattr(socket, "getfqdn", lambda name="": asked.append(name) or name)

    # Hand over the server that _start creates, to learn its port and to stop it.
    servers: "Queue[BaseWSGIServer]" = Queue()
    serve_forever = BaseWSGIServer.serve_forever

    def hand_over_and_serve(server, *args, **kwargs):
        servers.put(server)
        serve_forever(server, *args, **kwargs)

    monkeypatch.setattr(BaseWSGIServer, "serve_forever", hand_over_and_serve)
    memory = get_storage_methods()["memory"]
    thread = Thread(target=_start, args=(memory, host, 0, True), daemon=True)
    thread.start()
    server = servers.get(timeout=5)
    connection = http.client.HTTPConnection(host, server.server_port, timeout=5)
    try:
        connection.request("GET", "/api/0/info")
        assert json.loads(connection.getresponse().read())["testing"] is True
    finally:
        connection.close()
        server.shutdown()  # serve_forever closes the socket when it ends
        thread.join(timeout=5)
    assert not thread.is_alive()
    assert asked == []
