import csv
import io
import json
import logging
import math
import random
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from urllib.parse import quote

import pytest
from aw_core.models import Event
from werkzeug.http import parse_options_header

from aw_server.exceptions import NotFound
from aw_server.server import _start
from aw_server.surrogates import SurrogateSafeJSONEncoder


@pytest.fixture()
def bucket(flask_client):
    "Context manager for creating and deleting a testing bucket"
    try:
        bucket_id = "test"
        r = flask_client.post(
            f"/api/0/buckets/{bucket_id}",
            json={"client": "test", "type": "test", "hostname": "test"},
        )
        assert r.status_code == 200
        yield bucket_id
    finally:
        r = flask_client.delete(f"/api/0/buckets/{bucket_id}")
        assert r.status_code == 200


def test_info(flask_client):
    r = flask_client.get("/api/0/info")
    assert r.status_code == 200
    assert r.json["testing"]
    assert r.json["profile"] == "testing"


def test_buckets(flask_client, bucket, benchmark):
    @benchmark
    def list_buckets():
        r = flask_client.get("/api/0/buckets/")
        print(r.json)
        assert r.status_code == 200
        assert len(r.json) == 1


def test_heartbeats(flask_client, bucket, benchmark):
    # FIXME: Currently tests using the memory storage method
    # TODO: Test with a longer data section and see if there's a significant difference
    # TODO: Test with a larger bucket and see if there's a significant difference
    @benchmark
    def heartbeat():
        now = datetime.now()
        r = flask_client.post(
            f"/api/0/buckets/{bucket}/heartbeat?pulsetime=1",
            json={"timestamp": now, "duration": 0, "data": {"random": random.random()}},
        )
        assert r.status_code == 200


def test_get_events(flask_client, bucket, benchmark):
    n_events = 100
    start_time = datetime.now() - timedelta(days=100)
    for i in range(n_events):
        now = start_time + timedelta(hours=i)
        r = flask_client.post(
            f"/api/0/buckets/{bucket}/heartbeat?pulsetime=0",
            json={"timestamp": now, "duration": 0, "data": {"random": random.random()}},
        )
        assert r.status_code == 200

    @benchmark
    def get_events():
        r = flask_client.get(f"/api/0/buckets/{bucket}/events")
        assert r.status_code == 200
        assert r.json
        assert len(r.json) == n_events

        r = flask_client.get(f"/api/0/buckets/{bucket}/events?limit=-1")
        assert r.status_code == 200
        assert r.json
        assert len(r.json) == n_events

        r = flask_client.get(f"/api/0/buckets/{bucket}/events?limit=10")
        assert r.status_code == 200
        assert r.json
        assert len(r.json) == 10

        r = flask_client.get(f"/api/0/buckets/{bucket}/events?limit=100")
        assert r.status_code == 200
        assert r.json
        assert len(r.json) == n_events

        r = flask_client.get(f"/api/0/buckets/{bucket}/events?limit=1000")
        assert r.status_code == 200
        assert r.json
        assert len(r.json) == n_events


def test_insert_event_returns_list(flask_client, bucket):
    """Test that POST /events returns a list of events with IDs (matching aw-server-rust)."""
    now = datetime.now()
    event_data = {
        "timestamp": now.isoformat(),
        "duration": 0,
        "data": {"label": "test"},
    }

    # Single event as list
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/events",
        json=[event_data],
    )
    assert r.status_code == 200
    assert isinstance(r.json, list), f"Expected list, got {type(r.json)}"
    assert len(r.json) == 1
    assert r.json[0]["id"] is not None
    assert r.json[0]["data"] == {"label": "test"}

    # Single event as dict (legacy format)
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/events",
        json=event_data,
    )
    assert r.status_code == 200
    assert isinstance(r.json, list), f"Expected list, got {type(r.json)}"
    assert len(r.json) == 1
    assert r.json[0]["id"] is not None


def test_insert_events_returns_list(flask_client, bucket):
    """Test that POST /events with multiple events returns a list."""
    now = datetime.now()
    events_data = [
        {
            "timestamp": (now - timedelta(hours=i)).isoformat(),
            "duration": 0,
            "data": {"label": f"test-{i}"},
        }
        for i in range(3)
    ]

    r = flask_client.post(
        f"/api/0/buckets/{bucket}/events",
        json=events_data,
    )
    assert r.status_code == 200
    assert isinstance(r.json, list), f"Expected list, got {type(r.json)}"
    assert len(r.json) == 0


