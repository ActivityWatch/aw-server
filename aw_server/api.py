import copy
import functools
import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from socket import gethostname
from contextlib import closing, contextmanager
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Set,
    Tuple,
)
from uuid import uuid4

import iso8601
from aw_core.dirs import get_data_dir
from aw_core.log import get_log_file_path
from aw_core.models import Event
from aw_query import query2
from aw_query.exceptions import QueryException
from aw_transform import heartbeat_merge

from .__about__ import __version__
from .csv_export import events_to_csv
from .exceptions import BadRequest, NotFound, QueryAbandoned
from .privacy_filter import SETTING_KEY as PRIVACY_FILTERS_KEY
from .privacy_filter import PrivacyFilter
from .profile import profile_from_env
from .query_cache import QueryCache, event_range
from .query_turns import LONG_PERIOD, QueryTurns
from .settings import Settings
from .surrogates import SurrogateSafeJSONEncoder, repair_surrogates

logger = logging.getLogger(__name__)


class ImportRollbackError(RuntimeError):
    """An import failed and rollback could not undo it for every bucket.

    A distinct type so the REST layer can return the bucket IDs to the client:
    those buckets still hold a part of the import.
    """


class InvalidEventError(ValueError):
    """The datastore refused an event a client sent.

    Only this is a client error. Any other ValueError during a write can come from
    reading a stored event that is damaged, and a watcher answered with 400 for
    that would drop its event instead of sending it again.
    """


@contextmanager
def _rejecting_invalid_events() -> Iterator[None]:
    """Mark a ValueError from storing an event as the client's error."""
    try:
        yield
    except ValueError as e:
        raise InvalidEventError(str(e)) from e


def get_device_id() -> str:
    path = Path(get_data_dir("aw-server")) / "device_id"
    if path.exists():
        with open(path) as f:
            return f.read()
    else:
        uuid = str(uuid4())
        with open(path, "w") as f:
            f.write(uuid)
        return uuid


def _parse_events(events: List[Any]) -> List[Event]:
    """Events of an import, without the ids they had in another database."""
    parsed = []
    for event in events:
        if not isinstance(event, dict):  # An Event is a dict too
            raise TypeError("Event must be an object")
        ts = event.get("timestamp")
        # datetime is what this Python-level API accepts for `created`
        # and what Event(**e) parses natively; JSON payloads cannot
        # carry one, so only the other JSON types are a client error.
        if ts is not None and not isinstance(ts, (str, datetime)):
            raise ValueError(
                "Event timestamp must be a string, datetime or null, "
                f"not {type(ts).__name__!r}"
            )
        parsed.append(Event(**{k: v for k, v in event.items() if k != "id"}))
    return parsed


def _event_key(event: Event) -> Tuple[datetime, str]:
    return event.timestamp, json.dumps(event.data, sort_keys=True)


def check_bucket_exists(f):
    @functools.wraps(f)
    def g(self, bucket_id, *args, **kwargs):
        # Datastore caches bucket handles and invalidates them on deletion.
        # Reuse that lookup instead of loading every bucket's metadata per call.
        try:
            self.db[bucket_id]
        except KeyError:
            raise NotFound(
                "NoSuchBucket", f"There's no bucket named {bucket_id}"
            ) from None
        return f(self, bucket_id, *args, **kwargs)

    return g


def _serialized(f):
    """Run a write under the API's write lock, so reading an event's old range,
    the write, and the cache invalidation can't interleave with another write
    (see query_cache.py). SQLite serializes writes anyway."""

    @functools.wraps(f)
    def g(self, *args, **kwargs):
        with self._write_lock:
            return f(self, *args, **kwargs)

    return g


# Most events one query timeperiod may load from storage (#187). A loaded and
# transformed event costs roughly 1.3 KB of Python memory, so this bounds one
# period to about 1.3 GB instead of letting an "All time" query grow until the
# machine swaps and heartbeats stall. 0 disables the limit.
DEFAULT_QUERY_MAX_EVENTS = 1_000_000


