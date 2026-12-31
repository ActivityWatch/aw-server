"""Rules saved under Settings -> Privacy must hold for everything that is stored."""

import json
import unicodedata
from datetime import datetime, timedelta, timezone

import pytest
from aw_core.models import Event
from aw_datastore import get_storage_methods
from aw_server.exceptions import BadRequest
from aw_server.privacy_filter import PrivacyFilter
from aw_server.server import AWFlask

BUCKET = "aw-watcher-window_pc"
NOW = datetime(2026, 11, 1, 12, tzinfo=timezone.utc)
DROP = {
    "enabled": True,
    "bucket_prefix": "aw-watcher-window",
    "field": "title",
    "pattern": "(?i)private browsing",
    "action": "drop",
}
REDACT = {
    "enabled": True,
    "bucket_prefix": "aw-watcher-window",
    "field": "title",
    "pattern": "(?i)banking",
    "action": "redact",
    "replacement": "REDACTED",
}
TITLES = ["a.py", "News - Private Browsing", "My Banking 1234", "b.py"]
KEPT = ["a.py", "REDACTED", "b.py"]


def _event(title, seconds=0):
    return Event(
        timestamp=NOW + timedelta(seconds=seconds),
        duration=1,
        data={"app": "x", "title": title},
    )


def _create_bucket(api, bucket_id=BUCKET):
    api.create_bucket(bucket_id, "currentwindow", "test", "pc")


def _titles(api, bucket_id=BUCKET):
    return [e["data"]["title"] for e in api.get_events(bucket_id)][::-1]


def test_heartbeats(isolated_api):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [DROP, REDACT])
    for i, title in enumerate(TITLES):
        # Two each, so that the redacted ones have to merge
        for seconds in (0, 2):
            isolated_api.heartbeat(BUCKET, _event(title, 60 * i + seconds), 10)
    assert _titles(isolated_api) == KEPT


def _heartbeat(api, seconds, title="a.py"):
    event = _event(title, seconds)
    event.duration = 0
    api.heartbeat(BUCKET, event, 10)


def _stored_seconds(api):
    """Start and duration of the stored events"""
    return sorted(
        ((e["timestamp"] - NOW).total_seconds(), e["duration"].total_seconds())
        for e in api.db[BUCKET].get()
    )


def test_dropped_heartbeats_leave_a_gap(isolated_api):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [DROP])
    _heartbeat(isolated_api, 0)
    _heartbeat(isolated_api, 3)
    _heartbeat(isolated_api, 6, "News - Private Browsing")
    _heartbeat(isolated_api, 9)
    _heartbeat(isolated_api, 12)
    # Not one event of 12 seconds that covers the private one
    assert _stored_seconds(isolated_api) == [(0, 3), (9, 3)]


def test_gap_survives_a_reconnecting_watcher(isolated_api):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [DROP])
    _heartbeat(isolated_api, 0)
    _heartbeat(isolated_api, 3, "News - Private Browsing")
    _create_bucket(isolated_api)  # exists already
    _heartbeat(isolated_api, 6)
    assert _stored_seconds(isolated_api) == [(0, 0), (6, 0)]


def test_gap_survives_a_failed_insert(isolated_api, monkeypatch):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [DROP])
    _heartbeat(isolated_api, 0)
    _heartbeat(isolated_api, 3, "News - Private Browsing")

    def disk_full(*args):
        raise OSError("disk full")

    with monkeypatch.context() as m:
        m.setattr(type(isolated_api.db[BUCKET]), "insert", disk_full)
        with pytest.raises(OSError):
            _heartbeat(isolated_api, 6)
    _heartbeat(isolated_api, 9)
    assert _stored_seconds(isolated_api) == [(0, 0), (9, 0)]


@pytest.mark.parametrize("rules", [[REDACT, DROP], [DROP, REDACT]])
def test_drop_rules_hold_wherever_they_stand(isolated_api, rules):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", rules)
    isolated_api.create_events(BUCKET, [_event("My Banking - Private Browsing")])
    assert _titles(isolated_api) == []


