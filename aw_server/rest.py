import json
import math
import re
import select
import socket
import traceback
from datetime import datetime
from functools import wraps
from threading import Lock
from typing import Any, Callable, Dict, Optional, Tuple, TypeVar
from urllib.parse import urlsplit

import iso8601
from aw_core import schema
from aw_core.models import Event
from aw_query.exceptions import QueryException
from flask import (
    Blueprint,
    Response,
    current_app,
    jsonify,
    request,
    stream_with_context,
)
from flask_restx import Api, Resource, fields
from werkzeug.exceptions import RequestEntityTooLarge

from . import logger
from .api import ImportRollbackError, ServerAPI
from .csv_export import content_disposition
from .exceptions import BadRequest, QueryAbandoned
from .extension_cors import _matches_configured_origin
from .surrogates import repair_surrogates

T = TypeVar("T")


def host_header_check(f):
    """
    Protects against DNS rebinding attacks (see https://github.com/ActivityWatch/activitywatch/security/advisories/GHSA-v9fg-6g9j-h4x4)

    Some discussion in Syncthing how they do it: https://github.com/syncthing/syncthing/issues/4819
    """

    @wraps(f)
    def decorator(*args, **kwargs):
        server_host = current_app.config["HOST"]
        req_host = request.headers.get("host", None)
        if server_host == "0.0.0.0":
            logger.warning(
                "Server is listening on 0.0.0.0, host header check is disabled (potential security issue)."
            )
        elif req_host is None:
            return {"message": "host header is missing"}, 400
        else:
            try:
                # Host is an authority: IPv6 literals use brackets, optionally
                # followed by a port. Splitting on ':' truncates them to '['.
                authority = urlsplit("//" + req_host)
                # urlsplit accepts empty ports and discards empty query or
                # fragment delimiters. Require a complete Host authority too.
                valid = (
                    re.fullmatch(
                        r"(?:\[[^\[\]\s/?#@]+\]|[^\s:/?#@\[\]]+)(?::[0-9]+)?",
                        req_host,
                    )
                    is not None
                    and authority.hostname
                    in ["localhost", "127.0.0.1", "::1", server_host.lower()]
                    and authority.username is None
                    and authority.password is None
                    and not authority.path
                    and not authority.query
                    and not authority.fragment
                )
                # Validate the optional port too (including unbracketed IPv6).
                authority.port
            except ValueError:
                valid = False
            if not valid:
                return {"message": f"host header is invalid (was {req_host})"}, 400
        return f(*args, **kwargs)

    return decorator


blueprint = Blueprint("api", __name__, url_prefix="/api")
api = Api(blueprint, doc="/", decorators=[host_header_check])


# Loads event and bucket schema from JSONSchema in aw_core
event = api.schema_model("Event", schema.get_json_schema("event"))
bucket = api.schema_model("Bucket", schema.get_json_schema("bucket"))
buckets_export = api.schema_model("Export", schema.get_json_schema("export"))

# TODO: Construct all the models from JSONSchema?
#       A downside to contructing from JSONSchema: flask-restplus does not have marshalling support

info = api.model(
    "Info",
    {
        "hostname": fields.String(),
        "version": fields.String(),
        "testing": fields.Boolean(),
        "device_id": fields.String(),
        "profile": fields.String(),
    },
)

create_bucket = api.model(
    "CreateBucket",
    {
        "client": fields.String(required=True),
        "type": fields.String(required=True),
        "hostname": fields.String(required=True),
        "created": fields.String(required=False),
        "data": fields.Raw(required=False),
    },
)

update_bucket = api.model(
    "UpdateBucket",
    {
        "client": fields.String(required=False),
        "type": fields.String(required=False),
        "hostname": fields.String(required=False),
        "data": fields.String(required=False),
    },
)

