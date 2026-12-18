import threading
from uuid import UUID

from aw_server.api import get_device_id


def test_get_device_id_is_stable_across_concurrent_first_calls(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    barrier = threading.Barrier(8)
    results = [None] * 8

    def worker(i):
        barrier.wait()
        results[i] = get_device_id()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(results)
    assert len(set(results)) == 1
    UUID(results[0])
    assert (tmp_path / "device_id").read_text() == results[0]
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".device_id.")]
    assert leftovers == []


def test_get_device_id_returns_existing_file(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    (tmp_path / "device_id").write_text("already-set")
    assert get_device_id() == "already-set"
