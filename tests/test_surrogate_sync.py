"""Lone UTF-16 surrogates must never reach a client as JSON.

Strict decoders (aw-sync's serde_json) reject an unpaired ``\\ud835`` escape,
so one bad window title blocked a whole bucket from syncing
(ActivityWatch/activitywatch#1621). The server replaces lone surrogates with
U+FFFD on write and when serving events that were stored before this fix.
"""

import json
from datetime import datetime, timedelta, timezone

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


@pytest.mark.parametrize("isolated_api", ["peewee"], indirect=True)
def test_stored_colliding_keys_can_still_be_read(
    app, flask_client, isolated_api, monkeypatch
):
    # Stored by an older release: two field names that repair to the same one.
    monkeypatch.setattr(app, "api", isolated_api)
    isolated_api.create_bucket(BUCKET, "test", "currentwindow", "test")
    ts = datetime(2026, 12, 1, 13, tzinfo=timezone.utc)
    odd = {"a\ud83d": 1, f"a{REPLACEMENT}": 2, f"a{REPLACEMENT} (2)": 3}
    isolated_api.db[BUCKET].insert(
        [
            Event(timestamp=ts, duration=1, data={"nested": [odd]}),
            Event(timestamp=ts + timedelta(seconds=5), duration=1, data={"t": "ok"}),
        ]
    )
    # No value is lost, and a name that needed no repair keeps its value
    shown = {f"a{REPLACEMENT}": 2, f"a{REPLACEMENT} (2)": 3, f"a{REPLACEMENT} (3)": 1}

    def check(events):
        assert [e["data"] for e in events] == [{"t": "ok"}, {"nested": [shown]}]

    base = f"/api/0/buckets/{BUCKET}"
    r = flask_client.get(f"{base}/events")
    assert r.status_code == 200, r.data
    check(json.loads(r.data))
    for path in (f"{base}/export", "/api/0/export"):
        r = flask_client.get(path)
        assert r.status_code == 200, r.data
        check(json.loads(r.data)["buckets"][BUCKET]["events"])
    r = flask_client.post(
        "/api/0/query/",
        json={
            "timeperiods": ["2026-12-01T00:00:00+00:00/2026-12-02T00:00:00+00:00"],
            "query": [f'RETURN = query_bucket("{BUCKET}");'],
        },
    )
    assert r.status_code == 200, r.data
    check(json.loads(r.data)[0])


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


@pytest.mark.parametrize("isolated_api", ["memory"], indirect=True)
@pytest.mark.parametrize("ids", [("\ud800", "�"), ("�", "\ud800")])
def test_bucket_listing_never_invents_a_bucket_id(
    app, flask_client, isolated_api, monkeypatch, ids
):
    # Only field names inside event data are renamed. A bucket map key that
    # clashes must not become "\ufffd (2)": no bucket has that ID.
    monkeypatch.setattr(app, "api", isolated_api)
    for bid in ids:
        isolated_api.create_bucket(bid, "test", "currentwindow", "test")
    r = flask_client.get("/api/0/buckets/")
    assert r.status_code != 200, r.data
    assert b"(2)" not in r.data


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


def test_valid_non_bmp_skips_repair_fast_path(app, monkeypatch):
    from aw_server import server, surrogates

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("repair_surrogates must not run on valid non-BMP text")

    monkeypatch.setattr(surrogates, "repair_surrogates", fail_if_called)
    monkeypatch.setattr(server, "repair_surrogates", fail_if_called)

    payload = {
        "emoji": "🎉 party 🚀 𝐬𝐬",
        "hangul": "\ud55c\uae00",
        "literal_escape": r"\ud835",
    }
    encoded_restx = json.dumps(payload, cls=surrogates.SurrogateSafeJSONEncoder)
    assert json.loads(encoded_restx) == payload

    encoded_flask = app.json.dumps(payload)
    assert json.loads(encoded_flask) == payload


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("\ud835", REPLACEMENT),
        ("\udc1c", REPLACEMENT),
        ("\\ud83d\ude80", f"\\ud83d{REPLACEMENT}"),
        ("\ud83d\\ude80", f"{REPLACEMENT}\\ude80"),
        ("\ud83d\ud83d\ude80", f"{REPLACEMENT}🚀"),
        ("\ud83d\ude80\ude80", f"🚀{REPLACEMENT}"),
    ],
)
def test_unpaired_surrogate_escapes_still_repaired(raw, expected):
    from aw_server.surrogates import SurrogateSafeJSONEncoder, may_hold_surrogate

    dumped = json.dumps({"title": raw})
    assert may_hold_surrogate(dumped) is True
    encoded = json.dumps({"title": raw}, cls=SurrogateSafeJSONEncoder)
    assert json.loads(encoded) == {"title": expected}


def test_may_hold_surrogate_ensure_ascii_false():
    from aw_server.surrogates import may_hold_surrogate

    assert may_hold_surrogate(json.dumps("🚀", ensure_ascii=False)) is False
    assert may_hold_surrogate(json.dumps("x \ud835", ensure_ascii=False)) is True
    assert (
        may_hold_surrogate(json.dumps("\\ud83d\\ude80\ud835", ensure_ascii=False))
        is True
    )


@pytest.mark.parametrize("isolated_api", ["memory"], indirect=True)
def test_settings_with_clashing_field_names_can_be_saved_and_read(
    app, flask_client, isolated_api, monkeypatch
):
    # The caller is the settings endpoint, whose value has no "data" wrapper.
    monkeypatch.setattr(app, "api", isolated_api)
    body = '{"a\\ud800": 1, "a\\ufffd": 2, "nested": [{"b\\udc00": 3, "b\\ufffd": 4}]}'
    shown = {
        "a�": 2,
        "a� (2)": 1,
        "nested": [{"b�": 4, "b� (2)": 3}],
    }
    r = _post_raw(flask_client, "/api/0/settings/example", body)
    assert r.status_code == 200, r.data
    assert json.loads(r.data) == shown
    r = flask_client.get("/api/0/settings/example")
    assert r.status_code == 200, r.data
    assert json.loads(r.data) == shown
    r = flask_client.get("/api/0/settings")
    assert r.status_code == 200, r.data
    assert json.loads(r.data)["example"] == shown