query = api.model(
    "Query",
    {
        "timeperiods": fields.List(
            fields.String, required=True, description="List of periods to query"
        ),
        "query": fields.List(
            fields.String, required=True, description="String list of query statements"
        ),
        "cache": fields.Boolean(
            required=False,
            description="Set to false to bypass the cache for finished past periods",
        ),
    },
)


def _parse_arg(args, name: str, parse: Callable[[str], T]) -> Optional[T]:
    """Parse an optional query parameter, raising BadRequest on malformed input."""
    if name not in args:
        return None
    try:
        return parse(args[name])
    except ValueError as e:
        raise BadRequest("InvalidParameter", f"Invalid value for parameter {name}: {e}")


def _validate_event_data(value: object) -> None:
    """Reject numbers that would make the stored event invalid JSON on read."""
    if isinstance(value, float) and not math.isfinite(value):
        raise BadRequest("InvalidEvent", "Numbers in event data must be finite")
    if isinstance(value, dict):
        for item in value.values():
            _validate_event_data(item)
    elif isinstance(value, list):
        for item in value:
            _validate_event_data(item)


def _parse_event(data) -> Event:
    """Construct an Event from client JSON, raising BadRequest on malformed input."""
    if not isinstance(data, dict):
        raise BadRequest("InvalidEvent", "Event must be a JSON object")
    timestamp = data.get("timestamp")
    if timestamp is not None and not isinstance(timestamp, str):
        raise BadRequest("InvalidEvent", "Event timestamp must be a string or null")
    event_id = data.get("id")
    if event_id is not None:
        # bool subclasses int and floats are silently coerced by Peewee, so
        # require a real integer before checking the SQLite int64 range.
        if isinstance(event_id, bool) or not isinstance(event_id, int):
            raise BadRequest("InvalidEvent", "Event id must be an integer or null")
        if not -(2**63) <= event_id <= 2**63 - 1:
            raise BadRequest(
                "InvalidEvent", "Event id is outside the SQLite int64 range"
            )
    try:
        _validate_event_data(data.get("data"))
        return Event(**repair_surrogates(data))
    except (ValueError, TypeError) as e:
        raise BadRequest("InvalidEvent", f"Invalid event: {e}")


def copy_doc(api_method):
    """Decorator that copies another functions docstring to the decorated function.
    Used to copy the docstrings in ServerAPI over to the flask-restplus Resources.
    (The copied docstrings are then used by flask-restplus/swagger)"""

    def decorator(f):
        f.__doc__ = api_method.__doc__
        return f

    return decorator


# SERVER INFO


@api.route("/0/info")
class InfoResource(Resource):
    @api.marshal_with(info)
    @copy_doc(ServerAPI.get_info)
    def get(self) -> Dict[str, Dict]:
        return current_app.api.get_info()


# BUCKETS


@api.route("/0/buckets/")
class BucketsResource(Resource):
    # TODO: Add response marshalling/validation
    @copy_doc(ServerAPI.get_buckets)
    def get(self) -> Dict[str, Dict]:
        return current_app.api.get_buckets()


