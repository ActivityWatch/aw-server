"""Malformed client input must be rejected with 400 and a JSON message, not 500."""

import pytest

BUCKET = "test-input-validation"
TS = "2026-01-01T00:00:00Z"


@pytest.fixture()
def bucket(flask_client):
    r = flask_client.post(
        f"/api/0/buckets/{BUCKET}",
        json={"client": "test", "type": "test", "hostname": "test"},
    )
    assert r.status_code == 200
    try:
        yield BUCKET
    finally:
        flask_client.delete(f"/api/0/buckets/{BUCKET}")


def assert_bad_request(r, expect: str):
    """400 with a JSON message that names the offending parameter/field/value."""
    assert r.status_code == 400, r.data
    assert r.is_json
    assert expect in r.json["message"], r.json


@pytest.mark.parametrize(
    "query,expect",
    [
        ("limit=abc", "limit"),
        ("start=garbage", "start"),
        ("end=garbage", "end"),
    ],
)
def test_get_events_bad_args(flask_client, bucket, query, expect):
    assert_bad_request(
        flask_client.get(f"/api/0/buckets/{bucket}/events?{query}"), expect
    )


@pytest.mark.parametrize("name", ["start", "end"])
def test_eventcount_bad_args(flask_client, bucket, name):
    assert_bad_request(
        flask_client.get(f"/api/0/buckets/{bucket}/events/count?{name}=garbage"),
        name,
    )


def test_heartbeat_bad_pulsetime(flask_client, bucket):
    assert_bad_request(
        flask_client.post(
            f"/api/0/buckets/{bucket}/heartbeat?pulsetime=abc",
            json={"timestamp": TS, "duration": 0, "data": {}},
        ),
        "pulsetime",
    )


BAD_EVENTS = [
    ({"timestamp": "not-a-date", "duration": 0, "data": {}}, "not-a-date"),
    ({"timestamp": TS, "duration": "abc", "data": {}}, "duration"),
]


@pytest.mark.parametrize(
    "event,expect",
    BAD_EVENTS
    + [({"timestamp": TS, "duration": 0, "data": {}, "unknown": 1}, "unknown")],
)
def test_post_events_bad_event(flask_client, bucket, event, expect):
    assert_bad_request(
        flask_client.post(f"/api/0/buckets/{bucket}/events", json=event), expect
    )
    assert_bad_request(
        flask_client.post(f"/api/0/buckets/{bucket}/events", json=[event]), expect
    )


@pytest.mark.parametrize("event,expect", BAD_EVENTS)
def test_heartbeat_bad_event(flask_client, bucket, event, expect):
    r = flask_client.post(f"/api/0/buckets/{bucket}/heartbeat?pulsetime=1", json=event)
    if expect == "duration":
        # rejected by the existing schema validation, which names the field
        assert r.status_code == 400, r.data
        assert "duration" in str(r.json)
    else:
        assert_bad_request(r, expect)


@pytest.mark.parametrize(
    "body,expect",
    [
        ({}, "type, client, hostname"),
        ({"client": "test", "type": "test"}, "hostname"),
    ],
)
def test_create_bucket_missing_fields(flask_client, body, expect):
    assert_bad_request(
        flask_client.post("/api/0/buckets/test-input-validation-missing", json=body),
        expect,
    )
    assert (
        flask_client.get("/api/0/buckets/test-input-validation-missing").status_code
        == 404
    )


def test_valid_input_still_accepted(flask_client, bucket):
    r = flask_client.post(
        f"/api/0/buckets/{bucket}/events",
        json={"timestamp": TS, "duration": 1.5, "data": {"a": 1}},
    )
    assert r.status_code == 200
    r = flask_client.get(f"/api/0/buckets/{bucket}/events?limit=10&start={TS}")
    assert r.status_code == 200
    assert len(r.json) == 1
    r = flask_client.get(
        f"/api/0/buckets/{bucket}/events/count?end=2027-01-01T00:00:00Z"
    )
    assert r.status_code == 200
    assert r.json == 1


@pytest.mark.parametrize("pulsetime", ["inf", "-inf", "nan", "1e999"])
@pytest.mark.parametrize("seeded", [False, True])
def test_heartbeat_nonfinite_pulsetime(flask_client, bucket, pulsetime, seeded):
    endpoint = f"/api/0/buckets/{bucket}/heartbeat"
    heartbeat = {"timestamp": TS, "duration": 0, "data": {"app": "test"}}
    if seeded:
        assert (
            flask_client.post(
                endpoint, query_string={"pulsetime": "1"}, json=heartbeat
            ).status_code
            == 200
        )
        merged = flask_client.post(
            endpoint,
            query_string={"pulsetime": "1"},
            json=dict(heartbeat, timestamp="2026-01-01T00:00:01Z"),
        )
        assert merged.status_code == 200
        assert merged.json["duration"] == 1
    before = flask_client.get(f"/api/0/buckets/{bucket}/events").json
    response = flask_client.post(
        endpoint,
        query_string={"pulsetime": pulsetime},
        json=dict(heartbeat, timestamp="2026-01-01T00:00:02Z"),
    )
    assert_bad_request(response, "pulsetime")
    assert flask_client.get(f"/api/0/buckets/{bucket}/events").json == before
    followup = flask_client.post(
        endpoint,
        query_string={"pulsetime": "1"},
        json=dict(heartbeat, timestamp="2026-01-01T00:00:02Z"),
    )
    assert followup.status_code == 200
    assert followup.json["duration"] == (2 if seeded else 0)


@pytest.mark.parametrize(
    "event",
    [
        {"timestamp": TS, "duration": 1e12, "data": {}},
        {"timestamp": "9999-12-31T23:59:59Z", "duration": 10, "data": {}},
        {"timestamp": "0001-01-01T00:00:00Z", "duration": -10, "data": {}},
    ],
)
def test_post_events_overflowing_duration_or_timestamp(flask_client, bucket, event):
    r = flask_client.post(f"/api/0/buckets/{bucket}/events", json=event)
    assert_bad_request(r, "Invalid event")
    r_list = flask_client.post(f"/api/0/buckets/{bucket}/events", json=[event])
    assert_bad_request(r_list, "Invalid event")


def test_heartbeat_overflowing_pulsetime(flask_client, bucket):
    endpoint = f"/api/0/buckets/{bucket}/heartbeat"
    heartbeat = {"timestamp": TS, "duration": 0, "data": {"app": "test"}}
    assert (
        flask_client.post(
            endpoint, query_string={"pulsetime": "1"}, json=heartbeat
        ).status_code
        == 200
    )
    r = flask_client.post(
        endpoint,
        query_string={"pulsetime": "1e12"},
        json=dict(heartbeat, timestamp="2026-01-01T00:00:02Z"),
    )
    assert_bad_request(r, "pulsetime")


def test_heartbeat_near_max_timestamp_overflows_pulsetime(flask_client, bucket):
    endpoint = f"/api/0/buckets/{bucket}/heartbeat"
    heartbeat = {
        "timestamp": "9999-12-31T23:59:55Z",
        "duration": 0,
        "data": {"app": "test"},
    }
    assert (
        flask_client.post(
            endpoint, query_string={"pulsetime": "1"}, json=heartbeat
        ).status_code
        == 200
    )
    r = flask_client.post(
        endpoint,
        query_string={"pulsetime": "10"},
        json=dict(heartbeat, timestamp="9999-12-31T23:59:56Z"),
    )
    assert_bad_request(r, "pulsetime")