def test_drop_rule_on_a_replacement():
    rules = [REDACT, {**DROP, "pattern": "REDACTED"}]
    privacy_filter = PrivacyFilter(rules, strict=True)
    assert privacy_filter.apply(BUCKET, _event("My Banking 1234")) is None


def test_insert(isolated_api):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [DROP, REDACT])
    isolated_api.create_events(
        BUCKET, [_event(t, 60 * i) for i, t in enumerate(TITLES)]
    )
    assert _titles(isolated_api) == KEPT
    assert isolated_api.create_events(BUCKET, [_event(TITLES[1], 600)]) == []
    assert _titles(isolated_api) == KEPT


def test_import(isolated_api):
    isolated_api.set_setting("privacy_filters", [DROP, REDACT])
    bucket = {
        "id": BUCKET,
        "type": "currentwindow",
        "client": "test",
        "hostname": "pc",
        "created": NOW.isoformat(),
        "events": [_event(t, 60 * i).to_json_dict() for i, t in enumerate(TITLES)],
    }
    isolated_api.import_all({BUCKET: bucket})
    assert _titles(isolated_api) == KEPT


def test_only_buckets_with_the_prefix(isolated_api):
    _create_bucket(isolated_api, "other")
    isolated_api.set_setting("privacy_filters", [DROP])
    isolated_api.create_events("other", [_event(TITLES[1])])
    assert _titles(isolated_api, "other") == [TITLES[1]]


def test_removing_the_rules_stops_filtering(isolated_api):
    _create_bucket(isolated_api)
    for value in ([], None, [{**DROP, "enabled": False}]):
        isolated_api.set_setting("privacy_filters", [DROP])
        isolated_api.set_setting("privacy_filters", value)
        assert isolated_api.create_events(BUCKET, [_event(TITLES[1])])


@pytest.mark.parametrize(
    "title",
    [
        "Private notes\nsecond line",
        "Private notes\r\nsecond line",
        "Private notes\u2028second line",
        "Private notes\n",
    ],
)
@pytest.mark.parametrize("pattern", [r"^Private .*$", r"^(\w+) .*$", r"^Private .*"])
def test_rule_for_the_whole_title_sees_a_line_break(isolated_api, pattern, title):
    """`.` stops at a line break unless told otherwise (same as aw-server-rust)."""
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [{**DROP, "pattern": pattern}])
    assert isolated_api.create_events(BUCKET, [_event(title)]) == []
    assert _titles(isolated_api) == []


def test_line_break_rules_keep_their_anchors():
    def kept(pattern, title):
        rule = {**DROP, "pattern": pattern}
        return (
            PrivacyFilter([rule], strict=True).apply(BUCKET, _event(title)) is not None
        )

    assert not kept(r"^a.*\n.*z$", "a1\nz")  # a rule over two lines
    assert kept(r"^bank", "foo\nbank account")  # ^ is the start of the title
    assert kept(r"^Private .*$", "not Private x\ny")
    assert kept(r"(?-s:^Private .*$)", "Private a\nb")  # (?-s:...) switches it off


def test_redact_whole_title_with_line_break():
    rule = {**REDACT, "pattern": r"^(\w+) .*$", "replacement": "REDACTED"}
    filtered = PrivacyFilter([rule], strict=True).apply(
        BUCKET, _event("Private notes\nsecond line")
    )
    assert filtered.data["title"] == "REDACTED"


def test_nested_field_and_original_unchanged():
    rule = {**REDACT, "field": "tab.title"}
    event = Event(timestamp=NOW, data={"tab": {"title": "Banking"}, "title": "Banking"})
    filtered = PrivacyFilter([rule], strict=True).apply(BUCKET, event)
    assert filtered.data == {"tab": {"title": "REDACTED"}, "title": "Banking"}
    assert event.data["tab"]["title"] == "Banking"
    for data in ({}, {"tab": "Banking"}, {"tab": {"title": 1}}):
        event = Event(timestamp=NOW, data=data)
        assert PrivacyFilter([rule], strict=True).apply(BUCKET, event) == event