@api.route("/0/buckets/<string:bucket_id>")
class BucketResource(Resource):
    @api.doc(model=bucket)
    @copy_doc(ServerAPI.get_bucket_metadata)
    def get(self, bucket_id):
        return current_app.api.get_bucket_metadata(bucket_id)

    @api.expect(create_bucket)
    @copy_doc(ServerAPI.create_bucket)
    def post(self, bucket_id):
        data = request.get_json()
        if not isinstance(data, dict):
            raise BadRequest("InvalidBucket", "Bucket must be a JSON object")
        missing = [k for k in ("type", "client", "hostname") if k not in data]
        if missing:
            raise BadRequest(
                "MissingParameter",
                f"Missing required field(s): {', '.join(missing)}",
            )
        # Optional, like aw-server-rust: aw-sync sets created and data
        # ($aw.sync.origin) on the buckets it pulls.
        bucket_data = data.get("data")
        if bucket_data is not None and not isinstance(bucket_data, dict):
            raise BadRequest("InvalidData", "Bucket data must be an object")
        try:
            created = (
                iso8601.parse_date(data["created"])
                if data.get("created") is not None
                else None
            )
        except iso8601.ParseError as e:
            raise BadRequest("InvalidCreated", str(e))
        bucket_created = current_app.api.create_bucket(
            bucket_id,
            event_type=data["type"],
            client=data["client"],
            hostname=data["hostname"],
            created=created,
            data=bucket_data,
        )
        if bucket_created:
            return {}, 200
        else:
            return {}, 304

    @api.expect(update_bucket)
    @copy_doc(ServerAPI.update_bucket)
    def put(self, bucket_id):
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return {"message": "Request body must be a JSON object"}, 400
        current_app.api.update_bucket(
            bucket_id,
            event_type=data.get("type"),
            client=data.get("client"),
            hostname=data.get("hostname"),
            data=data.get("data"),
        )
        return {}, 200

    @copy_doc(ServerAPI.delete_bucket)
    @api.param(
        "force",
        "Ignored. Accepted for compatibility with clients that still send ?force=1",
    )
    def delete(self, bucket_id):
        current_app.api.delete_bucket(bucket_id)
        return {}, 200


# EVENTS


@api.route("/0/buckets/<string:bucket_id>/events")
class EventsResource(Resource):
    # For some reason this doesn't work with the JSONSchema variant
    # Marshalling doesn't work with JSONSchema events
    # @api.marshal_list_with(event)
    @api.doc(model=event)
    @api.param("limit", "the maximum number of requests to get")
    @api.param("start", "Start date of events")
    @api.param("end", "End date of events")
    @copy_doc(ServerAPI.get_events)
    def get(self, bucket_id):
        args = request.args
        limit = _parse_arg(args, "limit", int)
        if limit is None:
            limit = -1
        start = _parse_arg(args, "start", iso8601.parse_date)
        end = _parse_arg(args, "end", iso8601.parse_date)

        events = current_app.api.get_events(
            bucket_id, limit=limit, start=start, end=end
        )
        return events, 200

    # TODO: How to tell expect that it could be a list of events? Until then we can't use validate.
    @api.expect(event)
    @copy_doc(ServerAPI.create_events)
    def post(self, bucket_id):
        data = request.get_json()
        logger.debug(
            "Received post request for event in bucket '%s' and data: %s",
            bucket_id,
            data,
        )

        if isinstance(data, dict):
            events = [_parse_event(data)]
        elif isinstance(data, list):
            events = [_parse_event(e) for e in data]
        else:
            raise BadRequest("Invalid POST data", "")

        try:
            events = current_app.api.create_events(bucket_id, events)
        except ValueError as e:
            raise BadRequest("InvalidEvent", f"Invalid event: {e}") from e
        return [e.to_json_dict() for e in events], 200


@api.route("/0/buckets/<string:bucket_id>/events/count")
class EventCountResource(Resource):
    @api.doc(model=fields.Integer)
    @api.param("start", "Start date of eventcount")
    @api.param("end", "End date of eventcount")
    @copy_doc(ServerAPI.get_eventcount)
    def get(self, bucket_id):
        args = request.args
        start = _parse_arg(args, "start", iso8601.parse_date)
        end = _parse_arg(args, "end", iso8601.parse_date)

        events = current_app.api.get_eventcount(bucket_id, start=start, end=end)
        return events, 200


# Each id is one datastore round-trip under the write lock, so an unbounded
# list would let one request stall all event writes. Matches aw-server-rust.
MAX_BULK_DELETE_IDS = 10_000


