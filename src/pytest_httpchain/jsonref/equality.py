"""Equality of JSON values as JSON means it."""

from typing import Any


def json_equal(a: Any, b: Any) -> bool:
    """Equality as JSON means it: a boolean never equals a number (Python's
    ``True == 1``), an int equals the float of the same value (``1 == 1.0``),
    and arrays and objects compare element by element with the same rules.

    A value is of the JSON type it is an instance of, whatever its class: a
    connection's message may hold an enum's member or a library's own text
    type, and a ``StrEnum`` member is equal to the text it is, as an
    ``IntEnum`` member is to its number. Text and bytes are compared as
    ``str`` and ``bytes`` compare them, not as a subclass's ``__eq__`` does,
    and a list is as long as ``list`` counts it, not its own ``__len__``.
    Anything else (null, a MessagePack timestamp or extension value) is equal
    to a value of its own type only.

    The one definition shared by the sibling merge (an equal value keeps, a
    different one conflicts), ``verify.jmespath`` and the validator's checks
    on it, so all three agree on what equal is."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, int | float) and isinstance(b, int | float):
        return a == b
    if isinstance(a, str) and isinstance(b, str):
        return str.__eq__(a, b)
    if isinstance(a, bytes) and isinstance(b, bytes):
        return bytes.__eq__(a, b)
    if isinstance(a, list) and isinstance(b, list):
        return list.__len__(a) == list.__len__(b) and all(json_equal(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(json_equal(a[key], b[key]) for key in a)
    return type(a) is type(b) and a == b
