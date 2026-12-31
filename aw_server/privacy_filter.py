"""
Drops or redacts events before they are stored, by the rules in the
``privacy_filters`` setting (Settings -> Privacy in the web UI).

Rules mean the same as in aw-server-rust (aw-datastore/src/privacy_filter.rs).
"""

import copy
import logging
import re
import unicodedata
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


# Spaces that look like the one on the keyboard: "105\u00a0x\u00a0148\u00a0mm"
_SPACES = "\u00a0\u1680\u202f\u205f\u3000" + "".join(map(chr, range(0x2000, 0x200B)))
# Characters nobody sees: "Microsoft\u200b Edge", "\u200eWhatsApp" on a Mac. The joiners
# U+200C and U+200D are not among them, they change how the letters around them look.
_INVISIBLE = "\u00ad\u061c\u200b\u200e\u200f\u2060\ufeff" + "".join(
    map(chr, [*range(0x202A, 0x202F), *range(0x2066, 0x206A)])
)
_AS_TYPED = str.maketrans(_SPACES, " " * len(_SPACES), _INVISIBLE)


def _composed(text: str) -> str:
    """The text with each accented letter as one character (Unicode NFC)."""
    return unicodedata.normalize("NFC", text)


def _as_typed(text: str) -> str:
    """The composed text with only ordinary spaces and without invisible characters.

    That is how somebody would type it: a keyboard has no U+00A0 and no U+200B.
    """
    return _composed(text.translate(_AS_TYPED))


def _has_separate_marks(pattern: str) -> bool:
    """Whether a pattern contains an accent as a separate mark, or a Korean letter in parts.

    It doesn't matter what is before the mark: in "[ae]\u0301" it is a "]", which has no
    form with an accent. The variation selectors after emoji and enclosing marks such as
    the keycap are marks, too, but no letter has them as a part.
    """
    return not pattern.isascii() and any(
        "\u1100" <= char <= "\u1112"
        or "\u1161" <= char <= "\u1175"
        or "\u11a8" <= char <= "\u11c2"
        or (
            unicodedata.category(char) in ("Mn", "Mc")
            and not "\ufe00" <= char <= "\ufe0f"
        )
        for char in pattern
    )


def _found_in(pattern: Pattern[str], text: str) -> bool:
    """Whether the pattern matches the text, or another text that looks the same.

    macOS stores "\u00e9" in file names, and so in window titles, as a letter and a
    separate mark, while a keyboard types one character. Many web pages have U+00A0 for a
    space, and Edge puts U+200B into its own name. The text is also compared as it came:
    what an existing rule keeps out must stay out.

    The pattern itself is never rewritten: composing "e\u0301?" would make the "?" apply
    to the letter, and the ends of a range like [x-y] can move. So a pattern with
    separate marks, such as one pasted from a file name, needs the text that way too.
    """
    if pattern.search(text):
        return True
    if text.isascii():
        return False
    forms = {_composed(text), _as_typed(text)}
    if _has_separate_marks(pattern.pattern):
        forms |= {unicodedata.normalize("NFD", form) for form in forms}
    return any(map(pattern.search, forms))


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
        # DOTALL: `.` also matches a line break, so a rule such as
        # `^Private .*$` written for the whole title also sees a title with one
        # (same as aw-server-rust). `(?-s:...)` in the pattern switches it off.
        pattern = re.compile(rule["pattern"], re.DOTALL)
    except (re.error, OverflowError, RecursionError) as e:
        raise ValueError(f"invalid regex {rule['pattern']!r}: {e}") from e
    if not rule["enabled"]:
        return None
    return _Rule(pattern, rule["field"].split("."), bucket_prefix or "", replacement)


def _matches(rule: _Rule, data: Any) -> bool:
    for key in rule.path:
        data = data.get(key) if isinstance(data, dict) else None
    return isinstance(data, str) and _found_in(rule.pattern, data)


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
        rules = [r for r in self._rules if bucket_id.startswith(r.bucket_prefix)]
        # Drop rules see the event as it came in, wherever they stand in the list:
        # a redact rule before them may hide what they look for.
        if any(r.replacement is None and _matches(r, event.data) for r in rules):
            return None
        for rule in rules:
            if not _matches(rule, event.data):
                continue
            if rule.replacement is None:
                return None
            event = copy.deepcopy(event)
            *parents, key = rule.path
            data = event.data
            for parent in parents:
                data = data[parent]
            data[key] = rule.replacement
        return event