# TODO: Add benchmark for basic AFK-filtering query


def test_query_invalid_timeperiod(flask_client):
    """Malformed timeperiods must yield 400 (client error), not 500.

    Regression test: a non-ISO8601 timeperiod previously raised an uncaught
    iso8601.ParseError, surfacing as an Internal Server Error.
    """
    r = flask_client.post(
        "/api/0/query/",
        json={"query": ["RETURN = 1;"], "timeperiods": ["not-a-valid-period"]},
    )
    assert r.status_code == 400
    assert "not-a-valid-period" in r.json["message"]


def test_query_timeperiod_missing_slash(flask_client):
    """A timeperiod without a start/end slash separator must yield 400, not 500.

    Regression test: a single ISO8601 datetime (no slash) previously raised an
    uncaught IndexError when indexing the split result.
    """
    r = flask_client.post(
        "/api/0/query/",
        json={"query": ["RETURN = 1;"], "timeperiods": ["2024-01-01T00:00:00+00:00"]},
    )
    assert r.status_code == 400


def test_query_valid_timeperiod(flask_client):
    """A well-formed query with a valid timeperiod still succeeds."""
    r = flask_client.post(
        "/api/0/query/",
        json={
            "query": ["RETURN = 1;"],
            "timeperiods": ["2024-01-01T00:00:00+00:00/2024-01-02T00:00:00+00:00"],
        },
    )
    assert r.status_code == 200
    assert r.json == [1]


@pytest.mark.parametrize(
    "statement, expected",
    [
        # aw-core#198: negative integer literals
        ("RETURN = -1;", -1),
        # aw-core#187: whitespace-only empty collections
        ("RETURN = [ ];", []),
    ],
)
def test_query_uses_current_aw_core_parser(flask_client, statement, expected):
    """Guards the aw-core pin: a stale or forked aw-core rejects these as parse errors."""
    r = flask_client.post(
        "/api/0/query/",
        json={
            "query": [statement],
            "timeperiods": ["2024-01-01T00:00:00+00:00/2024-01-02T00:00:00+00:00"],
        },
    )
    assert r.status_code == 200, r.json
    assert r.json == [expected]


def test_export_bucket_csv(flask_client, bucket):
    now = datetime(2026, 10, 6, 12, 0, 0, 123456)
    events = [
        {
            "timestamp": now.isoformat() + "+00:00",
            "duration": 1.5,
            "data": {"app": "Firefox", "title": 'a, "quoted" title'},
        },
        {
            "timestamp": (now + timedelta(seconds=2)).isoformat() + "+00:00",
            "duration": 0,
            "data": {"app": "=cmd", "count": 3, "flag": None},
        },
    ]
    r = flask_client.post(f"/api/0/buckets/{bucket}/events", json=events)
    assert r.status_code == 200

    r = flask_client.get(f"/api/0/buckets/{bucket}/export/csv")
    assert r.status_code == 200
    assert r.mimetype == "text/csv"
    assert parse_options_header(r.headers["Content-Disposition"]) == (
        "attachment",
        {"filename": f"aw-events-export-{bucket}.csv"},
    )
    lines = r.get_data(as_text=True).split("\r\n")
    # Newest first, union of data keys, formula-looking values neutralized
    assert lines[0] == "id,timestamp,duration,app,count,flag,title"
    assert lines[1].endswith(
        ",2026-10-06T12:00:02.123000+00:00,0.000000000,'=cmd,3,null,"
    )
    assert lines[2].endswith(
        ',2026-10-06T12:00:00.123000+00:00,1.500000000,Firefox,,,"a, ""quoted"" title"'
    )
    assert lines[3] == ""

    r = flask_client.get(f"/api/0/buckets/{bucket}/export/csv?limit=1")
    assert len(r.get_data(as_text=True).split("\r\n")) == 3

    r = flask_client.get(f"/api/0/buckets/{bucket}/export/csv?start=notadate")
    assert r.status_code == 400

    r = flask_client.get("/api/0/buckets/does-not-exist/export/csv")
    assert r.status_code == 404