@api.route("/0/buckets/<string:bucket_id>/events/delete")
class EventsDeleteResource(Resource):
    @copy_doc(ServerAPI.delete_events)
    def post(self, bucket_id: str):
        data = request.get_json(silent=True)
        ids = data.get("ids") if isinstance(data, dict) else None
        if not isinstance(ids, list) or not all(
            isinstance(i, int)
            and not isinstance(i, bool)
            and 0 <= i <= 9223372036854775807  # non-negative, within SQLite int64 range
            for i in ids
        ):
            raise BadRequest(
                "InvalidBody", 'Body must be {"ids": [...]} with integer ids'
            )
        if len(ids) > MAX_BULK_DELETE_IDS:
            raise RequestEntityTooLarge(
                f"Too many ids in bulk delete request: {len(ids)} "
                f"(max {MAX_BULK_DELETE_IDS})"
            )
        return current_app.api.delete_events(bucket_id, ids), 200


@api.route("/0/buckets/<string:bucket_id>/events/<int:event_id>")
class EventResource(Resource):
    @api.doc(model=event)
    @copy_doc(ServerAPI.get_event)
    def get(self, bucket_id: str, event_id: int):
        logger.debug(
            "Received get request for event with id '%s' in bucket '%s'",
            event_id,
            bucket_id,
        )
        event = current_app.api.get_event(bucket_id, event_id)
        if event:
            return event, 200
        else:
            return None, 404

    @copy_doc(ServerAPI.delete_event)
    def delete(self, bucket_id: str, event_id: int):
        logger.debug(
            "Received delete request for event with id '%s' in bucket '%s'",
            event_id,
            bucket_id,
        )
        success = current_app.api.delete_event(bucket_id, event_id)
        return {"success": success}, 200


@api.route("/0/buckets/<string:bucket_id>/heartbeat")
class HeartbeatResource(Resource):
    # Class-level lock shared across all instances.
    # Flask-RESTX creates a new Resource instance per request, so an
    # instance-level lock would provide no mutual exclusion.
    lock = Lock()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    @api.expect(event, validate=True)
    @api.param(
        "pulsetime", "Largest timewindow allowed between heartbeats for them to merge"
    )
    @copy_doc(ServerAPI.heartbeat)
    def post(self, bucket_id):
        heartbeat = _parse_event(request.get_json())

        pulsetime = _parse_arg(request.args, "pulsetime", float)
        if pulsetime is None:
            raise BadRequest("MissingParameter", "Missing required parameter pulsetime")
        if not math.isfinite(pulsetime):
            raise BadRequest("InvalidParameter", "Parameter pulsetime must be finite")

        # This lock is meant to ensure that only one heartbeat is processed at a time,
        # as the heartbeat function is not thread-safe.
        # This should maybe be moved into the api.py file instead (but would be very messy).
        acquired = self.lock.acquire(timeout=10)
        if not acquired:
            logger.warning(
                "Heartbeat lock could not be acquired within timeout, rejecting request."
            )
            return {"message": "Server busy, try again later"}, 503
        try:
            event = current_app.api.heartbeat(bucket_id, heartbeat, pulsetime)
        except ValueError as e:
            raise BadRequest("InvalidEvent", f"Invalid event: {e}") from e
        finally:
            self.lock.release()
        return event.to_json_dict(), 200


# QUERY


def _client_disconnected(environ) -> bool:
    """Whether the client closed the connection this request came in on.

    The request body has been read by now, so a readable socket without data
    means the client hung up. Answers False whenever that can't be determined
    (e.g. under another WSGI server), so the request just runs to completion.
    """
    sock = environ.get("werkzeug.socket")
    if sock is None:
        return False
    try:
        readable, _, _ = select.select([sock], [], [], 0)
        return bool(readable) and sock.recv(1, socket.MSG_PEEK) == b""
    except ConnectionError:
        return True
    except (OSError, ValueError):  # e.g. a descriptor too large for select
        return False


