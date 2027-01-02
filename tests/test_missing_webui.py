import logging

import pytest

from aw_server.server import AWFlask


def _get_root(folder):
    app = AWFlask("127.0.0.1", testing=True, static_folder=str(folder))
    return app.test_client().get("/")


def test_dashboard_is_served(tmp_path):
    (tmp_path / "index.html").write_text("the dashboard")
    response = _get_root(tmp_path)
    assert response.status_code == 200
    assert response.text == "the dashboard"


def _no_folder(folder):
    return folder / "static"


def _empty_folder(folder):
    return folder


def _unreadable_file(folder):
    (folder / "index.html").write_text("the dashboard")
    return folder


@pytest.mark.parametrize("prepare", [_no_folder, _empty_folder, _unreadable_file])
def test_missing_webui_is_explained(tmp_path, monkeypatch, caplog, prepare):
    """It used to be a bare "Not Found", as if the address were wrong."""
    folder = prepare(tmp_path)
    if prepare is _unreadable_file:
        # chmod doesn't stop root, and Windows has no such mode
        def refuse(*args, **kwargs):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr("werkzeug.utils.send_file", refuse)

    with caplog.at_level(logging.ERROR):
        response = _get_root(folder)

    assert response.status_code == 503
    assert response.mimetype == "text/html"
    assert "The web interface is missing" in response.text
    # the page is public, and the path holds the user's name
    assert str(folder) not in response.text
    assert str(folder) in caplog.text


def test_other_missing_files_stay_404(tmp_path):
    app = AWFlask("127.0.0.1", testing=True, static_folder=str(tmp_path))
    assert app.test_client().get("/favicon.ico").status_code == 404
