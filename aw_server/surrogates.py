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


def _repair_str(s: str) -> str:
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        # Re-pairs split pairs and turns unpaired halves into U+FFFD.
        return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def repair_surrogates(obj: Any) -> Any:
    """Repair strings and keys, rejecting key collisions rather than losing fields."""
    if isinstance(obj, str):
        return _repair_str(obj)
    if isinstance(obj, dict):
        repaired = {}
        for key, value in obj.items():
            key = _repair_str(key) if isinstance(key, str) else key
            if key in repaired:
                raise ValueError("Dictionary keys collide after surrogate repair")
            repaired[key] = repair_surrogates(value)
        return repaired
    if isinstance(obj, (list, tuple)):
        # Before Python 3.12 a comprehension adds a frame per list level,
        # halving the nesting depth accepted by the JSON decoder.
        repaired_list = []
        for value in obj:
            repaired_list.append(repair_surrogates(value))
        return repaired_list
    return obj


def may_hold_surrogate(dumped: str) -> bool:
    """Cheap check on serialized JSON: False means no surrogate can be in it."""
    if "\\ud" in dumped:  # ensure_ascii escapes (paired or lone)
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
        return super().encode(repair_surrogates(o))
