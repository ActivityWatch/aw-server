"""Lone UTF-16 surrogates must never reach a client as JSON.

Strict decoders (aw-sync's serde_json) reject an unpaired ``\\ud835`` escape,
so one bad window title blocked a whole bucket from syncing
(ActivityWatch/activitywatch#1621). The server replaces lone surrogates with
U+FFFD on write and when serving events that were stored before this fix.
"""

import json
from datetime import datetime, timezone

import pytest
from aw_core.models import Event

BUCKET = "test-surrogate-sync"
REPLACEMENT = "�"


@pytest.fixture()
def bucket(flask_client):
    r = flask_client.post(
        f"/api/0/buckets/{BUCKET}",
        json={"client": "test", "type": "currentwindow", "hostname": "test"},
    )
    assert r.status_code == 200
    try:
        yield BUCKET
    finally:
        flask_client.delete(f"/api/0/buckets/{BUCKET}")


def _strict_titles(r) -> list:
    """Titles from a response body, failing on anything a strict decoder rejects."""
    assert r.status_code == 200, r.data
    events = json.loads(r.data)

    def walk(v):
        if isinstance(v, str):
            v.encode("utf-8")  # raises on a lone surrogate
        elif isinstance(v, dict):
            for k, x in v.items():
                walk(k)
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(events)
    return [e["data"]["title"] for e in sorted(events, key=lambda e: e["timestamp"])]


def _post_raw(flask_client, path, body: str):
    # Raw text so the escape reaches the server exactly as a watcher sent it.
    return flask_client.post(path, data=body, content_type="application/json")


def test_lone_surrogate_does_not_block_push(flask_client, bucket):
    body = (
        '[{"timestamp":"2026-12-01T10:00:00+00:00","duration":60,'
        '"data":{"app":"a.exe","title":"ok before"}},'
        '{"timestamp":"2026-12-01T10:01:00+00:00","duration":60,'
        '"data":{"app":"a.exe","title":"cut \\ud835 here"}},'
        '{"timestamp":"2026-12-01T10:02:00+00:00","duration":60,'
        '"data":{"app":"a.exe","title":"ok after"}}]'
    )
    assert (
        _post_raw(flask_client, f"/api/0/buckets/{bucket}/events", body).status_code
        == 200
    )
    titles = _strict_titles(flask_client.get(f"/api/0/buckets/{bucket}/events"))
    assert titles == ["ok before", f"cut {REPLACEMENT} here", "ok after"]


def test_heartbeat_lone_low_surrogate_in_nested_data(flask_client, bucket):
    body = (
        '{"timestamp":"2026-12-01T11:00:00+00:00","duration":0,'
        '"data":{"title":"x \\udc1c y","nested":{"list":["\\udc1c"]}}}'
    )
    r = _post_raw(flask_client, f"/api/0/buckets/{bucket}/heartbeat?pulsetime=1", body)
    assert r.status_code == 200, r.data
    r = flask_client.get(f"/api/0/buckets/{bucket}/events")
    assert _strict_titles(r) == [f"x {REPLACEMENT} y"]
    assert json.loads(r.data)[0]["data"]["nested"]["list"] == [REPLACEMENT]


def test_valid_non_bmp_text_is_preserved(flask_client, bucket):
    body = (
        '[{"timestamp":"2026-12-01T12:00:00+00:00","duration":1,'
        '"data":{"title":"\\ud835\\udc1c\\ud835\\udc1e 𝐬𝐬"}}]'
    )
    assert (
        _post_raw(flask_client, f"/api/0/buckets/{bucket}/events", body).status_code
        == 200
    )
    titles = _strict_titles(flask_client.get(f"/api/0/buckets/{bucket}/events"))
    assert titles == ["𝐜𝐞 𝐬𝐬"]


