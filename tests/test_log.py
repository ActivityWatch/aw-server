import json

import pytest


@pytest.mark.parametrize("configured", [False, True])
def test_get_log_without_file(flask_client, monkeypatch, tmp_path, configured):
    log_path = str(tmp_path / "missing.log") if configured else None
    monkeypatch.setattr("aw_server.api.get_log_file_path", lambda: log_path)
    response = flask_client.get("/api/0/log")
    assert response.status_code == 200
    assert response.get_json() == []


def test_get_log_returns_mixed_lines_newest_first(flask_client, monkeypatch, tmp_path):
    log_path = tmp_path / "server.log"
    entry = {"level": "INFO", "message": "JSON entry"}
    log_path.write_text(f"{json.dumps(entry)}\n\nPlain-text entry\n", encoding="utf-8")
    monkeypatch.setattr("aw_server.api.get_log_file_path", lambda: str(log_path))
    response = flask_client.get("/api/0/log")
    assert response.status_code == 200
    assert response.get_json() == [{"message": "Plain-text entry"}, entry]
