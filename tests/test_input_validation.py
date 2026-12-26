"""Malformed client input must be rejected with 400 and a JSON message, not 500."""

import json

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


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("route", ["events", "batch", "heartbeat?pulsetime=1"])
def test_nonfinite_event_data_rejected_before_write(flask_client, bucket, value, route):
    base = f"/api/0/buckets/{bucket}"
    valid = {"timestamp": TS, "duration": 0, "data": {"temp": 1.5}}
    invalid = dict(valid, data={"readings": [{"temp": value}]})
    path, body = ("events", [valid, invalid]) if route == "batch" else (route, invalid)
    # Not json=, which would send null: the test client uses the app's encoder
    response = flask_client.post(
        f"{base}/{path}", data=json.dumps(body), content_type="application/json"
    )

    assert_bad_request(response, "data")
    assert flask_client.get(f"{base}/events").json == []


def test_finite_event_data_round_trip(flask_client, bucket):
    url = f"/api/0/buckets/{bucket}/events"
    data = {"readings": [1.25, -3, None, "NaN", "Infinity", True]}
    event = {"timestamp": TS, "duration": 0, "data": data}
    assert flask_client.post(url, json=event).status_code == 200
    assert flask_client.get(url).json[0]["data"] == data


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


def test_update_bucket_preserves_omitted_fields(flask_client, bucket):
    url = f"/api/0/buckets/{bucket}"
    before = flask_client.get(url)
    assert before.status_code == 200

    update = {"updated": True}
    response = flask_client.put(url, json={"data": update})
    assert response.status_code == 200, response.data

    after = flask_client.get(url)
    assert after.status_code == 200
    assert after.json["data"] == update
    for field in ("type", "client", "hostname"):
        assert after.json[field] == before.json[field]


@pytest.mark.parametrize("body", [[], "not an object"])
def test_update_bucket_rejects_non_object_body(flask_client, bucket, body):
    assert_bad_request(
        flask_client.put(f"/api/0/buckets/{bucket}", json=body), "JSON object"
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


@pytest.mark.parametrize("timestamp", [5, 5.0, True, False, [], {}])
@pytest.mark.parametrize("batch", [False, True])
def test_numeric_event_timestamp_rejected_without_storage_mutation(
    flask_client, bucket, timestamp, batch
):
    url = f"/api/0/buckets/{bucket}/events"
    valid = {"timestamp": TS, "duration": 1, "data": {"control": True}}
    assert flask_client.post(url, json=valid).status_code == 200
    before = flask_client.get(url).json
    invalid = {"timestamp": timestamp, "duration": 0, "data": {}}
    # A valid event before the bad item must not make a batch partially commit.
    body = [valid, invalid] if batch else invalid
    assert_bad_request(flask_client.post(url, json=body), "timestamp")
    assert flask_client.get(url).json == before
    assert flask_client.post(url, json=valid).status_code == 200
    assert len(flask_client.get(url).json) == 2


@pytest.mark.parametrize("timestamp", [5, 5.0, True, [], {}])
def test_numeric_event_timestamp_heartbeat_rejected(flask_client, bucket, timestamp):
    url = f"/api/0/buckets/{bucket}"
    # Heartbeats already reject these values through schema validation.
    response = flask_client.post(
        f"{url}/heartbeat?pulsetime=1",
        json={"timestamp": timestamp, "duration": 0, "data": {}},
    )
    assert response.status_code == 400
    assert response.is_json
    assert "timestamp" in response.json["errors"]
    assert flask_client.get(f"{url}/events").json == []
    assert (
        flask_client.post(
            f"{url}/heartbeat?pulsetime=1",
            json={"timestamp": TS, "duration": 0, "data": {}},
        ).status_code
        == 200
    )


@pytest.mark.parametrize("body", [{"timestamp": None}, {}])
def test_numeric_event_timestamp_absent_and_null_compatibility(
    flask_client, bucket, body
):
    url = f"/api/0/buckets/{bucket}/events"
    r = flask_client.post(url, json={**body, "duration": 0, "data": {}})
    assert r.status_code == 200, r.data
    assert isinstance(r.json[0]["timestamp"], str)
    assert len(flask_client.get(url).json) == 1
