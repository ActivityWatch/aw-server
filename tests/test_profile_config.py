"""Port, settings, and CLI wiring for named profiles."""

import os
import sys
from pathlib import Path

import pytest

from aw_server.config import config_section, default_port
from aw_server.main import main, parse_settings
from aw_server.profile import DEFAULT_PROFILE, TESTING_PROFILE, export_profile
from aw_server.settings import Settings


@pytest.fixture
def xdg_tmp(tmp_path, monkeypatch):
    """Isolate dirs on every OS.

    ``XDG_*_HOME`` only redirects platformdirs on Linux. Windows/macOS keep
    using APPDATA / ~/Library, so a marker planted under the XDG data path
    is invisible there (CI: Test on windows-latest / macOS-latest). Patch
    the same platformdirs getters aw-core tests patch.
    """
    data = tmp_path / "data"
    config = tmp_path / "config"
    cache = tmp_path / "cache"

    def _join(root: Path, appname: str) -> str:
        return str(root / appname)

    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setattr(
        "aw_core.dirs.platformdirs.user_data_dir",
        lambda appname, *a, **k: _join(data, appname),
    )
    monkeypatch.setattr(
        "aw_core.dirs.platformdirs.user_config_dir",
        lambda appname, *a, **k: _join(config, appname),
    )
    monkeypatch.setattr(
        "aw_core.dirs.platformdirs.user_cache_dir",
        lambda appname, *a, **k: _join(cache, appname),
    )
    monkeypatch.setattr(
        "aw_core.dirs.platformdirs.user_cache_path",
        lambda appname, *a, **k: cache / appname,
    )
    monkeypatch.setattr(
        "aw_core.dirs.platformdirs.user_log_dir",
        lambda appname, *a, **k: str(cache / appname / "log"),
    )
    monkeypatch.delenv("AW_PROFILE", raising=False)
    return tmp_path


def _plant_legacy_testing_db(xdg_tmp: Path) -> None:
    data = xdg_tmp / "data" / "activitywatch" / "aw-server"
    data.mkdir(parents=True)
    (data / "peewee-sqlite-testing.v2.db").write_text("")


class TestConfigHelpers:
    def test_isolated_roots_use_server_section(self, xdg_tmp, monkeypatch):
        monkeypatch.delenv("AW_PROFILE", raising=False)
        assert config_section("default") == "server"
        monkeypatch.setenv("AW_PROFILE", "testing")
        assert config_section("testing") == "server"
        monkeypatch.setenv("AW_PROFILE", "research")
        assert config_section("research") == "server"

    def test_legacy_testing_keeps_server_testing_section(self, xdg_tmp, monkeypatch):
        _plant_legacy_testing_db(xdg_tmp)
        monkeypatch.setenv("AW_PROFILE", "testing")
        assert config_section("testing") == "server-testing"

    def test_default_ports(self):
        assert default_port(DEFAULT_PROFILE) == 5600
        assert default_port(TESTING_PROFILE) == 5666
        assert default_port("research") == 5600


