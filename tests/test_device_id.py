import errno
import os
import threading
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from aw_server.api import _lock_device_id, get_device_id


def test_get_device_id_is_stable_across_concurrent_first_calls(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))

    # uuid4 runs only after a caller has passed the exists() check. Blocking
    # there puts every caller on the publish path, so losers really do hit
    # FileExistsError instead of finding the file already present.
    barrier = threading.Barrier(8)

    def blocked_uuid4():
        barrier.wait()
        return uuid4()

    monkeypatch.setattr("aw_server.api.uuid4", blocked_uuid4)
    results = [None] * 8

    def worker(i):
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


def test_get_device_id_falls_back_when_hard_links_unsupported(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))

    def unsupported_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    monkeypatch.setattr("aw_server.api._link", unsupported_link)
    device_id = get_device_id()
    UUID(device_id)
    assert (tmp_path / "device_id").read_text() == device_id
    # A second call returns the published id, not a new one.
    assert get_device_id() == device_id
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".device_id.")]
    assert leftovers == []


def test_get_device_id_fallback_is_stable_across_concurrent_callers(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))

    def unsupported_link(src, dst):
        raise OSError(errno.EOPNOTSUPP, "hard links unsupported")

    monkeypatch.setattr("aw_server.api._link", unsupported_link)
    barrier = threading.Barrier(8)

    def blocked_uuid4():
        barrier.wait()
        return uuid4()

    monkeypatch.setattr("aw_server.api.uuid4", blocked_uuid4)
    results = [None] * 8

    def worker(i):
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


def test_get_device_id_returns_existing_file(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    existing = str(uuid4())
    (tmp_path / "device_id").write_text(existing)
    assert get_device_id() == existing


def test_get_device_id_keeps_file_with_trailing_newline(tmp_path, monkeypatch):
    # A hand-edited id written with `echo <uuid> > device_id` has a trailing
    # newline. It is a valid id and must be returned unchanged; replacing it
    # would silently change the server's device identity.
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    existing = str(uuid4()) + "\n"
    (tmp_path / "device_id").write_text(existing)
    assert get_device_id() == existing
    assert (tmp_path / "device_id").read_text() == existing
    assert get_device_id() == existing


def test_get_device_id_repairs_empty_file(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    (tmp_path / "device_id").write_text("")
    device_id = get_device_id()
    UUID(device_id)
    assert (tmp_path / "device_id").read_text() == device_id
    assert get_device_id() == device_id


def test_get_device_id_keeps_uuid_prefix_shaped_file(tmp_path, monkeypatch):
    # Non-empty content is a published id, never a crashed write: publishes
    # are atomic, so a partial UUID can no longer be produced. A hand-set id
    # that merely looks like a UUID prefix must not be replaced (silently
    # changing the device identity), which is why no content is inspected.
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    for existing in (str(uuid4())[:10], "deadbeef-cafe"):
        (tmp_path / "device_id").write_text(existing)
        assert get_device_id() == existing
        assert (tmp_path / "device_id").read_text() == existing


def test_get_device_id_keeps_non_uuid_file(tmp_path, monkeypatch):
    # An id predating this module's uuid4 values (hand-set, or migrated from a
    # fork) is not a crashed write. Replacing it would silently change the
    # server's device identity and split it from its existing buckets.
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    for existing in ("my-laptop", "deadbeef", "cafe"):
        (tmp_path / "device_id").write_text(existing)
        assert get_device_id() == existing
        assert (tmp_path / "device_id").read_text() == existing


def test_get_device_id_falls_back_on_windows_einval(tmp_path, monkeypatch):
    # CreateHardLinkW fails with ERROR_INVALID_FUNCTION / ERROR_NOT_SUPPORTED
    # on FAT32/exFAT and SMB volumes; CPython maps both to EINVAL. Without the
    # fallback, /api/0/info and create_bucket("!local") would raise there.
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))

    def unsupported_link(src, dst):
        raise OSError(errno.EINVAL, "hard links unsupported")

    monkeypatch.setattr("aw_server.api._link", unsupported_link)
    device_id = get_device_id()
    UUID(device_id)
    assert (tmp_path / "device_id").read_text() == device_id
    assert get_device_id() == device_id
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".device_id.")]
    assert leftovers == []