class _EventBudget:
    """Datastore view handed to query2 that refuses to load more than
    ``max_events`` events across the ``query_bucket`` calls of one timeperiod.

    The check counts matching rows before fetching them, so an oversized
    query fails fast with a QueryException (HTTP 400) instead of first
    materializing millions of events. 0 disables the limit.

    ``check_abandoned`` is called before each fetch, and raises to stop the
    query when nobody is waiting for the result anymore.
    """

    def __init__(
        self, db, max_events: int, period, check_abandoned: Callable[[], None]
    ) -> None:
        self._db = db
        self.max_events = max_events
        self._period = period
        self.check_abandoned = check_abandoned
        self._loaded = 0

    def __getattr__(self, name):
        return getattr(self._db, name)

    def __getitem__(self, bucket_id: str):
        return _BudgetedBucket(self, self._db[bucket_id], bucket_id)

    def charge(self, bucket_id: str, count: int) -> None:
        if self._loaded + count > self.max_events:
            start, end = self._period
            raise QueryException(
                f"Query would load {self._loaded + count} events (bucket "
                f"'{bucket_id}' alone has {count} in {start.isoformat()}/"
                f"{end.isoformat()}), more than the server limit of "
                f"{self.max_events} per timeperiod. Split the query into "
                "shorter timeperiods, or raise query_max_events in the "
                "aw-server config."
            )
        self._loaded += count


class _BudgetedBucket:
    def __init__(self, budget: _EventBudget, bucket, bucket_id: str) -> None:
        self._budget = budget
        self._bucket = bucket
        self._bucket_id = bucket_id

    def __getattr__(self, name):
        return getattr(self._bucket, name)

    def get(self, limit: int = -1, starttime=None, endtime=None):
        self._budget.check_abandoned()
        if self._budget.max_events > 0:
            count = self._bucket.get_eventcount(starttime=starttime, endtime=endtime)
            if 0 <= limit < count:
                count = limit
            self._budget.charge(self._bucket_id, count)
        return self._bucket.get(limit=limit, starttime=starttime, endtime=endtime)


def _forget_last_event(f):
    """Drop the cached heartbeat state for the bucket before a non-heartbeat
    write, so a later heartbeat re-reads the stored last event instead of
    merging into (and replacing by ID) a stale one. Use under _serialized."""

    @functools.wraps(f)
    def g(self, bucket_id, *args, **kwargs):
        self.last_event.pop(bucket_id, None)
        return f(self, bucket_id, *args, **kwargs)

    return g


def _repairs_to(stored: dict, incoming: dict) -> bool:
    try:
        return repair_surrogates(stored) == incoming
    except ValueError:  # keys collide after repair: not the same data
        return False


