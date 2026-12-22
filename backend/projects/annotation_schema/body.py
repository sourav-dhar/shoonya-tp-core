"""Reading a request body that carries owner JSON (design spec B.13, B.14).

``load_limited_json(stream, content_length)`` returns the decoded JSON object, or raises ``BodyError`` with the HTTP
status to answer. It refuses, in this order:

* a body over ``MAX_BODY_BYTES``: by the declared length without reading anything, and in any case no more than one
  byte over the cap is ever read;
* anything that is not UTF-8 (``json.loads`` would also guess UTF-16 and UTF-32, which the nesting scan below would not
  understand);
* containers nested more than ``MAX_DEPTH`` levels, found by a scan that skips string contents, **before** the JSON
  parser runs, so a deep body is a 400 and never a ``RecursionError``;
* a key written twice (the parser would silently keep the last value), ``NaN``, ``Infinity`` and numbers too large for
  a float, numbers the parser refuses (over 4,300 digits), any other JSON error, and a top level that is not an
  object.

Messages never contain any part of the body.

Pure Python 3.7, no Django.
"""

import json
import math

#: the whole body of a schema route, spec B.13
MAX_BODY_BYTES = 64 * 1024
#: levels of arrays and objects; the outermost object is level 1
MAX_DEPTH = 20


class BodyError(ValueError):
    """The body is refused: ``status`` is the HTTP status, ``code`` a stable name of the rule."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _too_large():
    return BodyError(
        "body_too_large",
        "The request is too large (at most %d KB)." % (MAX_BODY_BYTES // 1024),
        status=413,
    )


def _nested_too_deeply(text):
    depth = 0
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > MAX_DEPTH:
                return True
        elif char in "]}":
            depth -= 1
    return False


class _Refused(ValueError):
    """Raised from a parser hook."""


def _pairs(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _Refused("A key appears twice in the same object.")
    return found


def _no_constant(_name):
    raise _Refused("NaN and Infinity are not JSON.")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise _Refused("A number is too large.")
    return value


def loads_limited(raw):
    """The JSON object in ``raw`` (bytes), under the rules above (the size was checked by the caller)."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BodyError("body_encoding", "The request must be UTF-8 JSON.") from None
    if _nested_too_deeply(text):
        raise BodyError(
            "body_too_deep",
            "The request is nested too deeply (at most %d levels)." % MAX_DEPTH,
        )
    try:
        data = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_constant=_no_constant,
            parse_float=_finite_float,
        )
    except _Refused as error:
        raise BodyError("body_invalid", str(error)) from None
    except (ValueError, RecursionError):
        # a syntax error, a number of more than 4,300 digits; the message of the parser can quote the body
        raise BodyError("body_invalid", "The request is not valid JSON.") from None
    if not isinstance(data, dict):
        raise BodyError("body_not_object", "Send a JSON object.")
    return data


def load_limited_json(stream, content_length=None):
    """Read at most ``MAX_BODY_BYTES`` from ``stream`` and decode it (``content_length`` is the declared length,
    as the request header gave it, when there is one)."""
    try:
        declared = int(content_length)
    except (TypeError, ValueError):
        declared = 0
    if declared > MAX_BODY_BYTES:
        raise _too_large()
    raw = stream.read(MAX_BODY_BYTES + 1)
    if len(raw) > MAX_BODY_BYTES:
        raise _too_large()
    return loads_limited(raw)