@pytest.mark.parametrize("n_keys", [32, 33])
def test_export_bucket_csv_wide(flask_client, bucket, n_keys):
    # Keys spread across events: the column decision uses their union
    keys = [f"k{i:02d}" for i in range(n_keys)]
    now = datetime(2026, 10, 6, 12, 0, 0)
    events = [
        {
            "timestamp": (now + timedelta(seconds=i)).isoformat() + "+00:00",
            "duration": 1,
            "data": {k: j for j, k in enumerate(chunk)},
        }
        for i, chunk in enumerate([keys[:16], keys[16:]])
    ]
    r = flask_client.post(f"/api/0/buckets/{bucket}/events", json=events)
    assert r.status_code == 200

    r = flask_client.get(f"/api/0/buckets/{bucket}/export/csv")
    assert r.status_code == 200
    header, *rows = csv.reader(io.StringIO(r.get_data(as_text=True)))
    assert len(rows) == 2
    if n_keys <= 32:
        assert header == ["id", "timestamp", "duration"] + keys[16:] + keys[:16]
        assert all(len(row) == len(header) for row in rows)
    else:
        assert header == ["id", "timestamp", "duration", "data"]
        newest = rows[0][3]
        assert newest == json.dumps(
            events[1]["data"], separators=(",", ":")
        )  # compact JSON
        assert json.loads(rows[1][3]) == events[0]["data"]


def test_create_bucket_keeps_created_and_data(flask_client):
    # aw-sync creates pulled buckets with created + data ($aw.sync.origin)
    bucket_id = "test-synced-from-otherhost"
    try:
        r = flask_client.post(
            f"/api/0/buckets/{bucket_id}",
            json={
                "client": "aw-watcher-afk",
                "type": "afkstatus",
                "hostname": "otherhost",
                "created": "2026-09-26T22:39:59.959388+00:00",
                "data": {"$aw.sync.origin": "otherhost"},
            },
        )
        assert r.status_code == 200
        r = flask_client.get(f"/api/0/buckets/{bucket_id}")
        assert r.json["data"] == {"$aw.sync.origin": "otherhost"}
        assert r.json["created"].startswith("2026-09-26T22:39:59")

        r = flask_client.post(
            "/api/0/buckets/test-bad-data",
            json={"client": "c", "type": "t", "hostname": "h", "data": "nope"},
        )
        assert r.status_code == 400

        r = flask_client.post(
            "/api/0/buckets/test-empty-created",
            json={"client": "c", "type": "t", "hostname": "h", "created": ""},
        )
        assert r.status_code == 400
    finally:
        flask_client.delete(f"/api/0/buckets/{bucket_id}")


def test_create_bucket_uses_utc_for_created_timestamp(isolated_api, monkeypatch):
    api = isolated_api
    create_bucket = Mock(wraps=api.db.create_bucket)
    monkeypatch.setattr(api.db, "create_bucket", create_bucket)

    assert api.create_bucket("test-utc", "test", "test", "test")

    created = create_bucket.call_args.kwargs["created"]
    assert created.tzinfo is not None
    assert created.utcoffset() == timedelta(0)


@pytest.mark.parametrize("n_inserted", [1, 2])
def test_heartbeat_after_insert_does_not_merge_into_stale_event(
    flask_client, bucket, n_inserted
):
    """Inserting events must invalidate the heartbeat cache.

    Otherwise a later heartbeat merges into the cached pre-insert event and
    replaces the newest stored event, losing an inserted one.
    """
    t = datetime(2026, 1, 1)

    def event(offset, label):
        return {
            "timestamp": (t + timedelta(seconds=offset)).isoformat(),
            "duration": 0.5,
            "data": {"label": label},
        }

    r = flask_client.post(
        f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", json=event(0, "a")
    )
    assert r.status_code == 200
    inserted = [event(1 + i, f"inserted-{i}") for i in range(n_inserted)]
    r = flask_client.post(f"/api/0/buckets/{bucket}/events", json=inserted)
    assert r.status_code == 200
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10",
        json=event(1 + n_inserted, "a"),
    )
    assert r.status_code == 200

    r = flask_client.get(f"/api/0/buckets/{bucket}/events")
    events = sorted(r.json, key=lambda e: e["timestamp"])
    assert [e["data"]["label"] for e in events] == [
        "a",
        *(f"inserted-{i}" for i in range(n_inserted)),
        "a",
    ]
    assert [e["duration"] for e in events] == [0.5] * (n_inserted + 2)


