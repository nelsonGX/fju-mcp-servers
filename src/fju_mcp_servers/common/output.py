"""Shape what a tool returns: strip personal identifiers and cap the size.

School systems return more about the student than Claude needs. Anything that
identifies them outside school (national ID, birthday, home address, phone)
is replaced before it reaches a tool result, and no token ever leaves the server.
"""

from __future__ import annotations

import json
import re
from typing import Any

REDACTED = "[redacted]"

# Keys whose values are never returned. Matched case-insensitively against the
# key with separators removed, so "id_no", "IdNo" and "idNO" all match.
_SENSITIVE_KEY_PARTS = (
    "idno",
    "identity",
    "idcard",
    "personid",
    "pid",
    "birth",
    "address",
    "addr",
    "phone",
    "mobile",
    "cellphone",
    "tel",
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "bankaccount",
    "account_no",
    "accountno",
    "passport",
    "residence",
)

# A Taiwan national ID or resident certificate number (one letter, then 9 characters).
_NATIONAL_ID = re.compile(r"\b[A-Z][12ABCD89]\d{8}\b")

DEFAULT_MAX_CHARS = 60_000


_SHORT_PARTS = {"tel", "pid", "pwd", "addr"}


def _key_is_sensitive(key: str) -> bool:
    norm = re.sub(r"[^a-z0-9]", "", key.lower())
    for part in _SENSITIVE_KEY_PARTS:
        part = part.replace("_", "")
        if part not in _SHORT_PARTS and part in norm:
            return True
    # Short parts only count as whole words, so "title" or "hotel" stay.
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    words = {w.lower() for w in re.split(r"[^A-Za-z0-9]+", spaced) if w}
    return bool(words & _SHORT_PARTS)


def redact(value: Any) -> Any:
    """Return a copy of value with personal identifiers replaced."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _key_is_sensitive(key) and item not in (None, "", [], {}):
                out[key] = REDACTED
            else:
                out[key] = redact(item)
        return out
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _NATIONAL_ID.sub(REDACTED, value)
    return value


def guard(value: Any, max_chars: int = DEFAULT_MAX_CHARS) -> Any:
    """Keep a JSON-able result under max_chars, trimming long lists first."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return value
    if isinstance(value, list) and value:
        keep = len(value)
        while keep > 1:
            keep = max(1, keep // 2)
            trimmed = value[:keep]
            if len(json.dumps(trimmed, ensure_ascii=False, default=str)) <= max_chars:
                break
        return {
            "items": value[:keep],
            "truncated": True,
            "total_items": len(value),
            "note": "Result was too large; showing the first items. Use a filter or a smaller page.",
        }
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, list) and len(item) > 1:
                shrunk = dict(value)
                shrunk[key] = guard(item, max_chars // 2)
                if len(json.dumps(shrunk, ensure_ascii=False, default=str)) <= max_chars:
                    return shrunk
    return {
        "truncated": True,
        "preview": text[: max_chars - 200],
        "note": "Result was too large and was cut. Use a filter or a smaller page.",
    }


def shape(value: Any, max_chars: int = DEFAULT_MAX_CHARS) -> Any:
    """Redact, then size-guard. Every tool result goes through this."""
    return guard(redact(value), max_chars)