def test_already_stored_lone_surrogate_is_served_strict(app, flask_client, bucket):
    # Events stored by an older server bypassed write-side repair.
    ts = datetime(2026, 12, 1, 13, tzinfo=timezone.utc)
    app.api.db[bucket].insert(
        [
            Event(timestamp=ts, duration=1, data={"title": "old \ud835 title"}),
            Event(timestamp=ts.replace(minute=1), duration=1, data={"title": "ok"}),
        ]
    )
    titles = _strict_titles(flask_client.get(f"/api/0/buckets/{bucket}/events"))
    assert titles == [f"old {REPLACEMENT} title", "ok"]


@pytest.mark.parametrize(
    "title, merged",
    [("cut \\ud835", True), ("other \\ud835", False)],
)
def test_heartbeat_merges_onto_stored_raw_title(
    app, flask_client, bucket, title, merged
):
    # A watcher keeps sending the same cut title across the upgrade: the
    # repaired heartbeat must extend the pre-upgrade raw event, not start a new one.
    ts = datetime(2026, 12, 1, 13, tzinfo=timezone.utc)
    app.api.db[bucket].insert(
        Event(timestamp=ts, duration=0, data={"app": "a", "title": "cut \ud835"})
    )
    body = (
        '{"timestamp":"2026-12-01T13:00:05+00:00","duration":0,'
        f'"data":{{"app":"a","title":"{title}"}}}}'
    )
    r = _post_raw(flask_client, f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", body)
    assert r.status_code == 200, r.data
    r = flask_client.get(f"/api/0/buckets/{bucket}/events")
    titles = _strict_titles(r)
    if merged:
        assert titles == [f"cut {REPLACEMENT}"]
        assert json.loads(r.data)[0]["duration"] == 5
        # The merge also rewrites the stored row in its repaired form.
        assert app.api.db[bucket].get(limit=1)[0].data["title"] == f"cut {REPLACEMENT}"
    else:
        assert titles == [f"cut {REPLACEMENT}", f"other {REPLACEMENT}"]


def test_heartbeat_after_stored_colliding_keys_starts_new_event(
    app, flask_client, bucket
):
    # Keys that collide after repair are not the same data: no merge, no 500.
    ts = datetime(2026, 12, 1, 13, tzinfo=timezone.utc)
    app.api.db[bucket].insert(
        Event(timestamp=ts, duration=0, data={"t\ud835": 1, f"t{REPLACEMENT}": 2})
    )
    body = (
        '{"timestamp":"2026-12-01T13:00:05+00:00","duration":0,'
        f'"data":{{"t{REPLACEMENT}":2}}}}'
    )
    r = _post_raw(flask_client, f"/api/0/buckets/{bucket}/heartbeat?pulsetime=10", body)
    assert r.status_code == 200, r.data
    assert app.api.db[bucket].get_eventcount() == 2


def test_query_result_is_served_strict(app, flask_client, bucket):
    # /api/0/query returns through Flask's JSON provider, not flask_restx.
    ts = datetime(2026, 12, 1, 14, tzinfo=timezone.utc)
    app.api.db[bucket].insert(
        [Event(timestamp=ts, duration=1, data={"title": "q \ud835"})]
    )
    r = flask_client.post(
        "/api/0/query/",
        json={
            "timeperiods": ["2026-12-01T00:00:00+00:00/2026-12-02T00:00:00+00:00"],
            "query": [f'RETURN = query_bucket("{bucket}");'],
        },
    )
    assert r.status_code == 200, r.data
    (events,) = json.loads(r.data)
    assert [e["data"]["title"] for e in events] == [f"q {REPLACEMENT}"]


@pytest.mark.parametrize("path", ["/api/0/export", f"/api/0/buckets/{BUCKET}/export"])
def test_streamed_export_repairs_legacy_data(app, flask_client, bucket, path):
    # The export caller bypasses both Flask serializers with a raw Response.
    ts = datetime(2026, 12, 1, 15, tzinfo=timezone.utc)
    app.api.db[bucket].insert(
        [
            Event(
                timestamp=ts,
                duration=1,
                data={"title": "old \ud835", "nested": ["\udc1c", "😀"]},
            )
        ]
    )
    r = flask_client.get(path)
    assert r.status_code == 200, r.data
    exported = json.loads(r.data)["buckets"][bucket]
    assert exported["events"][0]["data"] == {
        "title": f"old {REPLACEMENT}",
        "nested": [REPLACEMENT, "😀"],
    }
    # Export repairs the view, not the stored row.
    assert app.api.db[bucket].get()[0].data["title"] == "old \ud835"


@pytest.mark.parametrize("endpoint", ["events", "heartbeat?pulsetime=1"])
@pytest.mark.parametrize("keys", ['"\\ud800":1,"�":2', '"�":2,"\\ud800":1'])
def test_colliding_repaired_keys_are_rejected(flask_client, bucket, endpoint, keys):
    event = (
        '{"timestamp":"2026-12-01T16:00:00+00:00","duration":1,'
        '"data":{"nested":{' + keys + "}}}"
    )
    body = f"[{event}]" if endpoint == "events" else event
    r = _post_raw(flask_client, f"/api/0/buckets/{bucket}/{endpoint}", body)
    assert r.status_code == 400, r.data
    assert "collid" in r.get_json()["message"].lower()
    assert flask_client.get(f"/api/0/buckets/{bucket}/events").get_json() == []


def _bucket_body(data: str, client: str = "test") -> str:
    return (
        f'{{"client":"{client}","type":"currentwindow","hostname":"test",'
        f'"data":{data}}}'
    )


@pytest.mark.parametrize("keys", ['"\\ud800":1,"�":2', '"�":2,"\\ud800":1'])
def test_bucket_metadata_colliding_keys_are_rejected(flask_client, bucket, keys):
    # Accepting them made every later bucket listing fail (aw-server#263).
    body = _bucket_body('{"nested":{' + keys + "}}")
    before = flask_client.get(f"/api/0/buckets/{bucket}").get_json()

    try:
        created = _post_raw(flask_client, f"/api/0/buckets/{bucket}-new", body)
        updated = flask_client.put(
            f"/api/0/buckets/{bucket}", data=body, content_type="application/json"
        )
        for r in (created, updated):
            assert r.status_code == 400, r.data
            assert "collid" in r.get_json()["message"].lower()

        listing = flask_client.get("/api/0/buckets/")
        assert listing.status_code == 200, listing.data
        assert f"{bucket}-new" not in listing.get_json()
        assert flask_client.get(f"/api/0/buckets/{bucket}").get_json() == before
    finally:
        # Exists only if the rejection regressed; it would break every later listing.
        flask_client.delete(f"/api/0/buckets/{bucket}-new")


def test_bucket_metadata_is_stored_repaired(app, flask_client, bucket):
    new = f"{bucket}-new"
    body = _bucket_body(
        '{"cut \\ud835":"\\udc1c","ok":"\\ud835\\udc1c 😀"}', "c \\ud835"
    )
    expected = {f"cut {REPLACEMENT}": REPLACEMENT, "ok": "𝐜 😀"}
    try:
        assert _post_raw(flask_client, f"/api/0/buckets/{new}", body).status_code == 200
        r = flask_client.put(
            f"/api/0/buckets/{bucket}", data=body, content_type="application/json"
        )
        assert r.status_code == 200, r.data
        for bid in (new, bucket):
            stored = app.api.db.buckets()[bid]
            assert stored["data"] == expected
            assert stored["client"] == f"c {REPLACEMENT}"
    finally:
        flask_client.delete(f"/api/0/buckets/{new}")


@pytest.mark.parametrize("isolated_api", ["memory"], indirect=True)
@pytest.mark.parametrize("ids", [("\ud800", "�"), ("�", "\ud800")])
def test_streamed_export_rejects_colliding_bucket_ids(
    app, flask_client, isolated_api, monkeypatch, ids
):
    # Memory storage can hold these distinct legacy IDs; SQLite cannot encode
    # the lone surrogate. Exercise the actual streaming HTTP caller.
    monkeypatch.setattr(app, "api", isolated_api)
    for bid in ids:
        isolated_api.create_bucket(bid, "test", "currentwindow", "test")
    r = flask_client.get("/api/0/export")
    assert r.status_code == 400, r.data
    assert "collid" in r.get_json()["message"].lower()
    assert set(isolated_api.db.buckets()) == set(ids)
    # Exporting only one of the buckets has no sibling-key collision.
    exported = json.loads("".join(isolated_api.stream_export(ids[0])))
    assert list(exported["buckets"]) == [REPLACEMENT]


@pytest.mark.parametrize("multipart", [False, True])
@pytest.mark.parametrize("colliding", [False, True])
def test_import_repairs_surrogates_before_any_write(
    app, flask_client, isolated_api, monkeypatch, multipart, colliding
):
    import io

    monkeypatch.setattr(app, "api", isolated_api)
    data = {"t\ud835": 1}
    if colliding:
        data[f"t{REPLACEMENT}"] = 2

    def imported_bucket(bid, event_data):
        return {
            "id": bid,
            "type": "currentwindow",
            "client": "test",
            "hostname": "test",
            "created": "2026-12-01T10:00:00+00:00",
            "events": [
                {
                    "timestamp": "2026-12-01T10:00:00+00:00",
                    "duration": 1,
                    "data": event_data,
                }
            ],
        }

    # A clean first bucket must not be written before the second is rejected.
    payload = json.dumps(
        {
            "buckets": {
                "test-import-clean": imported_bucket(
                    "test-import-clean", {"title": "ok"}
                ),
                "test-import-surrogate": imported_bucket("test-import-surrogate", data),
            }
        }
    )
    if multipart:
        response = flask_client.post(
            "/api/0/import",
            data={"file": (io.BytesIO(payload.encode()), "export.json")},
            content_type="multipart/form-data",
        )
    else:
        response = _post_raw(flask_client, "/api/0/import", payload)
    if colliding:
        assert response.status_code == 400, response.data
        assert "collid" in response.get_json()["message"].lower()
        assert isolated_api.db.buckets() == {}
    else:
        assert response.status_code == 200, response.data
        events = flask_client.get("/api/0/buckets/test-import-surrogate/events")
        assert events.status_code == 200, events.data
        assert events.get_json()[0]["data"] == {f"t{REPLACEMENT}": 1}
        assert isolated_api.db["test-import-surrogate"].get()[0].data == {
            f"t{REPLACEMENT}": 1
        }


@pytest.mark.parametrize("endpoint", ["events", "heartbeat?pulsetime=1"])
def test_deep_valid_lists_are_accepted(flask_client, bucket, endpoint):
    # Raw JSON from the reported path: decoding 600 lists succeeds under the
    # default recursion limit, including on Python before comprehensions inlined.
    nested = "[" * 600 + '"ordinary text"' + "]" * 600
    event = (
        '{"timestamp":"2026-12-01T17:00:00+00:00","duration":1,'
        '"data":{"nested":' + nested + "}}"
    )
    body = f"[{event}]" if endpoint == "events" else event
    r = _post_raw(flask_client, f"/api/0/buckets/{bucket}/{endpoint}", body)
    assert r.status_code == 200, r.data
    # Inspect the write response: MemoryStorage.get_events uses deepcopy, whose
    # independent nesting limit would obscure the ingestion regression.
    result = r.get_json()
    stored = result[0] if endpoint == "events" else result
    value = stored["data"]["nested"]
    for _ in range(600):
        assert len(value) == 1
        value = value[0]
    assert value == "ordinary text"