def test_heartbeat_after_delete_does_not_merge_into_deleted_event(flask_client, bucket):
    """Deleting events must invalidate the heartbeat cache.

    Otherwise a later heartbeat merges into the cached (deleted) event and
    replace_last() targets an event that no longer exists.
    """
    t = datetime(2026, 1, 1)

    def event(offset, label):
        return {
            "timestamp": (t + timedelta(seconds=offset)).isoformat(),
            "duration": 0.5,
            "data": {"label": label},
        }

    r = flask_client.post(
        f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", json=event(0, "a")
    )
    assert r.status_code == 200

    r = flask_client.get(f"/api/0/buckets/{bucket}/events")
    stored = r.json[0]
    r = flask_client.delete(f"/api/0/buckets/{bucket}/events/{stored['id']}")
    assert r.status_code == 200

    # The heartbeat data matches the deleted cached event, so without the
    # cache invalidation it would merge into the deleted event and
    # replace_last() would operate on a nonexistent event.
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", json=event(1, "a")
    )
    assert r.status_code == 200

    r = flask_client.get(f"/api/0/buckets/{bucket}/events")
    events = r.json
    assert len(events) == 1
    assert events[0]["data"]["label"] == "a"
    assert events[0]["duration"] == 0.5
    ts = datetime.fromisoformat(events[0]["timestamp"]).replace(tzinfo=None)
    assert ts == t + timedelta(seconds=1)


def test_bulk_delete_events(flask_client, bucket, monkeypatch):
    t = datetime(2026, 1, 1)
    events = [
        {
            "timestamp": (t + timedelta(seconds=i)).isoformat(),
            "duration": 0.5,
            "data": {"n": i},
        }
        for i in range(5)
    ]
    r = flask_client.post(f"/api/0/buckets/{bucket}/events", json=events)
    assert r.status_code == 200
    ids = sorted(
        e["id"] for e in flask_client.get(f"/api/0/buckets/{bucket}/events").json
    )
    assert len(ids) == 5

    url = f"/api/0/buckets/{bucket}/events/delete"
    # Mixed known, unknown and duplicate ids: only distinct existing ones count
    r = flask_client.post(url, json={"ids": [ids[0], ids[2], ids[2], ids[4], 999999]})
    assert r.status_code == 200
    assert r.json == 3
    remaining = sorted(
        e["id"] for e in flask_client.get(f"/api/0/buckets/{bucket}/events").json
    )
    assert remaining == [ids[1], ids[3]]

    # Empty list is a no-op
    r = flask_client.post(url, json={"ids": []})
    assert r.status_code == 200
    assert r.json == 0

    # Malformed bodies are rejected
    for body in (
        {},
        {"ids": "1"},
        {"ids": [1, "2"]},
        {"ids": [True]},
        [1, 2],
        {"ids": [-1]},  # negative ids rejected
        {"ids": [-1]},  # negative ids rejected (listed twice for clarity, same check)
        {"ids": [9223372036854775808]},  # overflows SQLite int64
    ):
        assert flask_client.post(url, json=body).status_code == 400

    # Oversized requests are rejected before touching storage
    def unexpected_delete(*args, **kwargs):
        pytest.fail("Oversized request reached ServerAPI.delete_events")

    with monkeypatch.context() as patch:
        patch.setattr(flask_client.application.api, "delete_events", unexpected_delete)
        r = flask_client.post(url, json={"ids": list(range(1, 10_002))})
    assert r.status_code == 413
    assert flask_client.get(f"/api/0/buckets/{bucket}/events/count").json == 2

    # Unknown bucket
    r = flask_client.post(
        "/api/0/buckets/no-such-bucket/events/delete", json={"ids": [1]}
    )
    assert r.status_code == 404


def test_heartbeat_after_bulk_delete_does_not_merge_into_deleted_event(
    flask_client, bucket
):
    t = datetime(2026, 1, 1)

    def event(offset, label):
        return {
            "timestamp": (t + timedelta(seconds=offset)).isoformat(),
            "duration": 0.5,
            "data": {"label": label},
        }

    r = flask_client.post(
        f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", json=event(0, "a")
    )
    assert r.status_code == 200
    stored = flask_client.get(f"/api/0/buckets/{bucket}/events").json[0]
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/events/delete", json={"ids": [stored["id"]]}
    )
    assert r.json == 1

    r = flask_client.post(
        f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", json=event(1, "a")
    )
    assert r.status_code == 200
    events = flask_client.get(f"/api/0/buckets/{bucket}/events").json
    assert len(events) == 1
    assert events[0]["duration"] == 0.5


