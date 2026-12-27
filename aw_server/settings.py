import errno
import json
import locale
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from threading import Lock

from aw_core.dirs import get_config_dir

from .profile import profile_from_env, profile_suffix

logger = logging.getLogger(__name__)


def _settings_suffix(testing: bool) -> str:
    """Bare ``settings.json`` in isolated roots; ``-testing`` only in legacy."""
    try:
        from aw_core.dirs import legacy_testing_suffix

        return legacy_testing_suffix(testing)
    except ImportError:
        return profile_suffix(profile_from_env(testing=testing))


def _replace_json(path: Path, data):
    """Write `data` beside `path`, then put it in its place in one step."""
    tmp_path = None
    try:
        # Same directory, so os.replace is an atomic rename on one filesystem.
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as f:
            tmp_path = f.name
            json.dump(data, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            shutil.copymode(path, tmp_path)
        # The temp file is closed before the rename, which Windows requires.
        os.replace(tmp_path, path)
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                # Cleanup must not hide the original persistence failure.
                pass
        raise


def _decode(contents: bytes) -> str:
    try:
        # utf-8-sig: some Windows editors put a byte order mark in front.
        return contents.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Edited by hand and saved in the system's own encoding, such as cp1252
        # on Windows. Up to v0.14.6 that was how this file was read.
        return contents.decode(locale.getpreferredencoding(False))


class Settings:
    def __init__(self, testing: bool):
        # Isolated roots (including new-style activitywatch-testing/) use
        # bare settings.json — the directory already isolates. The
        # settings-testing.json suffix stays so legacy shared-root testing
        # still finds its file next to prod.
        filename = f"settings{_settings_suffix(testing)}.json"
        self.config_file = Path(get_config_dir("aw-server")) / filename
        # What the settings were when they could last be read or saved. If the
        # file gets damaged, they come from here: without them the server would
        # store what the user's privacy filters keep out.
        self.last_good_file = self.config_file.with_name(f"{filename}.last-good")
        self._lock = Lock()
        self.load()
        self._warn_if_not_writable()

    def __getitem__(self, key):
        return self.get(key)

    def __setitem__(self, key, value):
        return self.set(key, value)

    def load(self):
        if not self.config_file.exists():
            self.data = {}
            return
        try:
            data = json.loads(_decode(self.config_file.read_bytes()))
        except ValueError as e:
            # Covers json.JSONDecodeError and UnicodeDecodeError.
            self._recover(f"invalid JSON: {e}")
            return
        if not isinstance(data, dict):
            self._recover(f"expected a JSON object, got {type(data).__name__}")
            return
        self.data = data
        self._keep_last_good(data)

    def _recover(self, reason: str):
        """Keep an unreadable settings file for inspection, and go on with the
        last good settings, or with empty ones if there are none."""
        # Behind a managed-config symlink, move the file it points to and keep the link.
        path = self.config_file.resolve()
        name = f"{path.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
        backup, n = path.with_name(name), 0
        while backup.exists():  # never overwrite an earlier one
            n += 1
            backup = path.with_name(f"{name}-{n}")
        last_good = self._read_last_good()
        os.replace(path, backup)
        problem = f"Could not read settings file {self.config_file} ({reason})."
        if last_good is None:
            logger.error(
                f"{problem} Moved it to {backup} and started with empty settings."
            )
            self.data = {}
            return
        self.data = last_good
        try:
            self._write(last_good)
        except OSError as e:
            # Without a settings file the next start would be an empty one, so
            # put the damaged one back: then the next start recovers again.
            os.replace(backup, path)
            logger.error(
                f"{problem} Using the last good settings from {self.last_good_file}, "
                f"but they could not be saved: {e}"
            )
            return
        logger.error(
            f"{problem} Moved it to {backup} and restored the last good settings "
            f"from {self.last_good_file}."
        )

    def _read_last_good(self):
        try:
            with open(self.last_good_file, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _keep_last_good(self, data):
        # Never a reason to fail: the settings themselves are fine.
        try:
            _replace_json(self.last_good_file, data)
        except OSError as e:
            logger.warning(f"Could not keep a copy of the settings: {e}")

    def _warn_if_not_writable(self):
        # Best effort only: a warning at startup, never a startup failure.
        if self.config_file.exists() and not os.access(self.config_file, os.W_OK):
            logger.warning(
                f"Settings file is not writable, changes will not be saved: {self.config_file}"
            )

    def save(self):
        with self._lock:
            self._write(self.data)
            self._keep_last_good(self.data)

    def _write(self, data):
        """Replace the settings file with `data` atomically.

        The original file is only replaced once the complete new contents are
        written, flushed and closed, so a failure leaves the old file intact.
        """
        # Preserve managed-config symlinks: replace their target, not the link.
        path = self.config_file.resolve()
        if path.exists() and not os.access(path, os.W_OK):
            # Respect a deliberately read-only file; os.replace would otherwise
            # succeed where a direct write would not.
            raise PermissionError(errno.EACCES, "Settings file is read-only", str(path))

        _replace_json(path, data)

    def get(self, key: str, default=None):
        if not key:
            return self.data
        return self.data.get(key, default)

    def set(self, key, value):
        # Build the new contents separately so a failed save leaves self.data
        # (and any earlier snapshot handed out by get()) unchanged.
        # Flask serves concurrent requests; serialize snapshot, write and commit
        # so independent setting updates cannot overwrite one another.
        with self._lock:
            data = dict(self.data)
            # Only null removes a key: [], {}, false, 0 and "" are real values
            # (an emptied category list, an unchecked default-on toggle).
            if value is not None:
                data[key] = value
            else:
                data.pop(key, None)
            self._write(data)
            self.data = data
            self._keep_last_good(data)