@api.route("/0/query/")
class QueryResource(Resource):
    # TODO Docs
    @api.expect(query, validate=True)
    @api.param("name", "Name of the query")
    @api.param(
        "cache",
        "Set to false to bypass the server-side cache of results for finished past periods"
        " (also accepted as a boolean `cache` field in the body). Default: true.",
    )
    def post(self):
        name = ""
        if "name" in request.args:
            name = request.args["name"]
        query = request.get_json()
        cache = request.args.get("cache", "true").lower() not in ("false", "0", "no")
        if query.get("cache") is False:
            cache = False
        try:
            result = current_app.api.query2(
                name,
                query["query"],
                query["timeperiods"],
                cache,
                is_abandoned=lambda: _client_disconnected(request.environ),
            )
            return jsonify(result)
        except QueryAbandoned as e:
            logger.info(f"Query stopped, the client disconnected: {e}")
            return {"message": "Client disconnected"}, 499  # nobody reads this
        except QueryException as qe:
            traceback.print_exc()
            return {"type": type(qe).__name__, "message": str(qe)}, 400


# EXPORT AND IMPORT


def _export_range() -> Tuple[Optional[datetime], Optional[datetime]]:
    """The `start` and `end` of an export request, None where not given."""
    args = request.args
    try:
        start = iso8601.parse_date(args["start"]) if "start" in args else None
        end = iso8601.parse_date(args["end"]) if "end" in args else None
    except iso8601.ParseError as e:
        raise BadRequest("InvalidParameter", str(e))
    return start, end


@api.route("/0/export")
class ExportAllResource(Resource):
    @api.doc(model=buckets_export)
    @api.param("start", "Start date of events")
    @api.param("end", "End date of events")
    @copy_doc(ServerAPI.export_all)
    def get(self):
        start, end = _export_range()
        response = Response(
            stream_with_context(
                current_app.api.stream_export(start=start, end=end),
            ),
            mimetype="application/json",
        )
        filename = "aw-buckets-export.json"
        response.headers["Content-Disposition"] = content_disposition(filename)
        return response


# TODO: Perhaps we don't need this, could be done with a query argument to /0/export instead
@api.route("/0/buckets/<string:bucket_id>/export")
class BucketExportResource(Resource):
    @api.doc(model=buckets_export)
    @api.param("start", "Start date of events")
    @api.param("end", "End date of events")
    @copy_doc(ServerAPI.export_bucket)
    def get(self, bucket_id):
        start, end = _export_range()
        response = Response(
            stream_with_context(current_app.api.stream_export(bucket_id, start, end)),
            mimetype="application/json",
        )
        filename = "aw-bucket-export_{}.json".format(bucket_id)
        response.headers["Content-Disposition"] = content_disposition(filename)
        return response


@api.route("/0/buckets/<string:bucket_id>/export/csv")
class BucketExportCsvResource(Resource):
    @api.param("limit", "the maximum number of events to export")
    @api.param("start", "Start date of events")
    @api.param("end", "End date of events")
    @copy_doc(ServerAPI.export_bucket_csv)
    def get(self, bucket_id):
        args = request.args
        try:
            limit = int(args["limit"]) if "limit" in args else -1
        except ValueError as e:
            raise BadRequest("InvalidParameter", str(e))
        start, end = _export_range()
        rows = current_app.api.export_bucket_csv(
            bucket_id, limit=limit, start=start, end=end
        )
        response = Response(stream_with_context(rows), mimetype="text/csv")
        response.headers["Content-Disposition"] = content_disposition(
            f"aw-events-export-{bucket_id}.csv"
        )
        return response


def _import_origin_allowed(origin: str) -> bool:
    """Same-origin (the bundled web UI) or an origin the user configured.

    Same-origin means scheme, host and port all match the request, as browsers
    define an origin. Behind a reverse proxy (for example one terminating TLS),
    the browser sends the public ``Origin: https://aw.example.com`` while the
    request arrives over plain HTTP with a local Host (the server's host check
    refuses others), so the import is refused. Add the public origin to
    ``cors_origins``. Forwarded headers are deliberately not trusted here: any
    client can set them.
    """
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme == request.scheme and parts.netloc.lower() == request.host.lower():
        return True
    return any(
        # Flask-CORS treats "*" as every origin; honour the same opt-in here.
        pattern == "*" or _matches_configured_origin(origin, pattern)
        for pattern in current_app.config.get("AW_CORS_USER_ORIGINS", [])
    )