def test_export_bucket_csv_prefixes_colliding_data_keys(flask_client, bucket):
    data = {"app": "x", "duration": 7, "id": "a", "timestamp": "t"}
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/events",
        json=[{"timestamp": "2026-10-06T12:00:00+00:00", "duration": 1, "data": data}],
    )
    assert r.status_code == 200

    r = flask_client.get(f"/api/0/buckets/{bucket}/export/csv")
    assert r.status_code == 200
    header, row = csv.reader(io.StringIO(r.get_data(as_text=True)))
    assert header[:3] == ["id", "timestamp", "duration"]
    columns = dict(zip(header[3:], row[3:]))
    assert columns == {
        "app": "x",
        "data.duration": "7",
        "data.id": "a",
        "data.timestamp": "t",
    }


@pytest.mark.parametrize("format", ["json", "csv"])
@pytest.mark.parametrize(
    "bucket_id,safe_id",
    [
        ("plain", "plain"),
        ("work;secondary", "work_secondary"),
        ('quoted"name', "quoted_name"),
        ("back\\slash", "back_slash"),
        ("line\nbreak", "line_break"),
        ("carriage\rreturn", "carriage_return"),
        ("tab\tname", "tab_name"),
        ("control\x01\x7f\x85", "control___"),
        ("with spaces", "with spaces"),
        ("café", "café"),
        ("工作", "工作"),
        ("percent%name", "percent%name"),
    ],
)
def test_export_attachment_filename(flask_client, bucket_id, safe_id, format):
    route = "/api/0/buckets/" + quote(bucket_id, safe="")
    created = flask_client.post(
        route, json={"client": "test", "type": "test", "hostname": "test"}
    )
    assert created.status_code == 200
    try:
        event = {
            "timestamp": "2026-10-01T00:00:00Z",
            "duration": 5,
            "data": {"label": "unchanged café 工作"},
        }
        inserted = flask_client.post(route + "/events", json=event)
        assert inserted.status_code == 200
        suffix = "/export" if format == "json" else "/export/csv"
        response = flask_client.get(route + suffix, buffered=True)
        assert response.status_code == 200
        header = response.headers["Content-Disposition"]
        # WSGI servers encode response header values as Latin-1, unlike the
        # Flask test client. Require ASCII, including the Unicode fallback.
        for key, value in response.headers.to_wsgi_list():
            key.encode("latin-1")
            value.encode("latin-1")
        header.encode("ascii")
        assert all(32 <= ord(c) < 127 for c in header)
        prefix = "aw-bucket-export_" if format == "json" else "aw-events-export-"
        expected = f"{prefix}{safe_id}.{format}"
        disposition, options = parse_options_header(header)
        assert disposition == "attachment"
        assert options == {"filename": expected}
        fallback = parse_options_header(header.split("; filename*=", 1)[0])[1]
        assert fallback["filename"] == "".join(
            c if c.isascii() else "_" for c in expected
        )
        if not expected.isascii():
            assert "filename*=UTF-8''" in header
        if format == "json":
            payload = json.loads(response.get_data())
            exported = payload["buckets"][bucket_id]
            assert exported["id"] == bucket_id
            assert exported["events"][0]["data"] == event["data"]
        else:
            header_row, row = csv.reader(io.StringIO(response.get_data(as_text=True)))
            assert header_row == ["id", "timestamp", "duration", "label"]
            assert row[-1] == event["data"]["label"]
    finally:
        deleted = flask_client.delete(route)
        assert deleted.status_code == 200