class ServerAPI:
    def __init__(
        self,
        db,
        testing,
        query_cache: bool = True,
        query_max_events: int = DEFAULT_QUERY_MAX_EVENTS,
    ) -> None:
        self.db = db
        self.settings = Settings(testing)
        self.privacy_filter = PrivacyFilter(self.settings.get(PRIVACY_FILTERS_KEY))
        self.testing = testing
        self.profile = profile_from_env(testing=testing)
        self.last_event = {}  # type: dict
        # Buckets whose latest heartbeat was dropped by a privacy filter. Not in
        # last_event, which other calls clear (watchers create their bucket again
        # whenever they reconnect).
        self.dropped_heartbeat: Set[str] = set()
        # Every write below must invalidate the cache (see query_cache.py).
        self.query_cache: Optional[QueryCache] = QueryCache() if query_cache else None
        self._write_lock = threading.RLock()
        self._query_turns = QueryTurns()
        self.query_max_events = query_max_events

    def _invalidate(self, ranges) -> None:
        if self.query_cache:
            self.query_cache.invalidate(ranges)

    def _invalidate_all(self) -> None:
        if self.query_cache:
            self.query_cache.clear()

    def get_info(self) -> Dict[str, Any]:
        """Get server info"""
        payload = {
            "hostname": gethostname(),
            "version": __version__,
            "testing": self.testing,
            "device_id": get_device_id(),
            "profile": self.profile,
        }
        return payload

    def get_buckets(self) -> Dict[str, Dict]:
        """Get dict {bucket_name: Bucket} of all buckets"""
        logger.debug("Received get request for buckets")
        return self.db.buckets(include_last_updated=True)

    @check_bucket_exists
    def get_bucket_metadata(self, bucket_id: str) -> Dict[str, Any]:
        """Get metadata about bucket."""
        bucket = self.db[bucket_id]
        return bucket.metadata()

    @check_bucket_exists
    def export_bucket(self, bucket_id: str) -> Dict[str, Any]:
        """Export a bucket to a dataformat consistent across versions, including all events in it."""
        bucket = self.get_bucket_metadata(bucket_id)
        bucket["events"] = self.get_events(bucket_id, limit=-1)
        # Scrub event IDs
        for event in bucket["events"]:
            del event["id"]
        return bucket

    @check_bucket_exists
    def export_bucket_csv(
        self,
        bucket_id: str,
        limit: int = -1,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> Iterator[str]:
        """Export events in a bucket as CSV rows, newest first."""
        # Fetch before returning the generator, so errors surface before the response starts
        return events_to_csv(self.db[bucket_id].get(limit, start, end))

    def export_all(self) -> Dict[str, Any]:
        """Exports all buckets and their events to a format consistent across versions"""
        buckets = self.db.buckets()
        exported_buckets = {}
        for bid in buckets.keys():
            exported_buckets[bid] = self.export_bucket(bid)
        return exported_buckets

    def stream_export(
        self,
        bucket_id: Optional[str] = None,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> Iterator[str]:
        """Stream one bucket, or all of them, as JSON.

        With `start` or `end`, the events are those `get_events` returns for that
        range: the ones overlapping it, which only the peewee storage (the
        default) also cuts to it.
        """

        # Validate before returning the generator so a missing bucket is a 404,
        # not an exception after the HTTP response has started.
        if bucket_id is not None:
            buckets = {bucket_id: self.get_bucket_metadata(bucket_id)}
        else:
            buckets = self.db.buckets()

        # Each ID is streamed separately below, so the encoder cannot detect
        # collisions between siblings. Validate just the keys before starting
        # the response; keep original IDs for datastore lookups.
        try:
            repair_surrogates(dict.fromkeys(buckets))
        except ValueError as e:
            raise BadRequest("InvalidExport", str(e)) from e

        def events_of(bid: str) -> Iterator[Event]:
            if start is None and end is None:
                yield from self.db[bid].iter_events()
            else:
                yield from self.db[bid].get(-1, start, end)

        def generate():
            yield '{"buckets":{'
            for index, (bid, metadata) in enumerate(buckets.items()):
                if index:
                    yield ","
                yield json.dumps(bid, cls=SurrogateSafeJSONEncoder) + ":"
                yield json.dumps(metadata, cls=SurrogateSafeJSONEncoder)[
                    :-1
                ] + ',"events":['
                with closing(events_of(bid)) as events:
                    for event_index, event in enumerate(events):
                        if event_index:
                            yield ","
                        payload = event.to_json_dict()
                        payload.pop("id", None)
                        yield json.dumps(payload, cls=SurrogateSafeJSONEncoder)
                yield "]}"
            yield "}}"

        def buffered():
            # Avoid a socket write for every separator/small event while retaining
            # only a bounded batch (plus the largest individual event).
            with closing(generate()) as fragments:
                batch = []
                size = 0
                for fragment in fragments:
                    batch.append(fragment)
                    size += len(fragment)
                    if size >= 64 * 1024:
                        yield "".join(batch)
                        batch = []
                        size = 0
                if batch:
                    yield "".join(batch)

        return buffered()

    def _import_bucket(self, bucket_data: Any, undo: Dict[str, Callable[[], None]]):
        """Import a new bucket, adding to ``undo`` how to take it back."""
        bucket_id = bucket_data["id"]
        self.last_event.pop(bucket_id, None)
        logger.info(f"Importing bucket {bucket_id}")

        undo[bucket_id] = lambda: self._delete_if_exists(bucket_id)
        try:
            self.db.create_bucket(
                bucket_id,
                type=bucket_data["type"],
                client=bucket_data["client"],
                hostname=bucket_data["hostname"],
                created=(
                    bucket_data["created"]
                    if isinstance(bucket_data["created"], datetime)
                    else iso8601.parse_date(bucket_data["created"])
                ),
                # Exports carry these; dropping them loses e.g. device_id.
                name=bucket_data.get("name"),
                data=bucket_data.get("data"),
            )
        finally:
            self._invalidate_all()

        self.create_events(bucket_id, _parse_events(bucket_data["events"]))

    def _delete_if_exists(self, bucket_id: str) -> None:
        if self.db.has_bucket(bucket_id):
            self.delete_bucket(bucket_id)

    def _merge_events(
        self, bucket_id: str, events: List[Event], undo: Dict[str, Callable[[], None]]
    ) -> None:
        """Add the events that an existing bucket doesn't have yet.

        This is somebody restoring a backup after a reinstall, when the watchers
        have already created the buckets, or importing a newer export again.

        An event with the same start and data as a stored one is the same event.
        If their durations differ, one of them was saved while the event was still
        growing, so the longer one is kept.

        Events are only compared with stored ones, not with each other: two equal
        events in a file were two events in the exported bucket as well.
        """
        total = len(events)
        # Not a time span; aw-server-rust leaves them out too.
        events = [e for e in events if e.duration >= timedelta()]
        if not events:
            return
        self.last_event.pop(bucket_id, None)
        bucket = self.db[bucket_id]
        # get() cuts events off at the ends of the range. Starting earlier keeps
        # such an event from looking like one that starts with the import.
        start = min(e.timestamp for e in events) - timedelta(seconds=1)
        end = max(e.timestamp + e.duration for e in events)
        stored = bucket.get(-1, start, end)
        stored_ids = {e.id for e in stored}
        longest: Dict[Any, Event] = {}
        # The same by what the privacy rules make of the stored events: they may
        # be older than a rule that the imported copy has already been through.
        longest_filtered: Dict[Any, Event] = {}
        for e in stored:
            filtered = self.privacy_filter.apply(bucket_id, e)
            for found, event in ((longest, e), (longest_filtered, filtered)):
                if event is None:
                    continue
                key = _event_key(event)
                if key not in found or found[key].duration < e.duration:
                    found[key] = e

        new = []
        replaced: Dict[Any, Event] = {}
        for e in events:
            filtered = self.privacy_filter.apply(bucket_id, e)
            if filtered is None:
                continue
            # The stored event may be older than the privacy rule, or newer
            keys = {_event_key(e), _event_key(filtered)}
            matches = [longest[key] for key in keys if key in longest]
            if _event_key(e) in longest_filtered:
                matches.append(longest_filtered[_event_key(e)])
            same = max(
                matches,
                key=lambda stored: stored.duration,
                default=None,
            )
            if same is not None:
                # The database rounds durations
                if e.duration - same.duration <= timedelta(milliseconds=1):
                    continue
                e.id = same.id
                replaced.setdefault(same.id, same)
                for key in keys:
                    longest[key] = e
                longest_filtered[_event_key(filtered)] = e
            new.append(e)

        def restore():
            added = [e.id for e in bucket.get(-1, start, end)]
            self.delete_events(bucket_id, [i for i in added if i not in stored_ids])
            try:
                for event_id, event in replaced.items():
                    bucket.replace(event_id, event)
            finally:
                self._invalidate_all()

        undo[bucket_id] = restore
        self.create_events(bucket_id, new)
        logger.info(
            f"Bucket {bucket_id} already exists: added {len(new)} of {total} events"
        )

    @_serialized
    def import_all(self, buckets: Dict[str, Any]):
        if not isinstance(buckets, dict):
            raise ValueError(
                "'buckets' must be an object mapping bucket IDs to buckets"
            )
        # Import bypasses REST's event parser. Repair before any writes so
        # colliding keys cannot create a bucket that later fails to serialize.
        try:
            buckets = repair_surrogates(buckets)
        except ValueError as e:
            raise ValueError(
                f"{e}: rename or remove the colliding keys before importing"
            ) from e
        # Check every bucket up front, so a rejected import writes nothing.
        # Track seen IDs in a set: an O(n) membership check instead of the
        # O(n^2) list.count() scan, which mattered because this runs while
        # import_all holds the write lock shared by bucket and event writes.
        bucket_ids = [bucket["id"] for bucket in buckets.values()]
        seen: Set[str] = set()
        for bucket_id in bucket_ids:
            if bucket_id in seen:
                raise ValueError(
                    f"Bucket '{bucket_id}' appears more than once in the import."
                )
            seen.add(bucket_id)
        undo: Dict[str, Callable[[], None]] = {}
        try:
            # Existing buckets come last, with their events checked before anything
            # is written: a broken file then never touches them.
            existing = {
                bucket["id"]: _parse_events(bucket["events"])
                for bucket in buckets.values()
                if self.db.has_bucket(bucket["id"])
            }
            for bucket in buckets.values():
                if bucket["id"] not in existing:
                    self._import_bucket(bucket, undo)
            for bucket_id, events in existing.items():
                self._merge_events(bucket_id, events, undo)
        except Exception as import_error:
            # Includes a bucket whose events failed after it was created.
            failed_rollbacks = []
            for bucket_id, undo_bucket in undo.items():
                try:
                    undo_bucket()
                except Exception:
                    # Keep rolling back the remaining buckets, but record the
                    # failure: what is left behind must not be reported as a
                    # clean partial import.
                    logger.exception(
                        "Failed to roll back bucket '%s' after a failed import",
                        bucket_id,
                    )
                    failed_rollbacks.append(bucket_id)
            if failed_rollbacks:
                # The import failed *and* the rollback is incomplete. Surface
                # this as a server error (not the client-fault 400) with the
                # partial state spelled out.
                raise ImportRollbackError(
                    "Import failed and rollback could not undo it for bucket(s) "
                    f"{failed_rollbacks!r}; they hold a part of the import. "
                    f"Original error: {import_error!r}"
                ) from import_error
            raise

    @_serialized
    @_forget_last_event
    def create_bucket(
        self,
        bucket_id: str,
        event_type: str,
        client: str,
        hostname: str,
        created: Optional[datetime] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Create a bucket.

        If hostname is "!local", the hostname and device_id will be set from the server info.
        This is useful for watchers which are known/assumed to run locally but might not know their hostname (like aw-watcher-web).

        Returns True if successful, otherwise false if a bucket with the given ID already existed.
        """
        if created is None:
            created = datetime.now(timezone.utc)
        if self.db.has_bucket(bucket_id):
            return False
        if hostname == "!local":
            info = self.get_info()
            if data is None:
                data = {}
            hostname = info["hostname"]
            data["device_id"] = info["device_id"]
        try:
            self.db.create_bucket(
                bucket_id,
                type=event_type,
                client=client,
                hostname=hostname,
                created=created,
                data=data,
            )
        finally:
            self._invalidate_all()
        return True

    @check_bucket_exists
    @_serialized
    @_forget_last_event
    def update_bucket(
        self,
        bucket_id: str,
        event_type: Optional[str] = None,
        client: Optional[str] = None,
        hostname: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Update bucket metadata"""
        try:
            self.db.update_bucket(
                bucket_id,
                type_id=event_type,
                client=client,
                hostname=hostname,
                data=data,
            )
        finally:
            # hostname/type changes can change what find_bucket() resolves to
            self._invalidate_all()
        return None

    @check_bucket_exists
    @_serialized
    @_forget_last_event
    def delete_bucket(self, bucket_id: str) -> None:
        """Delete a bucket"""
        try:
            self.db.delete_bucket(bucket_id)
        finally:
            self._invalidate_all()
            self.last_event.pop(bucket_id, None)
        logger.debug("Deleted bucket '%s'", bucket_id)
        return None

    @check_bucket_exists
    def get_event(
        self,
        bucket_id: str,
        event_id: int,
    ) -> Optional[Event]:
        """Get a single event from a bucket"""
        logger.debug(
            "Received get request for event %s in bucket '%s'", event_id, bucket_id
        )
        event = self.db[bucket_id].get_by_id(event_id)
        return event.to_json_dict() if event else None

    @check_bucket_exists
    def get_events(
        self,
        bucket_id: str,
        limit: int = -1,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> List[Event]:
        """Get events from a bucket"""
        logger.debug("Received get request for events in bucket '%s'", bucket_id)
        if limit is None:  # Let limit = None also mean "no limit"
            limit = -1
        events = [
            event.to_json_dict() for event in self.db[bucket_id].get(limit, start, end)
        ]
        return events

    @check_bucket_exists
    @_serialized
    @_forget_last_event
    def create_events(self, bucket_id: str, events: List[Event]) -> List[Event]:
        """Create events for a bucket. Can handle both single events and multiple ones.

        Always returns a list of inserted events (matching aw-server-rust behavior).
        For single events, the returned event includes the server-assigned ID.
        For bulk inserts, returns empty list (events may not have IDs without a response-SQL roundtrip).
        Events dropped by the user's privacy filters are neither stored nor returned.
        """
        filtered = [self.privacy_filter.apply(bucket_id, e) for e in events]
        events = [e for e in filtered if e is not None]
        if not events:
            return []
        affected = [event_range(e) for e in events]
        # An event with an ID replaces the stored one, whose range changes too
        for e in events:
            if e.id is not None:
                old = self.db[bucket_id].get_by_id(e.id)
                if old:
                    affected.append(event_range(old))
        # The cached last heartbeat may no longer be the bucket's last event,
        # and a heartbeat merging into it would replace the wrong one.
        self.last_event.pop(bucket_id, None)
        try:
            if len(events) == 1:
                # Pass as single Event so Bucket.insert uses insert_one (returns Event with ID)
                with _rejecting_invalid_events():
                    inserted = self.db[bucket_id].insert(events[0])
                return [inserted]
            else:
                with _rejecting_invalid_events():
                    self.db[bucket_id].insert(events)
                return []
        finally:
            self._invalidate(affected)

    @check_bucket_exists
    def get_eventcount(
        self,
        bucket_id: str,
        start: Optional[datetime] = None,
        end: Optional[datetime] = None,
    ) -> int:
        """Get eventcount from a bucket"""
        logger.debug("Received get request for eventcount in bucket '%s'", bucket_id)
        return self.db[bucket_id].get_eventcount(start, end)

    @check_bucket_exists
    @_serialized
    @_forget_last_event
    def delete_event(self, bucket_id: str, event_id) -> bool:
        """Delete a single event from a bucket"""
        old = self.db[bucket_id].get_by_id(event_id)
        try:
            return self.db[bucket_id].delete(event_id)
        finally:
            if old:
                self._invalidate([event_range(old)])
                # If the deleted event was the cached heartbeat last_event, a
                # subsequent heartbeat would merge into the deleted event and
                # replace_last() would overwrite whatever is now the stored
                # last event. Drop the cache so it is re-read from storage.
                self.last_event.pop(bucket_id, None)

    @check_bucket_exists
    @_serialized
    def delete_events(self, bucket_id: str, event_ids: List[int]) -> int:
        """Delete many events from a bucket in one request.

        Unknown and duplicate ids are ignored. Returns the number of events
        that existed and were deleted.
        """
        ranges = []
        deleted = 0
        try:
            for event_id in dict.fromkeys(event_ids):
                old = self.db[bucket_id].get_by_id(event_id)
                if old:
                    ranges.append(event_range(old))
                    if self.db[bucket_id].delete(event_id):
                        deleted += 1
            return deleted
        finally:
            if ranges:
                self._invalidate(ranges)
                # Same reason as delete_event: a deleted event may be the
                # cached heartbeat last_event.
                self.last_event.pop(bucket_id, None)

    @check_bucket_exists
    @_serialized
    def heartbeat(self, bucket_id: str, heartbeat: Event, pulsetime: float) -> Event:
        """
        Heartbeats are useful when implementing watchers that simply keep
        track of a state, how long it's in that state and when it changes.
        A single heartbeat always has a duration of zero.

        If the heartbeat was identical to the last (apart from timestamp), then the last event has its duration updated.
        If the heartbeat differed, then a new event is created.

        Such as:
         - Active application and window title
           - Example: aw-watcher-window
         - Currently open document/browser tab/playing song
           - Example: wakatime
           - Example: aw-watcher-web
           - Example: aw-watcher-spotify
         - Is the user active/inactive?
           Send an event on some interval indicating if the user is active or not.
           - Example: aw-watcher-afk

        Inspired by: https://wakatime.com/developers#heartbeats

        A heartbeat dropped by the user's privacy filters is returned as it came,
        and not stored. The next one starts a new event, so that the time of the
        dropped one isn't counted for what was there before.
        """
        filtered = self.privacy_filter.apply(bucket_id, heartbeat)
        if filtered is None:
            self.dropped_heartbeat.add(bucket_id)
            return heartbeat
        heartbeat = filtered

        logger.debug(
            "Received heartbeat in bucket '%s'\n\ttimestamp: %s, duration: %s, pulsetime: %s\n\tdata: %s",
            bucket_id,
            heartbeat.timestamp,
            heartbeat.duration,
            pulsetime,
            heartbeat.data,
        )

        last_event = None
        if bucket_id in self.dropped_heartbeat:
            pass  # never merges
        elif bucket_id not in self.last_event:
            last_events = self.db[bucket_id].get(limit=1)
            if len(last_events) > 0:
                last_event = last_events[0]
        else:
            last_event = copy.copy(self.last_event[bucket_id])

        if last_event:
            if last_event.data != heartbeat.data and _repairs_to(
                last_event.data, heartbeat.data
            ):
                # Stored before write-side surrogate repair: merge as the repaired form.
                last_event = copy.copy(last_event)
                last_event.data = heartbeat.data
            if last_event.data == heartbeat.data:
                merged = heartbeat_merge(last_event, heartbeat, pulsetime)
                if merged is not None:
                    # Heartbeat was merged into last_event
                    logger.debug(
                        "Received valid heartbeat, merging. (bucket: %s)", bucket_id
                    )
                    affected = [event_range(last_event), event_range(merged)]
                    if merged.id is None and self.query_cache:
                        # replace_last() replaces the *stored* last event, which
                        # is not always last_event (other writes, or an earlier
                        # out-of-order heartbeat), so invalidate its range too.
                        stored = self.db[bucket_id].get(limit=1)
                        affected += [event_range(e) for e in stored]
                    replaced = False
                    try:
                        # Replace the event we merged into by id. replace_last()
                        # targets whichever event sorts last by timestamp, which
                        # after an out-of-order heartbeat is a different event:
                        # it gets overwritten with a copy of this one, leaving
                        # same-timestamp duplicates (aw-watcher-afk#61).
                        if merged.id is not None:
                            replaced = self.db[bucket_id].replace(merged.id, merged)
                        else:
                            self.db[bucket_id].replace_last(merged)
                            replaced = True
                    finally:
                        self._invalidate(affected)
                    if replaced:
                        self.last_event[bucket_id] = merged
                        return merged
                    # The row may have been removed by another datastore user.
                    self.last_event.pop(bucket_id, None)
                else:
                    logger.info(
                        "Received heartbeat after pulse window, inserting as new event. (bucket: %s)",
                        bucket_id,
                    )
            else:
                logger.debug(
                    "Received heartbeat with differing data, inserting as new event. (bucket: %s)",
                    bucket_id,
                )
        else:
            logger.info(
                "Received heartbeat with no event to merge into, inserting as new event. (bucket: %s)",
                bucket_id,
            )

        try:
            with _rejecting_invalid_events():
                inserted = self.db[bucket_id].insert(heartbeat)
        finally:
            self._invalidate([event_range(heartbeat)])
        # Cache the event as stored, with the id insert() assigned. Without the
        # id, a later merge falls back to replace_last(), which targets whatever
        # sorts last by timestamp and can overwrite a newer event.
        stored = inserted if inserted is not None else heartbeat
        self.last_event[bucket_id] = stored
        self.dropped_heartbeat.discard(bucket_id)
        return stored

    def query2(
        self,
        name,
        query,
        timeperiods,
        cache: bool = True,
        is_abandoned: Callable[[], bool] = lambda: False,
    ):
        """Run a query for each timeperiod.

        Results for periods that ended a while ago are cached in memory unless
        ``cache`` is False (see query_cache.py for invalidation).

        Each period waits for its turn, see query_turns.py.

        ``is_abandoned`` is polled while waiting, between timeperiods, and
        between bucket fetches unless a day is being finished for the cache.
        Once it returns True, the rest of the work is skipped by raising QueryAbandoned.
        Periods finished by then stay cached for a retry.
        """
        query = "".join(query)
        qc = self.query_cache if cache else None
        result: List[Any] = []

        def check_abandoned() -> None:
            if is_abandoned():
                raise QueryAbandoned(
                    f"{len(result)} of {len(timeperiods)} timeperiods done"
                )

        for timeperiod in timeperiods:
            check_abandoned()
            period = timeperiod.split("/")[
                :2
            ]  # iso8601 timeperiods are separated by a slash
            if len(period) != 2:
                raise QueryException(
                    f"Invalid timeperiod '{timeperiod}': expected two ISO8601 "
                    "datetimes separated by a slash (start/end)"
                )
            try:
                starttime = iso8601.parse_date(period[0])
                endtime = iso8601.parse_date(period[1])
            except iso8601.ParseError as e:
                raise QueryException(f"Invalid timeperiod '{timeperiod}': {e}")
            period = (starttime, endtime)
            if (
                qc is None
                or not qc.cacheable(period)
                or QueryCache.reads_outside_period(query)
            ):
                with self._query_turns.turn(endtime - starttime, check_abandoned):
                    db: Any = _EventBudget(
                        self.db, self.query_max_events, period, check_abandoned
                    )
                    result.append(query2.query(name, query, starttime, endtime, db))
                continue
            key = QueryCache.key(query, period, name)
            cached = qc.get(key)
            if cached is not None:
                result.append(cached)
                continue
            with self._query_turns.turn(endtime - starttime, check_abandoned):
                # The same query may have been answered while this one waited.
                res = qc.get(key)
                if res is None:
                    # Once started, a day is finished even if the client leaves:
                    # with the result in the cache, the retry gets through.
                    finish = endtime - starttime <= LONG_PERIOD
                    db = _EventBudget(
                        self.db,
                        self.query_max_events,
                        period,
                        (lambda: None) if finish else check_abandoned,
                    )
                    started = qc.generation()
                    res = query2.query(name, query, starttime, endtime, db)
                    qc.put(key, period, res, started)
            result.append(res)
        return result

    # TODO: Right now the log format on disk has to be JSON, this is hard to read by humans...
    def get_log(self):
        """Get the server log in json format"""
        log_path = get_log_file_path()
        if not log_path or not Path(log_path).exists():
            return []
        payload = []
        with open(log_path, encoding="utf-8", errors="replace") as log_file:
            for line in log_file.readlines()[::-1]:
                stripped = line.rstrip("\r\n")
                if not stripped:
                    continue
                try:
                    payload.append(json.loads(stripped))
                except json.JSONDecodeError:
                    payload.append({"message": stripped})
        return payload

    def get_setting(self, key):
        """Get a setting"""
        return self.settings.get(key, None)

    # Serialized with event writes: once saving a privacy filter has returned,
    # nothing is stored without it.
    @_serialized
    def set_setting(self, key, value):
        """Set a setting"""
        if key != PRIVACY_FILTERS_KEY:
            self.settings[key] = value
            return value
        try:
            privacy_filter = PrivacyFilter(value, strict=True)
        except ValueError as e:
            raise BadRequest("InvalidPrivacyFilters", str(e)) from e
        self.settings[key] = value
        self.privacy_filter = privacy_filter
        return value