@api.route("/0/import")
class ImportAllResource(Resource):
    @api.expect(buckets_export)
    @copy_doc(ServerAPI.import_all)
    def post(self):
        # A multipart upload is a CORS "simple request", sent without a
        # preflight, so CORS alone would let any web page import data.
        origin = request.headers.get("Origin")
        if origin is not None and not _import_origin_allowed(origin):
            safe_origin = origin.replace("\r", "").replace("\n", "")
            logger.warning(f"Rejected import from cross-site origin {safe_origin!r}")
            return {"message": f"Import from origin {origin!r} is not allowed"}, 403
        try:
            # If import comes from a form in the web-ui
            if len(request.files) > 0:
                # web-ui form only allows one file, but technically it's possible to
                # upload multiple files at the same time
                # Import every file as one batch, so a failure rolls back all of them.
                buckets = {}
                for filename, f in request.files.items(multi=True):
                    file_buckets = json.loads(f.stream.read())["buckets"]
                    if not isinstance(file_buckets, dict):
                        raise ValueError(
                            "'buckets' must be an object mapping bucket IDs to buckets"
                        )
                    for key, bucket in file_buckets.items():
                        if key in buckets:
                            raise ValueError(
                                f"Bucket '{key}' appears in more than one uploaded file."
                            )
                        buckets[key] = bucket
                current_app.api.import_all(buckets)
            # Normal import from body
            else:
                buckets = request.get_json()["buckets"]
                current_app.api.import_all(buckets)
        except ImportRollbackError as e:
            # The import failed *and* rollback could not remove some created
            # buckets: they are still stored, so a retry would be rejected as a
            # duplicate. This is a server-side failure, but the message names the
            # buckets to clean up before retrying.
            logger.error(f"Import failed with incomplete rollback: {e!r}")
            return {"message": str(e)}, 500
        except (KeyError, TypeError, ValueError) as e:
            # Malformed export or a bucket that already exists: the client's
            # fault, so a 400 with a message instead of a traceback.
            logger.warning(f"Import failed: {e!r}")
            reason = f"missing field {e}" if isinstance(e, KeyError) else str(e)
            return {"message": f"Import failed: {reason}"}, 400
        return {"message": "Import successful"}, 200


# LOGGING


@api.route("/0/log")
class LogResource(Resource):
    @copy_doc(ServerAPI.get_log)
    def get(self):
        return current_app.api.get_log(), 200


# SETTINGS


def _settings_for_response(key: str, data: Any) -> Any:
    # A setting's value is free-form data, so field names that clash once
    # repaired are renamed instead of failing the read. The names of the
    # settings themselves (the listing) are identifiers and stay strict.
    if key:
        return repair_surrogates(data, rename_collisions=True, in_data=True)
    if isinstance(data, dict):
        return {
            k: repair_surrogates(v, rename_collisions=True, in_data=True)
            for k, v in data.items()
        }
    return data


@api.route("/0/settings", defaults={"key": ""})
@api.route("/0/settings/<string:key>")
class SettingsResource(Resource):
    def get(self, key: str):
        data = current_app.api.get_setting(key)
        return jsonify(_settings_for_response(key, data))

    def post(self, key: str):
        if not key:
            raise BadRequest("MissingParameter", "Missing required parameter key")
        try:
            data = current_app.api.set_setting(key, request.get_json())
        except OSError as e:
            # Only I/O failures get this response; validation errors still propagate.
            path = str(current_app.api.settings.config_file)
            reason = e.strerror or str(e)
            logger.error(
                f"Unable to save settings to {path}: {reason} (errno {e.errno})"
            )
            return {
                "message": f"Unable to save settings to {path}: {reason}",
                "path": path,
                "errno": e.errno,
            }, 500
        return _settings_for_response(key, data)