class TestSettingsFilename:
    def test_legacy_testing_keeps_suffixed_name(self, xdg_tmp, monkeypatch):
        _plant_legacy_testing_db(xdg_tmp)
        monkeypatch.setenv("AW_PROFILE", "testing")
        settings = Settings(True)
        assert settings.config_file.name == "settings-testing.json"

    def test_isolated_testing_uses_bare_name(self, xdg_tmp, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "testing")
        settings = Settings(True)
        assert settings.config_file.name == "settings.json"

    def test_default_unsuffixed(self, xdg_tmp, monkeypatch):
        monkeypatch.delenv("AW_PROFILE", raising=False)
        settings = Settings(False)
        assert settings.config_file.name == "settings.json"

    def test_named_profile_uses_bare_name(self, xdg_tmp, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        settings = Settings(False)
        assert settings.config_file.name == "settings.json"


class TestParseSettings:
    def test_testing_flag_selects_testing_port(self, xdg_tmp, monkeypatch):
        monkeypatch.setenv("AW_PROFILE", "research")
        monkeypatch.setattr(sys, "argv", ["aw-server", "--testing"])
        settings, _storage = parse_settings()
        assert settings.testing is True
        assert settings.profile == TESTING_PROFILE
        assert settings.port == 5666
        assert os.environ["AW_PROFILE"] == "testing"

    def test_profile_testing_is_alias_for_testing_flag(self, xdg_tmp, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["aw-server", "--profile", "testing"])
        settings, _storage = parse_settings()
        assert settings.testing is True
        assert settings.profile == TESTING_PROFILE
        assert settings.port == 5666

    @pytest.mark.parametrize("args", [[], ["--profile", "default"]])
    def test_default_keeps_port_5600_and_unsets_env(self, xdg_tmp, monkeypatch, args):
        if args:
            monkeypatch.setenv("AW_PROFILE", "research")
        monkeypatch.setattr(sys, "argv", ["aw-server", *args])
        settings, _storage = parse_settings()
        assert settings.testing is False
        assert settings.profile == DEFAULT_PROFILE
        assert settings.port == 5600
        assert "AW_PROFILE" not in os.environ

    def test_named_profile_exports_env_and_uses_server_section(
        self, xdg_tmp, monkeypatch
    ):
        monkeypatch.setattr(sys, "argv", ["aw-server", "--profile", "research"])
        settings, _storage = parse_settings()
        assert settings.testing is False
        assert settings.profile == "research"
        assert settings.port == 5600
        assert os.environ["AW_PROFILE"] == "research"

    @pytest.mark.parametrize("args", [[], ["--profile", "research"]])
    def test_isolated_named_profile_reads_server_section_port(
        self, xdg_tmp, monkeypatch, args
    ):
        import aw_core.dirs as aw_dirs

        export_profile("research")
        cfg = Path(aw_dirs.get_config_dir("aw-server")) / "aw-server.toml"
        cfg.write_text(
            '[server]\nhost = "localhost"\nport = "5667"\n'
            'storage = "peewee"\ncors_origins = ""\n[server.custom_static]\n'
        )
        monkeypatch.setattr(sys, "argv", ["aw-server", *args])
        settings, _storage = parse_settings()
        assert settings.profile == "research"
        assert settings.port == 5667

    def test_cli_port_override(self, xdg_tmp, monkeypatch):
        monkeypatch.setattr(
            sys, "argv", ["aw-server", "--profile", "research", "--port", "5667"]
        )
        settings, _storage = parse_settings()
        assert settings.port == 5667
        assert settings.profile == "research"

    @pytest.mark.parametrize(
        "value, expected, ignored",
        [
            ('""', [], False),
            ('"http://localhost:8000"', ["http://localhost:8000"], False),
            ('"http://a:1,http://b:2"', ["http://a:1", "http://b:2"], False),
            ('"http://a:1, http://b:2"', ["http://a:1", "http://b:2"], False),
            ("[]", [], False),
            ('["http://a:1", "http://b:2"]', ["http://a:1", "http://b:2"], False),
            ('["http://a:1,http://b:2"]', ["http://a:1", "http://b:2"], False),
            ('["http://a:1", 8000]', ["http://a:1"], True),
            ("false", [], True),
        ],
    )
    def test_cors_origins_from_config(
        self, xdg_tmp, monkeypatch, value, expected, ignored
    ):
        import aw_core.dirs as aw_dirs

        cfg = Path(aw_dirs.get_config_dir("aw-server")) / "aw-server.toml"
        cfg.write_text(f"[server]\ncors_origins = {value}\n")
        monkeypatch.setattr(sys, "argv", ["aw-server"])
        settings, _storage = parse_settings()
        assert settings.cors_origins == expected
        assert settings.invalid_cors_origins is ignored

    def test_cors_origins_from_command_line(self, xdg_tmp, monkeypatch):
        monkeypatch.setattr(
            sys, "argv", ["aw-server", "--cors-origins", "http://a:1,http://b:2"]
        )
        settings, _storage = parse_settings()
        assert settings.cors_origins == ["http://a:1", "http://b:2"]

    def test_conflicting_flags_are_a_usage_error(self, xdg_tmp, monkeypatch):
        monkeypatch.setattr(
            sys, "argv", ["aw-server", "--testing", "--profile", "research"]
        )
        with pytest.raises(SystemExit):
            parse_settings()

    def test_invalid_profile_is_a_usage_error(self, xdg_tmp, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["aw-server", "--profile", "Research"])
        with pytest.raises(SystemExit):
            parse_settings()


def test_named_profile_config_is_isolated_from_default(xdg_tmp, monkeypatch):
    """AW_PROFILE must be exported before load_config, else both profiles
    share ~/.config/activitywatch/aw-server."""
    import aw_core.dirs as dirs

    export_profile("research")
    research_dir = dirs.get_config_dir("aw-server")
    export_profile(DEFAULT_PROFILE)
    default_dir = dirs.get_config_dir("aw-server")
    assert research_dir != default_dir
    assert "activitywatch-research" in research_dir
    assert "activitywatch-research" not in default_dir


class TestSqliteStorageRemoved:
    """``storage = "sqlite"`` stops with a message instead of failing requests."""

    @pytest.fixture
    def start(self, xdg_tmp, monkeypatch):
        """Run main() and return the logged errors; the server must not start."""
        # aw_server.main is the function; the package re-exports it over the module.
        module = sys.modules[main.__module__]
        started, errors = [], []
        monkeypatch.setattr(module, "setup_logging", lambda *a, **k: None)
        monkeypatch.setattr(module, "_start", lambda **k: started.append(k))
        monkeypatch.setattr(module.logger, "error", errors.append)

        def run(*args):
            monkeypatch.setattr(sys, "argv", ["aw-server", *args])
            with pytest.raises(SystemExit) as e:
                main()
            assert e.value.code == 1
            assert not started
            return "\n".join(errors)

        return run

    def test_config_names_the_files_and_leaves_them_alone(self, xdg_tmp, start):
        config = xdg_tmp / "config" / "activitywatch" / "aw-server" / "aw-server.toml"
        config.parent.mkdir(parents=True)
        config.write_text('[server]\nstorage = "sqlite"\n')
        data = xdg_tmp / "data" / "activitywatch" / "aw-server"
        data.mkdir(parents=True)
        names = ["peewee-sqlite.v2.db", "sqlite.v1.db"]
        for name in names:
            (data / name).write_text("untouched")

        message = start()

        for path in [config, *(data / name for name in names)]:
            assert str(path) in message
        assert sorted(p.name for p in data.iterdir()) == names
        assert all((data / name).read_text() == "untouched" for name in names)

    def test_flag_without_old_files_creates_none(self, xdg_tmp, start):
        message = start("--storage", "sqlite")
        assert 'storage = "peewee"' in message
        assert "v1.db" not in message
        assert not list(xdg_tmp.rglob("*.db"))

    def test_legacy_testing_file_is_found(self, xdg_tmp, start):
        _plant_legacy_testing_db(xdg_tmp)
        data = xdg_tmp / "data" / "activitywatch" / "aw-server"
        (data / "sqlite-testing.v1.db").touch()
        message = start("--testing", "--storage", "sqlite")
        assert str(data / "sqlite-testing.v1.db") in message

    def test_message_names_the_section_that_is_read(self, xdg_tmp, start):
        _plant_legacy_testing_db(xdg_tmp)
        message = start("--testing", "--storage", "sqlite")
        assert "under [server-testing]" in message

    def test_lookup_does_not_need_the_removed_entry(self, xdg_tmp, start, monkeypatch):
        """aw-core may drop "sqlite"; the user still gets the message."""
        module = sys.modules[main.__module__]
        monkeypatch.setattr(module, "get_storage_methods", lambda: {"peewee": object})
        assert 'storage = "peewee"' in start("--storage", "sqlite")
