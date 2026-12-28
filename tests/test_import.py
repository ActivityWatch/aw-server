from datetime import datetime, timezone

import pytest
from aw_core.models import Event
from aw_server.privacy_filter import SETTING_KEY as PRIVACY_FILTERS_KEY


def _bucket(bucket_id, events=None):
    return {
        "id": bucket_id,
        "type": "test",
        "client": "test",
        "hostname": "test",
        "created": datetime.now(timezone.utc).isoformat(),
        "events": (
            events
            if events is not None
            else [
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "duration": 1,
                    "data": {"label": "imported"},
                }
            ]
        ),
    }


@pytest.fixture()
def cleanup(flask_client, monkeypatch):
    ids = []
    yield ids
    # Fixtures tear down in reverse setup order, so a test listing
    # `monkeypatch` before `cleanup` still has e.g. a failing delete_bucket
    # patched here; undo first so cleanup can't leak buckets into later tests.
    monkeypatch.undo()
    buckets = flask_client.get("/api/0/buckets/").json
    for bucket_id in ids:
        if bucket_id in buckets:
            flask_client.delete(f"/api/0/buckets/{bucket_id}")


def _buckets(flask_client):
    return flask_client.get("/api/0/buckets/").json


def test_import_success(flask_client, cleanup):
    cleanup.append("test-import-ok")
    r = flask_client.post(
        "/api/0/import", json={"buckets": {"test-import-ok": _bucket("test-import-ok")}}
    )
    assert r.status_code == 200
    assert r.json == {"message": "Import successful"}
    events = flask_client.get("/api/0/buckets/test-import-ok/events").json
    assert len(events) == 1


def _event(minute, duration, title):
    timestamp = datetime(2024, 1, 1, 12, minute, tzinfo=timezone.utc)
    return {
        "timestamp": timestamp.isoformat(),
        "duration": duration,
        "data": {"app": "Code", "title": title},
    }


def _import(flask_client, *buckets):
    return flask_client.post(
        "/api/0/import", json={"buckets": {b["id"]: b for b in buckets}}
    )


def _stored(flask_client, bucket_id):
    """(title, duration) of every event, oldest first"""
    events = flask_client.get(f"/api/0/buckets/{bucket_id}/events?limit=-1").json
    return [(e["data"]["title"], e["duration"]) for e in reversed(events)]


def test_import_backup_after_reinstall(flask_client, cleanup):
    """The watchers of the new installation have already created the buckets."""
    bucket_id = "test-import-reinstall"
    cleanup.extend([bucket_id, "test-import-other"])
    new = _bucket(bucket_id, events=[_event(30, 60, "new")])
    assert _import(flask_client, new).status_code == 200

    backup = [
        _bucket(bucket_id, events=[_event(1, 60, "old 1"), _event(2, 60, "old 2")]),
        _bucket("test-import-other", events=[_event(1, 60, "other")]),
    ]
    everything = [("old 1", 60), ("old 2", 60), ("new", 60)]
    for _ in range(2):  # the second time adds nothing
        r = _import(flask_client, *backup)
        assert r.status_code == 200, r.json
        assert _stored(flask_client, bucket_id) == everything
        assert _stored(flask_client, "test-import-other") == [("other", 60)]


def test_import_own_export_adds_nothing(flask_client, cleanup):
    bucket_id = "test-import-own-export"
    cleanup.append(bucket_id)
    events = [_event(i, 0.123456 + i, f"e{i}") for i in range(20)]
    # Events may overlap, and differ only in their data or duration
    events += [_event(3, 5, "e3"), _event(3, 5, "same start"), _event(0, 1100, "long")]
    assert _import(flask_client, _bucket(bucket_id, events=events)).status_code == 200
    before = _stored(flask_client, bucket_id)
    assert len(before) == len(events)

    export = flask_client.get(f"/api/0/buckets/{bucket_id}/export").json
    assert flask_client.post("/api/0/import", json=export).status_code == 200
    assert _stored(flask_client, bucket_id) == before


