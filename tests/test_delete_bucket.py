"""DELETE /api/0/buckets/<id> does not require ?force=1 (aw-server#254).

aw-server-rust never required it, and aw-client-js always sends it, so the
flag is accepted and ignored in both testing and non-testing mode.
"""

import pytest

BUCKET = "test-delete-bucket-no-force"


@pytest.fixture(params=[True, False], ids=["testing", "non-testing"])
def client(request, app, flask_client, monkeypatch):
    monkeypatch.setattr(app.api, "testing", request.param)
    r = flask_client.post(
        f"/api/0/buckets/{BUCKET}",
        json={"client": "test", "type": "test", "hostname": "test"},
    )
    assert r.status_code == 200, r.data
    try:
        yield flask_client
    finally:
        # Clean up whatever the test left, through the API layer so a failing
        # handler can't leak the bucket into the next parametrization.
        if BUCKET in app.api.get_buckets():
            app.api.delete_bucket(BUCKET)


@pytest.mark.parametrize("query", ["", "?force=1", "?force=0"])
def test_delete_bucket_without_force_succeeds(client, query):
    r = client.delete(f"/api/0/buckets/{BUCKET}{query}")
    assert r.status_code == 200, r.data
    assert client.get(f"/api/0/buckets/{BUCKET}").status_code == 404
