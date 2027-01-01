import logging
import os
import sys
from typing import List, Tuple

from aw_core.dirs import get_config_dir, get_data_dir, legacy_testing_suffix
from aw_core.log import setup_logging
from aw_datastore import get_storage_methods

from . import __version__
from .api import DEFAULT_QUERY_MAX_EVENTS
from .config import config_section, default_port, load_config
from .memory import limit_arenas
from .profile import (
    DEFAULT_PROFILE,
    export_profile,
    is_testing,
    resolve_profile,
)
from .server import _start

logger = logging.getLogger(__name__)


def _coerce_api_key(raw: object) -> str:
    """Normalize a raw TOML api_key value to a string, or "" to disable auth.

    Only string values enable authentication. Booleans and numbers are
    disabled: ``api_key = true`` looks like a toggle and would otherwise
    silently enable auth with the trivially guessable key "True"; an
    integer such as ``api_key = 12345`` is likewise a misconfiguration that
    must not become the guessable key "12345".
    """
    if isinstance(raw, str):
        return raw
    return ""


def _parse_cors_origins(raw: object) -> Tuple[List[str], bool]:
    """Origins from a comma-separated string or a list of strings.

    aw-server-rust takes a list, so people write one here, too. The second
    value is True if something in it was no text and is ignored.
    """
    entries = raw if isinstance(raw, list) else [raw]
    texts = [e for e in entries if isinstance(e, str)]
    # Also within a list: ["http://a:1,http://b:2"] is the old value in brackets.
    origins = [o.strip() for text in texts for o in text.split(",")]
    return [o for o in origins if o], len(texts) < len(entries)


def _sqlite_removed_message(testing: bool, section: str = "server") -> str:
    """Tell somebody who still has ``storage = "sqlite"`` where their data is.

    Since v0.12.2 every request failed with that storage method, so there is
    nothing newer than what these files hold.
    """
    suffix = legacy_testing_suffix(testing)
    data_dir = get_data_dir("aw-server")
    sqlite_file = os.path.join(data_dir, f"sqlite{suffix}.v1.db")
    peewee_file = os.path.join(data_dir, f"peewee-sqlite{suffix}.v2.db")
    config_file = os.path.join(get_config_dir("aw-server"), "aw-server.toml")

    lines = [
        'The storage method "sqlite" has been removed. It has not recorded '
        "anything since ActivityWatch v0.12.2. None of your data was deleted.",
        f'To start recording again, set storage = "peewee" under [{section}] '
        f"in {config_file} (or drop --storage sqlite).",
    ]
    if os.path.isfile(peewee_file):
        lines.append(f'Events recorded with "peewee" are in {peewee_file}')
    if os.path.isfile(sqlite_file):
        lines.append(
            'Events recorded with "sqlite" (v0.12.1 or older) are in '
            f"{sqlite_file} and won't show up by themselves. "
            "How to add them to your history: "
            "https://docs.activitywatch.net/en/latest/migrating.html"
        )
    return "\n".join(lines)


def main():
    """Called from the executable and __main__.py"""
    limit_arenas()

    settings, storage_method = parse_settings()

    # FIXME: The LogResource API endpoint relies on the log being in JSON format
    # at the path specified by aw_core.log.get_log_file_path(). We probably want
    # to write the LogResource API so that it does not depend on any physical file
    # but instead add a logging handler that it can use privately.
    # That is why log_file_json=True currently.
    # UPDATE: The LogResource API is no longer available so log_file_json is now False.
    setup_logging(
        "aw-server",
        testing=settings.testing,
        verbose=settings.verbose,
        log_stderr=True,
        log_file=True,
    )

    if settings.storage == "sqlite":
        # Logged rather than printed: aw-qt shows the log when a module stops.
        logger.error(_sqlite_removed_message(settings.testing, settings.section))
        sys.exit(1)

    if settings.invalid_api_key:
        logger.warning(
            "Ignoring non-string api_key: API key authentication is DISABLED. "
            "Quote the key in the config file to enable it."
        )

    if settings.invalid_cors_origins:
        logger.warning(
            "Ignoring what is no text in cors_origins. Write the addresses in "
            'quotes, for example "http://localhost:8000"'
        )

    logger.info(f"Using storage method: {settings.storage}")

    if settings.testing:
        logger.info("Will run in testing mode")

    if settings.profile != DEFAULT_PROFILE:
        logger.info(f"Running with profile: {settings.profile}")

    if settings.custom_static:
        logger.info(f"Using custom_static: {settings.custom_static}")

    logger.info("Starting up...")
    _start(
        host=settings.host,
        port=settings.port,
        testing=settings.testing,
        storage_method=storage_method,
        cors_origins=settings.cors_origins,
        custom_static=settings.custom_static,
        query_cache=settings.query_cache,
        query_max_events=settings.query_max_events,
        api_key=settings.api_key,
    )