@pytest.mark.parametrize("stored, imported", [(120, 60), (60, 120)])
def test_import_keeps_longer_of_a_growing_event(
    flask_client, cleanup, stored, imported
):
    """The last event of an export was still growing when it was exported."""
    bucket_id = "test-import-growing"
    cleanup.append(bucket_id)
    for duration in (stored, imported):
        bucket = _bucket(bucket_id, events=[_event(1, duration, "growing")])
        assert _import(flask_client, bucket).status_code == 200
    assert _stored(flask_client, bucket_id) == [("growing", 120)]


def test_import_keeps_event_that_started_before(flask_client, cleanup):
    """A stored event that reaches into the import is not one that starts there."""
    bucket_id = "test-import-reaches-in"
    cleanup.append(bucket_id)
    bucket = _bucket(bucket_id, events=[_event(1, 300, "same")])
    assert _import(flask_client, bucket).status_code == 200
    bucket = _bucket(bucket_id, events=[_event(3, 60, "same")])
    assert _import(flask_client, bucket).status_code == 200
    assert _stored(flask_client, bucket_id) == [("same", 300), ("same", 60)]


def test_import_of_event_objects_ignores_their_ids(flask_client, app, cleanup):
    """An id from another database must not overwrite the event that has it here."""
    bucket_id = "test-import-event-objects"
    cleanup.append(bucket_id)
    bucket = _bucket(bucket_id, events=[_event(1, 60, "stored")])
    assert _import(flask_client, bucket).status_code == 200
    stored = flask_client.get(f"/api/0/buckets/{bucket_id}/events").json[0]

    event = Event(**_event(5, 60, "imported"), id=stored["id"])
    app.api.import_all({bucket_id: _bucket(bucket_id, events=[event])})
    assert _stored(flask_client, bucket_id) == [("stored", 60), ("imported", 60)]
    assert event.id == stored["id"]  # the caller's event is left alone


@pytest.mark.parametrize("fails", ["file", "storage"])
def test_import_failure_leaves_existing_bucket_as_it_was(
    flask_client, app, monkeypatch, cleanup, fails
):
    bucket_id = "test-import-existing"
    cleanup.extend([bucket_id, "test-import-new", "test-import-broken"])
    existing = _bucket(
        bucket_id,
        events=[_event(0, 600, "long"), _event(1, 60, "growing"), _event(5, 1, "x")],
    )
    assert _import(flask_client, existing).status_code == 200
    before = flask_client.get(f"/api/0/buckets/{bucket_id}/events").json

    broken = [{"not": "an event"}]
    if fails == "storage":
        # The events of the existing bucket are stored, then something goes wrong
        broken = [_event(1, 60, "fine")]
        create_events = app.api.create_events

        def create_then_fail(create_bucket_id, events):
            create_events(create_bucket_id, events)
            if create_bucket_id == bucket_id:
                assert ("added", 60) in _stored(flask_client, bucket_id)
                raise ValueError("simulated")

        monkeypatch.setattr(app.api, "create_events", create_then_fail)

    r = _import(
        flask_client,
        _bucket("test-import-new"),
        _bucket(bucket_id, events=[_event(1, 90, "growing"), _event(2, 60, "added")]),
        _bucket("test-import-broken", events=broken),
    )
    assert r.status_code == 400
    assert flask_client.get(f"/api/0/buckets/{bucket_id}/events").json == before
    buckets = _buckets(flask_client)
    assert "test-import-new" not in buckets
    assert "test-import-broken" not in buckets


def test_import_leaves_out_negative_durations(flask_client, cleanup):
    bucket_id = "test-import-negative"
    cleanup.append(bucket_id)
    assert _import(flask_client, _bucket(bucket_id, events=[])).status_code == 200
    bucket = _bucket(bucket_id, events=[_event(1, -5, "negative"), _event(2, 5, "ok")])
    for _ in range(2):
        assert _import(flask_client, bucket).status_code == 200
        assert _stored(flask_client, bucket_id) == [("ok", 5)]