def test_json_export_of_a_range(flask_client, bucket):
    events = [
        {"timestamp": timestamp, "duration": duration, "data": {"app": app}}
        for timestamp, duration, app in [
            ("2026-10-05T23:00:00+00:00", 7200, "over midnight"),
            ("2026-10-06T12:00:00+00:00", 60, "noon"),
            ("2026-10-07T01:00:00+00:00", 60, "next day"),
        ]
    ]
    r = flask_client.post(f"/api/0/buckets/{bucket}/events", json=events)
    assert r.status_code == 200

    start, end = "2026-10-06T00:00:00Z", "2026-10-07T00:00:00Z"
    for args, apps in [
        ({}, ["next day", "noon", "over midnight"]),
        ({"start": start}, ["next day", "noon", "over midnight"]),
        ({"end": end}, ["noon", "over midnight"]),
        ({"start": start, "end": end}, ["noon", "over midnight"]),
        ({"start": end}, ["next day"]),
    ]:
        same = flask_client.get(f"/api/0/buckets/{bucket}/events", query_string=args)
        expected = [{**event, "id": None} for event in same.json]
        assert [event["data"]["app"] for event in expected] == apps
        for route in (f"/api/0/buckets/{bucket}/export", "/api/0/export"):
            r = flask_client.get(route, query_string=args)
            assert r.status_code == 200
            exported = r.json["buckets"][bucket]["events"]
            assert [{**event, "id": None} for event in exported] == expected

    for route in (f"/api/0/buckets/{bucket}/export", "/api/0/export"):
        assert flask_client.get(f"{route}?start=notadate").status_code == 400
        assert flask_client.get(f"{route}?end=notadate").status_code == 400
    r = flask_client.get(f"/api/0/buckets/missing/export?start={start}")
    assert r.status_code == 404


def test_export_all_attachment_filename(flask_client):
    response = flask_client.get("/api/0/export")
    assert response.status_code == 200
    assert parse_options_header(response.headers["Content-Disposition"]) == (
        "attachment",
        {"filename": "aw-buckets-export.json"},
    )
    assert "buckets" in json.loads(response.get_data())


def test_csv_header_prefix_repeats_until_unique():
    from aw_server.csv_export import _header_names

    assert _header_names(["id", "data.id"]) == [
        "id",
        "timestamp",
        "duration",
        "data.id",
        "data.data.id",
    ]


def test_backward_clock_step_does_not_overwrite_newer_event(flask_client, bucket):
    """A heartbeat older than the cached one is inserted as a new event, and the
    next merge must rewrite *that* event rather than the newest stored one.

    Reproduces an NTP or manual clock step backwards: replace_last() resolves
    "last" by maximum timestamp, so merging into the out-of-order event used to
    overwrite the pre-step event, destroying it and leaving two rows at the
    same timestamp.
    """
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def event(offset):
        return {
            "timestamp": (t + timedelta(seconds=offset)).isoformat(),
            "duration": 0,
            "data": {"label": "a"},
        }

    def beat(offset):
        r = flask_client.post(
            f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", json=event(offset)
        )
        assert r.status_code == 200

    beat(0)
    beat(5)  # merged into the event at t, duration 5
    beat(-3600)  # clock stepped back: merge refused, inserted out of order
    beat(-3590)  # merges into the out-of-order event

    r = flask_client.get(f"/api/0/buckets/{bucket}/events")
    events = sorted(r.json, key=lambda e: e["timestamp"])
    assert [e["timestamp"] for e in events] == [
        (t - timedelta(seconds=3600)).astimezone(timezone.utc).isoformat(),
        t.astimezone(timezone.utc).isoformat(),
    ]
    assert [e["duration"] for e in events] == [10.0, 5.0]


def test_bucket_checks_reuse_datastore_lookup(isolated_api, monkeypatch):
    api = isolated_api
    api.create_bucket("test", "test", "test", "test")
    # Simulate the first access to a bucket that existed before server startup.
    api.db.bucket_instances.clear()
    listing = Mock(wraps=api.db.buckets)
    monkeypatch.setattr(api.db, "buckets", listing)

    assert api.get_events("test") == []
    listing.assert_not_called()
    listing.reset_mock()

    timestamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    api.heartbeat("test", Event(timestamp=timestamp, data={"app": "test"}), 60)
    merged = api.heartbeat(
        "test",
        Event(timestamp=timestamp + timedelta(seconds=1), data={"app": "test"}),
        60,
    )
    assert merged.duration == timedelta(seconds=1)
    assert api.get_eventcount("test") == 1
    assert len(api.get_events("test")) == 1
    assert len(api.export_bucket("test")["events"]) == 1
    listing.assert_not_called()