def test_link_unsupported_errnos_cover_macos_enotsup():
    from aw_server import api

    assert errno.ENOTSUP in api._LINK_UNSUPPORTED_ERRNOS


def test_link_unsupported_errnos_cover_windows_einval():
    from aw_server import api

    # ERROR_INVALID_FUNCTION and ERROR_NOT_SUPPORTED both map to EINVAL.
    assert errno.EINVAL in api._LINK_UNSUPPORTED_ERRNOS


def test_get_device_id_repair_is_stable_across_concurrent_callers(
    tmp_path, monkeypatch
):
    # Two callers finding the same crashed (empty) file must not each publish
    # and return a different id.
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    (tmp_path / "device_id").write_text("")
    barrier = threading.Barrier(8)

    def blocked_uuid4():
        try:
            barrier.wait(timeout=0.2)
        except threading.BrokenBarrierError:
            # Once repairs are serialized only the lock winner calls uuid4,
            # so the barrier times out instead of being met by 8 callers.
            pass
        return uuid4()

    monkeypatch.setattr("aw_server.api.uuid4", blocked_uuid4)
    results = [None] * 8

    def worker(i):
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
    # Temp files are cleaned up; the lock file is deliberately left in place
    # (unlinking a lock another process may be waiting on is itself a race).
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".device_id.")]
    assert leftovers == []
    assert (tmp_path / "device_id.lock").exists()
    assert get_device_id() == results[0]


def test_get_device_id_repairs_after_stalled_publish(tmp_path, monkeypatch):
    # A publish that created the path but never wrote it must converge on a
    # repair, not raise for every caller.
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))

    def stalled_link(src, dst):
        Path(dst).write_text("")

    monkeypatch.setattr("aw_server.api._link", stalled_link)
    device_id = get_device_id()
    UUID(device_id)


def test_get_device_id_survives_windows_sharing_violation_on_temp_unlink(
    tmp_path, monkeypatch
):
    """A reader holding the file open makes unlinking the temp name fail on Windows."""
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    real_unlink = os.unlink
    failures = {"left": 3}

    def busy_unlink(path, *args, **kwargs):
        if Path(path).name.startswith(".device_id.") and failures["left"]:
            failures["left"] -= 1
            raise PermissionError(errno.EACCES, "sharing violation")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr("aw_server.api.os.unlink", busy_unlink)
    device_id = get_device_id()
    UUID(device_id)
    assert (tmp_path / "device_id").read_text() == device_id
    assert failures["left"] == 0
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".device_id.")]
    assert leftovers == []


def test_get_device_id_keeps_id_when_temp_cannot_be_removed(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.api.get_data_dir", lambda _: str(tmp_path))
    monkeypatch.setattr("aw_server.api.time.sleep", lambda _: None)

    def always_busy(path, *args, **kwargs):
        raise PermissionError(errno.EACCES, "sharing violation")

    monkeypatch.setattr("aw_server.api.os.unlink", always_busy)
    device_id = get_device_id()
    assert (tmp_path / "device_id").read_text() == device_id


def test_lock_failure_on_unsupported_filesystem_is_not_retried(tmp_path, monkeypatch):
    calls = []

    def no_locks(fd):
        calls.append(fd)
        raise OSError(errno.ENOLCK, "no locks available")

    monkeypatch.setattr("aw_server.api._try_lock", no_locks)
    with pytest.raises(OSError) as exc:
        _lock_device_id(tmp_path / "device_id.lock")
    assert exc.value.errno == errno.ENOLCK
    assert len(calls) == 1


def test_lock_contention_is_retried_until_released(tmp_path, monkeypatch):
    calls = []

    def contended_twice(fd):
        calls.append(fd)
        if len(calls) < 3:
            raise OSError(errno.EWOULDBLOCK, "held")

    monkeypatch.setattr("aw_server.api._try_lock", contended_twice)
    fd = _lock_device_id(tmp_path / "device_id.lock")
    os.close(fd)
    assert len(calls) == 3
