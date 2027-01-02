import logging
import os
import socketserver
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

import aw_datastore
import flask.json.provider
from aw_datastore import Datastore
from aw_datastore.storages.peewee import PeeweeStorage
from flask import (
    Blueprint,
    Flask,
    current_app,
    send_from_directory,
)
from flask_cors import CORS
from werkzeug.exceptions import NotFound
from werkzeug.serving import BaseWSGIServer

from . import auth, extension_cors, rest
from .api import DEFAULT_QUERY_MAX_EVENTS, ServerAPI
from .custom_static import get_custom_static_blueprint
from .surrogates import (
    SurrogateSafeJSONEncoder,
    may_hold_surrogate,
    null_nonfinite,
    repair_surrogates,
)
from .log import FlaskLogHandler

logger = logging.getLogger(__name__)

app_folder = os.path.dirname(os.path.abspath(__file__))
static_folder = os.path.join(app_folder, "static")

root = Blueprint("root", __name__, url_prefix="/")

# Shown in place of the dashboard. Says no path: anyone who can reach the port can
# read it, and the path holds the user's name. The log has it.
MISSING_WEBUI_HTML = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<title>ActivityWatch: web interface missing</title>
<h1>The web interface is missing</h1>
<p>ActivityWatch's server is running, but the files of its web interface are missing
or can't be read, so there is no dashboard to show.</p>
<ul>
<li><b>Installed from a download?</b> Quit ActivityWatch and install it again from
<a href="https://activitywatch.net/downloads/">activitywatch.net/downloads</a>.
What it has recorded is stored elsewhere and stays. If the files go missing again, look
whether an antivirus program removes them.</li>
<li><b>Installed with pip, or built from source?</b> The web interface has to be built, too. See
<a href="https://docs.activitywatch.net/en/latest/installing-from-source.html">Installing from source</a>.</li>
</ul>
<p>The server's log names the folder where the files should be.</p>
</html>
"""


class AWFlask(Flask):
    def __init__(
        self,
        host: str,
        testing: bool,
        storage_method=None,
        cors_origins=None,
        custom_static=None,
        static_folder=static_folder,
        static_url_path="",
        query_cache: bool = True,
        api_key: str = "",
        query_max_events: int = DEFAULT_QUERY_MAX_EVENTS,
    ):
        if cors_origins is None:
            cors_origins = []
        if custom_static is None:
            custom_static = {}
        name = "aw-server"
        self.json_provider_class = CustomJSONProvider
        # only prettyprint JSON if testing (due to perf)
        self.json_provider_class.compact = not testing

        # Initialize Flask
        Flask.__init__(
            self,
            name,
            static_folder=static_folder,
            static_url_path=static_url_path,
        )
        self.config["HOST"] = host  # needed for host-header check
        # flask_restx resources serialize with stdlib json, not the provider above
        self.config["RESTX_JSON"] = {"cls": SurrogateSafeJSONEncoder}
        with self.app_context():
            _config_cors(cors_origins, testing)
            auth.register(self, api_key or None)

        # Initialize datastore and API
        if storage_method is None:
            storage_method = aw_datastore.get_storage_methods()["memory"]
        db = Datastore(storage_method, testing=testing)
        if isinstance(db.storage_strategy, PeeweeStorage):
            database = db.storage_strategy.db
            # aw-core enables WAL for concurrent readers and writers. Close
            # its initialization connection before serving request threads.
            database.close()

            @self.teardown_request
            def close_database(error):
                # Peewee opens connections lazily and keeps them thread-local.
                # Release cursors/locks even if handling a request failed.
                if not database.is_closed():
                    database.close()

        self.api = ServerAPI(
            db=db,
            testing=testing,
            query_cache=query_cache,
            query_max_events=query_max_events,
        )

        self.register_blueprint(root)
        self.register_blueprint(rest.blueprint)
        self.register_blueprint(get_custom_static_blueprint(custom_static))


class CustomJSONProvider(flask.json.provider.DefaultJSONProvider):
    # encoding/decoding of datetime as iso8601 strings
    # encoding of timedelta as second floats
    def default(self, obj, *args, **kwargs):
        try:
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, timedelta):
                return obj.total_seconds()
        except TypeError:
            pass
        return super().default(obj)

    def dumps(self, obj: Any, **kwargs: Any) -> str:
        kwargs["allow_nan"] = False
        try:
            dumped = super().dumps(obj, **kwargs)
        except ValueError:  # NaN or Infinity
            obj = null_nonfinite(obj)
            dumped = super().dumps(obj, **kwargs)
        if not may_hold_surrogate(dumped):
            return dumped
        return super().dumps(repair_surrogates(obj), **kwargs)


@root.route("/")
def static_root():
    try:
        return current_app.send_static_file("index.html")
    except (NotFound, OSError) as e:
        logger.error(
            "The web interface can't be shown: "
            f"no readable index.html in {current_app.static_folder} ({type(e).__name__})"
        )
        return MISSING_WEBUI_HTML, 503


@root.route("/css/<path:path>")
def static_css(path):
    return send_from_directory(static_folder + "/css", path)


@root.route("/js/<path:path>")
def static_js(path):
    return send_from_directory(static_folder + "/js", path)


def _config_cors(cors_origins: List[str], testing: bool):
    # Work on a copy: appending the defaults below to the caller's list would
    # leak them into the next app built from the same list.
    cors_origins = list(cors_origins)
    if cors_origins:
        logger.warning(
            "Running with additional allowed CORS origins specified through config "
            "or CLI argument (could be a security risk): {}".format(cors_origins)
        )

    if testing:
        # Used for development of aw-webui
        cors_origins.append("http://127.0.0.1:27180/*")

    # Capture user-configured origins before appending the built-in wildcard.
    # extension_cors uses this list to exempt explicit opt-ins from scope narrowing.
    user_origins = list(cors_origins)
    # /api/0/import checks Origin against these itself (see rest.py).
    current_app.config["AW_CORS_USER_ORIGINS"] = user_origins

    # TODO: This could probably be more specific
    #       See https://github.com/ActivityWatch/aw-server/pull/43#issuecomment-386888769
    cors_origins.append("moz-extension://*")

    # See: https://flask-cors.readthedocs.org/en/latest/
    CORS(current_app, resources={r"/api/*": {"origins": cors_origins}})

    # Narrow the moz-extension wildcard to only the endpoints aw-watcher-web needs.
    # See aw_server/extension_cors.py and ActivityWatch/aw-server-rust#637.
    extension_cors.register(current_app._get_current_object(), user_origins)


def _bind_without_name_lookup(server: BaseWSGIServer) -> None:
    """
    Bind the port without asking for the name of the address.

    http.server.HTTPServer looks that name up when it binds (socket.getfqdn). Nothing
    here uses it, and on macOS the answer can take 35 seconds. Until then the server
    doesn't listen, and the web interface can't be opened.
    """
    socketserver.TCPServer.server_bind(server)
    host, port = server.server_address[:2]
    server.server_name, server.server_port = str(host), port


BaseWSGIServer.server_bind = _bind_without_name_lookup  # type: ignore[assignment,method-assign]


# Only to be called from aw_server.main function!
def _start(
    storage_method,
    host: str,
    port: int,
    testing: bool = False,
    cors_origins: Optional[List[str]] = None,
    custom_static: Optional[Dict[str, str]] = None,
    query_cache: bool = True,
    api_key: str = "",
    query_max_events: int = DEFAULT_QUERY_MAX_EVENTS,
):
    app = AWFlask(
        host,
        testing=testing,
        storage_method=storage_method,
        cors_origins=cors_origins,
        custom_static=custom_static,
        query_cache=query_cache,
        api_key=api_key,
        query_max_events=query_max_events,
    )
    try:
        app.run(
            debug=testing,
            host=host,
            port=port,
            request_handler=FlaskLogHandler,
            use_reloader=False,
            threaded=True,
        )
    except SystemExit as e:
        # werkzeug handles bind failures itself: it prints the error to stderr
        # and calls sys.exit(1). aw-qt spawns modules without a console, so that
        # message is lost; log the likely cause before the process exits.
        if e.code not in (None, 0):
            logger.error(
                f"Server failed to start: could not bind to {host}:{port}. "
                "The port may be in use by another program, or blocked by the "
                "operating system."
            )
            if sys.platform == "win32":
                logger.error(
                    "On Windows this is often caused by Hyper-V/WSL reserving a "
                    "range of ports. Check with `netsh interface ipv4 show "
                    "excludedportrange protocol=tcp`. To reserve the port for "
                    f"ActivityWatch, run `net stop winnat`, `netsh interface ipv4 "
                    f"add excludedportrange protocol=tcp startport={port} "
                    "numberofports=1`, then `net start winnat` as administrator."
                )
        raise
    except OSError as e:
        logger.exception(e)
        raise e