def test_bucket_checks_follow_datastore_lifecycle(isolated_api):
    api = isolated_api
    with pytest.raises(NotFound, match="There's no bucket named test"):
        api.get_events("test")

    api.create_bucket("test", "test", "test", "test")
    assert api.get_events("test") == []
    api.delete_bucket("test")
    with pytest.raises(NotFound, match="There's no bucket named test"):
        api.get_events("test")

    # Changes made through Datastore must also be visible to the API.
    api.db.create_bucket("test", type="test", client="test", hostname="test")
    assert api.get_events("test") == []
    api.db.delete_bucket("test")
    with pytest.raises(NotFound):
        api.get_events("test")


def test_bucket_check_does_not_mask_operation_errors(isolated_api, monkeypatch):
    api = isolated_api
    api.create_bucket("test", "test", "test", "test")
    monkeypatch.setattr(api.db["test"], "get", Mock(side_effect=KeyError("event data")))
    with pytest.raises(KeyError, match="event data"):
        api.get_events("test")


def test_start_logs_bind_failure(monkeypatch, caplog):
    """A failed bind must be explained in the log, not just printed to stderr."""

    class FailingApp:
        def __init__(self, *args, **kwargs):
            pass

        def run(self, *args, **kwargs):
            raise SystemExit(1)

    monkeypatch.setattr("aw_server.server.AWFlask", FailingApp)
    caplog.set_level(logging.ERROR)

    with pytest.raises(SystemExit):
        _start(None, "127.0.0.1", 5600)

    assert "could not bind to 127.0.0.1:5600" in caplog.text


def _strict_json(response):
    """Parse a response like a strict decoder, which rejects NaN and Infinity."""

    def reject(constant):
        raise AssertionError(f"{constant} is not valid JSON")

    assert response.status_code == 200, response.data
    return json.loads(response.data, parse_constant=reject)


def test_stored_nonfinite_numbers_are_served_as_null(app, flask_client):
    """Older versions stored NaN/Infinity, and imports still can. One such event
    must not make the whole response invalid (ActivityWatch/aw-server#246)."""
    bucket_id = "test-nonfinite"
    base = f"/api/0/buckets/{bucket_id}"
    ts = "2026-01-01T00:00:00+00:00"
    data = {"temp": float("nan"), "l": [float("inf"), {"x": -float("inf")}, 1.5]}
    # A lone surrogate in the same event needs its own repair
    bad = {"timestamp": ts, "duration": 1, "data": {**data, "title": "\ud800"}}
    good = {"timestamp": "2026-01-01T00:01:00+00:00", "duration": 1, "data": {"n": 1}}
    expected = [
        {"n": 1},
        {"temp": None, "l": [None, {"x": None}, 1.5], "title": "\ufffd"},
    ]
    bucket = {
        "id": bucket_id,
        "type": "test",
        "client": "test",
        "hostname": "test",
        "created": ts,
        "events": [bad, good],
    }
    # Not json=, which would send null: the test client uses the app's encoder
    r = flask_client.post(
        "/api/0/import",
        data=json.dumps({"buckets": {bucket_id: bucket}}),
        content_type="application/json",
    )
    assert r.status_code == 200, r.data
    try:
        events = _strict_json(flask_client.get(f"{base}/events"))
        assert [e["data"] for e in events] == expected

        one = _strict_json(flask_client.get(f"{base}/events/{events[1]['id']}"))
        assert one["data"] == expected[1]

        for path in ("/api/0/export", f"{base}/export"):
            exported = _strict_json(flask_client.get(path))["buckets"][bucket_id]
            by_time = sorted(exported["events"], key=lambda e: e["timestamp"])
            assert [e["data"] for e in by_time] == expected[::-1]

        query = {
            "timeperiods": ["2026-01-01T00:00:00+00:00/2026-01-02T00:00:00+00:00"],
            "query": [f'RETURN = query_bucket("{bucket_id}");'],
        }
        (result,) = _strict_json(flask_client.post("/api/0/query/", json=query))
        assert [e["data"] for e in result] == expected

        # Serving must not change what is stored
        stored = app.api.db[bucket_id].get(-1)[1].data["temp"]
        assert math.isnan(stored)
    finally:
        flask_client.delete(base)


def test_nonfinite_number_beside_deep_nesting_is_served_as_null():
    # As deep as repair_surrogates accepts on Python before 3.12, where a
    # comprehension would add a frame per level
    nested = [float("nan")]
    for _ in range(600):
        nested = [nested]
    dumped = json.dumps(nested, cls=SurrogateSafeJSONEncoder)
    assert dumped == "[" * 601 + "null" + "]" * 601
