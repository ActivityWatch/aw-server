"""Replace lone UTF-16 surrogates before they reach a client.

Python happily stores a string holding half of a surrogate pair (for example a
window title cut mid-character) and ``json.dumps`` serves it as an unpaired
``\\ud835`` escape. Strict decoders such as aw-sync's serde_json reject the whole
response, so one bad title blocked a bucket from syncing
(ActivityWatch/activitywatch#1621). Lone surrogates become U+FFFD; valid text,
including characters outside the BMP, is unchanged.
"""

import json
import math
from typing import Any

_HEX_DIGITS = frozenset("0123456789abcdef")
_HIGH_SURROGATE_NIBBLE = frozenset("89ab")
_LOW_SURROGATE_NIBBLE = frozenset("cdef")


def _has_unpaired_surrogate_escape(dumped: str) -> bool:
    """Return True if ``dumped`` contains an unpaired ``\\ud800``-``\\udfff`` escape."""
    n = len(dumped)
    pos = dumped.find("\\ud")
    while pos != -1:
        if pos + 6 <= n:
            # An odd number of preceding backslashes means this backslash is escaped.
            backslashes = 0
            k = pos - 1
            while k >= 0 and dumped[k] == "\\":
                backslashes += 1
                k -= 1
            if backslashes % 2 == 0:
                nibble = dumped[pos + 3]
                if dumped[pos + 4] in _HEX_DIGITS and dumped[pos + 5] in _HEX_DIGITS:
                    if nibble in _HIGH_SURROGATE_NIBBLE:
                        if (
                            pos + 12 <= n
                            and dumped[pos + 6 : pos + 9] == "\\ud"
                            and dumped[pos + 9] in _LOW_SURROGATE_NIBBLE
                            and dumped[pos + 10] in _HEX_DIGITS
                            and dumped[pos + 11] in _HEX_DIGITS
                        ):
                            pos = dumped.find("\\ud", pos + 12)
                            continue
                        return True
                    if nibble in _LOW_SURROGATE_NIBBLE:
                        return True
        pos = dumped.find("\\ud", pos + 3)
    return False


def _repair_str(s: str) -> str:
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        # Re-pairs split pairs and turns unpaired halves into U+FFFD.
        return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def repair_surrogates(
    obj: Any, rename_collisions: bool = False, in_data: bool = False
) -> Any:
    """Repair strings and keys without ever losing a field.

    Two keys can become equal once repaired. Writes reject that (ValueError).
    Responses pass ``rename_collisions``: inside an event's ``data`` the repaired
    key gets a suffix, so data that is already stored can still be read. Maps
    keyed by an identifier (bucket IDs) are never renamed: an invented key would
    name nothing a client can address. ``in_data`` marks ``obj`` as free-form
    data from the start (a setting's value).
    """
    if isinstance(obj, str):
        return _repair_str(obj)
    if isinstance(obj, dict):
        repaired = {}
        for key, value in obj.items():
            name = _repair_str(key) if isinstance(key, str) else key
            if rename_collisions and in_data and name != key:
                # A key that needed no repair keeps its name
                base, n = name, 1
                while name in obj or name in repaired:
                    n += 1
                    name = f"{base} ({n})"
            elif name in repaired:
                raise ValueError("Dictionary keys collide after surrogate repair")
            repaired[name] = repair_surrogates(
                value, rename_collisions, in_data or key == "data"
            )
        return repaired
    if isinstance(obj, (list, tuple)):
        # Before Python 3.12 a comprehension adds a frame per list level,
        # halving the nesting depth accepted by the JSON decoder.
        repaired_list = []
        for value in obj:
            repaired_list.append(repair_surrogates(value, rename_collisions, in_data))
        return repaired_list
    return obj


def may_hold_surrogate(dumped: str) -> bool:
    """Cheap check on serialized JSON: False means no lone surrogate can be in it."""
    if _has_unpaired_surrogate_escape(dumped):
        return True
    try:
        dumped.encode("utf-8")  # ensure_ascii=False leaves raw lone surrogates
        return False
    except UnicodeEncodeError:
        return True


def null_nonfinite(obj: Any) -> Any:
    """Copy ``obj`` with NaN and Infinity, which JSON cannot express, as None."""
    if isinstance(obj, float) and not math.isfinite(obj):
        return None
    # Loops, not comprehensions, for the same reason as in repair_surrogates
    if isinstance(obj, dict):
        copied = {}
        for key, value in obj.items():
            copied[key] = null_nonfinite(value)
        return copied
    if isinstance(obj, (list, tuple)):
        copied_list = []
        for value in obj:
            copied_list.append(null_nonfinite(value))
        return copied_list
    return obj


class SurrogateSafeJSONEncoder(json.JSONEncoder):
    """JSON encoder for flask_restx (``RESTX_JSON``) that never emits a lone
    surrogate, nor NaN or Infinity (ActivityWatch/aw-server#246)."""

    def encode(self, o: Any) -> str:
        self.allow_nan = False
        try:
            dumped = super().encode(o)
        except ValueError:  # NaN or Infinity
            o = null_nonfinite(o)
            dumped = super().encode(o)
        if not may_hold_surrogate(dumped):
            return dumped
        return super().encode(repair_surrogates(o, rename_collisions=True))
