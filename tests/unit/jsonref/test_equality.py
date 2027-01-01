"""json_equal: equality as JSON means it, the one definition the sibling
merge, ``verify.jmespath`` and the validator's checks on it share."""

import enum

import pytest

from pytest_httpchain.jsonref import json_equal


class _Kind(enum.StrEnum):
    PONG = "pong"


class _Code(enum.IntEnum):
    OK = 200


class _Topic(str):
    """A text type of a library's own."""


class _Frame(bytes):
    """A bytes type of a library's own."""


@pytest.mark.parametrize(
    ("a", "b", "equal"),
    [
        pytest.param(True, 1, False, id="true-vs-1"),
        pytest.param(False, 0, False, id="false-vs-0"),
        pytest.param(0, False, False, id="0-vs-false"),
        pytest.param(True, True, True, id="true-vs-true"),
        pytest.param(1, 1.0, True, id="int-vs-float"),
        pytest.param(1, 1.5, False, id="int-vs-other-float"),
        pytest.param("1", 1, False, id="text-vs-number"),
        pytest.param(None, None, True, id="null"),
        pytest.param(None, 0, False, id="null-vs-0"),
        pytest.param(None, "", False, id="null-vs-empty"),
        pytest.param([1, [2.0, {"a": True}]], [1.0, [2, {"a": True}]], True, id="nested"),
        pytest.param([1, [2, {"a": True}]], [1, [2, {"a": 1}]], False, id="nested-bool-vs-1"),
        pytest.param([1, 2], [1, 2, 3], False, id="array-length"),
        pytest.param([1, 2], [2, 1], False, id="array-order"),
        pytest.param({"a": 1, "b": 2}, {"b": 2.0, "a": 1}, True, id="object-key-order"),
        pytest.param({"a": 1}, {"a": 1, "b": 2}, False, id="object-keys"),
        pytest.param({"a": None}, {}, False, id="null-member-vs-none"),
        pytest.param([], {}, False, id="array-vs-object"),
    ],
)
def test_json_equal(a, b, equal):
    assert json_equal(a, b) is equal
    assert json_equal(b, a) is equal


@pytest.mark.parametrize(
    ("a", "b", "equal"),
    [
        pytest.param(_Kind.PONG, "pong", True, id="str-enum-member"),
        pytest.param(_Kind.PONG, "ping", False, id="str-enum-member-of-another-text"),
        pytest.param(_Topic("sensors/1"), "sensors/1", True, id="str-subclass"),
        pytest.param(_Topic("a"), _Kind("pong"), False, id="two-str-subclasses"),
        pytest.param(_Topic("pong"), _Kind.PONG, True, id="two-str-subclasses-of-one-text"),
        pytest.param(_Frame(b"\x00"), b"\x00", True, id="bytes-subclass"),
        pytest.param(_Frame(b"\x00"), b"\x01", False, id="bytes-subclass-of-other-bytes"),
        pytest.param(_Code.OK, 200, True, id="int-enum-member"),
        pytest.param([_Kind.PONG, {"k": _Topic("a")}], ["pong", {"k": "a"}], True, id="nested"),
        # Text is no bytes, whatever it spells.
        pytest.param(_Topic("a"), b"a", False, id="text-vs-bytes"),
        pytest.param(_Kind.PONG, None, False, id="text-vs-null"),
    ],
)
def test_json_equal_reads_a_subclass_as_its_json_type(a, b, equal):
    """A connection's adapter may hand back a subclass of str or of bytes,
    an enum's member for one: text is equal to the same text, as a number
    is to the same number whatever its class. Held to its exact type, a
    ``StrEnum`` member never equalled the text a scenario expects, and the
    failure read ``expected "pong", got "pong"``."""
    assert json_equal(a, b) is equal
    assert json_equal(b, a) is equal


def _asked(*_):
    raise AssertionError("asked")


def _never(base: type, *methods: str) -> type:
    """A subclass of ``base`` whose own ``methods`` are not to be called."""
    return type("Never", (base,), {"__hash__": base.__hash__, **dict.fromkeys(methods, _asked)})


@pytest.mark.parametrize(
    ("value", "same", "other"),
    [
        pytest.param(_never(str, "__eq__")("a"), "a", "b", id="text"),
        pytest.param(_never(bytes, "__eq__")(b"a"), b"a", b"b", id="bytes"),
        pytest.param(_never(list, "__eq__", "__len__")(["a"]), ["a"], ["a", "b"], id="array"),
        pytest.param(_never(dict, "__eq__", "__len__")(a=1), {"a": 1}, {"a": 1, "b": 2}, id="object"),
    ],
)
def test_json_equal_asks_no_subclass(value, same, other):
    """Text, bytes, a list's length are compared, not what a subclass makes
    of ``==`` or of ``len()``, which may raise."""
    assert json_equal(value, same) is json_equal(same, value) is True
    assert json_equal(value, other) is json_equal(other, value) is False
