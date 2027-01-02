"""wire_codec.py: MessagePack's wire representation (text and binary kept
apart, a ``vars`` object packed as its dict, a value it cannot encode
refused, a map's keys held to text, an extension value as a hook reads it),
which Content-Type is a MessagePack one, and which codec reads a response
body under a stage's ``response_codec``.

How a stage's checks and the report read a body with these is pinned in
test_response_steps.py and test_report_formatter.py.
"""

import re
from types import SimpleNamespace

import msgpack
import pytest

from pytest_httpchain.wire_codec import RESPONSE_CODEC_EXTENSION, NonTextKeys, is_msgpack_content_type, pack_msgpack, selected_codec, timestamp_text, unpack_msgpack

# Why an int MessagePack cannot hold is refused.
INT_OUT_OF_RANGE = "cannot encode int outside MessagePack's range, -2**63 to 2**64 - 1"


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        pytest.param("application/msgpack", True, id="msgpack"),
        pytest.param("application/x-msgpack", True, id="x-msgpack"),
        # A structured syntax suffix: a vendor's type, encoded as MessagePack.
        pytest.param("application/vnd.x+msgpack", True, id="suffix"),
        # Its parameters dropped, the media type compared case-insensitively.
        pytest.param("Application/MsgPack; charset=binary", True, id="mixed-case-with-parameters"),
        pytest.param("application/json", False, id="json"),
        # A response that sent no Content-Type.
        pytest.param("", False, id="empty"),
    ],
)
def test_msgpack_content_type(content_type, expected):
    assert is_msgpack_content_type(content_type) is expected


def test_round_trip_keeps_text_and_binary_apart():
    value = {"text": "abc", "binary": b"abc", "nested": [{"b": b"\x00\xff"}, "s"]}
    unpacked = unpack_msgpack(pack_msgpack(value))
    assert unpacked == value
    assert (type(unpacked["text"]), type(unpacked["binary"])) == (str, bytes)


def test_vars_object_packs_as_its_dict():
    """Scenario ``vars`` turn each object into a SimpleNamespace, the ones
    nested in it too, for templates' attribute access."""
    value = SimpleNamespace(id=1, owner=SimpleNamespace(name="a"), tags=[SimpleNamespace(t="x")])
    assert unpack_msgpack(pack_msgpack(value)) == {"id": 1, "owner": {"name": "a"}, "tags": [{"t": "x"}]}


def test_value_it_cannot_encode_is_refused_by_its_type():
    """Naming no caller: a body.msgpack packs as the msgpack_pack() helper
    does, and the helper names itself (test_functions.py)."""
    with pytest.raises(TypeError, match=r"^cannot encode set as MessagePack$"):
        pack_msgpack({1, 2})


@pytest.mark.parametrize("value", [2**64, -(2**63) - 1, [1, 2**70], {"id": 2**70}], ids=["past-the-top", "past-the-bottom", "in-a-list", "in-a-map"])
def test_int_outside_its_range_is_refused_for_its_size(value):
    """An int is a type MessagePack has: one it cannot hold is refused as
    out of its range, as msgpack refuses it, never as a type it lacks. The
    codec's hook, which msgpack calls for such an int too, said `cannot
    encode int`."""
    with pytest.raises(OverflowError, match=rf"^{re.escape(INT_OUT_OF_RANGE)}$"):
        pack_msgpack(value)


@pytest.mark.parametrize("value", [2**64 - 1, -(2**63)], ids=["top", "bottom"])
def test_int_at_its_range_s_ends_is_encoded(value):
    assert unpack_msgpack(pack_msgpack(value)) == value


def _keyed_by(key: bytes) -> bytes:
    """A map of one member under the packed ``key``: msgpack packs no dict
    keyed by an array or a map, which Python has no dict of."""
    return b"\x81" + key + b"\x01"


@pytest.mark.parametrize(
    ("data", "kinds"),
    [
        pytest.param(msgpack.packb({1: "one"}), "int", id="int"),
        # Each kind once, wherever the maps are.
        pytest.param(msgpack.packb({"a": [{"b": {2.5: 1, 7: 2}}], 8: 3, None: 4, True: 5}), "float, int, nil, bool", id="each-kind-once-at-any-depth"),
        pytest.param(_keyed_by(b"\x92\x01\x02"), "array", id="array"),
        pytest.param(_keyed_by(b"\x81\xa1a\x01"), "map", id="map"),
        pytest.param(_keyed_by(msgpack.packb(msgpack.ExtType(5, b"abc"))), "ext", id="ext"),
        pytest.param(_keyed_by(msgpack.packb(msgpack.Timestamp(1, 2))), "timestamp", id="timestamp"),
    ],
)
def test_map_key_that_is_not_text_is_refused(data, kinds):
    """A body's map whose key is not text is refused, one of the same map
    keyed by text taken: it is MessagePack, but JMESPath and JSON Schema
    address text keys. The refusal is the codec's own, naming each kind of
    key: msgpack's names the first and an option of its API (`int is not
    allowed for map key when strict_map_key=True`)."""
    assert unpack_msgpack(msgpack.packb({"1": "one"})) == {"1": "one"}
    with pytest.raises(NonTextKeys, match=rf"^map keys that are not text \({kinds}\)$"):
        unpack_msgpack(data)


