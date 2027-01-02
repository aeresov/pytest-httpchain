"""MessagePack's wire representation, shared by expressions and HTTP steps,
and which codec reads an HTTP response's body (`selected_codec`), for the
stage's checks and for the report alike."""

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal

import msgpack

MSGPACK_DECODE_ERRORS = (ValueError, TypeError, RecursionError, msgpack.UnpackException)

# A stage's ``response_codec``: the codec its response body is read with, or
# ``auto``, chosen by the body's Content-Type (`selected_codec`).
type ResponseCodec = Literal["auto", "json", "msgpack"]

# The ``httpx.Response.extensions`` key under which the carrier hands the
# report a stage's ``response_codec``, so that the report decodes the body as
# the stage's checks did.
RESPONSE_CODEC_EXTENSION = "httpchain_response_codec"


def _pack_default(value: Any) -> Any:
    # Scenario vars are namespaces so templates can use attribute access.
    if isinstance(value, SimpleNamespace):
        return vars(value)
    # Naming no caller: a body.msgpack packs it as the msgpack_pack() helper
    # does, and the helper names itself (`templates.functions`). msgpack asks
    # here for an int it cannot hold too, which is a type it has: refused for
    # its size, as msgpack refuses it with no hook (its value is not shown:
    # an int that long may not even turn into text).
    if isinstance(value, int):
        raise OverflowError("cannot encode int outside MessagePack's range, -2**63 to 2**64 - 1")
    raise TypeError(f"cannot encode {type(value).__name__} as MessagePack")


def pack_msgpack(value: Any) -> bytes:
    """Pack a value, keeping text and binary distinct on the wire. A value
    of no type MessagePack has is a TypeError saying so, and an int outside
    MessagePack's 64-bit range an OverflowError."""
    return msgpack.packb(value, use_bin_type=True, default=_pack_default)


class NonTextKeys(ValueError):
    """MessagePack with map keys that are neither text nor binary: valid, and
    refused all the same, for JMESPath and JSON Schema address text keys."""


# MessagePack's name for a map key that is not text, by the type msgpack reads
# it as.
_KEY_KINDS = {bool: "bool", int: "int", float: "float", type(None): "nil", list: "array", dict: "map", msgpack.ExtType: "ext", msgpack.Timestamp: "timestamp"}


def unpack_msgpack(data: bytes, *, ext_hook: Callable[[int, bytes], Any] = msgpack.ExtType) -> Any:
    """Decode one value; MessagePack bin values stay Python bytes, and an
    application's extension value is what ``ext_hook`` makes of its code and
    data. A map key that is neither text nor binary is refused
    (`NonTextKeys`)."""
    try:
        return msgpack.unpackb(data, raw=False, strict_map_key=True, ext_hook=ext_hook)
    except ValueError:
        # Which may be such a key: msgpack refuses it in the words of its own
        # API (``strict_map_key``), at the first one, the rest unread.
        pass
    # Data that is no MessagePack raises here, for what is wrong with it; in
    # the rest, only such keys can have stopped the reading above.
    raise NonTextKeys(f"map keys that are not text ({', '.join(_non_text_key_kinds(data))})")


def _non_text_key_kinds(data: bytes) -> list[str]:
    """The kinds of map key in ``data`` that `unpack_msgpack` refuses, each
    once. Raises as msgpack does for data that is no MessagePack."""
    kinds: dict[str, None] = {}

    def members_read(members: Iterable[tuple[Any, Any]]) -> dict[Any, Any]:
        for key, _ in members:
            if type(key) not in (str, bytes):
                kinds[_KEY_KINDS.get(type(key), type(key).__name__)] = None
        # Nothing of the map is kept: one that is a key is known by its type.
        return {}

    # A hook given the members, for msgpack to build no dict: a key that is an
    # array or a map is none a dict takes.
    msgpack.unpackb(data, raw=False, strict_map_key=False, object_pairs_hook=members_read)
    return list(kinds)


# What a MessagePack timestamp counts its seconds from, in UTC.
_EPOCH = datetime(1970, 1, 1)


def timestamp_text(value: msgpack.Timestamp) -> str:
    """A MessagePack timestamp as the report and a failure's line show one:
    ISO 8601 text, in UTC and to the nanosecond it holds, or its repr where
    it is outside the years a date has."""
    try:
        moment = _EPOCH + timedelta(seconds=value.seconds)
    except OverflowError:
        return repr(value)
    fraction = f".{value.nanoseconds:09d}".rstrip("0") if value.nanoseconds else ""
    return f"{moment.isoformat()}{fraction}Z"


def is_msgpack_content_type(content_type: str) -> bool:
    media_type = content_type.partition(";")[0].strip().lower()
    return media_type in {"application/msgpack", "application/x-msgpack"} or media_type.endswith("+msgpack")


def selected_codec(codec: ResponseCodec, content_type: str) -> Literal["json", "msgpack"]:
    """The codec a response body sent as ``content_type`` is read with under
    ``codec``: the one it names, or for ``auto`` MessagePack where the type is
    a MessagePack one (`is_msgpack_content_type`), else JSON."""
    if codec == "auto":
        return "msgpack" if is_msgpack_content_type(content_type) else "json"
    return codec
