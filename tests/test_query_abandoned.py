"""A query stops once the client that asked for it has disconnected (#187)."""

import json
import socket
import threading
from datetime import datetime, timedelta, timezone

import aw_datastore
import pytest
from aw_core.models import Event
from aw_datastore import Datastore
from aw_datastore.datastore import Bucket
from werkzeug.serving import make_server

from aw_server.api import ServerAPI
from aw_server.exceptions import QueryAbandoned
from aw_server.rest import _client_disconnected

START = datetime(2024, 1, 1, tzinfo=timezone.utc)
DAYS = [
    f"{(START + timedelta(days=d)).isoformat()}/{(START + timedelta(days=d + 1)).isoformat()}"
    for d in range(3)
]


@pytest.fixture
def fetched(monkeypatch):
    """Start of every period that was fetched from the datastore, in order."""
    starts = []
    get = Bucket.get

    def recording_get(self, limit=-1, starttime=None, endtime=None):
        starts.append(starttime)
        return get(self, limit, starttime, endtime)

    monkeypatch.setattr(Bucket, "get", recording_get)
    return starts


@pytest.fixture
def api():
    db = Datastore(aw_datastore.get_storage_methods()["memory"], testing=True)
    api = ServerAPI(db=db, testing=True, query_cache=False)
    for bucket in ("a", "b"):
        api.create_bucket(bucket, "test", "test", "testhost")
        api.create_events(bucket, [Event(timestamp=START, duration=60, data={})])
    return api


def test_stops_between_timeperiods(api, fetched):
    with pytest.raises(QueryAbandoned, match="1 of 3 timeperiods done"):
        api.query2(
            "t",
            'RETURN = query_bucket("a");',
            DAYS,
            is_abandoned=lambda: len(fetched) >= 1,
        )
    assert len(fetched) == 1


@pytest.mark.parametrize("max_events", [0, 1000])
def test_stops_between_bucket_fetches_of_one_timeperiod(api, fetched, max_events):
    api.query_max_events = max_events
    q = 'a = query_bucket("a"); b = query_bucket("b"); RETURN = [a, b];'
    with pytest.raises(QueryAbandoned, match="0 of 1 timeperiods done"):
        api.query2("t", q, DAYS[:1], is_abandoned=lambda: len(fetched) >= 1)
    assert len(fetched) == 1


def test_retry_reuses_periods_finished_before_the_disconnect(api, fetched):
    cached_api = ServerAPI(db=api.db, testing=True, query_cache=True)
    q = 'a = query_bucket("a"); b = query_bucket("b"); RETURN = [a, b];'
    # The client leaves during the second day, which is finished for the retry.
    with pytest.raises(QueryAbandoned, match="2 of 3 timeperiods done"):
        cached_api.query2("t", q, DAYS, is_abandoned=lambda: len(fetched) >= 3)
    assert fetched == [START + timedelta(days=d) for d in (0, 0, 1, 1)]

    fetched.clear()
    result = cached_api.query2("t", q, DAYS)
    assert [len(events) for events in result[0]] == [1, 1]
    assert fetched == [START + timedelta(days=2)] * 2


def test_a_long_period_is_not_finished_for_the_cache(api, fetched):
    cached_api = ServerAPI(db=api.db, testing=True, query_cache=True)
    q = 'a = query_bucket("a"); b = query_bucket("b"); RETURN = [a, b];'
    period = f"{START.isoformat()}/{(START + timedelta(days=30)).isoformat()}"
    with pytest.raises(QueryAbandoned, match="0 of 1 timeperiods done"):
        cached_api.query2("t", q, [period], is_abandoned=lambda: len(fetched) >= 1)
    assert len(fetched) == 1


def test_client_disconnected():
    server, client = socket.socketpair()
    with server, client:
        environ = {"werkzeug.socket": server}
        assert not _client_disconnected(environ)
        client.sendall(b"x")  # e.g. a pipelined request: still there
        assert not _client_disconnected(environ)
        assert server.recv(1) == b"x"  # peeking did not consume it
        client.close()
        assert _client_disconnected(environ)
    assert not _client_disconnected(environ)  # closed on our side: unknown
    assert not _client_disconnected({})  # another WSGI server


@pytest.mark.parametrize("disconnect", [True, False])
def test_server_stops_querying_after_disconnect(
    app, flask_client, monkeypatch, disconnect
):
    bucket = "test-query-abandoned"
    flask_client.post(
        f"/api/0/buckets/{bucket}",
        json={"client": "test", "type": "test", "hostname": "test"},
    )
    fetching, resume, fetches = threading.Event(), threading.Event(), []
    get = Bucket.get

    def blocking_get(self, *args, **kwargs):
        fetches.append(self.bucket_id)
        fetching.set()
        assert resume.wait(timeout=30)
        return get(self, *args, **kwargs)

    monkeypatch.setattr(Bucket, "get", blocking_get)
    # Not daemonic, so server_close() below waits for the request to finish.
    server = make_server("127.0.0.1", 0, app, threaded=True)
    server.daemon_threads = False
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        body = json.dumps(
            {"query": [f'RETURN = query_bucket("{bucket}");'], "timeperiods": DAYS}
        ).encode()
        client = socket.create_connection(("127.0.0.1", server.server_port), 30)
        with client:
            client.sendall(
                b"POST /api/0/query/?cache=false HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\nConnection: close\r\n"
                b"Content-Length: %d\r\n\r\n%s" % (len(body), body)
            )
            assert fetching.wait(timeout=30)
            if disconnect:
                client.close()
            resume.set()
            if not disconnect:
                assert client.makefile("rb").readline().split()[1] == b"200"
    finally:
        resume.set()
        server.shutdown()
        thread.join()
        server.server_close()
        flask_client.delete(f"/api/0/buckets/{bucket}?force=1")

    assert len(fetches) == (1 if disconnect else len(DAYS))