def test_map_key_that_is_binary_is_taken():
    """As msgpack takes it: what is refused is as it was."""
    assert unpack_msgpack(msgpack.packb({b"k": 1})) == {b"k": 1}


@pytest.mark.parametrize(
    ("data", "error", "message"),
    [
        # Worded by msgpack: its C extension gives this one no message.
        pytest.param(b"\xc1", msgpack.FormatError, None, id="no-such-type"),
        pytest.param(msgpack.packb({"a": 1})[:-1], ValueError, "Unpack failed: incomplete input", id="cut-short"),
        # msgpack stops at such a key, before it has seen the rest.
        pytest.param(msgpack.packb({1: "one"}) + b"\x00", msgpack.ExtraData, "unpack(b) received extra data.", id="more-after-a-map-keyed-by-an-int"),
        pytest.param(msgpack.packb({1: "one", "a": "bcd"})[:-1], ValueError, "Unpack failed: incomplete input", id="cut-short-after-a-key-that-is-an-int"),
    ],
)
def test_what_is_no_messagepack_is_refused_for_what_is_wrong_with_it(data, error, message):
    """Not for its keys, in the codec's words or in msgpack's, where it has
    such a key too."""
    with pytest.raises(error, match=message and re.escape(message)) as refusal:
        unpack_msgpack(data)
    assert type(refusal.value) is error


def test_extension_value_is_what_the_hook_makes_of_it():
    """Without one, msgpack's ``ExtType``. The timestamp extension is no
    application's, and a ``Timestamp`` either way."""
    data = msgpack.packb([msgpack.ExtType(5, b"abc"), msgpack.Timestamp(1, 2)])
    assert unpack_msgpack(data) == [msgpack.ExtType(5, b"abc"), msgpack.Timestamp(1, 2)]
    assert unpack_msgpack(data, ext_hook=lambda code, data: (code, data.hex())) == [(5, "616263"), msgpack.Timestamp(1, 2)]


@pytest.mark.parametrize(
    ("timestamp", "text"),
    [
        pytest.param(msgpack.Timestamp(1700000000), "2023-11-14T22:13:20Z", id="whole-seconds"),
        pytest.param(msgpack.Timestamp(1700000000, 120_000_000), "2023-11-14T22:13:20.12Z", id="fraction-without-its-zeros"),
        pytest.param(msgpack.Timestamp(1700000000, 123_456_789), "2023-11-14T22:13:20.123456789Z", id="nanoseconds"),
        pytest.param(msgpack.Timestamp(0, 1), "1970-01-01T00:00:00.000000001Z", id="one-nanosecond"),
        pytest.param(msgpack.Timestamp(-1), "1969-12-31T23:59:59Z", id="before-the-epoch"),
        # No date has such a year: the value's repr, which still says what it holds.
        pytest.param(msgpack.Timestamp(2**40, 7), "Timestamp(seconds=1099511627776, nanoseconds=7)", id="outside-the-years-a-date-has"),
    ],
)
def test_timestamp_text(timestamp, text):
    """The one text of a MessagePack timestamp, for the report and for a
    failure's line: ISO 8601 in UTC, to the nanosecond it holds."""
    assert timestamp_text(timestamp) == text


@pytest.mark.parametrize(
    ("codec", "content_type", "expected"),
    [
        # auto reads the body as its Content-Type says ...
        pytest.param("auto", "application/msgpack", "msgpack", id="auto-msgpack"),
        pytest.param("auto", "application/json", "json", id="auto-json"),
        # ... and a codec the stage names reads it whatever it says.
        pytest.param("json", "application/msgpack", "json", id="json-over-msgpack"),
        pytest.param("json", "application/json", "json", id="json"),
        pytest.param("msgpack", "application/msgpack", "msgpack", id="msgpack"),
        pytest.param("msgpack", "application/json", "msgpack", id="msgpack-over-json"),
    ],
)
def test_selected_codec(codec, content_type, expected):
    assert selected_codec(codec, content_type) == expected


def test_response_codec_extension():
    """The key of ``httpx.Response.extensions`` under which the carrier hands
    the report a stage's ``response_codec``."""
    assert RESPONSE_CODEC_EXTENSION == "httpchain_response_codec"
