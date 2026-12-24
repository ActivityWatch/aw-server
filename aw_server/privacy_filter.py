"""
Drops or redacts events before they are stored, by the rules in the
``privacy_filters`` setting (Settings -> Privacy in the web UI).

Rules mean the same as in aw-server-rust (aw-datastore/src/privacy_filter.rs).
"""

import copy
import logging
import re
from typing import Any, List, NamedTuple, Optional, Pattern

from aw_core.models import Event

logger = logging.getLogger(__name__)

SETTING_KEY = "privacy_filters"


class _Rule(NamedTuple):
    pattern: Pattern[str]
    path: List[str]
    bucket_prefix: str
    # None drops the event
    replacement: Optional[str]


def _parse_rule(rule: Any) -> Optional[_Rule]:
    """Returns None for a disabled rule, raises ValueError for an unusable one."""
    if not isinstance(rule, dict):
        raise ValueError("must be an object")
    if not isinstance(rule.get("enabled"), bool):
        raise ValueError("'enabled' must be true or false")
    for key in ("pattern", "field"):
        if not isinstance(rule.get(key), str) or not rule[key]:
            raise ValueError(f"'{key}' must be a non-empty string")
    bucket_prefix = rule.get("bucket_prefix")
    if bucket_prefix is not None and not isinstance(bucket_prefix, str):
        raise ValueError("'bucket_prefix' must be a string")
    action = rule.get("action")
    if action not in ("drop", "redact"):
        raise ValueError('\'action\' must be "drop" or "redact"')
    replacement = rule.get("replacement") if action == "redact" else None
    if action == "redact" and (not isinstance(replacement, str) or not replacement):
        raise ValueError("a redact rule needs a non-empty 'replacement' string")
    try:
        pattern = re.compile(rule["pattern"])
    except (re.error, OverflowError, RecursionError) as e:
        raise ValueError(f"invalid regex {rule['pattern']!r}: {e}") from e
    if not rule["enabled"]:
        return None
    return _Rule(pattern, rule["field"].split("."), bucket_prefix or "", replacement)


class PrivacyFilter:
    def __init__(self, setting: Any, strict: bool = False) -> None:
        """
        With `strict`, raises ValueError if a rule can't be used. Otherwise
        such a rule is logged and skipped, and the others still apply.
        """
        self._rules: List[_Rule] = []
        if setting is None:
            return
        errors = []
        if isinstance(setting, list):
            for number, raw in enumerate(setting, 1):
                try:
                    rule = _parse_rule(raw)
                except ValueError as e:
                    errors.append(f"Privacy filter rule {number}: {e}")
                else:
                    if rule:
                        self._rules.append(rule)
        else:
            errors.append("Privacy filters must be a list of rules")
        if errors and strict:
            raise ValueError("; ".join(errors))
        for error in errors:
            logger.error(f"{error}. It is NOT applied.")

    def apply(self, bucket_id: str, event: Event) -> Optional[Event]:
        """Returns None if the event should be dropped. Never changes `event`."""
        for rule in self._rules:
            if not bucket_id.startswith(rule.bucket_prefix):
                continue
            *parents, key = rule.path
            data: Any = event.data
            for parent in parents:
                data = data.get(parent) if isinstance(data, dict) else None
            value = data.get(key) if isinstance(data, dict) else None
            if not isinstance(value, str) or not rule.pattern.search(value):
                continue
            if rule.replacement is None:
                return None
            event = copy.deepcopy(event)
            data = event.data
            for parent in parents:
                data = data[parent]
            data[key] = rule.replacement
        return event