def parse_settings():
    import argparse

    """ CLI Arguments """
    parser = argparse.ArgumentParser(description="Starts an ActivityWatch server")
    parser.add_argument(
        "--testing",
        action="store_true",
        help="Run aw-server in testing mode using different ports and database (alias for --profile testing)",
    )
    parser.add_argument(
        "--profile",
        dest="profile",
        default=None,
        help="Named instance profile (data, config, port and settings are isolated). --testing is an alias for --profile testing.",
    )
    parser.add_argument("--verbose", action="store_true", help="Be chatty.")
    parser.add_argument(
        "--version",
        action="store_true",
        help="Print version and quit",
    )
    parser.add_argument(
        "--log-json", action="store_true", help="Output the logs in JSON format"
    )
    parser.add_argument(
        "--host", dest="host", help="Which host address to bind the server to"
    )
    parser.add_argument(
        "--port", dest="port", type=int, help="Which port to run the server on"
    )
    parser.add_argument(
        "--storage",
        dest="storage",
        help="The method to use for storing data: peewee (the default) or memory (nothing is saved, useful in testing)",
    )
    parser.add_argument(
        "--cors-origins",
        dest="cors_origins",
        help="CORS origins to allow (as a comma separated list)",
    )
    parser.add_argument(
        "--custom-static",
        dest="custom_static",
        help="The custom static directories. Format: watcher_name=path,watcher_name2=path2,...",
    )
    args = parser.parse_args()
    if args.version:
        print(__version__)
        sys.exit(0)

    try:
        profile = resolve_profile(args.profile, args.testing)
    except ValueError as e:
        parser.error(str(e))
    # Export before loading config so aw-core dirs isolate this profile.
    export_profile(profile)
    testing = is_testing(profile)

    """ Parse config file """
    config = load_config(profile)
    section = config_section(profile)
    if section not in config:
        if profile not in (DEFAULT_PROFILE,) and section != "server":
            logger.warning(
                "Profile %s has no [%s] section, falling back to [server] "
                "(port %s may collide with the default instance)",
                profile,
                section,
                default_port(profile),
            )
        section = "server"
    settings = argparse.Namespace()
    settings.host = config[section]["host"]
    settings.port = int(config[section]["port"])
    settings.storage = config[section]["storage"]
    settings.cors_origins = config[section]["cors_origins"]
    settings.custom_static = dict(config[section]["custom_static"])
    settings.query_cache = bool(config[section].get("query_cache", True))
    settings.query_max_events = int(
        config[section].get("query_max_events", DEFAULT_QUERY_MAX_EVENTS)
    )
    raw_api_key = config[section].get("auth", {}).get("api_key", "")
    # Defer the warning until logging is ready; never pass config data to it.
    settings.invalid_api_key = not isinstance(raw_api_key, str)
    settings.api_key = _coerce_api_key(raw_api_key)
    settings.profile = profile
    settings.testing = testing
    settings.section = section

    """ If a argument is not none, override the config value """
    for key, value in vars(args).items():
        if key in ("testing", "profile"):
            # Resolved above; --profile testing must keep testing=True
            # even when the raw --testing flag was absent.
            continue
        if value is not None:
            if key == "custom_static":
                settings.custom_static = parse_str_to_dict(value)
            else:
                vars(settings)[key] = value

    # The warning is deferred until logging is ready, like the one for api_key.
    settings.cors_origins, settings.invalid_cors_origins = _parse_cors_origins(
        settings.cors_origins
    )

    # main() explains a removed option; the lookup must not fail first, also
    # once aw-core drops its "sqlite" entry.
    storage_method = (
        None
        if settings.storage == "sqlite"
        else get_storage_methods()[settings.storage]
    )

    return settings, storage_method


def parse_str_to_dict(str_value):
    """Parses a dict from a string in format: key=value,key2=value2,..."""
    output = dict()
    key_value_pairs = str_value.split(",")

    for pair in key_value_pairs:
        pair_split = pair.split("=")

        if len(pair_split) != 2:
            raise ValueError(f"Cannot parse key value pair: {pair}")

        key, value = pair_split
        output[key] = value

    return output