def test_import_into_existing_bucket_with_privacy_rule(flask_client, app, cleanup):
    """Neither an event stored before the rule nor one stored after is doubled."""
    bucket_id = "test-import-privacy"
    cleanup.append(bucket_id)
    first = _bucket(bucket_id, events=[_event(1, 60, "secret before")])
    both = _bucket(
        bucket_id, events=[_event(1, 60, "secret before"), _event(2, 60, "secret")]
    )
    assert _import(flask_client, first).status_code == 200
    rule = {
        "enabled": True,
        "pattern": "secret",
        "field": "title",
        "action": "redact",
        "replacement": "hidden",
    }
    app.api.set_setting(PRIVACY_FILTERS_KEY, [rule])
    try:
        for _ in range(2):
            assert _import(flask_client, both).status_code == 200
            stored = _stored(flask_client, bucket_id)
            assert stored == [("secret before", 60), ("hidden", 60)]
        # A redacted event that starts together with an older one stays as it is
        redacted = _bucket(bucket_id, events=[_event(1, 1, "hidden")])
        assert _import(flask_client, redacted).status_code == 200
        before = _stored(flask_client, bucket_id)
        assert _import(flask_client, both).status_code == 200
        assert _stored(flask_client, bucket_id) == before
    finally:
        app.api.set_setting(PRIVACY_FILTERS_KEY, [])


@pytest.mark.parametrize("duration, expected", [(60, "secret"), (90, "hidden")])
def test_import_redacted_copy_of_an_event_older_than_the_rule(
    flask_client, app, cleanup, duration, expected
):
    """The backup comes from an installation that already had the rule."""
    bucket_id = "test-import-redacted-copy"
    cleanup.append(bucket_id)
    stored = _bucket(bucket_id, events=[_event(1, 60, "secret")])
    assert _import(flask_client, stored).status_code == 200
    rule = {
        "enabled": True,
        "pattern": "secret",
        "field": "title",
        "action": "redact",
        "replacement": "hidden",
    }
    app.api.set_setting(PRIVACY_FILTERS_KEY, [rule])
    try:
        redacted = _bucket(bucket_id, events=[_event(1, duration, "hidden")])
        for _ in range(2):
            assert _import(flask_client, redacted).status_code == 200
            assert _stored(flask_client, bucket_id) == [(expected, duration)]
    finally:
        app.api.set_setting(PRIVACY_FILTERS_KEY, [])


def test_import_bad_events_rolls_back_failing_bucket(flask_client, cleanup):
    cleanup.append("test-import-badevents")
    r = flask_client.post(
        "/api/0/import",
        json={
            "buckets": {
                "test-import-badevents": _bucket(
                    "test-import-badevents", events=[{"not": "an event"}]
                )
            }
        },
    )
    assert r.status_code == 400
    assert r.json["message"]
    assert "test-import-badevents" not in _buckets(flask_client)


def test_import_missing_buckets_key(flask_client):
    r = flask_client.post("/api/0/import", json={"nope": {}})
    assert r.status_code == 400
    assert r.json["message"]


def test_import_malformed_json(flask_client):
    r = flask_client.post(
        "/api/0/import", data="{not json", content_type="application/json"
    )
    assert r.status_code == 400


def test_import_reads_every_file_in_a_field(flask_client, cleanup):
    import io
    import json

    cleanup.extend(["test-import-multi-1", "test-import-multi-2"])
    f1 = io.BytesIO(
        json.dumps(
            {"buckets": {"test-import-multi-1": _bucket("test-import-multi-1")}}
        ).encode()
    )
    f2 = io.BytesIO(
        json.dumps(
            {"buckets": {"test-import-multi-2": _bucket("test-import-multi-2")}}
        ).encode()
    )
    r = flask_client.post(
        "/api/0/import",
        content_type="multipart/form-data",
        data={"files": [(f1, "a.json"), (f2, "b.json")]},
    )
    assert r.status_code == 200
    buckets = _buckets(flask_client)
    assert "test-import-multi-1" in buckets
    assert "test-import-multi-2" in buckets


def test_import_duplicate_ids_within_export(flask_client, cleanup):
    cleanup.append("test-import-twice")
    r = flask_client.post(
        "/api/0/import",
        json={
            "buckets": {
                "a": _bucket("test-import-twice"),
                "b": _bucket("test-import-twice"),
            }
        },
    )
    assert r.status_code == 400
    assert "more than once" in r.json["message"]
    assert "test-import-twice" not in _buckets(flask_client)