@pytest.mark.parametrize(
    "rules",
    [
        {},
        ["x"],
        [{**DROP, "pattern": "("}],
        [{**DROP, "field": None}],
        [{**DROP, "action": "hide"}],
        [{**DROP, "enabled": "yes"}],
        [{**DROP, "bucket_prefix": 1}],
        [{**REDACT, "replacement": ""}],
    ],
)
def test_unusable_rules_are_refused(isolated_api, rules):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [DROP])
    with pytest.raises(BadRequest):
        isolated_api.set_setting("privacy_filters", rules)
    # The rules from before stay saved and in force
    assert isolated_api.get_setting("privacy_filters") == [DROP]
    assert isolated_api.create_events(BUCKET, [_event(TITLES[1])]) == []


def test_saved_rules_apply_after_a_restart(tmp_path, monkeypatch, caplog):
    """One that can't be used (older versions saved any) must not disable the rest."""
    monkeypatch.setattr("aw_server.settings.get_config_dir", lambda _: str(tmp_path))
    monkeypatch.delenv("AW_PROFILE", raising=False)
    (tmp_path / "settings-testing.json").write_text(
        json.dumps({"privacy_filters": [{**DROP, "pattern": "("}, DROP, REDACT]})
    )
    app = AWFlask(
        "127.0.0.1", testing=True, storage_method=get_storage_methods()["memory"]
    )
    assert "rule 1" in caplog.text
    client = app.test_client()
    url = f"/api/0/buckets/{BUCKET}"
    bucket = {"type": "currentwindow", "client": "test", "hostname": "pc"}
    assert client.post(url, json=bucket).status_code == 200
    for i, title in enumerate(TITLES):
        event = json.loads(_event(title, 60 * i).to_json_str())
        r = client.post(f"{url}/heartbeat?pulsetime=10", json=event)
        assert r.status_code == 200 and Event(**r.json)
    assert [e["data"]["title"] for e in client.get(f"{url}/events").json][::-1] == KEPT

    bad = client.post(
        "/api/0/settings/privacy_filters", json=[{**DROP, "pattern": "("}]
    )
    assert bad.status_code == 400 and "invalid regex" in bad.json["message"]


def test_rules_survive_a_damaged_settings_file(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_server.settings.get_config_dir", lambda _: str(tmp_path))
    monkeypatch.delenv("AW_PROFILE", raising=False)

    def start():
        memory = get_storage_methods()["memory"]
        return AWFlask("127.0.0.1", testing=True, storage_method=memory).api

    start().set_setting("privacy_filters", [DROP])
    path = tmp_path / "settings-testing.json"
    path.write_text(path.read_text()[:-5])

    api = start()
    _create_bucket(api)
    assert api.get_setting("privacy_filters") == [DROP]
    assert api.create_events(BUCKET, [_event(TITLES[1])]) == []


@pytest.mark.parametrize(
    "word", ["Geh\u00e4lter", "\u7d66\u4e0e\u30c7\u30fc\u30bf", "\ubcf4\uace0\uc11c"]
)
def test_rule_sees_accents_however_they_are_stored(isolated_api, word):
    """A keyboard types "ä" as one character, a file name on a Mac has two."""
    forms = [unicodedata.normalize(form, word) for form in ("NFC", "NFD")]
    assert forms[0] != forms[1]
    _create_bucket(isolated_api)
    for pattern in forms:
        isolated_api.set_setting("privacy_filters", [{**DROP, "pattern": pattern}])
        for title in forms:
            assert isolated_api.create_events(BUCKET, [_event(f"{title}.xlsx")]) == []
    assert _titles(isolated_api) == []


def test_accents_that_no_rule_is_about_stay_as_stored(isolated_api):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [{**DROP, "pattern": "bank"}])
    isolated_api.create_events(BUCKET, [_event("re\u0301sume\u0301")])
    assert _titles(isolated_api) == ["re\u0301sume\u0301"]


