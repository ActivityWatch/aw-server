"""The server has to start on a damaged database and keep its history.

Requires an aw-core containing ActivityWatch/aw-core#220.
"""

import os
import sqlite3
from functools import partial

from aw_datastore.storages import PeeweeStorage

from aw_server.server import AWFlask

ROUTE = "/api/0/buckets/window"
EVENTS = 5000


def test_starts_on_a_database_with_its_last_pages_missing(tmp_path, monkeypatch):
    """A power cut can leave the file shorter than its header says.

    See ActivityWatch/activitywatch#1412.
    """
    monkeypatch.setattr(
        "aw_datastore.storages.peewee.get_data_dir", lambda _: str(tmp_path)
    )
    monkeypatch.setattr("aw_server.settings.get_config_dir", lambda _: str(tmp_path))
    path = str(tmp_path / "events.db")

    def start():
        app = AWFlask(
            "127.0.0.1",
            testing=True,
            storage_method=partial(PeeweeStorage, filepath=path),
            query_cache=False,
        )
        return app, app.test_client()

    app, client = start()
    client.post(ROUTE, json={"type": "test", "client": "test", "hostname": "test"})
    events = [
        {
            "timestamp": f"2026-10-01T{i // 3600:02}:{i // 60 % 60:02}:{i % 60:02}Z",
            "duration": 1,
            "data": {"app": "editor", "title": f"file {i}"},
        }
        for i in range(EVENTS)
    ]
    assert client.post(ROUTE + "/events", json=events).status_code == 200

    app.api.db.storage_strategy.db.close()
    db = sqlite3.connect(path)
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    page_size = db.execute("PRAGMA page_size").fetchone()[0]
    db.close()
    os.truncate(path, os.path.getsize(path) - 3 * page_size)

    app, client = start()
    count = client.get(ROUTE + "/events/count")
    app.api.db.storage_strategy.db.close()
    assert count.status_code == 200
    assert count.json > EVENTS * 0.9