@pytest.mark.parametrize("buckets", [[], None, "invalid", 1])
def test_import_all_invalid_buckets_preserves_value_error(app, buckets):
    before = app.api.get_buckets()
    with pytest.raises(ValueError, match="'buckets' must be an object"):
        app.api.import_all(buckets)
    assert app.api.get_buckets() == before


def test_import_buckets_not_an_object(flask_client):
    r = flask_client.post("/api/0/import", json={"buckets": []})
    assert r.status_code == 400
    assert r.json["message"]


@pytest.mark.parametrize("malformed_buckets", [[], None, "invalid", 1])
def test_import_multipart_buckets_not_an_object(
    flask_client, cleanup, malformed_buckets
):
    import io
    import json

    cleanup.append("test-import-file-shape")
    good = {"buckets": {"test-import-file-shape": _bucket("test-import-file-shape")}}
    r = flask_client.post(
        "/api/0/import",
        data={
            "file1": (io.BytesIO(json.dumps(good).encode()), "one.json"),
            "file2": (
                io.BytesIO(json.dumps({"buckets": malformed_buckets}).encode()),
                "two.json",
            ),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 400
    assert r.json == {
        "message": "Import failed: 'buckets' must be an object mapping bucket IDs to buckets"
    }
    assert "test-import-file-shape" not in _buckets(flask_client)


def test_import_multipart_failure_rolls_back_every_file(flask_client, cleanup):
    import io
    import json

    cleanup.extend(["test-import-file1", "test-import-file2"])
    good = {"buckets": {"test-import-file1": _bucket("test-import-file1")}}
    bad = {
        "buckets": {
            "test-import-file2": _bucket(
                "test-import-file2", events=[{"not": "an event"}]
            )
        }
    }
    r = flask_client.post(
        "/api/0/import",
        data={
            "file1": (io.BytesIO(json.dumps(good).encode()), "one.json"),
            "file2": (io.BytesIO(json.dumps(bad).encode()), "two.json"),
        },
        content_type="multipart/form-data",
    )
    assert r.status_code == 400
    buckets = _buckets(flask_client)
    assert "test-import-file1" not in buckets
    assert "test-import-file2" not in buckets


def test_import_rollback_failure_is_reported_as_server_error(
    flask_client, app, monkeypatch, cleanup
):
    """If rollback cannot delete the buckets it created, the request must not
    report a clean client-fault 400: the buckets are still stored, so the
    incomplete rollback is surfaced as a server error."""
    cleanup.extend(["test-import-rb-a", "test-import-rb-b"])

    calls = []

    def failing_delete(bucket_id):
        calls.append(bucket_id)
        raise RuntimeError("simulated database error during rollback")

    monkeypatch.setattr(app.api, "delete_bucket", failing_delete)

    r = flask_client.post(
        "/api/0/import",
        json={
            "buckets": {
                "test-import-rb-a": _bucket("test-import-rb-a"),
                "test-import-rb-b": _bucket(
                    "test-import-rb-b", events=[{"not": "an event"}]
                ),
            }
        },
    )
    assert r.status_code == 500
    # Both buckets were attempted, so one failure did not abort the rollback.
    assert sorted(calls) == ["test-import-rb-a", "test-import-rb-b"]
    # The buckets that could not be rolled back are named in the response, so
    # the client knows what to delete before retrying.
    message = r.get_json()["message"]
    assert "test-import-rb-a" in message
    assert "test-import-rb-b" in message


def test_import_rollback_failure_does_not_abort_other_deletes(
    flask_client, app, monkeypatch, cleanup
):
    """A failure deleting one bucket must not abort the rollback of the others,
    and the bucket that could not be removed is reported honestly."""
    cleanup.extend(["test-import-rb-c", "test-import-rb-d"])
    original_delete = app.api.delete_bucket

    def flaky_delete(bucket_id):
        if bucket_id == "test-import-rb-c":
            raise RuntimeError("simulated database error during rollback")
        return original_delete(bucket_id)

    monkeypatch.setattr(app.api, "delete_bucket", flaky_delete)

    r = flask_client.post(
        "/api/0/import",
        json={
            "buckets": {
                "test-import-rb-c": _bucket("test-import-rb-c"),
                "test-import-rb-d": _bucket(
                    "test-import-rb-d", events=[{"not": "an event"}]
                ),
            }
        },
    )
    assert r.status_code == 500
    buckets = _buckets(flask_client)
    # The other bucket was still rolled back
    assert "test-import-rb-d" not in buckets
    # The one whose delete failed remains, which is why this returns a 500
    assert "test-import-rb-c" in buckets
    # ...and it is named in the response so the client can clean it up
    assert "test-import-rb-c" in r.get_json()["message"]


def test_export_import_round_trip_keeps_bucket_data_and_name(flask_client, cleanup):
    bucket_id = "test-import-metadata"
    cleanup.append(bucket_id)
    data = {"device_id": "abc", "$aw.sync.origin": "laptop"}
    # REST create has no name field, so create through the datastore.
    flask_client.application.api.db.create_bucket(
        bucket_id, "test", "test", "test", name="My bucket", data=data
    )
    export = flask_client.get(f"/api/0/buckets/{bucket_id}/export").json

    r = flask_client.delete(f"/api/0/buckets/{bucket_id}")
    assert r.status_code == 200
    r = flask_client.post("/api/0/import", json=export)
    assert r.status_code == 200

    metadata = flask_client.get(f"/api/0/buckets/{bucket_id}").json
    assert metadata["data"] == data
    assert metadata["name"] == "My bucket"


def test_import_without_bucket_data_or_name_still_succeeds(flask_client, cleanup):
    # Older exports and hand-written ones carry neither field.
    cleanup.append("test-import-no-metadata")
    payload = _bucket("test-import-no-metadata")
    assert "data" not in payload and "name" not in payload
    r = flask_client.post(
        "/api/0/import", json={"buckets": {"test-import-no-metadata": payload}}
    )
    assert r.status_code == 200
    metadata = flask_client.get("/api/0/buckets/test-import-no-metadata").json
    assert metadata["data"] == {}


@pytest.mark.parametrize("event", [123, 1.5, True, None, [], "invalid"])
def test_import_non_object_event_rejected(flask_client, cleanup, event):
    """Malformed event entries must return 400 and roll back the import."""
    bucket_id = "test-import-non-object"
    cleanup.append(bucket_id)
    r = flask_client.post(
        "/api/0/import",
        json={"buckets": {bucket_id: _bucket(bucket_id, events=[event])}},
    )
    assert r.status_code == 400, r.data
    assert r.is_json
    assert "event" in r.json["message"].lower()
    assert bucket_id not in _buckets(flask_client)


@pytest.mark.parametrize("timestamp", [5, 5.0, True, [], {}])
def test_import_numeric_event_timestamp_rejected(flask_client, cleanup, timestamp):
    """Non-string timestamps in imported events must return 400, not 500."""
    bucket_id = "test-import-numeric-ts"
    cleanup.append(bucket_id)
    r = flask_client.post(
        "/api/0/import",
        json={
            "buckets": {
                bucket_id: _bucket(
                    bucket_id,
                    events=[{"timestamp": timestamp, "duration": 0, "data": {}}],
                )
            }
        },
    )
    assert r.status_code == 400, r.data
    assert r.is_json
    assert "timestamp" in r.json["message"]
    # Rollback must have removed the partially-created bucket
    assert bucket_id not in _buckets(flask_client)


def test_import_all_accepts_datetime_event_timestamp(app, cleanup):
    """In-process callers may pass a datetime timestamp, as Event() accepts.

    The JSON endpoint cannot carry a datetime, so only the other JSON types
    are a client error. Rejecting datetimes here broke import_all callers that
    pass event objects now that import_bucket validates the Python API too.
    """
    bucket_id = "test-import-datetime-ts"
    cleanup.append(bucket_id)
    timestamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    app.api.import_all(
        {
            bucket_id: {
                "id": bucket_id,
                "type": "test",
                "client": "test",
                "hostname": "test",
                "created": timestamp,
                "events": [{"timestamp": timestamp, "duration": 1, "data": {}}],
            }
        }
    )
    events = app.api.get_events(bucket_id)
    assert len(events) == 1
    stored = events[0]["timestamp"]
    if isinstance(stored, str):
        stored = datetime.fromisoformat(stored.replace("Z", "+00:00"))
    assert stored.timestamp() == timestamp.timestamp()