KEPT_OUT_TODAY = [
    ("cafe", "cafe\u0301"),
    ("\\u0301", "cafe\u0301"),
    # Rules with separate marks, such as one pasted from a file name
    ("cafe\u0301?$", "cafe"),
    ("\u1112\u1161", "\u1112\u1161\u11ab\u1100\u116e\u11a8"),
    # The composed forms of these are no valid range
    ("[\uf900-\ufa6d]", "\uf900"),
]


@pytest.mark.parametrize("pattern, title", KEPT_OUT_TODAY)
def test_what_a_rule_keeps_out_today_stays_out(pattern, title):
    rule = {**DROP, "pattern": pattern}
    event = _event(title)
    assert PrivacyFilter([rule], strict=True).apply(BUCKET, event) is None


@pytest.mark.parametrize(
    "pattern, title",
    [
        # Nothing to compose with: the character before the mark is a "]", "." or ")"
        (pattern, title)
        for pattern in ("[ae]\u0301", "caf.\u0301", "(e)\u0301")
        for title in ("caf\u00e9", "cafe\u0301")
    ]
    # Korean, the vowel and the final consonant of "\ud55c"
    + [("[\u1112]\u1161", "\ud55c"), ("(\u1112\u1161)\u11ab", "\ud55c")],
)
def test_a_mark_after_a_group_or_a_dot_finds_the_typed_letter(pattern, title):
    rule = {**DROP, "pattern": pattern}
    event = _event(title)
    assert PrivacyFilter([rule], strict=True).apply(BUCKET, event) is None


@pytest.mark.parametrize(
    "pattern, title",
    [
        # Composed, the first would find "caf" and the second every small letter
        ("^cafe\u0301?$", "caf"),
        ("[\u212a-\u212b]", "report"),
        # An emoji is no accent: "^e" doesn't find the "\u00e9" of "\u00e9t\u00e9"
        ("\u2764\ufe0f|^e", "\u00e9t\u00e9"),
        ("1\ufe0f\u20e3|^e", "\u00e9t\u00e9"),
    ],
)
def test_a_rule_with_separate_marks_finds_nothing_else(pattern, title):
    rule = {**DROP, "pattern": pattern}
    event = _event(title)
    assert PrivacyFilter([rule], strict=True).apply(BUCKET, event) == event


@pytest.mark.parametrize(
    "title, pattern",
    [
        # What the title has, and a rule that somebody types: the same on the screen
        ("Tarjeta (105\u00a0x\u00a0148\u00a0mm)", "105 x 148 mm"),
        ("Prix : 1\u202f000 \u20ac", "1 000 \u20ac"),
        ("Docs - Work - Microsoft\u200b Edge", "Microsoft Edge"),
        ("\u200eWhatsApp", "^WhatsApp$"),
        ("cafe\u200b\u0301", "^caf\u00e9$"),
        ("cafe\u200b\u0301", "^caf[ae]\u0301$"),
        # The rule itself has such a character, for example copied from the title
        ("105\u00a0x", "105\u00a0x"),
        ("105\u00a0x", r"105\xa0x"),
        ("Microsoft\u200b Edge", "Microsoft. Edge"),
    ],
)
def test_rule_sees_other_spaces_and_invisible_characters(isolated_api, title, pattern):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [{**DROP, "pattern": pattern}])
    assert isolated_api.create_events(BUCKET, [_event(title)]) == []
    assert _titles(isolated_api) == []


@pytest.mark.parametrize(
    "title, pattern",
    [
        ("a\u00a0b\u200b", "bank"),
        ("Microsoft\u200bEdge", "Microsoft Edge"),
        # Joiners change how the letters around them look
        ("\u0645\u06cc\u200c\u062e", "\u0645\u06cc\u062e"),
    ],
)
def test_other_titles_with_such_characters_stay_as_they_came(
    isolated_api, title, pattern
):
    _create_bucket(isolated_api)
    isolated_api.set_setting("privacy_filters", [{**DROP, "pattern": pattern}])
    isolated_api.create_events(BUCKET, [_event(title)])
    assert _titles(isolated_api) == [title]
