"""response_steps: the meaning of one verify or save step.

The passing side of each step type runs end to end in
tests/integration/test_verify.py and test_save.py; this pins the failure
messages and the edge cases a mock server cannot produce cheaply.
"""

import collections
import enum
import functools
import json
import operator
import re
from collections import ChainMap
from http import HTTPStatus
from typing import Any

import httpx
import jsonschema
import msgpack
import pytest

from pytest_httpchain import failure_text
from pytest_httpchain.body_schema import BodySchema, ReferenceBounds
from pytest_httpchain.errors import SaveError, VerificationError
from pytest_httpchain.models import (
    JSON_TYPE_NAMES,
    ConnectionExpect,
    JMESPathMatcher,
    JMESPathSave,
    RegexSave,
    SubstitutionsSave,
    UserFunctionsSave,
    Verify,
    validate_rendered_expectations,
)
from pytest_httpchain.models.entities import ResponseBody
from pytest_httpchain.models.types import convert_dict_to_namespace
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, Redaction
from pytest_httpchain.rendering import verify_renderer
from pytest_httpchain.response_steps import (
    MATCH,
    NO_MESSAGE,
    Match,
    MessageSubject,
    NoMatch,
    RenderFailure,
    RenderOutcome,
    _shown,
    is_json_type,
    message_matches,
    process_save,
    process_verify,
)
from pytest_httpchain.templates import TemplatesError
from pytest_httpchain.userfunc import UserFunctionError
from tests.unit import response_steps_test_helpers
from tests.unit.helpers import LOADABLE_BUT_DEEP, NOT_FOUND, TOO_DEEP_TO_PARSE, TOO_DEEP_TO_WALK, Proxy, nested, on_bounded_stack

# Bytes as a value of any type, for what refuses them to be called with them.
_BYTES: Any = b"x"

NOT_JSON = httpx.Response(200, content=b"not json", headers={"content-type": "text/plain"})
# The decoder raises RecursionError, which is not a ValueError: a narrower except
# let it escape the chain-abort machinery, with no report section and no HAR entry.
# Tests parse it via `on_bounded_stack`, where it overflows on every interpreter.
TOO_DEEP_JSON = httpx.Response(200, content=TOO_DEEP_TO_PARSE, headers={"content-type": "application/json"})
# Past the int-to-str digit limit (4300 by default) json.loads raises a bare
# ValueError, not a JSONDecodeError.
INT_TOO_LONG = httpx.Response(200, content=b'{"a": ' + b"1" * 5000 + b"}")
# A scenario file may hold comments and trailing commas (jsonref/jsonc.py), but
# what comes over HTTP stays strict JSON: the server sent a broken body.
COMMENTED_JSON = httpx.Response(200, content=b'{"a": 1 // c\n}', headers={"content-type": "application/json"})
TRAILING_COMMA_JSON = httpx.Response(200, content=b'{"a": [1,]}', headers={"content-type": "application/json"})
# Three parts, the first a JSON object's in base64: what a JWT looks like.
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"


def test_msgpack_save_and_verify_preserve_binary_with_content_type_or_override():
    packet = {"b": b"\x00\xff", "name": "device"}
    packed = msgpack.packb(packet, use_bin_type=True)
    response = httpx.Response(200, content=packed, headers={"content-type": "Application/Vnd.Device+Msgpack; version=1"})
    assert process_save(JMESPathSave(jmespath={"packet": "@", "binary": "b"}), response, ChainMap()) == {"packet": packet, "binary": b"\x00\xff"}
    process_verify(Verify.model_validate({"jmespath": {"b": {"eq": b"\x00\xff"}}}), response)

    mislabeled = httpx.Response(200, content=packed, headers={"content-type": "application/octet-stream"})
    assert process_save(JMESPathSave(jmespath={"binary": "b"}), mislabeled, ChainMap(), codec="msgpack") == {"binary": b"\x00\xff"}
    process_verify(Verify.model_validate({"jmespath": {"b": b"\x00\xff"}}), mislabeled, codec="msgpack")


def test_invalid_msgpack_is_step_failure():
    response = httpx.Response(200, content=b"\xc1", headers={"content-type": "application/msgpack"})
    with pytest.raises(SaveError, match="response is not valid MessagePack"):
        process_save(JMESPathSave(jmespath={"b": "b"}), response, ChainMap())
    with pytest.raises(VerificationError, match="response is not valid MessagePack"):
        process_verify(Verify(jmespath={"b": 1}), response)


@pytest.mark.parametrize(
    ("step", "purpose"),
    [
        pytest.param(JMESPathSave(jmespath={"name": "name"}), "extract variables", id="save-jmespath"),
        pytest.param(Verify(jmespath={"name": "x"}), "check verify.jmespath", id="verify-jmespath"),
        pytest.param(Verify(body=ResponseBody(schema={"type": "object"})), "validate schema", id="verify-body-schema"),
    ],
)
def test_msgpack_map_keyed_by_other_than_text_is_refused_as_valid_messagepack(step, purpose):
    """Integer keys are common in compact protocols: such a body is
    MessagePack, so it is not called invalid, nor refused in msgpack's words
    (`int is not allowed for map key when strict_map_key=True`). It is still
    refused: no expression or schema addresses such a key. A retry may get
    another body, as for one that is not valid."""
    response = httpx.Response(200, content=msgpack.packb({1: "a", 2: "b", "name": "x"}), headers={"content-type": "application/msgpack"})
    with pytest.raises(SaveError if isinstance(step, JMESPathSave) else VerificationError) as excinfo:
        process_save(step, response, ChainMap()) if isinstance(step, JMESPathSave) else process_verify(step, response)
    assert str(excinfo.value) == f"Cannot {purpose}, response is MessagePack with map keys that are not text (int): JMESPath and JSON Schema address text keys only"
    assert excinfo.value.retryable is True


def test_msgpack_mismatch_shows_nested_binary_as_hex():
    response = httpx.Response(200, content=msgpack.packb({"b": b"\x00\xff"}, use_bin_type=True), headers={"content-type": "application/msgpack"})
    with pytest.raises(VerificationError, match="0x00ff"):
        process_verify(Verify.model_validate({"jmespath": {"@": {"eq": {"b": "wrong"}}}}), response)


def _msgpack(value) -> httpx.Response:
    return httpx.Response(200, content=msgpack.packb(value, use_bin_type=True), headers={"content-type": "application/msgpack"})


@pytest.mark.parametrize(
    ("value", "shown", "kind"),
    [
        pytest.param(msgpack.Timestamp(1700000000, 0), '"2023-11-14T22:13:20Z"', "timestamp", id="timestamp"),
        pytest.param(msgpack.Timestamp(1700000000, 5), '"2023-11-14T22:13:20.000000005Z"', "timestamp", id="timestamp-to-the-nanosecond"),
        pytest.param(msgpack.ExtType(5, b"abc"), '[5, "0x616263"]', "extension", id="extension"),
    ],
)
def test_msgpack_value_that_json_has_no_form_for_is_shown_and_named(value, shown, kind):
    """A MessagePack body holds two kinds of value JSON has none of, a
    timestamp and an application's extension value. A failure shows a
    timestamp as the report does, and names each for what it is, where both
    read ``(not JSON: holds a JMESPath expression reference)``, or
    ``expref``: what jmespath hands back for ``&name``, and nothing of a
    body."""
    response = _msgpack({"v": value})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"v": {"type": "string"}}}), response)
    assert str(excinfo.value) == f"JMESPath 'v' doesn't match: expected type string, got {shown} ({kind})"
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"@": {"eq": {"v": "x"}}}}), response)
    assert str(excinfo.value) == f'JMESPath \'@\' doesn\'t match: expected eq {{"v": "x"}}, got {{"v": {shown}}}; first difference at v: expected "x", got {shown} ({kind})'


@pytest.mark.parametrize(
    ("value", "shown", "kind"),
    [
        pytest.param(msgpack.Timestamp(1700000000, 5), '"2023-11-14T22:13:20.000000005Z"', "timestamp", id="timestamp"),
        pytest.param(msgpack.ExtType(5, b"abc"), '[5, "0x616263"]', "extension", id="extension"),
    ],
)
def test_msgpack_value_is_told_from_the_json_it_is_written_as(value, shown, kind):
    """A line writes a timestamp as the string of its text and an extension
    value as an array. A scenario that expects what the line showed still
    fails, for neither is equal to that: the line names the type of what was
    found, where it read ``expected X, got X``, at a first difference too."""
    response = _msgpack({"v": value})
    as_shown = json.loads(shown)
    for expectation, said in ((as_shown, ""), ({"eq": as_shown}, "eq ")):
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify.model_validate({"jmespath": {"v": expectation}}), response)
        assert str(excinfo.value) == f"JMESPath 'v' doesn't match: expected {said}{shown}, got {shown} ({kind})"
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"[v]": [as_shown]}}), response)
    assert str(excinfo.value) == f"JMESPath '[v]' doesn't match: expected [{shown}], got [{shown}]; first difference at [0]: expected {shown}, got {shown} ({kind})"


@pytest.mark.parametrize(
    ("value", "operand", "held", "named"),
    [
        pytest.param(msgpack.Timestamp(1700000000, 0), "2023-11-14T22:13:20Z", '"2023-11-14T22:13:20Z"', "a timestamp", id="timestamp"),
        pytest.param(msgpack.ExtType(5, b"abc"), [5, "0x616263"], '[5, "0x616263"]', "an extension value", id="extension"),
        # Alone, binary is written without quotes (``got 0x00ff``); in an
        # array, as the string of its hex.
        pytest.param(b"\x00\xff", "0x00ff", '"0x00ff"', "binary", id="binary"),
    ],
)
def test_contains_names_an_element_that_is_written_as_the_operand_is(value, operand, held, named):
    """``contains`` compares each element as an equality does, so one that is
    written as the operand is, and is none, fails it: the line read
    ``expected contains X, got [X]``. It names the first such element, by
    its type and its place; no other, and none where the operand is found."""
    response = _msgpack({"v": ["a", value, value], "plain": [value, operand]})
    shown_operand = json.dumps(operand)
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"v": {"contains": operand}}}), response)
    assert str(excinfo.value) == f"JMESPath 'v' doesn't match: expected contains {shown_operand}, got [\"a\", {held}, {held}] ({named} at [1])"
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"v": {"contains": "b"}, "plain": {"not_contains": operand}}}), response)
    assert str(excinfo.value).splitlines()[1:] == [
        f'  1. JMESPath \'v\' doesn\'t match: expected contains "b", got ["a", {held}, {held}]',
        f"  2. JMESPath 'plain' doesn't match: expected not_contains {shown_operand}, got [{held}, {shown_operand}]",
    ]


@pytest.mark.parametrize(
    ("elements", "operand", "named"),
    [
        pytest.param([{"id": 0}, {"id": 1, "at": msgpack.Timestamp(1700000000, 0)}], {"id": 1, "at": "2023-11-14T22:13:20Z"}, "a timestamp at [1].at", id="member"),
        pytest.param([[msgpack.Timestamp(1700000000, 0)]], ["2023-11-14T22:13:20Z"], "a timestamp at [0][0]", id="item"),
        pytest.param([{"v": {"a b": msgpack.ExtType(5, b"abc")}}], {"v": {"a b": [5, "0x616263"]}}, 'an extension value at [0].v."a b"', id="deeper"),
        pytest.param([{"raw": b"\x00\xff"}], {"raw": "0x00ff"}, "binary at [0].raw", id="binary"),
    ],
)
def test_contains_names_the_value_in_an_element_that_is_written_as_the_operand_is(elements, operand, named):
    """An element that is an object or an array reads as the operand does
    where a value in it is written as JSON writes another: the place of the
    first such value in it is named."""
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"v": {"contains": operand}}}), _msgpack({"v": elements}))
    assert str(excinfo.value) == f"JMESPath 'v' doesn't match: expected contains {json.dumps(operand)}, got {_shown(elements)} ({named})"


def test_contains_names_no_element_that_is_hidden():
    """What is hidden says nothing of what it is."""
    response = _msgpack({"passwords": [msgpack.Timestamp(1700000000, 0)], "id": 1})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"passwords": {"contains": "2023-11-14T22:13:20Z"}}}), response)
    assert str(excinfo.value) == 'JMESPath \'passwords\' doesn\'t match: expected contains "[REDACTED]", got ["[REDACTED]"]'


def test_contains_names_no_element_beside_a_hidden_one():
    """The operand is hidden with what the expression found: an element
    named as written like it would say what the operand is."""
    response = _msgpack({"at": msgpack.Timestamp(1700000000, 0), "password": "s3cret"})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"[at, password]": {"contains": "2023-11-14T22:13:20Z"}}}), response)
    assert str(excinfo.value) == 'JMESPath \'[at, password]\' doesn\'t match: expected contains "[REDACTED]", got ["2023-11-14T22:13:20Z", "[REDACTED]"]'


def test_binary_found_is_told_from_the_text_of_its_hex_by_its_quotes():
    """Alone, binary is written without the quotes a string has, so an
    equality that found it needs no type named to tell the two apart; in an
    array it is a string, and the first difference has it alone again."""
    response = _msgpack({"raw": b"\x00\xff"})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"raw": "0x00ff", "[raw]": ["0x00ff"]}}), response)
    assert str(excinfo.value).splitlines()[1:] == [
        "  1. JMESPath 'raw' doesn't match: expected \"0x00ff\", got 0x00ff",
        '  2. JMESPath \'[raw]\' doesn\'t match: expected ["0x00ff"], got ["0x00ff"]; first difference at [0]: expected "0x00ff", got 0x00ff',
    ]


def test_hidden_msgpack_value_is_not_named():
    """What is hidden says nothing of what it is."""
    response = _msgpack({"token": msgpack.Timestamp(1700000000, 0)})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"token": "2023-11-14T22:13:20Z"}}), response)
    assert str(excinfo.value) == 'JMESPath \'token\' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"'


def test_msgpack_extension_value_is_named_beside_a_hidden_part():
    """Where a value found hides anything it is rebuilt from what it has in
    common with the copy, and an extension value, a tuple, was taken apart as
    an array is: the first difference read ``expected [5, "0x616263"], got
    [5, "0x616263"]`` beside a hidden token, and named the type beside none."""
    response = _msgpack({"blob": msgpack.ExtType(5, b"abc"), "seen": msgpack.Timestamp(1700000000, 0), "token": "s3cret"})
    for expression, at in (("[blob, token]", '[5, "0x616263"] (extension)'), ("[seen, token]", '"2023-11-14T22:13:20Z" (timestamp)')):
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify.model_validate({"jmespath": {expression: [json.loads(at.rpartition(" (")[0]), "guess"]}}), response)
        shown = at.rpartition(" (")[0]
        assert str(excinfo.value) == (
            f'JMESPath {expression!r} doesn\'t match: expected "[REDACTED]", got [{shown}, "[REDACTED]"]; first difference at [0]: expected "[REDACTED]", got {at}'
        )


@pytest.mark.parametrize("redaction", [DEFAULT_REDACTION, NO_REDACTION], ids=["default", "disabled"])
def test_msgpack_value_that_json_has_no_form_for_is_named_where_the_body_hides_one(redaction):
    """Where a body hides anything, a value a JMESPath function refuses is
    named by its type alone. It is the function's argument, of a type
    jmespath has no name for: the line read ``got an array holding a
    timestamp``, as for an element of an array argument, with no array
    there."""
    response = _msgpack({"at": msgpack.Timestamp(1700000000, 0), "blob": msgpack.ExtType(5, b"abc"), "raw": b"\x00\xff", "token": "s3cret"})
    refused = (
        ("abs(at)", "a timestamp", '"2023-11-14T22:13:20Z" (timestamp)'),
        ("abs(blob)", "an extension value", '[5, "0x616263"] (extension)'),
        ("abs(raw)", "binary", "0x00ff (binary)"),
    )
    for expression, named, shown in refused:
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify.model_validate({"jmespath": {expression: 1}}), response, redaction=redaction)
        got = named if redaction.message_keys else shown
        assert str(excinfo.value) == f"JMESPath {expression!r} cannot be evaluated against the response body: abs() needs number, got {got}"


# What a ``*_by()`` function's expression gave for an element, of a type
# jmespath calls ``unknown``.
_NO_NAME_FOR_ONE = "got for one a value of a type JMESPath has no name for"


@pytest.mark.parametrize(
    ("expression", "reason"),
    [
        # An element of an array argument is still one.
        pytest.param("join(', ', ats)", 'join() needs array-string, got an array holding "1970-01-01T00:00:01Z" (timestamp)', id="element"),
        pytest.param("max(mixed)", 'max() needs array-number or array-string, got an array holding "1970-01-01T00:00:01Z" (timestamp)', id="later-element"),
        # What a *_by() expression gave: the error holds that, or the first
        # element itself, so its type is not said.
        pytest.param("max_by(events, &at)", f"max_by() needs its expression to give number or string for every element, {_NO_NAME_FOR_ONE}", id="by-key"),
        pytest.param("sort_by(events, &at)", f"sort_by() needs its expression to give string or number for every element, {_NO_NAME_FOR_ONE}", id="by-first-key"),
        pytest.param("sort_by(unlike, &k)", f"sort_by() needs its expression to give number for every element, {_NO_NAME_FOR_ONE}", id="by-key-unlike-first"),
    ],
)
def test_evaluation_error_over_msgpack_values_that_json_has_no_form_for(expression, reason):
    """jmespath calls the type of each ``unknown``, whether it is a
    function's argument or what a ``*_by()`` expression gave."""
    stamp = msgpack.Timestamp(1, 0)
    response = _msgpack({"ats": [stamp], "mixed": [1, stamp], "events": [{"at": stamp}, {"at": stamp}], "unlike": [{"k": 1}, {"k": stamp}]})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {expression: 1}}), response)
    assert str(excinfo.value) == f"JMESPath {expression!r} cannot be evaluated against the response body: {reason}"


def test_msgpack_map_keyed_by_binary_is_not_shown():
    """Binary keys are read, and no JSON writes them: the report shows no
    such body either. A failure says so, not that it holds an expression
    reference."""
    response = _msgpack({b"raw": 1, "n": 1})
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"jmespath": {"@": {"eq": {"n": 2}}}}), response, redaction=NO_REDACTION)
    got = "(not JSON: holds a map key that is not text)"
    assert str(excinfo.value) == f"JMESPath '@' doesn't match: expected eq {{\"n\": 2}}, got {got}; first difference at n: expected 2, got 1"


@pytest.mark.parametrize("packet", [{"id": 42, "nested": {"b": b"\x00\xff"}}, [{"b": b"\x00\xff"}, 42]])
@pytest.mark.parametrize("expectation", [{"eq": "{{ saved_packet }}"}, "{{ saved_packet }}"])
def test_msgpack_saved_structured_value_compares_with_nested_bytes(packet, expectation):
    verify = Verify.model_validate({"jmespath": {"d": expectation}})
    response = httpx.Response(200, headers={"Content-Type": "application/msgpack"}, content=msgpack.packb({"d": packet}, use_bin_type=True))
    process_verify(verify, response, render=verify_renderer(verify, ChainMap({"saved_packet": packet})))

    changed = msgpack.unpackb(msgpack.packb(packet, use_bin_type=True), raw=False)
    if isinstance(changed, dict):
        changed["nested"]["b"] = b"\x00\xfe"
    else:
        changed[0]["b"] = b"\x00\xfe"
    wrong = httpx.Response(200, headers={"Content-Type": "application/msgpack"}, content=msgpack.packb({"d": changed}, use_bin_type=True))
    with pytest.raises(VerificationError, match="doesn't match"):
        process_verify(verify, wrong, render=verify_renderer(verify, ChainMap({"saved_packet": packet})))


@pytest.mark.parametrize(
    ("response", "message"),
    [
        pytest.param(NOT_JSON, "response is not valid JSON", id="not-json"),
        pytest.param(TOO_DEEP_JSON, "response JSON is nested too deeply to parse", id="too-deep"),
        pytest.param(INT_TOO_LONG, "response is not valid JSON", id="int-too-long"),
        pytest.param(COMMENTED_JSON, "response is not valid JSON", id="comment"),
        pytest.param(TRAILING_COMMA_JSON, "response is not valid JSON", id="trailing-comma"),
    ],
)
def test_jmespath_save_rejects_non_json_response(response, message):
    """In the words a verify step uses for the same body (`_response_data`)."""
    with pytest.raises(SaveError, match=f"^Cannot extract variables, {message}: "):
        on_bounded_stack(process_save, JMESPathSave(jmespath={"value": "key"}), response, ChainMap())


@pytest.mark.parametrize(
    ("expression", "body", "reason"),
    [
        pytest.param("length(id)", {"id": 5}, "length() needs string or array or object, got 5 (number)", id="jmespath-type-error"),
        pytest.param("lenght(id)", {"id": 5}, "Unknown function: lenght()", id="unknown-function"),
        # Python's, from what jmespath hands its functions unchecked: json
        # reads 1e400 as inf.
        pytest.param("contains(s, n)", {"s": "abc", "n": 1}, "'in <string>' requires string as left operand, not int", id="number-in-string"),
        pytest.param("ceil(x)", b'{"x": 1e400}', "cannot convert float infinity to integer", id="ceil-of-inf"),
    ],
)
def test_jmespath_save_evaluation_error_fails_cleanly(expression, body, reason):
    """An expression that cannot be evaluated against this body is a save
    failure naming why, which `retry.on: save` retries, never a traceback."""
    response = httpx.Response(200, content=body) if isinstance(body, bytes) else httpx.Response(200, json=body)
    with pytest.raises(SaveError) as excinfo:
        process_save(JMESPathSave(jmespath={"v": expression}), response, ChainMap())
    assert str(excinfo.value) == f"Error saving variable v: {reason}"
    assert excinfo.value.retryable is True


PAGE = httpx.Response(
    200,
    text='<form><input name="csrf" value="tok-1"></form>\n<p>Order #42</p>\n<a href="?id=7">7</a> <a href="?id=8">8</a>',
    headers={"content-type": "text/html; charset=utf-8"},
)


def _save_regex(entry, response: httpx.Response = PAGE):
    """What one ``save.regex`` entry, as declared (and so as rendered: no
    template in it), saves from ``response``."""
    return process_save(RegexSave.model_validate({"regex": {"v": entry}}), response, ChainMap())["v"]


class TestRegexSave:
    """``save.regex``: values from a body that is not JSON."""

    @pytest.mark.parametrize(
        ("entry", "expected"),
        [
            # Group 1 when the pattern has groups, else the whole match.
            pytest.param('name="csrf" value="([^"]+)"', "tok-1", id="first-group"),
            pytest.param("Order #\\d+", "Order #42", id="whole-match"),
            pytest.param("(Order) #(\\d+)", "Order", id="first-of-several"),
            pytest.param("Order #(?P<id>\\d+)", "42", id="named-group-is-numbered"),
            # (?:...) is not a group.
            pytest.param("(?:Order) #\\d+", "Order #42", id="non-capturing"),
            pytest.param({"pattern": "Order #(?P<id>\\d+)", "group": "id"}, "42", id="group-name"),
            pytest.param({"pattern": "(Order) #(\\d+)", "group": 2}, "42", id="group-number"),
            pytest.param({"pattern": "(Order) #(\\d+)", "group": 0}, "Order #42", id="group-zero"),
            # The first match only: there are two ids.
            pytest.param("id=(\\d+)", "7", id="first-match"),
            pytest.param({"pattern": "id=(\\d+)", "all": True}, ["7", "8"], id="all"),
            pytest.param({"pattern": "id=\\d+", "all": True}, ["id=7", "id=8"], id="all-whole-matches"),
            pytest.param({"pattern": "(?P<k>id)=(?P<v>\\d+)", "group": "v", "all": True}, ["7", "8"], id="all-group-name"),
            # Nothing matching is a value with all: an empty list, not an error.
            pytest.param({"pattern": "sku=(\\d+)", "all": True}, [], id="all-without-a-match"),
            # A group that took no part in its match is None, as re has it.
            pytest.param("Order #(\\d+)|(pending)", "42", id="alternative-that-matched"),
            pytest.param({"pattern": "(pending)|Order #(\\d+)", "group": 1}, None, id="group-that-did-not-take-part"),
            # re.search, flags inline: `.` stops at a newline unless (?s).
            pytest.param({"pattern": "</form>(.*)</p>", "all": True}, [], id="dot-stops-at-a-newline"),
            pytest.param("(?s)</form>(.*)</p>", "\n<p>Order #42", id="dotall-inline-flag"),
            pytest.param("(?i)ORDER #(\\d+)", "42", id="ignorecase-inline-flag"),
        ],
    )
    def test_saves(self, entry, expected):
        assert _save_regex(entry) == expected

    def test_body_is_searched_as_decoded_text(self):
        """``response.text``, decoded by the charset the response declares, as
        ``verify.body`` reads it."""
        response = httpx.Response(200, content="café au lait".encode("latin-1"), headers={"content-type": "text/plain; charset=latin-1"})
        assert _save_regex("caf(.)", response) == "é"

    def test_every_entry_is_saved(self):
        save = RegexSave.model_validate({"regex": {"csrf": 'value="([^"]+)"', "order_id": "Order #(\\d+)", "ids": {"pattern": "id=(\\d+)", "all": True}}})
        assert process_save(save, PAGE, ChainMap()) == {"csrf": "tok-1", "order_id": "42", "ids": ["7", "8"]}

    @pytest.mark.parametrize(
        ("entry", "pattern"),
        [
            pytest.param("sku=(\\d+)", "sku=(\\d+)", id="pattern"),
            pytest.param({"pattern": "sku=(\\d+)", "group": 1}, "sku=(\\d+)", id="capture"),
        ],
    )
    def test_no_match_fails_naming_the_variable_and_the_pattern(self, entry, pattern):
        with pytest.raises(SaveError) as excinfo:
            _save_regex(entry)
        assert str(excinfo.value) == f"Error saving variable v: regex '{pattern}' does not match the response body"

    def test_step_stops_at_its_first_error(self):
        save = RegexSave.model_validate({"regex": {"first": "sku=(\\d+)", "second": "(nothing)"}})
        with pytest.raises(SaveError, match="^Error saving variable first: "):
            process_save(save, PAGE, ChainMap())

    # The rendered entries below hold template text a template rendered (a
    # value saved from a response), which each field's template branch takes
    # as it is: validation cannot judge them, so the save does.

    @pytest.mark.parametrize(
        ("pattern", "error"),
        [
            pytest.param("{{ ( }}", "missing ), unterminated subpattern at position 3", id="re-error"),
            pytest.param("a{4294967296}{{ x }}", "the repetition number is too large", id="overflow"),
            pytest.param("(" * 5000 + "{{ x }}" + ")" * 5000, "maximum recursion depth exceeded", id="recursion"),
        ],
    )
    def test_template_text_pattern_re_refuses_fails_cleanly(self, pattern, error):
        with pytest.raises(SaveError) as excinfo:
            _save_regex(pattern)
        assert str(excinfo.value) == f"Error saving variable v: pattern must resolve to a regular expression, got {pattern!r} ({error})"

    @pytest.mark.parametrize(
        ("capture", "message"),
        [
            pytest.param(
                {"pattern": "{{ x }}(a)", "group": 2},
                "regex '{{ x }}(a)' has no group 2 (it has 1 group; 0 is the whole match)",
                id="group-number",
            ),
            pytest.param({"pattern": "{{ x }}(a)", "group": "id"}, "regex '{{ x }}(a)' has no group named 'id' (it has no named groups)", id="group-name"),
            # Checked before any match is tried: all finding nothing does not
            # hide it behind an empty list.
            pytest.param(
                {"pattern": "{{ x }}(a)", "group": 2, "all": True},
                "regex '{{ x }}(a)' has no group 2 (it has 1 group; 0 is the whole match)",
                id="group-number-with-all",
            ),
            pytest.param({"pattern": "(a)", "group": "{{ y }}"}, "group must resolve to a group's number or name, got '{{ y }}'", id="group-template-text"),
            pytest.param({"pattern": "(a)", "all": "{{ y }}"}, "all must resolve to true or false, got '{{ y }}'", id="all-template-text"),
        ],
    )
    def test_rendered_capture_that_cannot_be_saved_fails_cleanly(self, capture, message):
        with pytest.raises(SaveError) as excinfo:
            _save_regex(capture)
        assert str(excinfo.value) == f"Error saving variable v: {message}"


class TestStatus:
    """``verify.status``: a code, a class, or a list of them any one of which passes."""

    @pytest.mark.parametrize(
        ("status", "actual"),
        [
            pytest.param(200, 200, id="code"),
            pytest.param(HTTPStatus.CREATED, 201, id="standard-code"),
            pytest.param(499, 499, id="nonstandard-code"),
            pytest.param("2xx", 204, id="class"),
            pytest.param("2XX", 299, id="class-uppercase"),
            pytest.param("1xx", 101, id="class-lowest"),
            pytest.param("5xx", 599, id="class-highest"),
            pytest.param([200, 201], 201, id="list-of-codes"),
            pytest.param(["2xx", 304], 304, id="list-code-matches"),
            pytest.param(["2xx", 304], 200, id="list-class-matches"),
            pytest.param([404], 404, id="list-of-one"),
        ],
    )
    def test_passes(self, status, actual):
        process_verify(Verify(status=status), httpx.Response(actual))

    @pytest.mark.parametrize(
        ("status", "actual", "message"),
        [
            pytest.param(200, 500, "expected 200, got 500", id="code"),
            # Shown as the number, never as `HTTPStatus.OK`.
            pytest.param(HTTPStatus.OK, 500, "expected 200, got 500", id="standard-code"),
            pytest.param("200", 500, "expected 200, got 500", id="stringified-code"),
            pytest.param([200, 201], 500, "expected one of [200, 201], got 500", id="list-of-codes"),
            pytest.param("2xx", 500, "expected 2xx, got 500", id="class"),
            # Shown in the one spelling the model keeps.
            pytest.param("2XX", 300, "expected 2xx, got 300", id="class-uppercase"),
            # The class is the hundreds digit, not a range around it.
            pytest.param("2xx", 199, "expected 2xx, got 199", id="class-just-below"),
            pytest.param(["2xx", 304], 500, "expected one of [2xx, 304], got 500", id="list-mixed"),
            pytest.param([404], 200, "expected one of [404], got 200", id="list-of-one"),
        ],
    )
    def test_mismatch_message(self, status, actual, message):
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify(status=status), httpx.Response(actual))
        assert str(excinfo.value) == f"Status code doesn't match: {message}"

    @pytest.mark.parametrize(
        "status",
        [
            pytest.param("{{ y }}", id="whole"),
            # Refused even though 200 would have passed on the other entry.
            pytest.param([200, "{{ y }}"], id="list-entry"),
        ],
    )
    def test_template_text_is_refused(self, status):
        """A template can render to another template's text (``x`` saved as
        ``"{{ y }}"``), which re-validates as the field's template branch. It
        failed as a mismatch against `{{ y }}` before; it is no status at all."""
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify(status=status), httpx.Response(200))
        assert str(excinfo.value) == "verify.status must resolve to a status code or a class such as 2xx, got '{{ y }}'"

    def test_status_zero_is_not_treated_as_absent(self):
        """The status gate is `is not None`, not truthiness."""
        verify = Verify.model_construct(status=0, headers={}, expressions=[], user_functions=[], body=ResponseBody())
        with pytest.raises(VerificationError, match="Status code doesn't match"):
            process_verify(verify, httpx.Response(200, json={}))


class TestBodySchema:
    # A byte-order mark, which editors on Windows write, failed the stage as invalid JSON.
    @pytest.mark.parametrize("prefix", ["", "\ufeff"], ids=["plain", "byte-order-mark"])
    def test_schema_file_is_loaded(self, tmp_path, prefix):
        schema_path = tmp_path / "schema.json"
        schema_path.write_text(prefix + json.dumps({"type": "object", "required": ["id"]}), encoding="utf-8")
        process_verify(Verify(body=ResponseBody(schema=str(schema_path))), httpx.Response(200, json={"id": 123}))

    @pytest.mark.parametrize(
        "content",
        [
            None,
            # UnicodeDecodeError is a ValueError, not a JSONDecodeError, so a
            # narrower except let it escape the chain-abort machinery.
            b'{"type": "\xff\xfe object"}',
            TOO_DEEP_TO_PARSE,
        ],
        ids=["missing", "non-utf8", "too-deep"],
    )
    def test_unreadable_schema_file_fails_cleanly(self, tmp_path, content):
        schema_path = tmp_path / "schema.json"
        if content is not None:
            schema_path.write_bytes(content)
        with pytest.raises(VerificationError, match="Error reading body schema file"):
            on_bounded_stack(process_verify, Verify(body=ResponseBody(schema=str(schema_path))), httpx.Response(200, json={"id": 1}))

    def test_schema_file_that_is_not_a_json_schema_fails_cleanly(self, tmp_path):
        """Valid JSON, invalid JSON Schema: only compiling it can tell, so the
        failure must still be a clean verification error naming the file."""
        schema_path = tmp_path / "schema.json"
        schema_path.write_text(json.dumps({"type": 12}))
        with pytest.raises(VerificationError, match="Invalid JSON Schema in file"):
            process_verify(Verify(body=ResponseBody(schema=str(schema_path))), httpx.Response(200, json={}))

    @pytest.mark.parametrize(
        "schema",
        [
            # The meta-schema's `format: regex` check declares only re.error, so
            # a pattern that re.compile rejects any other way escaped the stage raw.
            {"type": "string", "pattern": "a{4294967296}"},
            {"type": "string", "pattern": "(" * 1000 + ")" * 1000},
            # No regex involved: the meta-validator itself recurses too deep, so
            # a tolerant regex format checker alone would not cover it.
            functools.reduce(lambda inner, _: {"not": inner}, range(500), {"type": "string"}),
            # The meta-check fails cleanly, but the error's str() pretty-prints
            # the deep `type` value, inside the except clause.
            {"type": functools.reduce(lambda inner, _: [inner], range(1_000), [])},
        ],
        ids=["pattern-overflow", "pattern-nesting", "schema-nesting", "error-text-nesting"],
    )
    def test_schema_file_whose_meta_check_crashes_fails_cleanly(self, tmp_path, schema):
        """A meta-check that raises something other than SchemaError must still
        fail the stage as a verification error naming the file, not a bare
        traceback with no request/response report."""
        schema_path = tmp_path / "schema.json"
        schema_path.write_text(json.dumps(schema))
        with pytest.raises(VerificationError, match=r"Invalid JSON Schema in file '.*schema\.json': "):
            process_verify(Verify(body=ResponseBody(schema=str(schema_path))), httpx.Response(200, json="x"))

    @pytest.mark.parametrize(
        ("pattern", "error"),
        [
            pytest.param("a{4294967296}", "the repetition number is too large", id="overflow"),
            pytest.param("(" * 5000 + ")" * 5000, "maximum recursion depth exceeded", id="recursion"),
        ],
    )
    def test_schema_file_pattern_re_cannot_compile_fails_its_check(self, tmp_path, pattern, error):
        """Checking the file's schema compiles its patterns, and re raises
        OverflowError or RecursionError, not a SchemaError, for one too big: it
        escaped the step, and took the step's other failures with it. An
        inline schema's is refused when the model is validated."""
        schema_path = tmp_path / "schema.json"
        schema_path.write_text(json.dumps({"type": "object", "properties": {"a": {"type": "string", "pattern": pattern}}}))
        verify = {"status": 201, "body": {"schema": str(schema_path), "contains": ["zzz"]}}
        assert str(_failure(verify, httpx.Response(200, json={"a": "x"}))).split("\n") == [
            "3 verification checks failed:",
            "  1. Status code doesn't match: expected 201, got 200",
            f"  2. Invalid JSON Schema in file '{schema_path}': {error}",
            "  3. Body doesn't contain 'zzz'",
        ]

    @pytest.mark.parametrize(
        ("response", "message"),
        [
            pytest.param(NOT_JSON, "response is not valid JSON", id="text"),
            # The schema check shares the jmespath check's parse (one per
            # verify step), and so how it fails: json raises a bare ValueError
            # for an int past Python's digit limit, and RecursionError for
            # valid JSON nested past what it can parse. Both escaped as a raw
            # traceback here.
            pytest.param(httpx.Response(200, content=b'{"a": ' + b"1" * 5000 + b"}"), "response is not valid JSON", id="int-too-long"),
            pytest.param(httpx.Response(200, content=b"[" * 200_000 + b"]" * 200_000), "response JSON is nested too deeply to parse", id="too-deep"),
        ],
    )
    def test_non_json_response_fails_cleanly(self, response, message):
        with pytest.raises(VerificationError, match=f"^Cannot validate schema, {message}: "):
            process_verify(Verify(body=ResponseBody(schema={"type": "object"})), response)

    # json parses a body nested a thousand levels deep, on every platform, but
    # jsonschema recurses on it, pretty-printing the value that failed or
    # descending into it: a RecursionError escaped as a raw traceback, past the
    # report. And once every check runs, past an unrelated status failure
    # found first. (Five thousand levels is past what the decoder parses on
    # Windows, where it fails as a body too deep to parse instead.)
    DEEP = httpx.Response(200, content=TOO_DEEP_TO_WALK)

    def test_violation_in_a_body_too_deep_to_show(self):
        message = str(_failure({"status": 201, "body": {"schema": {"type": "object"}}}, self.DEEP))
        assert message.split("\n") == [
            "2 verification checks failed:",
            "  1. Status code doesn't match: expected 201, got 200",
            "  2. Body schema validation failed: the value does not satisfy 'type', at $",
            f"     Value (array): {'[' * 200}... (2000 characters)",
        ]

    def test_body_too_deep_to_validate(self):
        """A schema recursing as deep as the body cannot be checked on it."""
        schema = {"type": "array", "items": {"$ref": "#"}}
        with pytest.raises(VerificationError, match="^Cannot validate schema, response or schema is nested too deeply: maximum recursion depth exceeded"):
            process_verify(Verify(body=ResponseBody(schema=schema)), self.DEEP)

    @pytest.mark.parametrize(
        ("fmt", "value"),
        [
            ("email", "user@example.com"),
            ("ipv4", "192.0.2.1"),
            ("date", "2026-09-27"),
        ],
    )
    def test_conforming_format_passes(self, fmt, value):
        schema = {"type": "object", "properties": {"v": {"type": "string", "format": fmt}}}
        process_verify(Verify(body=ResponseBody(schema=schema)), httpx.Response(200, json={"v": value}))

    @pytest.mark.parametrize(
        ("fmt", "value"),
        [
            ("email", "not-an-email"),
            ("ipv4", "999.0.2.1"),
            ("date", "2026-13-45"),
            # `regex` means Python `re` syntax, as the docs say: a valid
            # ECMA-262 named group is not a 'regex'.
            ("regex", r"(?<year>\d{4})"),
            # The checker's `re.compile` raises OverflowError / RecursionError,
            # which jsonschema does not count as a format failure: they escaped
            # as a raw traceback with no request/response report.
            ("regex", "a{4294967296}"),
        ],
        ids=["email", "ipv4", "date", "regex-ecma-only", "regex-overflow"],
    )
    def test_nonconforming_format_fails(self, fmt, value):
        """`format` was only an annotation (no format checker was passed), so
        the documented `"format": "email"` accepted any string."""
        schema = {"type": "object", "properties": {"v": {"type": "string", "format": fmt}}}
        expected = re.escape(f"Body schema validation failed: {value!r} is not a {fmt!r}")
        with pytest.raises(VerificationError, match=expected):
            process_verify(Verify(body=ResponseBody(schema=schema)), httpx.Response(200, json={"v": value}))

    def test_nonconforming_format_of_a_pattern_too_deep_fails(self):
        """`re.compile` raises RecursionError on this one, as it overflows on
        the one above. jsonschema's sentence would quote its 10,000
        characters: the rule is named instead, and the value cut."""
        value = "(" * 5000 + ")" * 5000
        schema = {"type": "object", "properties": {"v": {"type": "string", "format": "regex"}}}
        message = str(_failure({"body": {"schema": schema}}, httpx.Response(200, json={"v": value})))
        assert message == f"Body schema validation failed: the value does not satisfy 'format', at $.v\nValue (string): {_cut(value)}"

    @pytest.mark.parametrize(
        ("dialect", "checked"),
        [
            (None, True),
            ("https://json-schema.org/draft/2020-12/schema", True),
            ("http://json-schema.org/draft-07/schema#", False),
        ],
        ids=["default", "draft-2020-12", "draft-07"],
    )
    def test_checked_formats_follow_the_declared_dialect(self, dialect, checked):
        """The checker is the dialect's own, not jsonschema's catch-all
        FormatChecker, so `uuid` (defined from Draft 2019-09 on) is checked
        under the default 2020-12 but not under Draft 7, as the docs promise."""
        schema = {"type": "object", "properties": {"v": {"type": "string", "format": "uuid"}}}
        if dialect is not None:
            schema["$schema"] = dialect
        verify = Verify(body=ResponseBody(schema=schema))
        response = httpx.Response(200, json={"v": "nope"})
        if checked:
            with pytest.raises(VerificationError, match="'nope' is not a 'uuid'"):
                process_verify(verify, response)
        else:
            process_verify(verify, response)


class TestSchemaFailureHidesSecrets:
    """jsonschema's words quote the value that failed and the schema it
    failed: where either says a secret, the plugin's own words take their
    place."""

    @pytest.mark.parametrize(
        ("schema", "body", "message"),
        [
            pytest.param(
                {"required": ["access_token"]},
                {"error": "invalid_grant"},
                '\'access_token\' is a required property, at $\nValue (object): {"error": "invalid_grant"}',
                id="required",
            ),
            pytest.param({"properties": {"token": {"type": "string"}}}, {"token": 5}, "the value does not satisfy 'type', at $.token\nValue (number): [REDACTED]", id="type"),
            pytest.param(
                {"type": "array"},
                {"user": "ann", "token": "s3cret"},
                'the value does not satisfy \'type\', at $\nValue (object): {"user": "ann", "token": "[REDACTED]"}',
                id="holds-a-secret",
            ),
            pytest.param(
                {"properties": {"password": {"const": "s3cret-2"}}},
                {"password": "s3cret"},
                "the value does not satisfy 'const', at $.password\nValue (string): [REDACTED]",
                id="secret-in-the-schema",
            ),
            pytest.param(
                {"additionalProperties": False},
                {"password": "s3cret"},
                'Additional properties are not allowed (\'password\' was unexpected), at $\nValue (object): {"password": "[REDACTED]"}',
                id="additional-properties",
            ),
            # The value is a property's name, which is no secret.
            pytest.param(
                {"propertyNames": {"maxLength": 5}}, {"access_token": "s3cret"}, "'access_token' is too long, at $\nValue (string): \"access_token\"", id="property-names"
            ),
            pytest.param(
                {"properties": {"propertyNames": {"properties": {"token": {"type": "integer"}}}}},
                {"propertyNames": {"token": "s3cret"}},
                "the value does not satisfy 'type', at $.propertyNames.token\nValue (string): [REDACTED]",
                id="a-property-called-property-names",
            ),
            # Nothing in "value" says it is a secret: what is beside it does.
            pytest.param(
                {"properties": {"value": {"type": "integer"}}},
                {"name": "DB_PASSWORD", "value": "s3cret"},
                "the value does not satisfy 'type', at $.value\nValue (string): [REDACTED]",
                id="labelled-value",
            ),
            # jsonschema puts a `false` schema's failure at the parent's path.
            pytest.param(
                {"properties": {"token": False}}, {"token": "s3cret"}, 'the value does not satisfy \'false\', at $\nValue (object): {"token": "[REDACTED]"}', id="false-schema"
            ),
            pytest.param(
                {"properties": {"user": {"properties": {"note": False}}}},
                {"user": {"note": JWT}},
                'the value does not satisfy \'false\', at $.user\nValue (object): {"note": "[REDACTED]"}',
                id="false-schema-of-a-jwt",
            ),
            # Draft 3's failure is at the property that is missing.
            pytest.param(
                {"$schema": "http://json-schema.org/draft-03/schema#", "properties": {"token": {"required": True}}},
                {"id": 1},
                "'token' is a required property, at $.token\nValue (object): {\"id\": 1}",
                id="draft-3-required",
            ),
            pytest.param(
                {"properties": {"reset": {"maxLength": 5}}},
                {"reset": "https://a.test/r?token=s3cret"},
                "the value does not satisfy 'maxLength', at $.reset\nValue (string): \"https://a.test/r?token=[REDACTED]\"",
                id="hidden-in-part",
            ),
            pytest.param(
                {"properties": {"ids": {"items": {"enum": [JWT]}}}}, {"ids": [7]}, "the value does not satisfy 'enum', at $.ids[0]\nValue (number): 7", id="jwt-in-the-schema"
            ),
        ],
    )
    def test_message(self, schema, body, message):
        assert str(_failure({"body": {"schema": schema}}, httpx.Response(200, json=body))) == f"Body schema validation failed: {message}"

    def test_msgpack_body_is_read_by_the_codec(self):
        response = httpx.Response(200, content=msgpack.packb({"token": b"s3cret"}))
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"properties": {"token": {"type": "string"}}}}}), response, codec="msgpack")
        assert str(failure.value) == "Body schema validation failed: the value does not satisfy 'type', at $.token\nValue (binary): [REDACTED]"

    def test_failure_of_a_message(self):
        """A boolean of a message is shown, as in every failure message."""
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"properties": {"secret": {"type": "integer"}}}}}), MessageSubject({"secret": True, "id": 1}))
        assert str(failure.value) == "Body schema validation failed: the value does not satisfy 'type', at $.secret\nValue (boolean): true"

    @pytest.mark.parametrize(
        ("schema", "message"),
        [
            # Below the object: the place stops at it, and says so.
            pytest.param(
                {"properties": {"nested": {"properties": {"apiUser": {"type": "integer"}}}}}, "the value does not satisfy 'type', inside $.credentials", id="member-below"
            ),
            pytest.param({"additionalProperties": {"type": "object"}}, "the value does not satisfy 'type', inside $.credentials", id="member-the-schema-does-not-name"),
            pytest.param({"properties": {"pins": {"items": {"type": "integer"}}}}, "the value does not satisfy 'type', inside $.credentials", id="element-below"),
            pytest.param({"properties": {"pins": {"maxItems": 1}}}, "the value does not satisfy 'maxItems', inside $.credentials", id="length-below"),
            pytest.param({"properties": {"nested": {"required": ["otp"]}}}, "the value does not satisfy 'required', inside $.credentials", id="required-below"),
            pytest.param({"properties": {"admin": {"const": False}}}, "the value does not satisfy 'const', inside $.credentials", id="boolean-below"),
            # About the object itself: no sentence of jsonschema's that
            # quotes its keys, or says which it has not.
            pytest.param({"additionalProperties": False}, "the value does not satisfy 'additionalProperties', at $.credentials", id="additional-properties"),
            pytest.param({"required": ["otp"]}, "the value does not satisfy 'required', at $.credentials", id="required"),
            pytest.param({"propertyNames": {"maxLength": 3}}, "the value does not satisfy 'maxLength', at $.credentials", id="property-names"),
            pytest.param({"type": "array"}, "the value does not satisfy 'type', at $.credentials", id="type"),
            # Draft 3's failure is at the property that is missing.
            pytest.param(
                {"$schema": "http://json-schema.org/draft-03/schema#", "properties": {"otp": {"required": True}}},
                "the value does not satisfy 'required', inside $.credentials",
                id="draft-3-required",
            ),
        ],
    )
    def test_failure_in_an_object_a_message_hides_whole(self, schema, message):
        """Under a secret's name a message's object is hidden whole, its keys
        and the length of its lists with it: a violation in it is placed at
        the object, and worded by the rule alone. The place named every key
        that led to the value (``$.credentials.nested.apiUser``), and
        jsonschema's sentence the keys the object has (``'admin', 'nested',
        'pin' were unexpected``)."""
        subject = MessageSubject({"op": "pong", "credentials": {"user": "ann", "pin": 1234567, "admin": True, "pins": [1, 2, "x"], "nested": {"apiUser": "x"}}})
        scoped = {key: schema.pop(key) for key in list(schema) if key == "$schema"} | {"properties": {"credentials": schema}}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": scoped}}), subject)
        assert str(failure.value) == f"Body schema validation failed: {message}\nValue (object): [REDACTED]"

    def test_failure_in_a_list_a_message_hides_whole(self):
        subject = MessageSubject({"tokens_issued": 2, "passwords": ["a1", 5]})
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"properties": {"passwords": {"items": {"type": "string"}}}}}}), subject)
        assert str(failure.value) == "Body schema validation failed: the value does not satisfy 'type', inside $.passwords\nValue (array): [REDACTED]"

    def test_failure_in_an_object_of_a_message_with_the_message_keys_off(self):
        """Nothing is hidden then, and the place leads to the value."""
        subject = MessageSubject({"credentials": {"nested": {"apiUser": "x" * 1200}}})
        schema = {"properties": {"credentials": {"properties": {"nested": {"properties": {"apiUser": {"type": "integer"}}}}}}}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": schema}}), subject, redaction=NO_REDACTION)
        assert str(failure.value).startswith("Body schema validation failed: the value does not satisfy 'type', at $.credentials.nested.apiUser\nValue (string): \"xxx")

    @pytest.mark.parametrize(
        ("schema", "redaction", "start"),
        [
            pytest.param({"properties": {"id": {"type": "string"}}}, DEFAULT_REDACTION, "5 is not of type 'string'\n\nFailed validating 'type'", id="harmless"),
            pytest.param({"properties": {"access_token": {"type": "integer"}}}, NO_REDACTION, "'s3cret' is not of type 'integer'\n\nFailed validating 'type'", id="off"),
        ],
    )
    def test_reads_as_before(self, schema, redaction, start):
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": schema}}), httpx.Response(200, json={"id": 5, "access_token": "s3cret"}), redaction=redaction)
        assert str(failure.value).startswith(f"Body schema validation failed: {start}")

    def test_secret_in_a_body_too_deep_to_show(self):
        deep = httpx.Response(200, content=b'{"token": "s3cret", "deep": ' + b"[" * 2_500 + b"]" * 2_500 + b"}")
        message = str(_failure({"body": {"schema": {"type": "array"}}}, deep))
        assert message.startswith("Body schema validation failed: the value does not satisfy 'type', at $\nValue (object): ")
        assert "s3cret" not in message


def _cut(value) -> str:
    """A value as a failure line shows it: its first 200 characters."""
    text = json.dumps(value)
    return text if len(text) <= 200 else f"{text[:200]}... ({len(text)} characters)"


class TestSchemaFailureIsBounded:
    """jsonschema's words print the value that failed whole, in its sentence
    and again pretty-printed, and the schema with it: 97 kB of report for one
    check of a 43 kB body. They are kept up to what the report shows of a
    body, 1000 characters; past that the plugin's own words take their place,
    as they do for a secret, with jsonschema's sentence where that is no
    longer than a failure's line."""

    ITEMS = [{"id": n, "name": f"item-{n}"} for n in range(400)]

    @pytest.mark.parametrize(
        ("schema", "body", "message"),
        [
            # The sentence quotes the whole array: `[{'id': 0, ...}] is too long`.
            pytest.param(
                {"properties": {"items": {"maxItems": 3}}},
                {"items": ITEMS},
                f"the value does not satisfy 'maxItems', at $.items\nValue (array): {_cut(ITEMS)}",
                id="sentence-quotes-the-value",
            ),
            # One that quotes 600 characters is no failure's line, though short
            # enough to print alone.
            pytest.param(
                {"properties": {"name": {"maxLength": 5}}},
                {"name": "y" * 600},
                f"the value does not satisfy 'maxLength', at $.name\nValue (string): {_cut('y' * 600)}",
                id="sentence-longer-than-a-line",
            ),
            # The sentence is short, and the body is printed under it.
            pytest.param({"required": ["phone"]}, {"items": ITEMS}, f"'phone' is a required property, at $\nValue (object): {_cut({'items': ITEMS})}", id="value"),
            pytest.param(
                {"properties": {"id": {"type": "string", "description": "An identifier. " * 80}}},
                {"id": 5},
                "5 is not of type 'string', at $.id\nValue (number): 5",
                id="schema",
            ),
            # jsonschema puts a `false` schema's failure at the parent's path.
            pytest.param(
                {"properties": {"items": False}}, {"items": ITEMS}, f"the value does not satisfy 'false', at $\nValue (object): {_cut({'items': ITEMS})}", id="false-schema"
            ),
            pytest.param(
                {"propertyNames": {"maxLength": 5, "description": "A short name. " * 80}},
                {"identifier": 1},
                "'identifier' is too long, at $\nValue (string): \"identifier\"",
                id="property-name",
            ),
            # The place is as long as the keys that lead to it, a map keyed by
            # long texts: jsonschema's words are too long by it alone.
            pytest.param(
                {"additionalProperties": {"type": "string"}},
                {"k" * 1200: 5},
                f"5 is not of type 'string', at $.{'k' * 198}... (1202 characters)\nValue (number): 5",
                id="place-longer-than-a-line",
            ),
        ],
    )
    def test_message(self, schema, body, message):
        assert str(_failure({"body": {"schema": schema}}, httpx.Response(200, json=body))) == f"Body schema validation failed: {message}"

    def test_shows_what_the_report_shows(self):
        """Off, the values are shown as everywhere; on, as much as the copy has."""
        verify = Verify.model_validate({"body": {"schema": {"properties": {"tokens": {"maxItems": 3}}}}})
        tokens = [f"s3cret-{n}" for n in range(200)]
        response = httpx.Response(200, json={"tokens": tokens})
        with pytest.raises(VerificationError) as shown:
            process_verify(verify, response, redaction=NO_REDACTION)
        assert str(shown.value) == f"Body schema validation failed: the value does not satisfy 'maxItems', at $.tokens\nValue (array): {_cut(tokens)}"
        with pytest.raises(VerificationError) as hidden:
            process_verify(verify, response, redaction=Redaction(message_keys=["tokens"]))
        assert str(hidden.value) == f"Body schema validation failed: the value does not satisfy 'maxItems', at $.tokens\nValue (array): {_cut(['[REDACTED]'] * 200)}"

    def test_sentence_about_names_is_bounded_too(self):
        """Beside a secret, jsonschema's sentence is kept where it quotes
        names alone. That of `additionalProperties` quotes every name the
        schema does not know: it is as long as the object is wide."""
        body = {f"field_{n}": n for n in range(60)} | {"password": "s3cret"}
        message = str(_failure({"body": {"schema": {"additionalProperties": False}}}, httpx.Response(200, json=body)))
        assert message == f"Body schema validation failed: the value does not satisfy 'additionalProperties', at $\nValue (object): {_cut(body | {'password': '[REDACTED]'})}"

    @pytest.mark.parametrize("redaction", [DEFAULT_REDACTION, NO_REDACTION], ids=["default", "disabled"])
    def test_failure_of_a_msgpack_body_with_timestamps(self, redaction):
        """A MessagePack body's timestamps are no JSON: the value is shown
        all the same, each of them as the report shows it, and one that is
        the value at the place is named a timestamp."""
        events = [{"id": n, "kind": "created", "at": msgpack.Timestamp(1700000000 + n, 0)} for n in range(12)]
        shown = [event | {"at": f"2023-11-14T22:13:{20 + n}Z"} for n, event in enumerate(events)]

        def message(schema: dict, body: dict) -> str:
            with pytest.raises(VerificationError) as failure:
                process_verify(Verify.model_validate({"body": {"schema": schema}}), _msgpack(body), redaction=redaction)
            return str(failure.value)

        assert message({"required": ["next_page"]}, {"events": events}) == (
            f"Body schema validation failed: 'next_page' is a required property, at $\nValue (object): {_cut({'events': shown})}"
        )
        assert message({"properties": {"events": {"maxItems": 10}}}, {"events": events}) == (
            f"Body schema validation failed: the value does not satisfy 'maxItems', at $.events\nValue (array): {_cut(shown)}"
        )
        documented = {"properties": {"at": {"type": "string", "description": "When it happened. " * 60}}}
        assert message(documented, events[0]) == (
            "Body schema validation failed: Timestamp(seconds=1700000000, nanoseconds=0) is not of type 'string', at $.at\nValue (timestamp): \"2023-11-14T22:13:20Z\""
        )

    def test_failure_of_a_msgpack_body_keyed_by_binary(self):
        body = {b"raw": 1, "items": self.ITEMS}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"required": ["phone"]}}}), _msgpack(body), redaction=NO_REDACTION)
        assert str(failure.value) == "Body schema validation failed: 'phone' is a required property, at $\nValue (object): (not JSON: holds a map key that is not text)"

    @pytest.mark.parametrize(
        "schema",
        [
            pytest.param({"patternProperties": {"^x": {"type": "integer"}}}, id="pattern-properties"),
            pytest.param({"properties": {"nested": {"patternProperties": {"^x": {"type": "integer"}}}}}, id="below"),
            pytest.param({"properties": {"rows": {"items": {"patternProperties": {"^x": {"type": "integer"}}}}}}, id="in-an-array-alone"),
            # Each looks for the keys the patterns beside it match.
            pytest.param({"patternProperties": {"^x": {}}, "additionalProperties": {"type": ["integer", "string", "object"]}}, id="additional-properties-beside"),
            pytest.param({"patternProperties": {"^x": {}}, "unevaluatedProperties": {"type": ["integer", "string", "object"]}}, id="unevaluated-properties-beside"),
            pytest.param({"$ref": "#/$defs/keyed", "$defs": {"keyed": {"patternProperties": {"^x": {"type": "integer"}}}}}, id="referenced"),
        ],
    )
    @pytest.mark.parametrize("redaction", [DEFAULT_REDACTION, NO_REDACTION], ids=["default", "disabled"])
    def test_pattern_properties_over_a_binary_key_of_a_msgpack_body(self, schema, redaction):
        """jsonschema matches a ``patternProperties`` pattern against every
        key, and ``re`` refuses bytes: the failure blamed the schema (``a
        schema it references is not valid: cannot use a string pattern on a
        bytes-like object``), and no attempt retried it. It is the body's
        key that cannot be read, which another response may not have, said
        as for a key of another kind; nothing of the body is shown."""
        body = {"password": "s3cret", b"raw": 1, "id": 7, "nested": {b"k": 1, "x": 1}}
        if "rows" in schema.get("properties", {}):
            body = {"password": "s3cret", "rows": [{"x": 1}, {b"k": 1}]}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": schema}}), _msgpack(body), redaction=redaction)
        assert str(failure.value) == (
            "Cannot validate schema, response is MessagePack with map keys that are not text (binary), "
            "which a patternProperties of the schema cannot read: JSON Schema addresses text keys only"
        )
        assert failure.value.retryable is True

    def test_pattern_properties_beside_a_binary_key_they_are_not_held_to(self):
        """Where no pattern meets the key, the schema is checked."""
        body = {b"raw": 1, "nested": {"x1": "one"}}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"properties": {"nested": {"patternProperties": {"^x": {"type": "integer"}}}}}}}), _msgpack(body))
        assert str(failure.value).startswith("Body schema validation failed: 'one' is not of type 'integer'")

    @pytest.mark.parametrize(
        ("body", "raised"),
        [
            # Another crash over a body keyed by binary is not the key's.
            pytest.param({b"raw": 1}, lambda: operator.lt(1, "a"), id="type-error-of-another-kind"),
            # Nor is the same crash over a body that has no such key.
            pytest.param({"raw": 1}, lambda: re.search("a", _BYTES), id="no-binary-key"),
        ],
    )
    def test_crash_that_is_not_a_pattern_meeting_a_binary_key_is_left_to_the_schema(self, monkeypatch, body, raised):
        monkeypatch.setattr(BodySchema, "validate", lambda self, instance: raised())
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"type": "object"}}}), _msgpack(body))
        assert str(failure.value).startswith("Cannot validate against inline body schema, a schema it references is not valid: ")
        assert failure.value.retryable is False

    @pytest.mark.parametrize("redaction", [DEFAULT_REDACTION, NO_REDACTION], ids=["default", "disabled"])
    @pytest.mark.parametrize(
        ("body", "schema", "message"),
        [
            # jsonschema's words are too long by the value alone.
            pytest.param(
                {"password": "s3cret", b"raw": "x" * 1200, "id": 1},
                {"properties": {"password": {"type": "string"}}, "additionalProperties": {"type": "integer"}},
                f"the value does not satisfy 'type', at $[0x726177]\nValue (string): {_cut('x' * 1200)}",
                id="value-too-long",
            ),
            pytest.param(
                {b"raw": {"rows": [{"note": "y" * 1200}]}},
                {"additionalProperties": {"properties": {"rows": {"items": {"properties": {"note": {"maxLength": 5}}}}}}},
                f"the value does not satisfy 'maxLength', at $[0x726177].rows[0].note\nValue (string): {_cut('y' * 1200)}",
                id="below-the-key",
            ),
        ],
    )
    def test_violation_under_a_binary_key_of_a_msgpack_body(self, redaction, body, schema, message):
        """jsonschema cannot write a place that a binary key leads to: its
        ``json_path`` raised a TypeError out of the step, and pytest's
        traceback printed the step's arguments, the body among them. The
        place is written by the plugin, such a key as its bytes in hex."""
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": schema}}), _msgpack(body), redaction=redaction)
        assert str(failure.value) == f"Body schema validation failed: {message}"

    def test_hidden_value_under_a_binary_key_of_a_msgpack_body(self):
        """The same place, where the short form is for what the value hides."""
        body = {b"raw": {"password": "s3cret"}, "id": 1}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"additionalProperties": {"type": "integer"}}}}), _msgpack(body))
        assert str(failure.value) == 'Body schema validation failed: the value does not satisfy \'type\', at $[0x726177]\nValue (object): {"password": "[REDACTED]"}'

    def test_failure_of_a_message(self):
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"required": ["phone"]}}}), MessageSubject({"items": self.ITEMS}))
        assert str(failure.value) == f"Body schema validation failed: 'phone' is a required property, at $\nValue (object): {_cut({'items': self.ITEMS})}"

    def test_jsonschema_s_words_are_kept_up_to_what_the_report_shows_of_a_body(self):
        schema = {"required": ["phone"]}
        kept = set()
        for count in range(80):
            body = {"items": list(range(count))}
            [error] = jsonschema.Draft202012Validator(schema).iter_errors(body)
            message = str(_failure({"body": {"schema": schema}}, httpx.Response(200, json=body)))
            if len(str(error)) <= 1000:
                assert message == f"Body schema validation failed: {error}"
            else:
                assert message == f"Body schema validation failed: 'phone' is a required property, at $\nValue (object): {_cut(body)}"
            kept.add(len(str(error)) <= 1000)
        assert kept == {True, False}

    @pytest.mark.parametrize(("length", "kept"), [(1000, True), (1001, False)], ids=["the-limit", "one-past-it"])
    def test_jsonschema_s_words_are_kept_up_to_the_limit_to_the_character(self, length, kept):
        """The documented limit is 1000 characters: jsonschema's words of just
        that many are printed, of one more are not."""
        schema = {"required": ["phone"]}

        def violation(pad: int) -> tuple[dict, jsonschema.ValidationError]:
            body = {"note": "x" * pad}
            [error] = jsonschema.Draft202012Validator(schema).iter_errors(body)
            return body, error

        body, error = next((body, error) for body, error in map(violation, range(1200)) if len(str(error)) == length)
        message = str(_failure({"body": {"schema": schema}}, httpx.Response(200, json=body)))
        if kept:
            assert message == f"Body schema validation failed: {error}"
        else:
            assert message == f"Body schema validation failed: 'phone' is a required property, at $\nValue (object): {_cut(body)}"

    @pytest.mark.parametrize(("length", "kept"), [(200, True), (201, False)], ids=["a-line", "one-past-it"])
    def test_jsonschema_s_sentence_is_kept_up_to_a_line_to_the_character(self, length, kept):
        """In the plugin's words, jsonschema's sentence stays where it is no
        longer than a failure's line shows of a value, 200 characters."""
        name = "y" * (length - len("'' is too long"))
        schema = {"properties": {"name": {"maxLength": 5, "description": "A short name. " * 80}}}
        [error] = jsonschema.Draft202012Validator(schema).iter_errors({"name": name})
        assert len(error.message) == length
        sentence = error.message if kept else "the value does not satisfy 'maxLength'"
        message = str(_failure({"body": {"schema": schema}}, httpx.Response(200, json={"name": name})))
        assert message == f"Body schema validation failed: {sentence}, at $.name\nValue (string): {_cut(name)}"

    def test_nothing_is_copied_where_nothing_is_hidden(self, monkeypatch):
        """With the message keys off the value shows as it is, and no
        redacted copy of the body is made to show it."""
        monkeypatch.setattr(failure_text, "copy_body", lambda *args, **kwargs: pytest.fail("copied"))
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": {"required": ["phone"]}}}), httpx.Response(200, json={"items": self.ITEMS}), redaction=NO_REDACTION)
        assert str(failure.value) == f"Body schema validation failed: 'phone' is a required property, at $\nValue (object): {_cut({'items': self.ITEMS})}"

    def test_body_too_deep_to_pretty_print(self):
        """Short enough to print, but pretty-printing recurses, and stops
        short of a value nested some hundreds of levels deep, which json
        parses: the plugin's words show it, as they show one too long."""
        deep = httpx.Response(200, content=b'{"deep": ' + b"[" * 450 + b"]" * 450 + b"}")
        message = str(_failure({"body": {"schema": {"required": ["phone"]}}}, deep))
        assert message == f"Body schema validation failed: 'phone' is a required property, at $\nValue (object): {_cut(deep.json())}"


class TestBodySchemaFileWithPointer:
    """A schema taken out of a document by a JSON pointer, its references
    resolved across the document and into local files (`body_schema`), each
    problem one failure naming the file and the pointer."""

    OPENAPI = {
        "openapi": "3.1.0",
        "components": {
            "schemas": {
                "User": {
                    "type": "object",
                    "required": ["id", "email"],
                    "properties": {"id": {"type": "integer"}, "email": {"$ref": "common.json#/$defs/Email"}, "role": {"$ref": "#/components/schemas/Role"}},
                },
                "Role": {"enum": ["admin", "user"]},
                "Invalid": {"type": 12},
                "Missing": {"$ref": "missing.json"},
                "Nowhere": {"$ref": "#/components/schemas/Nobody"},
                "Pair": {"prefixItems": [{"type": "string"}, {"type": "integer"}]},
                "ByName": {"$ref": "#/components/schemas/Pair/prefixItems/first"},
            }
        },
    }

    @pytest.fixture
    def api(self, tmp_path):
        """The OpenAPI document one directory down from the scenario's, a file
        its schemas reference beside it."""
        (tmp_path / "api").mkdir()
        (tmp_path / "api" / "openapi.json").write_text(json.dumps(self.OPENAPI))
        (tmp_path / "api" / "common.json").write_text(json.dumps({"$defs": {"Email": {"type": "string", "format": "email"}}}))
        return tmp_path

    def _verify(self, schema, body, scenario_dir, *, ref_root=None, status=None):
        verify = {"body": {"schema": schema}, **({"status": status} if status else {})}
        process_verify(Verify.model_validate(verify), httpx.Response(200, json=body), scenario_dir, ref_bounds=ReferenceBounds(ref_root, 3))

    def _failure(self, schema, body, scenario_dir, **kwargs):
        with pytest.raises(VerificationError) as excinfo:
            self._verify(schema, body, scenario_dir, **kwargs)
        return str(excinfo.value)

    def test_component_passes(self, api):
        self._verify("api/openapi.json#/components/schemas/User", {"id": 1, "email": "a@example.com", "role": "user"}, api, ref_root=api)

    def test_violation_reads_as_any_schema_violation(self, api):
        """The schema path is the target's own: jsonschema does not put the
        $ref that reached it in the path."""
        message = self._failure("api/openapi.json#/components/schemas/User", {"id": 1, "email": "a@example.com", "role": "root"}, api)
        assert message.startswith("Body schema validation failed: 'root' is not one of ['admin', 'user']\n\nFailed validating 'enum' in schema['properties']['role']:")

    def test_format_is_checked_in_a_referenced_file(self, api):
        """c00053f's format checking applies to what a reference reaches."""
        message = self._failure("api/openapi.json#/components/schemas/User", {"id": 1, "email": "nope"}, api)
        assert message.startswith("Body schema validation failed: 'nope' is not a 'email'")

    @pytest.mark.parametrize(
        ("pointer", "reason"),
        [
            pytest.param("/components/schemas/Nobody", "'#/components/schemas' has no key 'Nobody'", id="missing-key"),
            pytest.param("/components/schemas/User/required/2", "'#/components/schemas/User/required' is an array of 2, with no item '2'", id="index-out-of-range"),
            pytest.param("/openapi/x", "'#/openapi' is a string, with nothing in it to select", id="into-a-string"),
        ],
    )
    def test_pointer_leading_nowhere(self, api, pointer, reason):
        message = self._failure(f"api/openapi.json#{pointer}", {}, api)
        assert message == f"Body schema pointer '#{pointer}' leads nowhere in file '{api / 'api' / 'openapi.json'}': {reason}"

    @pytest.mark.parametrize(
        ("name", "content", "error"),
        [
            # The OS's own words, the path quoted as Python quotes it (its
            # backslashes doubled, on Windows).
            pytest.param("nope.json", None, NOT_FOUND + ": {path}", id="missing"),
            pytest.param("bad.json", "{not json", "Expecting property name enclosed in double quotes", id="not-json"),
        ],
    )
    def test_unreadable_file_names_the_pointer(self, api, name, content, error):
        path = api / "api" / name
        if content is not None:
            path.write_text(content)
        message = self._failure(f"api/{name}#/components/schemas/User", {}, api)
        prefix = f"Error reading body schema file '{path}#/components/schemas/User': "
        assert message.startswith(prefix)
        assert re.match(error.format(path=re.escape(repr(str(path)))), message.removeprefix(prefix))

    def test_path_no_file_can_have_is_one_failure(self, tmp_path):
        """A NUL, one JSON \\u escape away: the OS call raises ValueError, which
        escaped as a traceback and took the step's other failures with it.
        Shown escaped."""
        message = self._failure("a\x00b.json", {}, tmp_path, status=201)
        # Escaped as repr() escapes it: a Windows path's backslashes too.
        shown = repr(str(tmp_path / "a\x00b.json"))[1:-1]
        *lines, last = message.split("\n")
        assert lines == ["2 verification checks failed:", "  1. Status code doesn't match: expected 201, got 200"]
        # Python's own words from there on, which change with its patch releases.
        assert last.startswith(f"  2. Error reading body schema file '{shown}': ")
        assert "embedded null" in last

    @pytest.mark.parametrize(
        ("ref", "reason"),
        [
            pytest.param(
                "../../../../common.json",
                "exceeds the maximum parent traversal depth of 3 (httpchain_ref_parent_traversal_depth), as a scenario's $include path would",
                id="too-many-parents",
            ),
            pytest.param(
                "/etc/common.json",
                "is an absolute path, which is not allowed: a reference to a file is a path relative to the file it is in, as a scenario's $include path is",
                id="absolute",
            ),
        ],
    )
    def test_reference_path_rules(self, api, ref, reason):
        """The carrier passes httpchain_ref_parent_traversal_depth with the
        rootdir: the rules a scenario's $include path keeps."""
        scenario_dir = api / "a" / "b" / "c" / "d"
        message = self._failure({"$ref": ref}, {}, scenario_dir, ref_root=api)
        assert message == f"Cannot resolve a reference in inline body schema: $ref {ref!r} {reason}"

    def test_pointer_to_an_invalid_schema(self, api):
        message = self._failure("api/openapi.json#/components/schemas/Invalid", {}, api)
        assert message.startswith(f"Invalid JSON Schema in file '{api / 'api' / 'openapi.json'}#/components/schemas/Invalid': 12 is not valid under any of the given schemas")

    @pytest.mark.parametrize(
        ("component", "reason"),
        [
            pytest.param("Missing", "$ref 'missing.json' names {missing}, which does not exist", id="missing-file"),
            # Not referencing's own message, which quotes the whole document.
            pytest.param("Nowhere", "$ref '#/components/schemas/Nobody' points to nothing in {openapi}", id="pointer-to-nothing"),
            # What referencing lets through, int() refusing an index by a
            # name: in `validate --deep`'s words, not as an invalid schema.
            pytest.param("ByName", "$ref '#/components/schemas/Pair/prefixItems/first' cannot be resolved: invalid literal for int() with base 10: 'first'", id="array-by-a-name"),
        ],
    )
    def test_unresolvable_reference(self, api, component, reason):
        message = self._failure(f"api/openapi.json#/components/schemas/{component}", {}, api)
        openapi = api / "api" / "openapi.json"
        where = f"body schema file '{openapi}#/components/schemas/{component}'"
        assert message == f"Cannot resolve a reference in {where}: {reason.format(missing=api / 'api' / 'missing.json', openapi=openapi)}"

    def test_bundled_schema_resolves_by_its_ids(self, tmp_path):
        """The bundling form: a root `$id` is the base of the references
        inside it, so `/schemas/email` names the embedded resource, not an
        absolute file path to refuse."""
        schema = {
            "$id": "https://example.com/schemas/user",
            "type": "object",
            "properties": {"email": {"$ref": "/schemas/email"}},
            "$defs": {"email": {"$id": "/schemas/email", "type": "string", "format": "email"}},
        }
        self._verify(schema, {"email": "a@example.com"}, tmp_path, ref_root=tmp_path)
        assert self._failure(schema, {"email": "nope"}, tmp_path, ref_root=tmp_path).startswith("Body schema validation failed: 'nope' is not a 'email'")

    def test_reference_outside_the_root(self, api):
        """The carrier passes pytest's rootdir, which a scenario's $include
        must stay within too."""
        project = api / "api" / "project"
        project.mkdir()
        message = self._failure({"$ref": "../common.json"}, {}, project, ref_root=project)
        assert message == (
            f"Cannot resolve a reference in inline body schema: $ref '../common.json' names {api / 'api' / 'common.json'}, outside the reference root "
            f"{project.resolve()}: a schema's references must stay within it, as a scenario's $include must"
        )

    def test_remote_reference(self, tmp_path):
        message = self._failure({"$ref": "https://schemas.example.com/user.json"}, {}, tmp_path)
        assert message == (
            "Cannot resolve a reference in inline body schema: $ref 'https://schemas.example.com/user.json' names https://schemas.example.com/user.json, "
            "a remote document: remote references are not fetched, so keep it in a local file"
        )

    @pytest.mark.parametrize(
        ("referenced", "body", "reason"),
        [
            # Meta-checked when validating against it fails: each keyword
            # crashed on what its meta-schema refuses, in its own words
            # (jsonschema's UnknownType, re.error, a TypeError comparing).
            pytest.param({"type": "strin"}, 1, "'strin' is not valid under any of the given schemas", id="unknown-type"),
            pytest.param({"type": "string", "pattern": "("}, "x", "'(' is not a 'regex'", id="pattern-re-refuses"),
            pytest.param({"type": "integer", "minimum": "5"}, 1, "'5' is not of type 'number'", id="minimum-not-a-number"),
            # A reference that is not a string ('int' object has no attribute
            # 'partition'), a document that is not a schema ('list' object
            # has no attribute 'items').
            pytest.param({"$ref": 5}, 1, "5 is not of type 'string'", id="reference-not-a-string"),
            pytest.param({"$ref": None}, 1, "None is not of type 'string'", id="reference-null"),
            pytest.param([{"type": "integer"}], 1, "[{'type': 'integer'}] is not of type 'object', 'boolean'", id="document-a-list"),
            pytest.param(None, 1, "None is not of type 'object', 'boolean'", id="document-null"),
        ],
    )
    def test_invalid_schema_a_reference_reaches(self, tmp_path, referenced, body, reason):
        """Named by the reference, as `validate --deep` names it."""
        (tmp_path / "bad.json").write_text(json.dumps(referenced))
        message = self._failure({"$ref": "bad.json"}, body, tmp_path)
        assert message.startswith(f"Cannot validate against inline body schema: $ref 'bad.json' points to an invalid JSON Schema: {reason}\n")

    def test_invalid_schema_is_named_by_the_reference_nearest_to_it(self, tmp_path):
        """Through a component that references another, in the document the
        pointer selects it from: the reference to the invalid one, whatever
        references lead there."""
        components = {"A": {"properties": {"x": {"$ref": "#/components/schemas/B"}}}, "B": {"items": {"$ref": "#/components/schemas/C"}}, "C": {"$ref": ["#/components/schemas/B"]}}
        (tmp_path / "openapi.json").write_text(json.dumps({"openapi": "3.1.0", "components": {"schemas": components}}))
        message = self._failure("openapi.json#/components/schemas/A", {"x": [1]}, tmp_path)
        where = f"body schema file '{tmp_path / 'openapi.json'}#/components/schemas/A'"
        assert message.startswith(
            f"Cannot validate against {where}: $ref '#/components/schemas/C' points to an invalid JSON Schema: ['#/components/schemas/B'] is not of type 'string'\n"
        )

    def test_crash_nothing_accounts_for(self, tmp_path, monkeypatch):
        """Where the target's meta-check itself runs out of stack, it tells
        nothing: the keyword's crash is what the step reports."""
        (tmp_path / "list.json").write_text(json.dumps([{"type": "integer"}]))

        def too_deep(cls, schema, **kwargs):
            raise RecursionError("maximum recursion depth exceeded")

        verify = Verify.model_validate({"body": {"schema": {"$ref": "list.json"}}})
        monkeypatch.setattr(jsonschema.Draft202012Validator, "check_schema", classmethod(too_deep))
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, httpx.Response(200, json=1), tmp_path, ref_bounds=ReferenceBounds(None, 3))
        assert str(excinfo.value) == "Cannot validate against inline body schema, a schema it references is not valid: 'list' object has no attribute 'items'"

    def test_reference_that_is_not_a_string_where_the_dialect_allows_one(self, tmp_path):
        """Draft 4's meta-schema says nothing of `$ref`: an unresolvable
        reference, not a crash on it, in the words deep uses."""
        schema = {"$schema": "http://json-schema.org/draft-04/schema#", "properties": {"a": {"$ref": 5}}}
        (tmp_path / "d4.json").write_text(json.dumps(schema))
        message = self._failure("d4.json", {"a": 1}, tmp_path)
        assert message == f"Cannot resolve a reference in body schema file '{tmp_path / 'd4.json'}': $ref 5 is not a string: a reference is a URI reference"

    @pytest.mark.parametrize(
        ("document", "pointer", "reason"),
        [
            # urljoin's TypeError, "Cannot mix str and non-str arguments".
            pytest.param({"$id": 5, "$defs": {"a": {"type": "integer"}}}, "/$defs/a", "$id 5 is not a string: an $id is a URI reference", id="root-id-a-number"),
            # Draft 4 reads it with startswith(): "'dict' object has no
            # attribute 'startswith'".
            pytest.param(
                {"$schema": "http://json-schema.org/draft-04/schema#", "definitions": {"wrap": {"id": {"type": "string"}, "definitions": {"a": {"type": "integer"}}}}},
                "/definitions/wrap/definitions/a",
                'id {"type": "string"} is not a string: an id is a URI reference',
                id="draft-4-id-on-the-way-an-object",
            ),
        ],
    )
    def test_id_that_is_not_a_string_on_the_pointer_s_way(self, tmp_path, document, pointer, reason):
        """JSON Schema reads it before the schema, so no body passes, in the
        words `validate --deep` uses, which crashed on it."""
        (tmp_path / "doc.json").write_text(json.dumps(document))
        message = self._failure(f"doc.json#{pointer}", 1, tmp_path)
        assert message == f"Cannot resolve a reference in body schema file '{tmp_path / 'doc.json'}#{pointer}': {reason}"

    def test_template_text_is_refused(self):
        """A template can render to another template's text, which the
        field's template branch takes as it is: a file named '{{ y }}' was
        looked for."""
        message = str(_failure({"body": {"schema": "{{ y }}"}}))
        assert message == "verify.body.schema must resolve to a JSON Schema or a schema file, got '{{ y }}'"

    def test_listed_among_the_step_s_other_failures(self, api):
        message = self._failure("api/openapi.json#/components/schemas/Nobody", {}, api, status=201)
        assert message.split("\n") == [
            "2 verification checks failed:",
            "  1. Status code doesn't match: expected 201, got 200",
            f"  2. Body schema pointer '#/components/schemas/Nobody' leads nowhere in file '{api / 'api' / 'openapi.json'}': '#/components/schemas' has no key 'Nobody'",
        ]


class TestExpressions:
    def test_bools_pass(self):
        process_verify(Verify(expressions=[True, True]), httpx.Response(200))

    def test_false_fails(self):
        with pytest.raises(VerificationError, match="Expression 1 failed"):
            process_verify(Verify(expressions=[True, False, True]), httpx.Response(200))

    @staticmethod
    def _failure(expressions: list, context: dict) -> str:
        verify = Verify.model_validate({"expressions": expressions})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, httpx.Response(200), render=verify_renderer(verify, context))
        return str(excinfo.value)

    def test_false_names_its_template_as_written(self):
        """Which condition failed, without counting the step's entries: the
        template, never what it read, which can be a credential, as skip_if's
        failure names its own."""
        message = self._failure(["{{ limit > 1 }}", " {{ token == 'guess' and limit > 5 }}\n"], {"limit": 3, "token": "s3cret"})
        assert message == """Expression 1 failed: "{{ token == 'guess' and limit > 5 }}" evaluated to False"""

    def test_long_template_is_cut(self):
        template = "{{ " + " or ".join(f"limit == {n}" for n in range(100, 130)) + " }}"
        message = self._failure([template], {"limit": 3})
        assert message == f"Expression 0 failed: '{template[:199]}... ({len(template) + 2} characters) evaluated to False"

    def test_false_written_as_one_has_no_template_to_name(self):
        assert self._failure([False], {}) == "Expression 0 failed: evaluated to False"

    @pytest.mark.parametrize(
        ("value", "type_name"),
        [
            # `{{ response.status }}` against a 500: a value written where a
            # predicate belongs, truthy, and asserting nothing.
            pytest.param(500, "int", id="truthy-int"),
            # Forgetting the `{{ }}` leaves an always-truthy string behind.
            pytest.param("response.status == 200", "str", id="missing-braces"),
            pytest.param("", "str", id="falsy-str"),
            # Why `expressions` needs nothing from the carrier's rendered-away
            # guard: substitution rewrites the list element-wise, so a
            # rendered-away entry arrives here as None and fails the bool contract.
            pytest.param(None, "NoneType", id="rendered-away"),
            # The failure once quoted the value's repr, which a `vars` object
            # this deep overflowed, escaping as a bare RecursionError.
            pytest.param(convert_dict_to_namespace({"deep": nested("x", LOADABLE_BUT_DEEP)}), "VarsNamespace", id="vars-object-nested-hundreds-deep"),
        ],
    )
    def test_non_bool_is_rejected_naming_its_type(self, value, type_name):
        with pytest.raises(VerificationError, match=f"Verify expression 0 must evaluate to bool, got {type_name}"):
            process_verify(Verify(expressions=[value]), httpx.Response(200))

    def test_non_bool_failure_leaves_the_value_out(self):
        """The value can be a credential (`{{ response.headers['Set-Cookie'] }}`),
        which the report redacts among the headers: the failure names its
        type only, as skip_if's does."""
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify(expressions=["sid=s3cr3t; Path=/"]), httpx.Response(200))
        assert str(excinfo.value) == "Verify expression 0 must evaluate to bool, got str, a value written where a condition belongs"


@pytest.mark.parametrize(
    ("matcher", "message"),
    [
        ({"contains": ["goodbye"]}, "Body doesn't contain 'goodbye'"),
        ({"not_contains": ["hello"]}, "Body contains 'hello' while it shouldn't"),
        ({"matches": ["z{3}"]}, r"Body doesn't match 'z\{3\}'"),
        ({"not_matches": ["wor"]}, "Body matches 'wor' while it shouldn't"),
    ],
    ids=["contains", "not_contains", "matches", "not_matches"],
)
def test_body_text_matcher_failure(matcher, message):
    with pytest.raises(VerificationError, match=message):
        process_verify(Verify(body=ResponseBody(**matcher)), httpx.Response(200, content=b"hello world"))


class TestBodyIsDecodedOnlyForATextCheck:
    """httpx keeps the decoded text on the response, a second copy of the body
    for as long as the response is held: a step asks for it only where one of
    its text checks reads it."""

    @pytest.fixture
    def decoded(self, monkeypatch):
        """Whether the step decoded the body of the response it was given."""
        text = httpx.Response.text
        reads = []
        monkeypatch.setattr(httpx.Response, "text", property(lambda response: reads.append(1) or text.fget(response)))
        return lambda: bool(reads)

    @pytest.mark.parametrize(
        "verify",
        [
            pytest.param({"status": 200}, id="status"),
            pytest.param({"headers": {"Content-Type": {"contains": "json"}}}, id="headers"),
            pytest.param({"jmespath": {"data.id": 42}}, id="jmespath"),
            pytest.param({"expressions": [True]}, id="expressions"),
            pytest.param({"body": {"schema": {"type": "object"}}}, id="schema"),
        ],
    )
    def test_step_without_one_leaves_the_body_undecoded(self, decoded, verify):
        process_verify(Verify.model_validate(verify), httpx.Response(200, json=BODY))
        assert not decoded()

    @pytest.mark.parametrize("check", ResponseBody.TEXT_CHECKS)
    def test_each_text_check_reads_the_text(self, decoded, check):
        operand = "Alice" if check in ("contains", "matches") else "Bob"
        process_verify(Verify.model_validate({"body": {check: [operand]}}), httpx.Response(200, json=BODY))
        assert decoded()


@pytest.mark.parametrize(
    ("matcher", "redaction", "message"),
    [
        pytest.param({"not_contains": ["s3cret"]}, DEFAULT_REDACTION, "Body contains '[REDACTED]' (not_contains[0]) while it shouldn't", id="not-contains"),
        # Which one it is, the text no longer says.
        pytest.param({"not_contains": ["x9", "s3cret"]}, DEFAULT_REDACTION, "Body contains '[REDACTED]' (not_contains[1]) while it shouldn't", id="not-contains-second"),
        pytest.param({"not_matches": ["s3c.et"]}, DEFAULT_REDACTION, "Body matches '[REDACTED]' (not_matches[0]) while it shouldn't", id="not-matches"),
        pytest.param({"not_contains": ["access_token"]}, DEFAULT_REDACTION, "Body contains 'access_token' while it shouldn't", id="not-contains-shown-part"),
        # Not in the body, so it says nothing of it.
        pytest.param({"contains": ["guess"]}, DEFAULT_REDACTION, "Body doesn't contain 'guess'", id="contains"),
        pytest.param({"contains": [JWT]}, DEFAULT_REDACTION, "Body doesn't contain '[REDACTED]' (contains[0])", id="contains-jwt"),
        pytest.param(
            {"matches": ["x", JWT]},
            DEFAULT_REDACTION,
            "2 verification checks failed:\n  1. Body doesn't match 'x'\n  2. Body doesn't match '[REDACTED]' (matches[1])",
            id="matches-jwt",
        ),
        pytest.param({"not_contains": ["s3cret"]}, NO_REDACTION, "Body contains 's3cret' while it shouldn't", id="off"),
        pytest.param({"contains": [JWT]}, NO_REDACTION, f"Body doesn't contain '{JWT}'", id="off-jwt"),
    ],
)
def test_body_text_checks_hide_secrets(matcher, redaction, message):
    with pytest.raises(VerificationError) as failure:
        process_verify(Verify.model_validate({"body": matcher}), httpx.Response(200, json={"access_token": "s3cret"}), redaction=redaction)
    assert str(failure.value) == message


@pytest.mark.parametrize(
    ("verify", "message"),
    [
        pytest.param({"body": {"not_contains": ["'s3cret' is"]}}, "Body contains '[REDACTED]' (not_contains[0]) while it shouldn't", id="not-contains"),
        pytest.param({"jmespath": {"detail": "OK"}}, """JMESPath 'detail' doesn't match: expected "OK", got "'[REDACTED]' is too short\"""", id="jmespath"),
    ],
)
def test_checks_of_a_response_that_quotes_what_the_request_hides(verify, message):
    request = httpx.Request("POST", "https://x.test/", json={"password": "s3cret"})
    with pytest.raises(VerificationError) as failure:
        process_verify(Verify.model_validate(verify), httpx.Response(400, json={"detail": "'s3cret' is too short"}, request=request))
    assert str(failure.value) == message


def test_place_counts_operands_that_did_not_render():
    """A hidden operand is named by its place in the scenario's list."""
    verify = Verify.model_validate({"body": {"not_contains": ["{{ missing }}", "s3cret"]}})
    with pytest.raises(VerificationError) as failure:
        process_verify(verify, httpx.Response(200, json={"access_token": "s3cret"}), render=verify_renderer(verify, {}))
    assert str(failure.value).split("\n")[-1] == "  2. Body contains '[REDACTED]' (not_contains[1]) while it shouldn't"


@pytest.mark.parametrize(
    ("redaction", "shown"),
    [
        pytest.param(DEFAULT_REDACTION, "[REDACTED]", id="hidden"),
        pytest.param(NO_REDACTION, JWT, id="off"),
        pytest.param(Redaction(headers=["!X-Id"]), JWT, id="shown-header"),
    ],
)
@pytest.mark.parametrize(("key", "verb"), [("contains", "contain"), ("matches", "match")])
def test_header_matcher_hides_a_jwt_operand(key, verb, redaction, shown):
    with pytest.raises(VerificationError) as failure:
        process_verify(Verify.model_validate({"headers": {"X-Id": {key: JWT}}}), _COOKIE_RESPONSE, redaction=redaction)
    assert str(failure.value) == f"Header 'X-Id' (value: '7') doesn't {verb} '{shown}'"


_COOKIE_RESPONSE = httpx.Response(200, headers=[("set-cookie", "sid=abc; Path=/"), ("set-cookie", "csrf=def; Path=/"), ("x-id", "7")])


@pytest.mark.parametrize(
    ("headers", "redaction", "message"),
    [
        pytest.param(
            {"Set-Cookie": "sid=guess; Path=/"},
            DEFAULT_REDACTION,
            # The expected value is a whole value of the header, so it is redacted too.
            "Header 'Set-Cookie' doesn't match: expected sid=[REDACTED]; Path=/, got sid=[REDACTED]; Path=/, csrf=[REDACTED]; Path=/",
            id="exact-match",
        ),
        pytest.param({"Authorization": "Bearer abc"}, DEFAULT_REDACTION, "Header 'Authorization' doesn't match: expected [REDACTED], got None", id="exact-match-absent"),
        pytest.param(
            {"Set-Cookie": {"contains": "Secure"}},
            DEFAULT_REDACTION,
            # A failed contains/matches operand is not in the value, so it
            # reveals nothing of it: shown as written.
            "Header 'Set-Cookie' (value: 'sid=[REDACTED]; Path=/, csrf=[REDACTED]; Path=/') doesn't contain 'Secure'",
            id="matcher",
        ),
        pytest.param(
            {"Set-Cookie": {"not_contains": "abc"}},
            DEFAULT_REDACTION,
            # A failed not_contains operand is part of the value: the session a
            # logout check says must be gone is the secret the value hides.
            "Header 'Set-Cookie' (value: 'sid=[REDACTED]; Path=/, csrf=[REDACTED]; Path=/') contains '[REDACTED]' while it shouldn't",
            id="not-contains-hidden-part",
        ),
        pytest.param(
            {"Set-Cookie": {"not_matches": "sid=a.c"}},
            DEFAULT_REDACTION,
            "Header 'Set-Cookie' (value: 'sid=[REDACTED]; Path=/, csrf=[REDACTED]; Path=/') matches '[REDACTED]' while it shouldn't",
            id="not-matches-hidden-part",
        ),
        # An operand whose text the shown value already holds reveals nothing more.
        pytest.param(
            {"Set-Cookie": {"not_contains": "csrf="}},
            DEFAULT_REDACTION,
            "Header 'Set-Cookie' (value: 'sid=[REDACTED]; Path=/, csrf=[REDACTED]; Path=/') contains 'csrf=' while it shouldn't",
            id="not-contains-shown-part",
        ),
        pytest.param(
            {"Set-Cookie": {"not_matches": "Path=/"}},
            DEFAULT_REDACTION,
            "Header 'Set-Cookie' (value: 'sid=[REDACTED]; Path=/, csrf=[REDACTED]; Path=/') matches 'Path=/' while it shouldn't",
            id="not-matches-shown-part",
        ),
        pytest.param({"X-Id": "8"}, DEFAULT_REDACTION, "Header 'X-Id' doesn't match: expected 8, got 7", id="unlisted-header"),
        # Nothing of it is hidden, so a pattern that is not its literal text
        # is still shown: it was once "[REDACTED]" for a value shown whole.
        pytest.param({"X-Id": {"not_matches": "^[0-9]$"}}, DEFAULT_REDACTION, "Header 'X-Id' (value: '7') matches '^[0-9]$' while it shouldn't", id="unlisted-header-not-matches"),
        pytest.param(
            {"Set-Cookie": {"not_matches": "sid=a.c"}},
            NO_REDACTION,
            "Header 'Set-Cookie' (value: 'sid=abc; Path=/, csrf=def; Path=/') matches 'sid=a.c' while it shouldn't",
            id="disabled-not-matches",
        ),
        pytest.param(
            {"Set-Cookie": "sid=guess; Path=/"},
            NO_REDACTION,
            "Header 'Set-Cookie' doesn't match: expected sid=guess; Path=/, got sid=abc; Path=/, csrf=def; Path=/",
            id="disabled",
        ),
        pytest.param(
            {"Set-Cookie": {"not_contains": "abc"}},
            NO_REDACTION,
            "Header 'Set-Cookie' (value: 'sid=abc; Path=/, csrf=def; Path=/') contains 'abc' while it shouldn't",
            id="disabled-not-contains",
        ),
    ],
)
def test_header_failure_message_redacts_the_value(headers, redaction, message):
    """A header check's message is printed with the report, so a redacted
    header's value is hidden there as it is in the report sections."""
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify(headers=headers), _COOKIE_RESPONSE, redaction=redaction)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("header", "pattern", "shown", "error"),
    [
        pytest.param("X-Id", "{{ ( }}", "'{{ ( }}'", "missing ), unterminated subpattern at position 3", id="re-error"),
        pytest.param("X-Id", "a{4294967296}{{ x }}", "'a{4294967296}{{ x }}'", "the repetition number is too large", id="overflow"),
        # Its text is in the part of the value the redaction hides.
        pytest.param("Set-Cookie", "({{ x }}", "[REDACTED]", "missing ), unterminated subpattern at position 0", id="hidden-part"),
    ],
)
@pytest.mark.parametrize("key", ["matches", "not_matches"])
def test_header_pattern_re_refuses_fails_its_check(header, pattern, shown, error, key):
    """Template text a template rendered passes a header matcher's template
    branch, and ``re`` may refuse it (a pattern saved from a response): its
    check fails, and the step's other failures are still reported."""
    response = httpx.Response(200, headers=[("set-cookie", "sid=({{ x }}; Path=/"), ("x-id", "7")])
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate({"status": 201, "headers": {header: {key: pattern}}}), response)
    value = "'sid=[REDACTED]; Path=/'" if header == "Set-Cookie" else "'7'"
    assert str(excinfo.value).split("\n") == [
        "2 verification checks failed:",
        "  1. Status code doesn't match: expected 201, got 200",
        f"  2. Header '{header}' (value: {value}): {key} must resolve to a regular expression, got {shown} ({error})",
    ]


BODY = {
    "data": {"id": 42, "name": "Alice", "tags": ["new", "sale"], "meta": {"page": 1}},
    "items": [{"name": "Apple", "price": 1.5}, {"name": "Banana", "price": 0.25}, {"name": "Cherry", "price": 12}],
    "active": True,
    "count": 3,
    "deleted_at": None,
}
JSON_BODY = httpx.Response(200, json=BODY)


def _verify_jmespath(jmespath: dict, response: httpx.Response = JSON_BODY) -> None:
    process_verify(Verify(jmespath=jmespath), response)


class TestJmespath:
    """``verify.jmespath``: each expression's value against a value it must
    equal, or against a matcher every key of which must hold."""

    @pytest.mark.parametrize(
        "jmespath",
        [
            pytest.param({"data.id": 42, "data.name": "Alice", "active": True, "deleted_at": None}, id="scalars"),
            pytest.param({"data.tags": ["new", "sale"], "length(items)": 3, "items[?price > `1`].name": ["Apple", "Cherry"]}, id="arrays-and-functions"),
            # JSON equality: an int equals the float of the same value, deeply.
            pytest.param({"count": 3.0, "items[2]": {"eq": {"name": "Cherry", "price": 12.0}}}, id="int-equals-float"),
            # A missing path extracts null, as a null does.
            pytest.param({"no.such.path": None, "data.missing": {"type": "null"}}, id="missing-path-is-null"),
            pytest.param({"data.meta": {"eq": {"page": 1}}, "data.id": {"ne": 41}, "data": {"ne": None}}, id="eq-ne"),
            pytest.param({"items[0].price": {"gt": 1, "ge": 1.5, "lt": 2, "le": 1.5}, "count": {"ge": 3, "le": 3}}, id="orderings"),
            pytest.param({"data.name": {"contains": "lic", "not_contains": "bob"}}, id="contains-substring"),
            pytest.param({"data.tags": {"contains": "new", "not_contains": "old"}, "items[*].price": {"contains": 12.0}}, id="contains-element"),
            pytest.param({"data.meta": {"contains": "page", "not_contains": "size"}}, id="contains-key"),
            pytest.param({"data.name": {"matches": "^A", "not_matches": "^B"}}, id="patterns"),
            pytest.param({"data.tags": {"length": 2}, "data.name": {"length": 5}, "data.meta": {"length": 1}}, id="lengths"),
            pytest.param(
                {
                    "data.name": {"type": "string"},
                    "count": {"type": "integer"},
                    "items[0].price": {"type": "number"},
                    "items[2].price": {"type": "number"},
                    "active": {"type": "boolean"},
                    "data.tags": {"type": "array"},
                    "data": {"type": "object"},
                    "deleted_at": {"type": "null"},
                },
                id="types",
            ),
            pytest.param({"items[*].price": {"contains": 12, "length": 3, "type": "array"}}, id="several-keys"),
        ],
    )
    def test_passes(self, jmespath):
        _verify_jmespath(jmespath)

    @pytest.mark.parametrize(
        ("jmespath", "message"),
        [
            pytest.param({"data.id": 43}, "JMESPath 'data.id' doesn't match: expected 43, got 42", id="value"),
            # JSON equality: a boolean is never a number, text never a number.
            pytest.param({"active": 1}, "JMESPath 'active' doesn't match: expected 1, got true", id="bool-is-not-1"),
            pytest.param({"count": True}, "JMESPath 'count' doesn't match: expected true, got 3", id="1-is-not-bool"),
            pytest.param({"data.id": "42"}, "JMESPath 'data.id' doesn't match: expected \"42\", got 42", id="text-is-not-a-number"),
            # Two arrays, or two objects, and where they first differ.
            pytest.param(
                {"data.tags": ["new"]},
                'JMESPath \'data.tags\' doesn\'t match: expected ["new"], got ["new", "sale"]; first difference at [1]: expected no such element, got "sale"',
                id="array",
            ),
            pytest.param(
                {"data.meta": {"eq": {"page": True}}},
                'JMESPath \'data.meta\' doesn\'t match: expected eq {"page": true}, got {"page": 1}; first difference at page: expected true, got 1',
                id="nested-bool-is-not-1",
            ),
            # null cannot tell a missing path from a null value either way.
            pytest.param({"data.missing": {"ne": None}}, "JMESPath 'data.missing' doesn't match: expected ne null, got null", id="ne-null-on-missing"),
            pytest.param({"deleted_at": {"ne": None}}, "JMESPath 'deleted_at' doesn't match: expected ne null, got null", id="ne-null-on-null"),
            # Equal values have no first difference.
            pytest.param({"data.meta": {"ne": {"page": 1.0}}}, 'JMESPath \'data.meta\' doesn\'t match: expected ne {"page": 1.0}, got {"page": 1}', id="ne-object"),
            pytest.param({"count": {"gt": 3}}, "JMESPath 'count' doesn't match: expected gt 3, got 3", id="gt"),
            pytest.param({"count": {"ge": 3.5}}, "JMESPath 'count' doesn't match: expected ge 3.5, got 3", id="ge"),
            pytest.param({"count": {"lt": 3}}, "JMESPath 'count' doesn't match: expected lt 3, got 3", id="lt"),
            pytest.param({"count": {"le": 2}}, "JMESPath 'count' doesn't match: expected le 2, got 3", id="le"),
            pytest.param({"data.name": {"contains": "Bob"}}, 'JMESPath \'data.name\' doesn\'t match: expected contains "Bob", got "Alice"', id="contains-substring"),
            pytest.param(
                {"data.tags": {"not_contains": "new"}}, 'JMESPath \'data.tags\' doesn\'t match: expected not_contains "new", got ["new", "sale"]', id="not-contains-element"
            ),
            # An element is found by JSON equality: true is not 1.
            pytest.param(
                {"items[*].price": {"contains": True}}, "JMESPath 'items[*].price' doesn't match: expected contains true, got [1.5, 0.25, 12]", id="contains-element-bool"
            ),
            pytest.param({"data.meta": {"contains": "size"}}, 'JMESPath \'data.meta\' doesn\'t match: expected contains "size", got {"page": 1}', id="contains-key"),
            pytest.param({"data.name": {"matches": "^B"}}, 'JMESPath \'data.name\' doesn\'t match: expected matches "^B", got "Alice"', id="matches"),
            pytest.param({"data.name": {"not_matches": "l"}}, 'JMESPath \'data.name\' doesn\'t match: expected not_matches "l", got "Alice"', id="not-matches"),
            # integer is a number written without a fraction; no number is a boolean.
            pytest.param({"items[0].price": {"type": "integer"}}, "JMESPath 'items[0].price' doesn't match: expected type integer, got 1.5 (number)", id="type-integer"),
            pytest.param({"active": {"type": "number"}}, "JMESPath 'active' doesn't match: expected type number, got true (boolean)", id="type-bool-is-no-number"),
            pytest.param({"data.missing": {"type": "string"}}, "JMESPath 'data.missing' doesn't match: expected type string, got null (null)", id="type-missing"),
            pytest.param({"data.tags": {"length": 3}}, 'JMESPath \'data.tags\' doesn\'t match: expected length 3, got ["new", "sale"] (length 2)', id="length"),
            # Every key must hold, each a check of its own: here gt alone fails.
            pytest.param({"count": {"lt": 10, "gt": 5}}, "JMESPath 'count' doesn't match: expected gt 5, got 3", id="all-keys-must-hold"),
        ],
    )
    def test_mismatch_message(self, jmespath, message):
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath(jmespath)
        assert str(excinfo.value) == message

    @pytest.mark.parametrize(
        ("jmespath", "message"),
        [
            # A value the key cannot judge fails; it never passes vacuously.
            pytest.param({"data.name": {"gt": 0}}, "JMESPath 'data.name': gt needs a number, got \"Alice\" (string)", id="gt-on-string"),
            pytest.param({"active": {"le": 1}}, "JMESPath 'active': le needs a number, got true (boolean)", id="le-on-bool"),
            pytest.param({"data.missing": {"lt": 1}}, "JMESPath 'data.missing': lt needs a number, got null (null)", id="lt-on-missing"),
            pytest.param({"count": {"matches": "3"}}, "JMESPath 'count': matches needs a string, got 3 (number)", id="matches-on-number"),
            pytest.param({"count": {"not_matches": "3"}}, "JMESPath 'count': not_matches needs a string, got 3 (number)", id="not-matches-on-number"),
            pytest.param({"count": {"contains": 3}}, "JMESPath 'count': contains needs a string, array or object, got 3 (number)", id="contains-on-number"),
            pytest.param(
                {"data.missing": {"not_contains": "x"}}, "JMESPath 'data.missing': not_contains needs a string, array or object, got null (null)", id="not-contains-on-missing"
            ),
            pytest.param({"data.name": {"contains": 1}}, "JMESPath 'data.name': contains on a string needs a string to look for, got 1 (number)", id="contains-number-in-string"),
            pytest.param(
                {"data.meta": {"not_contains": None}},
                "JMESPath 'data.meta': not_contains on an object needs a key (a string) to look for, got null (null)",
                id="not-contains-null-key",
            ),
            pytest.param({"count": {"length": 1}}, "JMESPath 'count': length needs a string, array or object, got 3 (number)", id="length-on-number"),
        ],
    )
    def test_value_the_key_cannot_judge_fails(self, jmespath, message):
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath(jmespath)
        assert str(excinfo.value) == message

    @pytest.mark.parametrize(
        ("matcher", "message"),
        [
            # Template text a template rendered passes the template branch, as
            # verify.status's does: refused by name, never compared, before
            # the value is looked at.
            pytest.param({"gt": "{{ y }}"}, "gt must resolve to a number, got '{{ y }}'", id="gt"),
            pytest.param({"type": "{{ y }}"}, "type must resolve to one of string, number, integer, boolean, array, object, null, got '{{ y }}'", id="type"),
            pytest.param({"length": "{{ y }}"}, "length must resolve to a non-negative integer, got '{{ y }}'", id="length"),
            pytest.param({"matches": "[{{ y }}"}, "matches must resolve to a regular expression, got '[{{ y }}' (unterminated character set at position 0)", id="matches"),
        ],
    )
    def test_template_text_operand_is_refused(self, matcher, message):
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({"data.name": matcher})
        assert str(excinfo.value) == f"JMESPath 'data.name': {message}"

    @pytest.mark.parametrize(
        ("pattern", "error"),
        [
            pytest.param("a{4294967296}{{ x }}", "the repetition number is too large", id="overflow"),
            pytest.param("(" * 5000 + "{{ x }}" + ")" * 5000, "maximum recursion depth exceeded", id="recursion"),
        ],
    )
    @pytest.mark.parametrize("key", ["matches", "not_matches"])
    def test_template_text_pattern_re_cannot_compile_fails_its_check(self, pattern, error, key):
        """For a repeat count or a nesting too big, re raises OverflowError or
        RecursionError, not re.error: raised out of the step, it took the step's
        other failures with it."""
        verify = {"status": 201, "jmespath": {"data.name": {key: pattern}}, "body": {"contains": ["zzz"]}}
        assert str(_failure(verify)).split("\n") == [
            "3 verification checks failed:",
            "  1. Status code doesn't match: expected 201, got 200",
            f"  2. JMESPath 'data.name': {key} must resolve to a regular expression, got {pattern!r} ({error})",
            "  3. Body doesn't contain 'zzz'",
        ]

    def test_null_operand_is_an_element(self):
        _verify_jmespath({"list": {"contains": None}}, httpx.Response(200, json={"list": [1, None]}))
        with pytest.raises(VerificationError, match=r"expected not_contains null, got \[1, null\]"):
            _verify_jmespath({"list": {"not_contains": None}}, httpx.Response(200, json={"list": [1, None]}))

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param(NOT_JSON, id="text"),
            pytest.param(httpx.Response(204), id="empty"),
            pytest.param(httpx.Response(200, content=b"\xff\xfe{"), id="not-utf8"),
            # json raises a bare ValueError for an int past Python's digit limit.
            pytest.param(httpx.Response(200, content=b'{"a": ' + b"1" * 5000 + b"}"), id="int-too-long"),
            pytest.param(COMMENTED_JSON, id="comment"),
            pytest.param(TRAILING_COMMA_JSON, id="trailing-comma"),
        ],
    )
    def test_non_json_body_fails_cleanly(self, response):
        with pytest.raises(VerificationError, match="^Cannot check verify.jmespath, response is not valid JSON: "):
            _verify_jmespath({"a": 1}, response)

    def test_body_nested_too_deeply_fails_cleanly(self):
        """json raises RecursionError, not a ValueError, for valid JSON nested
        past what it can parse: a stage failure, not a raw traceback."""
        response = httpx.Response(200, content=b"[" * 200_000 + b"]" * 200_000)
        with pytest.raises(VerificationError, match="^Cannot check verify.jmespath, response JSON is nested too deeply to parse: "):
            _verify_jmespath({"a": 1}, response)

    def test_json_null_body_is_null_everywhere(self):
        _verify_jmespath({"a": None, "@": {"type": "null"}}, httpx.Response(200, content=b"null"))

    @pytest.mark.parametrize(
        ("expression", "body", "reason"),
        [
            # jmespath's type error, its value shown as JSON, not as a repr.
            pytest.param("length(count)", BODY, "length() needs string or array or object, got 3 (number)", id="wrong-type"),
            pytest.param("keys(flags)", {"flags": [True, None]}, "keys() needs object, got [true, null] (array)", id="wrong-type-shown-as-json"),
            # Compiled at validation, but only called against a body.
            pytest.param("lenght(count)", BODY, "Unknown function: lenght()", id="unknown-function"),
            pytest.param("length(count, count)", BODY, "Expected 1 argument for function length(), received 2", id="argument-count"),
            # jmespath hands these to Python's math and `in` unchecked: json
            # reads 1e400 as inf, and NaN as it is.
            pytest.param("ceil(x)", b'{"x": 1e400}', "cannot convert float infinity to integer", id="ceil-of-inf"),
            pytest.param("floor(x)", b'{"x": NaN}', "cannot convert float NaN to integer", id="floor-of-nan"),
            pytest.param("contains(s, n)", {"s": "abc", "n": 1}, "'in <string>' requires string as left operand, not int", id="number-in-string"),
            # An expression reference is no JSON value to show.
            pytest.param("length(&a)", BODY, "length() needs string or array or object, got (not JSON: holds a JMESPath expression reference) (expref)", id="expref"),
            # An array argument's element: jmespath names the element alone,
            # by its Python type (int, str, bool), which read as if the
            # argument were that scalar.
            pytest.param("join(',', a)", {"a": ["x", 1]}, "join() needs array-string, got an array holding 1 (number)", id="element"),
            pytest.param("sum(a)", {"a": [1, None]}, "sum() needs array-number, got an array holding null (null)", id="element-null"),
            pytest.param("sort(a)", {"a": [1, True]}, "sort() needs array-string or array-number, got an array holding true (boolean)", id="element-bool"),
            pytest.param("min(a)", {"a": [[1]]}, "min() needs array-number or array-string, got an array holding [1] (array)", id="first-element"),
            # Of a type the function takes, but not the first element's.
            pytest.param("max(a)", {"a": [1, "x"]}, 'max() needs array-number or array-string, got an array of mixed types holding "x" (string)', id="mixed"),
            pytest.param(
                "join(',', to_array(&a))",
                BODY,
                "join() needs array-string, got an array holding (not JSON: holds a JMESPath expression reference) (expref)",
                id="element-expref",
            ),
            # What a *_by() expression gave for an element, by its type: the
            # error holds that value, or the first element itself.
            pytest.param("max_by(a, &k)", {"a": [{"k": 1}, {}]}, "max_by() needs its expression to give number or string for every element, got null for one", id="by-key"),
            pytest.param(
                "sort_by(a, &k)",
                {"a": [{"k": 1}, {"k": "x"}]},
                "sort_by() needs its expression to give number for every element, got string for one",
                id="by-key-unlike-first",
            ),
            pytest.param(
                "sort_by(a, &k)",
                {"a": [{"k": True}]},
                "sort_by() needs its expression to give string or number for every element, got boolean for one",
                id="by-first-key",
            ),
            pytest.param("sort_by(a, &k)", {"a": {"k": 1}}, 'sort_by() needs array, got {"k": 1} (object)', id="by-argument"),
        ],
    )
    def test_evaluation_error_fails_cleanly(self, expression, body, reason):
        """Compiled at validation, an expression can still fail against a body:
        a stage failure naming why, never a raw traceback."""
        response = httpx.Response(200, content=body) if isinstance(body, bytes) else httpx.Response(200, json=body)
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({expression: 1}, response)
        assert str(excinfo.value) == f"JMESPath {expression!r} cannot be evaluated against the response body: {reason}"

    def test_evaluation_error_cuts_the_value_it_names(self):
        """jmespath's type error held the value it refused whole, as a Python
        repr: a line tens of kilobytes long for keys() over a large array."""
        response = httpx.Response(200, json={"items": [{"name": "x" * 50, "flag": True, "gone": None}] * 200})
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({"keys(items)": []}, response)
        message = str(excinfo.value)
        assert message.startswith('JMESPath \'keys(items)\' cannot be evaluated against the response body: keys() needs object, got [{"name": "xxx')
        assert re.search(r"\.\.\. \(\d+ characters\) \(array\)$", message)
        assert len(message) < 400

    @pytest.mark.parametrize(
        ("expectation", "message"),
        [
            pytest.param(1, "doesn't match: expected 1, got (not JSON: holds a JMESPath expression reference)", id="value"),
            pytest.param({"length": 2}, "doesn't match: expected length 2, got (not JSON: holds a JMESPath expression reference) (length 1)", id="matcher"),
        ],
    )
    def test_expression_reference_result_fails_cleanly(self, expectation, message):
        """jmespath hands back an expression reference (``&a``) as it is from
        to_array(), which json cannot show: the failure reads without it."""
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({"to_array(&a)": expectation})
        assert str(excinfo.value) == f"JMESPath 'to_array(&a)' {message}"

    def test_expression_reference_is_typed_as_jmespath_types_it(self):
        """A key that cannot judge an expression reference names its type as
        JMESPath does, not by the Python class jmespath holds it in."""
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({"to_array(&a)[0]": {"gt": 1}})
        assert str(excinfo.value) == "JMESPath 'to_array(&a)[0]': gt needs a number, got (not JSON: holds a JMESPath expression reference) (expref)"

    @pytest.mark.parametrize(
        "verify",
        [
            pytest.param({"jmespath": {"data.id": 42, "count": {"gt": 1}, "active": True}}, id="jmespath"),
            pytest.param({"jmespath": {"data.id": 42}, "body": {"schema": {"type": "object"}}}, id="jmespath-and-schema"),
            pytest.param({"body": {"schema": {"type": "object"}}}, id="schema"),
        ],
    )
    def test_body_is_parsed_once_per_step(self, monkeypatch, verify):
        response = httpx.Response(200, json=BODY)
        calls = []
        parse = response.json
        monkeypatch.setattr(response, "json", lambda: calls.append(1) or parse())
        process_verify(Verify.model_validate(verify), response)
        assert len(calls) == 1

    def test_body_is_not_parsed_when_nothing_reads_it(self, monkeypatch):
        response = httpx.Response(200, content=b"not json")
        monkeypatch.setattr(response, "json", lambda: pytest.fail("parsed"))
        process_verify(Verify.model_validate({"status": 200, "body": {"contains": ["not"]}}), response)

    def test_int_too_long_to_show(self):
        """A template can render an int no conversion to text takes: the
        failure still reads, without it."""
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({"count": {"eq": 10**5000}})
        assert str(excinfo.value) == "JMESPath 'count' doesn't match: expected eq (a number too long to show), got 3"

    def test_long_values_are_cut(self):
        response = httpx.Response(200, json={"big": list(range(1000))})
        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({"big": {"length": 1}}, response)
        message = str(excinfo.value)
        assert message.startswith("JMESPath 'big' doesn't match: expected length 1, got [0, 1, 2")
        assert re.search(r"\.\.\. \(\d+ characters\) \(length 1000\)$", message)
        assert len(message) < 300

    @pytest.mark.parametrize(
        ("expression", "expected", "place"),
        [
            pytest.param("@", lambda body: {"eq": body}, "items[57].nested.b[1]", id="eq"),
            pytest.param("items", lambda body: body["items"], "[57].nested.b[1]", id="value"),
        ],
    )
    def test_structured_mismatch_names_the_first_difference(self, expression, expected, place):
        """Two large values are each cut where they are still the same: the
        message goes on to where they are not, read from what the expression
        gave."""

        def body(changed: int) -> dict:
            return {"items": [{"n": n, "nested": {"a": "x" * 80, "b": [n, changed if n == 57 else n + 1]}} for n in range(60)]}

        with pytest.raises(VerificationError) as excinfo:
            _verify_jmespath({expression: expected(body(999))}, httpx.Response(200, json=body(58)))
        message = str(excinfo.value)
        assert message.startswith(f"JMESPath {expression!r} doesn't match: expected ")
        assert message.endswith(f" characters); first difference at {place}: expected 999, got 58")
        assert len(message) < 600


HELPERS = "tests.unit.response_steps_test_helpers"


class TestJmespathHidesSecrets:
    """A failure shows a value only where the body's redacted copy has it too:
    judged by where it was found, not by looking for secrets in the text."""

    @pytest.mark.parametrize(
        ("expression", "expected", "body", "message"),
        [
            pytest.param("access_token", "guess", {"access_token": "s3cret"}, ' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"', id="value"),
            pytest.param("access_token", "guess", {"error": "x"}, ' doesn\'t match: expected "[REDACTED]", got null', id="missing"),
            # A harmless value that is some password too.
            pytest.param("user.role", "user", {"user": {"role": "admin"}, "password": "admin"}, ' doesn\'t match: expected "user", got "admin"', id="equal-to-a-secret"),
            pytest.param("errors.password", "blank", {"errors": {"password": "too_short"}}, ' doesn\'t match: expected "blank", got "too_short"', id="error-about-a-secret"),
            pytest.param("has_password", True, {"has_password": False}, " doesn't match: expected true, got false", id="boolean"),
            pytest.param("join('-', [access_token, id])", "x", {"access_token": "s3cret", "id": "7"}, ' doesn\'t match: expected "[REDACTED]", got "[REDACTED]-7"', id="joined"),
            pytest.param("reverse(access_token)", "x", {"access_token": "s3cret"}, ' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"', id="rewritten"),
            pytest.param("length(access_token)", 5, {"access_token": "s3cret"}, ' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"', id="measured"),
            # abs() of the text the copy has in its place cannot be evaluated.
            pytest.param("abs(otp)", 1, {"otp": 1234}, ' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"', id="not-evaluable-on-the-copy"),
            pytest.param("abs(otp) > `5000`", True, {"otp": 1234}, " doesn't match: expected true, got false", id="not-evaluable-boolean"),
            pytest.param(
                "@",
                {"eq": {"user": "bob"}},
                {"user": "ann", "access_token": "s3cret"},
                ' doesn\'t match: expected eq "[REDACTED]", got {"user": "ann", "access_token": "[REDACTED]"}; first difference at user: expected "[REDACTED]", got "ann"',
                id="object",
            ),
            pytest.param(
                "user",
                {"eq": {"id": 7, "password": "x"}},
                {"user": {"id": 8}},
                ' doesn\'t match: expected eq {"id": 7, "password": "[REDACTED]"}, got {"id": 8}; first difference at id: expected 7, got 8',
                id="expected-object",
            ),
            # The first difference is read from the two values as shown.
            pytest.param(
                "@",
                {"eq": {"id": 1, "access_token": "guess"}},
                {"id": 1, "access_token": "s3cret"},
                ' doesn\'t match: expected eq "[REDACTED]", got {"id": 1, "access_token": "[REDACTED]"}; first difference at access_token: expected "[REDACTED]", got "[REDACTED]"',
                id="difference-in-a-hidden-member",
            ),
            pytest.param(
                "@",
                {"eq": {"otp": 1234, "user": {"name": "bob"}}},
                {"otp": 1234, "user": {"name": "ann"}},
                ' doesn\'t match: expected eq "[REDACTED]", got {"otp": "[REDACTED]", "user": {"name": "ann"}}; first difference at user.name: expected "[REDACTED]", got "ann"',
                id="difference-after-a-hidden-member",
            ),
            pytest.param(
                "user",
                {"eq": {"id": 8, "password": "x"}},
                {"user": {"id": 8}},
                ' doesn\'t match: expected eq {"id": 8, "password": "[REDACTED]"}, got {"id": 8}; first difference at password: expected "[REDACTED]", got no such key',
                id="difference-in-an-expected-secret",
            ),
            # How many items a filter on a secret takes is hidden, with the items.
            pytest.param(
                "items[?token=='abc']",
                [{"id": 2, "token": "abc"}],
                {"items": [{"id": 1, "token": "abc"}]},
                ' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"',
                id="no-difference-in-a-hidden-array",
            ),
            pytest.param("Parameters[?Name=='DB_PASSWORD'].Value | [0]", "x", {"Parameters": []}, ' doesn\'t match: expected "[REDACTED]", got null', id="name-in-a-filter"),
            pytest.param("{password: pw}.password", "x", {"id": 1}, ' doesn\'t match: expected "[REDACTED]", got null', id="name-of-the-expression-s-own"),
            pytest.param('merge(`{"password": null}`, @).id', "x", {"id": None}, ' doesn\'t match: expected "[REDACTED]", got null', id="name-in-a-literal"),
            # A slice's bounds are no part of an expression to look for names in.
            pytest.param(
                "items[:2].id", [1, 2], {"items": [{"id": 1}, {"id": 3}]}, " doesn't match: expected [1, 2], got [1, 3]; first difference at [1]: expected 2, got 3", id="slice"
            ),
            pytest.param("items[::-1]", {"contains": 7}, {"items": [1]}, " doesn't match: expected contains 7, got [1]", id="slice-in-a-matcher"),
            pytest.param("api_keys[1:]", ["k"], {"id": 1}, ' doesn\'t match: expected "[REDACTED]", got null', id="slice-of-a-secret"),
            # The body holds this very text: nothing was hidden.
            pytest.param("note", "x", {"note": "[REDACTED]", "id": 1}, ' doesn\'t match: expected "x", got "[REDACTED]"', id="marker-in-the-body"),
            pytest.param("access_token", {"type": "integer"}, {"access_token": "s3cret"}, ' doesn\'t match: expected type integer, got "[REDACTED]" (string)', id="type"),
            pytest.param("access_token", {"length": 5}, {"access_token": "s3cret"}, ' doesn\'t match: expected length 5, got "[REDACTED]" (length 6)', id="length"),
            pytest.param("access_token", {"gt": 5}, {"access_token": "s3cret"}, ': gt needs a number, got "[REDACTED]" (string)', id="gt-of-a-string"),
            pytest.param("otp", {"gt": 5000}, {"otp": 1234}, ' doesn\'t match: expected gt 5000, got "[REDACTED]"', id="gt"),
            pytest.param("access_token", {"matches": "^x"}, {"access_token": "s3cret"}, ' doesn\'t match: expected matches "[REDACTED]", got "[REDACTED]"', id="matches"),
            pytest.param(
                "access_token", {"contains": 7}, {"access_token": "s3cret"}, ': contains on a string needs a string to look for, got "[REDACTED]" (number)', id="contains-operand"
            ),
            pytest.param(
                "access_token", {"matches": "({{ x }}"}, {"access_token": "s3cret"}, ": matches must resolve to a regular expression, got '[REDACTED]'", id="refused-pattern"
            ),
            pytest.param(
                "keys(user)",
                [],
                {"user": "ann", "access_token": "t"},
                " cannot be evaluated against the response body: keys() needs object, got a string",
                id="type-error",
            ),
            pytest.param(
                "keys(user)", [], {"user": "ann"}, ' cannot be evaluated against the response body: keys() needs object, got "ann" (string)', id="type-error-nothing-hidden"
            ),
            pytest.param("keys(user)", [], {"access_token": "t"}, " cannot be evaluated against the response body: keys() needs object, got null", id="type-error-null"),
            pytest.param(
                "join(',', ids)",
                "x",
                {"ids": [1], "access_token": "t"},
                " cannot be evaluated against the response body: join() needs array-string, got an array holding a number",
                id="type-error-item",
            ),
            pytest.param(
                "keys(&user)",
                [],
                {"access_token": "t"},
                " cannot be evaluated against the response body: keys() needs object, got an expression reference",
                id="type-error-expression-reference",
            ),
        ],
    )
    def test_message(self, expression, expected, body, message):
        with pytest.raises(VerificationError) as failure:
            _verify_jmespath({expression: expected}, httpx.Response(200, json=body))
        assert str(failure.value) == f"JMESPath {expression!r}{message}"

    def test_off_shows_every_value(self):
        verify = Verify.model_validate({"jmespath": {"access_token": "guess"}})
        with pytest.raises(VerificationError) as failure:
            process_verify(verify, httpx.Response(200, json={"access_token": "s3cret"}), redaction=NO_REDACTION)
        assert str(failure.value) == 'JMESPath \'access_token\' doesn\'t match: expected "guess", got "s3cret"'

    def test_codec_decides_what_is_compared(self):
        response = httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=msgpack.packb({"access_token": "s3cret"}))
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {"access_token": "guess"}}), response, codec="msgpack")
        assert str(failure.value) == 'JMESPath \'access_token\' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"'

    @pytest.mark.parametrize(
        ("expression", "expected", "message"),
        [
            pytest.param("token", "guess", 'expected "[REDACTED]", got "[REDACTED]"', id="hidden"),
            pytest.param("secret", False, "expected false, got true", id="boolean"),
            pytest.param("id", 2, "expected 2, got 1", id="harmless"),
            pytest.param("session", JWT, 'expected "[REDACTED]", got null', id="jwt-expected"),
        ],
    )
    def test_message_subject(self, expression, expected, message):
        subject = MessageSubject({"token": "s3cret", "secret": True, "id": 1})
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {expression: expected}}), subject)
        assert str(failure.value) == f"JMESPath {expression!r} doesn't match: {message}"

    def test_message_subject_first_difference_stops_at_a_hidden_object(self):
        """A message hides an object whole under a secret's name: the first
        difference names no key of it."""
        subject = MessageSubject({"id": 1, "credentials": {"user": "ann", "pin": 1234}})
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {"@": {"eq": {"id": 1, "credentials": {"user": "ann", "pin": 4321}}}}}), subject)
        assert str(failure.value) == (
            'JMESPath \'@\' doesn\'t match: expected eq "[REDACTED]", got {"id": 1, "credentials": "[REDACTED]"}'
            '; first difference at credentials: expected "[REDACTED]", got "[REDACTED]"'
        )

    @pytest.mark.parametrize(
        ("redaction", "reason"),
        [pytest.param(DEFAULT_REDACTION, "a string", id="hidden"), pytest.param(NO_REDACTION, '"ann" (string)', id="off")],
    )
    def test_save_type_error_hides_the_value(self, redaction, reason):
        response = httpx.Response(200, json={"user": "ann", "access_token": "t"})
        with pytest.raises(SaveError) as failure:
            process_save(JMESPathSave(jmespath={"v": "keys(user)"}), response, ChainMap(), redaction=redaction)
        assert str(failure.value) == f"Error saving variable v: keys() needs object, got {reason}"

    def test_wait_misses_keep_the_text_search(self):
        """A wait's reasons are searched where they are reported
        (`Redaction.message_text`)."""
        assert message_matches({"id": 2}, {"id": 2}, {"id": 1, "token": "s3cret"}) == NoMatch("JMESPath 'id' doesn't match: expected 2, got 1")

    def test_passing_checks_make_no_copy(self, monkeypatch):
        def refused(*args, **kwargs):
            raise AssertionError("copied")

        monkeypatch.setattr(failure_text, "copy_body", refused)
        response = httpx.Response(200, json={"id": 1, "access_token": "s3cret"})
        process_verify(Verify.model_validate({"jmespath": {"id": 1, "access_token": {"matches": "^s", "length": 6}}}), response)
        process_save(JMESPathSave(jmespath={"v": "access_token"}), response, ChainMap())


def _failure(verify: dict, response: httpx.Response = JSON_BODY) -> VerificationError:
    with pytest.raises(VerificationError) as excinfo:
        process_verify(Verify.model_validate(verify), response)
    return excinfo.value


class TestEveryFailureIsReported:
    """A verify step runs all its checks and reports every one that failed,
    where it stopped at the first: fixing a scenario took one run per wrong
    assertion. One failure reads as it always has; several are counted, then
    numbered in the order the checks ran."""

    def test_one_failure_among_passing_checks_reads_as_before(self):
        verify = {
            "status": 200,
            "headers": {"X-Id": "7", "Content-Type": {"contains": "json"}},
            "jmespath": {"count": 3, "data.id": 43, "data.name": {"type": "string"}},
            "expressions": [True],
            "body": {"schema": {"type": "object"}, "contains": ["Alice"]},
        }
        response = httpx.Response(200, json=BODY, headers={"x-id": "7"})
        assert str(_failure(verify, response)) == "JMESPath 'data.id' doesn't match: expected 43, got 42"

    def test_failures_are_listed_in_the_order_the_checks_ran(self):
        """status, headers, jmespath, expressions, user_functions, body.schema,
        body text. Each header, jmespath entry, expression, user function and
        body operand is a check of its own, run in the order written; so is
        each field a header matcher sets and each key a jmespath matcher sets,
        run in the order the model lists them, whatever the order written."""
        verify = Verify.model_validate(
            {
                "status": 200,
                "headers": {"X-Id": "8", "Content-Type": {"not_contains": "json", "contains": "xml"}},
                "jmespath": {"data.id": 43, "count": {"type": "string", "lt": 10, "gt": 5}, "data.name": "Alice"},
                "expressions": [True, False, "x"],
                "user_functions": [f"{HELPERS}:returns_false", f"{HELPERS}:raises"],
                "body": {"schema": {"type": "object", "required": ["missing"]}, "contains": ["Bob"], "not_matches": ["Alice"]},
            }
        )
        response = httpx.Response(500, json=BODY, headers={"x-id": "7"})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, response)
        lines = str(excinfo.value).split("\n")
        # jsonschema's own lines under its first (the schema, the instance)
        # are its to format: `test_later_lines_of_a_message_stay_under_its_number`.
        schema_lines = slice(lines.index("  12. Body schema validation failed: 'missing' is a required property") + 1, -2)
        del lines[schema_lines]
        assert lines == [
            "14 verification checks failed:",
            "  1. Status code doesn't match: expected 200, got 500",
            "  2. Header 'X-Id' doesn't match: expected 8, got 7",
            "  3. Header 'Content-Type' (value: 'application/json') doesn't contain 'xml'",
            "  4. Header 'Content-Type' (value: 'application/json') contains 'json' while it shouldn't",
            "  5. JMESPath 'data.id' doesn't match: expected 43, got 42",
            "  6. JMESPath 'count' doesn't match: expected gt 5, got 3",
            "  7. JMESPath 'count' doesn't match: expected type string, got 3 (number)",
            "  8. Expression 1 failed: evaluated to False",
            "  9. Verify expression 2 must evaluate to bool, got str, a value written where a condition belongs",
            # Among several, a function is named by its import name and index.
            f"  10. Function '{HELPERS}:returns_false' (user_functions[0]) verification failed",
            f"  11. Error calling user function '{HELPERS}:raises' (user_functions[1]): Error calling function '{HELPERS}:raises': boom",
            "  12. Body schema validation failed: 'missing' is a required property",
            "  13. Body doesn't contain 'Bob'",
            "  14. Body matches 'Alice' while it shouldn't",
        ]

    def test_later_lines_of_a_message_stay_under_its_number(self):
        """A message of several lines (jsonschema's) is indented under its own
        first line, so the next number still starts a line of its own."""
        message = str(_failure({"status": 201, "body": {"schema": {"type": "array"}}}))
        first, second, *rest = message.split("\n")
        assert (first, second) == ("2 verification checks failed:", "  1. Status code doesn't match: expected 201, got 200")
        assert rest[0].startswith("  2. Body schema validation failed: ")
        assert all(line == "" or line.startswith("     ") for line in rest[1:])

    def test_numbers_past_nine_keep_their_lines_aligned(self):
        """Numbering goes on unpadded, and a message's later lines sit under
        its own first line's text: one space further in from 10 on."""
        verify = {"expressions": [False] * 9, "body": {"schema": {"type": "array"}, "contains": ["j"]}}
        lines = str(_failure(verify, httpx.Response(200, json={}))).split("\n")
        assert lines[:2] == ["11 verification checks failed:", "  1. Expression 0 failed: evaluated to False"]
        assert lines[9:11] == ["  9. Expression 8 failed: evaluated to False", "  10. Body schema validation failed: {} is not of type 'array'"]
        assert lines[11:-1] == [
            "",
            "      Failed validating 'type' in schema:",
            "          {'type': 'array'}",
            "",
            "      On instance:",
            "          {}",
        ]
        assert lines[-1] == "  11. Body doesn't contain 'j'"

    def test_functions_are_told_apart_among_several(self):
        """A lone failure keeps the words it had, some of which name no
        function; in a list, each names its function and its index, so two
        calls of one function are two items that can be told apart."""
        verify = {"user_functions": [f"{HELPERS}:returns_none", {"name": f"{HELPERS}:returns_none", "kwargs": {}}]}
        assert str(_failure(verify)).split("\n") == [
            "2 verification checks failed:",
            f"  1. Function '{HELPERS}:returns_none' (user_functions[0]) must return bool, got NoneType",
            f"  2. Function '{HELPERS}:returns_none' (user_functions[1]) must return bool, got NoneType",
        ]
        assert str(_failure({"user_functions": [f"{HELPERS}:returns_none"]})) == "Verify function must return bool, got NoneType"

    @pytest.mark.parametrize(
        ("verify", "message"),
        [
            # One failure however many entries, and in the words of the check
            # that read the body first, as when it stopped the step.
            pytest.param({"jmespath": {"a": 1, "b": {"gt": 0}, "c": None}}, "Cannot check verify.jmespath", id="jmespath-entries"),
            pytest.param({"jmespath": {"a": 1}, "body": {"schema": {"type": "object"}}}, "Cannot check verify.jmespath", id="jmespath-and-schema"),
            pytest.param({"body": {"schema": {"type": "object"}}}, "Cannot validate schema", id="schema"),
        ],
    )
    def test_body_that_is_not_json_fails_once(self, verify, message):
        assert str(_failure(verify, NOT_JSON)).startswith(f"{message}, response is not valid JSON: ")

    def test_checks_not_reading_the_json_still_run_beside_an_unparsable_body(self):
        verify = {"status": 201, "jmespath": {"a": 1, "b": 2}, "body": {"schema": {"type": "object"}, "contains": ["nope"]}}
        lines = str(_failure(verify, NOT_JSON)).split("\n")
        assert lines[0] == "3 verification checks failed:"
        assert lines[1] == "  1. Status code doesn't match: expected 201, got 200"
        assert lines[2].startswith("  2. Cannot check verify.jmespath, response is not valid JSON: ")
        assert lines[3:] == ["  3. Body doesn't contain 'nope'"]

    def test_expression_that_cannot_be_evaluated_fails_once_for_its_matcher(self):
        """No key of its matcher can be judged: one failure, not one per key.
        The expressions after it still run."""
        verify = {"jmespath": {"length(count)": {"gt": 1, "lt": 0, "type": "string"}, "data.id": 43}}
        assert str(_failure(verify)).split("\n") == [
            "2 verification checks failed:",
            "  1. JMESPath 'length(count)' cannot be evaluated against the response body: length() needs string or array or object, got 3 (number)",
            "  2. JMESPath 'data.id' doesn't match: expected 43, got 42",
        ]

    def test_lone_failure_keeps_its_cause(self):
        error = _failure({"user_functions": [f"{HELPERS}:raises"]})
        assert isinstance(error.__cause__, UserFunctionError)

    @pytest.mark.parametrize(
        ("function", "outcome"),
        [
            pytest.param("skips", pytest.skip.Exception, id="skip"),
            pytest.param("xfails", pytest.xfail.Exception, id="xfail"),
            pytest.param("fails", pytest.fail.Exception, id="fail"),
        ],
    )
    def test_user_function_outcome_ends_a_step_that_has_not_failed(self, function, outcome):
        """As before: the outcome is the stage's, and the checks after the
        function (the body's) do not run."""
        verify = Verify.model_validate({"user_functions": [f"{HELPERS}:{function}"], "body": {"contains": ["nope"]}})
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            process_verify(verify, JSON_BODY)
        assert excinfo.type is outcome

    @pytest.mark.parametrize(
        ("function", "listed"),
        [
            # The function ran only because the status failure no longer
            # stopped the step: its skip or xfail must not turn the failed
            # stage into a skipped or xfailed one.
            pytest.param("skips", [], id="skip"),
            pytest.param("xfails", [], id="xfail"),
            pytest.param("fails", [f"Function '{HELPERS}:fails' (user_functions[0]) called pytest.fail(): custom check failed"], id="fail"),
        ],
    )
    def test_user_function_outcome_cannot_override_an_earlier_failure(self, function, listed):
        """The outcome still ends the step: the body's check after it does not run."""
        verify = {"status": 201, "user_functions": [f"{HELPERS}:{function}"], "body": {"contains": ["nope"]}}
        status_failure = "Status code doesn't match: expected 201, got 200"
        expected = [status_failure] if not listed else ["2 verification checks failed:", f"  1. {status_failure}", f"  2. {listed[0]}"]
        assert str(_failure(verify)).split("\n") == expected


def _renderer(rendered: dict | None = None, asked: list | None = None):
    """A `VerifyRender` giving each value as declared, but ``rendered[where]``
    where it has one (a `RenderFailure`, a `RenderOutcome`), and leaving out
    the values after an outcome, as the carrier's does. ``asked`` notes each
    call's values, by where."""

    def render(values):
        if asked is not None:
            asked.append([where for where, _value in values])
        result = {}
        for where, value in values:
            result[where] = (rendered or {}).get(where, value)
            if isinstance(result[where], RenderOutcome):
                break
        return result

    return render


def _cannot_render(message: str) -> RenderFailure:
    return RenderFailure(VerificationError(message))


def _outcome(raise_it) -> RenderOutcome:
    """The outcome ``raise_it()`` raises, as a template raised it."""
    try:
        raise_it()
    except (pytest.skip.Exception, pytest.fail.Exception) as e:
        return RenderOutcome(e)
    raise AssertionError("raised no outcome")


def _shown_chain(error: BaseException | None):
    """The exceptions a report shows for ``error``: it, then what it was
    raised from, or while handling unless that is suppressed."""
    while error is not None:
        yield error
        error = error.__cause__ if error.__cause__ is not None or error.__suppress_context__ else error.__context__


@pytest.mark.parametrize(
    ("call", "name"),
    [
        pytest.param(f"{HELPERS}:raises", f"{HELPERS}:raises", id="name"),
        # What a template rendered into a kwarg is the function's to read: a token, here.
        pytest.param({"name": f"{HELPERS}:raises_given", "kwargs": {"api_key": "s3cr3t"}}, f"{HELPERS}:raises_given", id="kwargs"),
    ],
)
class TestFunctionThatRaisesIsNamedAsTheScenarioNamesIt:
    """A verify or save function that raises is named by its import name. Its
    failure showed the call as pydantic shows the model (``root='m:f'``,
    ``name=UserFunctionName(root='m:f') kwargs={...}``), every kwarg as its
    template rendered it, so a token handed to the function was in the report."""

    def test_verify(self, call, name):
        assert str(_failure({"user_functions": [call]})) == f"Error calling user function '{name}': Error calling function '{name}': boom"

    def test_save(self, call, name):
        with pytest.raises(SaveError) as excinfo:
            process_save(UserFunctionsSave.model_validate({"user_functions": [call]}), JSON_BODY, ChainMap())
        assert str(excinfo.value) == f"Error calling user function '{name}': Error calling function '{name}': boom"


def test_verify_function_that_fails_is_named_as_the_scenario_names_it():
    """As one that raises: the lone failure of a function returning false
    showed the call's kwargs too."""
    call = {"name": f"{HELPERS}:returns_false_given", "kwargs": {"api_key": "s3cr3t"}}
    assert str(_failure({"user_functions": [call]})) == f"Function '{HELPERS}:returns_false_given' verification failed"
    assert str(_failure({"user_functions": [f"{HELPERS}:returns_false"]})) == f"Function '{HELPERS}:returns_false' verification failed"


@pytest.mark.parametrize(
    ("subject", "function"),
    [
        pytest.param(httpx.Response(200, json={"access_token": "s3cret"}), "quotes_the_token", id="response"),
        pytest.param(MessageSubject({"access_token": "s3cret"}), "quotes_the_message_s_token", id="message"),
        pytest.param(MessageSubject({"access_token": "s3cret", "id": 1}, others=({"password": "s3cret"},)), "quotes_the_message_s_token", id="message-and-others"),
    ],
)
class TestExceptionThatQuotesASecret:
    """The text is the function's, so it is searched for the values the
    body's redacted copy hides."""

    def test_verify(self, subject, function):
        name = f"{HELPERS}:{function}"
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"user_functions": [name]}), subject)
        assert str(failure.value) == f"Error calling user function '{name}': Error calling function '{name}': got '[REDACTED]'"

    def test_listed(self, subject, function):
        name = f"{HELPERS}:{function}"
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"user_functions": [name, name]}), subject)
        assert "s3cret" not in str(failure.value)

    def test_save(self, subject, function):
        name = f"{HELPERS}:{function}"
        with pytest.raises(SaveError) as failure:
            process_save(UserFunctionsSave.model_validate({"user_functions": [name]}), subject, ChainMap())
        assert str(failure.value) == f"Error calling user function '{name}': Error calling function '{name}': got '[REDACTED]'"


class TestRender:
    """``render`` renders the step's values (the carrier renders templates),
    once, before the first check runs, given each where it is declared: a
    value that cannot be rendered is one failure in its check's place, and
    that check does not run, where rendering the step whole ended it at the
    first."""

    def test_is_given_each_value_where_declared_in_check_order(self):
        verify = Verify.model_validate(
            {
                "description": "d",
                "status": 200,
                "headers": {"A": "1", "B": {"contains": "x"}},
                "jmespath": {"data.id": 42, "count": {"gt": 1}},
                "expressions": [True, True],
                "user_functions": [f"{HELPERS}:returns_true"],
                "body": {"schema": {"type": "object"}, "contains": ["data"], "not_contains": ["zzz"], "matches": ["."], "not_matches": ["zzz"]},
            }
        )
        asked = []
        process_verify(verify, httpx.Response(200, json=BODY, headers={"a": "1", "b": "x"}), render=_renderer(asked=asked))
        assert asked == [
            [
                ("description",),
                ("status",),
                ("headers", "A"),
                ("headers", "B"),
                ("jmespath", "data.id"),
                ("jmespath", "count"),
                ("expressions", 0),
                ("expressions", 1),
                ("user_functions", 0),
                ("body", "schema"),
                ("body", "contains", 0),
                ("body", "not_contains", 0),
                ("body", "matches", 0),
                ("body", "not_matches", 0),
            ]
        ]

    def test_value_that_does_not_render_is_one_failure_and_its_check_does_not_run(self):
        unrenderable = [("headers", "A"), ("user_functions", 0), ("body", "contains", 1)]
        render = _renderer({where: _cannot_render(f"cannot render {where}") for where in unrenderable})
        # The function would raise: not called.
        verify = Verify.model_validate({"status": 201, "headers": {"A": "1"}, "user_functions": [f"{HELPERS}:raises"], "body": {"contains": ["zzz", "yyy", "www"]}})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, JSON_BODY, render=render)
        assert str(excinfo.value).split("\n") == [
            "6 verification checks failed:",
            "  1. Status code doesn't match: expected 201, got 200",
            "  2. cannot render ('headers', 'A')",
            "  3. cannot render ('user_functions', 0)",
            "  4. Body doesn't contain 'zzz'",
            "  5. cannot render ('body', 'contains', 1)",
            "  6. Body doesn't contain 'www'",
        ]

    def test_jmespath_entry_that_does_not_render_leaves_the_body_to_the_next(self):
        """The body is parsed by the first entry that renders: one that is not
        JSON is still one failure, after the entries that did not render."""
        render = _renderer({("jmespath", "a"): _cannot_render("cannot render a")})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify.model_validate({"jmespath": {"a": 1, "b": 2, "c": 3}}), NOT_JSON, render=render)
        first, cannot_render, not_json = str(excinfo.value).split("\n")
        assert (first, cannot_render) == ("2 verification checks failed:", "  1. cannot render a")
        assert not_json.startswith("  2. Cannot check verify.jmespath, response is not valid JSON: ")

    def test_every_value_renders_before_the_first_check(self, monkeypatch):
        """In one call, before the function (a check) is called."""
        events = []
        monkeypatch.setattr(response_steps_test_helpers, "EVENTS", events)
        verify = Verify.model_validate({"status": 200, "user_functions": [f"{HELPERS}:records"], "body": {"contains": ["data"]}})
        process_verify(verify, JSON_BODY, render=_renderer(asked=events))
        assert events == [[("status",), ("user_functions", 0), ("body", "contains", 0)], "called"]

    @pytest.mark.parametrize(
        ("function", "listed"),
        [
            pytest.param("skips", [], id="skip"),
            pytest.param("xfails", [], id="xfail"),
            pytest.param("fails", [f"Function '{HELPERS}:fails' (user_functions[0]) called pytest.fail(): custom check failed"], id="fail"),
        ],
    )
    def test_function_outcome_cannot_hide_a_value_after_it_that_did_not_render(self, function, listed):
        """The step still ends at the function: the body operand that did
        render is not checked. The one that did not is a failure of the step
        wherever it sits, and a skip or xfail must not make a stage whose
        template failed pass as skipped."""
        render = _renderer({("body", "contains", 1): _cannot_render("cannot render the operand")})
        verify = Verify.model_validate({"user_functions": [f"{HELPERS}:{function}"], "body": {"contains": ["nope", "{{ x }}"]}})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, JSON_BODY, render=render)
        expected = ["cannot render the operand"] if not listed else ["2 verification checks failed:", f"  1. {listed[0]}", "  2. cannot render the operand"]
        assert str(excinfo.value).split("\n") == expected

    TEMPLATE_FAILED = "The template at 'verify.body.contains[1]' called pytest.fail(): template failed"

    @pytest.mark.parametrize(
        ("function", "status", "expected"),
        [
            # The template's fail() is the step's one failure: raised as
            # itself, as when the step rendered whole before any check.
            pytest.param("skips", 200, None, id="skip"),
            pytest.param("xfails", 200, None, id="xfail"),
            pytest.param(
                "fails",
                200,
                ["2 verification checks failed:", f"  1. Function '{HELPERS}:fails' (user_functions[0]) called pytest.fail(): custom check failed", f"  2. {TEMPLATE_FAILED}"],
                id="fail",
            ),
            pytest.param(
                "skips",
                201,
                ["2 verification checks failed:", "  1. Status code doesn't match: expected 201, got 200", f"  2. {TEMPLATE_FAILED}"],
                id="skip-after-a-failure",
            ),
        ],
    )
    def test_function_outcome_cannot_hide_a_template_fail_after_it(self, function, status, expected):
        """A template after the function that called pytest.fail() failed the
        stage when the step rendered whole: a skip or xfail must not turn that
        into a skipped or xfailed stage either."""
        render = _renderer({("body", "contains", 1): _outcome(lambda: pytest.fail("template failed"))})
        verify = Verify.model_validate({"status": status, "user_functions": [f"{HELPERS}:{function}"], "body": {"contains": ["nope", "{{ end() }}"]}})
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception, VerificationError)) as excinfo:
            process_verify(verify, JSON_BODY, render=render)
        if expected is None:
            assert (excinfo.type, str(excinfo.value)) == (pytest.fail.Exception, "template failed")
        else:
            assert (excinfo.type, str(excinfo.value).split("\n")) == (VerificationError, expected)
        # Raised while the function's outcome was handled, the failure must not
        # show it: a report of a failed stage opened with "Skipped: ...".
        assert list(_shown_chain(excinfo.value)) == [excinfo.value]

    @pytest.mark.parametrize("later", [pytest.skip, pytest.xfail], ids=["skip", "xfail"])
    def test_template_skip_after_a_function_outcome_is_dropped(self, later):
        """It is no failure: the function's own outcome ends the step."""
        render = _renderer({("body", "contains", 0): _outcome(lambda: later("later"))})
        verify = Verify.model_validate({"user_functions": [f"{HELPERS}:skips"], "body": {"contains": ["{{ end() }}"]}})
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            process_verify(verify, JSON_BODY, render=render)
        assert (excinfo.type, str(excinfo.value)) == (pytest.skip.Exception, "not on this server")

    @pytest.mark.parametrize(
        ("failing", "outcome"),
        [
            pytest.param({}, pytest.skip.Exception, id="ends-a-step-that-has-not-failed"),
            pytest.param({("headers", "A"): _cannot_render("cannot render A")}, VerificationError, id="earlier-failure-wins"),
        ],
    )
    def test_outcome_raised_while_rendering_ends_the_step_there(self, failing, outcome):
        """When the checks reach it. The values after it, which the rendering
        left out, are not asked for."""
        render = _renderer({**failing, ("expressions", 0): _outcome(lambda: pytest.skip("not here"))})
        verify = Verify.model_validate({"headers": {"A": "1"}, "expressions": ["{{ x }}", "{{ y }}"], "body": {"contains": ["{{ z }}"]}})
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with pytest.raises((pytest.skip.Exception, VerificationError)) as excinfo:
            process_verify(verify, httpx.Response(200, headers={"a": "1"}), render=render)
        assert excinfo.type is outcome

    def test_lone_render_failure_keeps_its_message_and_cause(self):
        cause = TemplatesError("KeyError in expression")
        error = VerificationError("KeyError in expression")
        error.__cause__ = cause
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify(status=200), httpx.Response(200), render=_renderer({("status",): RenderFailure(error)}))
        assert str(excinfo.value) == "KeyError in expression"
        assert excinfo.value.__cause__ is cause


class TestRetryable:
    """Whether a stage's ``retry`` may attempt the stage again after the
    step's failure: after its checks failed on this response, not after one
    of the scenario's own failures, which the next attempt would repeat (a
    value that did not render or rendered one its check cannot take, a body
    schema that cannot be read, a user function that cannot be called or
    crashed), nor after a function ended it with pytest.fail()."""

    # Each schema file a row names, in the scenario's directory.
    SCHEMA_FILES = {"job.json": {"components": {"Job": {"type": "object", "required": ["id"]}}}, "invalid.json": {"type": "strin"}}

    @pytest.mark.parametrize(
        ("verify", "rendered", "retryable"),
        [
            pytest.param({"status": 201}, {}, True, id="check"),
            pytest.param({"user_functions": [f"{HELPERS}:returns_false"]}, {}, True, id="function-returned-false"),
            # A function's result on this response, however wrong its type.
            pytest.param({"user_functions": [f"{HELPERS}:returns_none"]}, {}, True, id="function-returned-non-bool"),
            # What a function raises to say "not yet", as a failed check does.
            pytest.param({"user_functions": [f"{HELPERS}:not_done_yet"]}, {}, True, id="function-raised-verification-error"),
            pytest.param({"user_functions": [f"{HELPERS}:not_done_ever"]}, {}, False, id="function-raised-unretryable-verification-error"),
            # A crash, and a function that cannot be called: every attempt alike.
            pytest.param({"user_functions": [f"{HELPERS}:raises"]}, {}, False, id="function-crashed"),
            pytest.param({"user_functions": [f"{HELPERS}:no_such_function"]}, {}, False, id="function-not-found"),
            pytest.param({"user_functions": ["no_such_module_xyz:check"]}, {}, False, id="module-not-importable"),
            pytest.param({"user_functions": [f"{HELPERS}:EVENTS"]}, {}, False, id="function-not-callable"),
            # One unretryable failure is enough, among checks that failed.
            pytest.param({"status": 201, "user_functions": [f"{HELPERS}:raises"]}, {}, False, id="function-crashed-among-check-failures"),
            pytest.param({"status": 200}, {("status",): _cannot_render("cannot render status")}, False, id="value-did-not-render"),
            pytest.param({"status": 201, "headers": {"A": "1"}}, {("headers", "A"): _cannot_render("cannot render A")}, False, id="value-did-not-render-among-check-failures"),
            # Rendered to template text, which its check cannot take.
            pytest.param({"status": "{{ x }}"}, {}, False, id="status-must-resolve"),
            pytest.param({"headers": {"A": {"matches": "{{ ( }}"}}}, {}, False, id="header-pattern-must-resolve"),
            pytest.param({"body": {"not_matches": ["{{ p }}"]}}, {("body", "not_matches", 0): "("}, False, id="body-pattern-must-resolve"),
            pytest.param({"jmespath": {"n": {"gt": "{{ x }}"}}}, {}, False, id="matcher-operand-must-resolve"),
            pytest.param({"status": 201, "jmespath": {"n": {"length": "{{ x }}"}}}, {}, False, id="matcher-operand-must-resolve-among-check-failures"),
            pytest.param({"body": {"schema": "{{ x }}"}}, {}, False, id="schema-must-resolve"),
            # Listed with the failure before it, not raised as itself.
            pytest.param({"status": 201, "expressions": ["{{ x }}"]}, {("expressions", 0): _outcome(lambda: pytest.fail("no"))}, False, id="template-called-fail"),
            pytest.param({"status": 201, "user_functions": [f"{HELPERS}:fails"]}, {}, False, id="function-called-fail"),
            # The body failing its schema is this response's; the schema
            # itself failing to be read is the scenario's.
            pytest.param({"body": {"schema": "job.json#/components/Job"}}, {}, True, id="body-fails-schema"),
            pytest.param({"body": {"schema": "missing.json"}}, {}, False, id="schema-file-missing"),
            pytest.param({"body": {"schema": "job.json#/components/Nobody"}}, {}, False, id="schema-pointer-leads-nowhere"),
            pytest.param({"body": {"schema": "invalid.json"}}, {}, False, id="schema-file-invalid"),
            pytest.param({"body": {"schema": {"$ref": "missing.json"}}}, {}, False, id="schema-reference-unresolvable"),
            pytest.param({"body": {"schema": {"$ref": "invalid.json"}}}, {}, False, id="schema-reference-invalid"),
        ],
    )
    def test_verify(self, tmp_path, verify, rendered, retryable):
        for name, schema in self.SCHEMA_FILES.items():
            (tmp_path / name).write_text(json.dumps(schema))
        with pytest.raises(VerificationError) as excinfo:
            process_verify(Verify.model_validate(verify), httpx.Response(200, json={"n": 1}), scenario_dir=tmp_path, render=_renderer(rendered))
        assert excinfo.value.retryable is retryable

    @pytest.mark.parametrize(
        ("save", "response", "retryable"),
        [
            pytest.param(JMESPathSave(jmespath={"id": "id"}), httpx.Response(502, text="<html>Bad Gateway</html>"), True, id="body-not-json"),
            pytest.param(JMESPathSave(jmespath={"n": "length(id)"}), httpx.Response(200, json={"id": 5}), True, id="expression-fails-on-this-body"),
            pytest.param(RegexSave(regex={"token": "token=(\\w+)"}), httpx.Response(200, text="pending"), True, id="regex-does-not-match"),
            # Rendered to what the step cannot use, as a value that does not validate.
            pytest.param(RegexSave.model_validate({"regex": {"token": "{{ ( }}"}}), httpx.Response(200, text="pending"), False, id="pattern-must-resolve"),
            pytest.param(RegexSave.model_validate({"regex": {"token": {"pattern": "(a)", "group": "{{ y }}"}}}), httpx.Response(200, text="a"), False, id="group-must-resolve"),
            pytest.param(RegexSave.model_validate({"regex": {"token": {"pattern": "(a)", "all": "{{ y }}"}}}), httpx.Response(200, text="a"), False, id="all-must-resolve"),
            pytest.param(RegexSave.model_validate({"regex": {"token": {"pattern": "{{ '(a)' }}", "group": 2}}}), httpx.Response(200, text="a"), False, id="group-not-in-pattern"),
            pytest.param(
                SubstitutionsSave.model_validate({"substitutions": [{"vars": {"x": "{{ missing }}"}}]}), httpx.Response(200, json={}), False, id="substitution-did-not-render"
            ),
            pytest.param(UserFunctionsSave(user_functions=[f"{HELPERS}:not_saved_yet"]), httpx.Response(200, json={}), True, id="function-raised-save-error"),
            pytest.param(UserFunctionsSave(user_functions=[f"{HELPERS}:returns_none"]), httpx.Response(200, json={}), True, id="function-returned-non-dict"),
            pytest.param(UserFunctionsSave(user_functions=[f"{HELPERS}:raises"]), httpx.Response(200, json={}), False, id="function-crashed"),
            pytest.param(UserFunctionsSave(user_functions=[f"{HELPERS}:no_such_function"]), httpx.Response(200, json={}), False, id="function-not-found"),
            pytest.param(UserFunctionsSave(user_functions=["no_such_module_xyz:extract"]), httpx.Response(200, json={}), False, id="module-not-importable"),
        ],
    )
    def test_save(self, save, response, retryable):
        with pytest.raises(SaveError) as excinfo:
            process_save(save, response, ChainMap())
        assert excinfo.value.retryable is retryable


@pytest.mark.parametrize(
    ("value", "types"),
    [
        pytest.param("s", {"string"}, id="string"),
        pytest.param(1, {"number", "integer"}, id="int"),
        pytest.param(1.0, {"number"}, id="float"),
        pytest.param(True, {"boolean"}, id="bool"),
        pytest.param([], {"array"}, id="array"),
        pytest.param({}, {"object"}, id="object"),
        pytest.param(None, {"null"}, id="null"),
    ],
)
def test_is_json_type(value, types):
    assert {name for name in JSON_TYPE_NAMES if is_json_type(value, name)} == types


class _Kind(enum.StrEnum):
    PONG = "pong"


class _Code(enum.IntEnum):
    OK = 200


class _Topic(str):
    """A text type of a library's own."""


class _NoLength(str):
    """Text whose own length raises."""

    def __len__(self) -> int:
        raise RuntimeError("no length")


class _NoLengthList(list):
    __len__ = _NoLength.__len__


class _NoLengthDict(dict):
    __len__ = _NoLength.__len__


class TestMessageSubject:
    """A connection stage's message as a step's subject: JMESPath and a body
    schema read the dict as it is, user functions get it as ``message=``, and
    what only an HTTP response has fails the step clearly."""

    MESSAGE = MessageSubject({"type": "ack", "ack_of": "c1", "raw": b"\x00\xff", "items": [1, 2]})

    def test_subclass_of_text_is_equal_to_its_text(self):
        """An adapter may hand back an enum's member, or a library's own text
        type, which a message takes: each is the text it is. A ``StrEnum``
        member failed ``"kind": "pong"`` with ``expected "pong", got
        "pong"``."""
        subject = MessageSubject({"kind": _Kind.PONG, "status": _Code.OK, "topic": _Topic("sensors/1"), "kinds": [_Kind.PONG]})
        process_verify(
            Verify.model_validate(
                {
                    "jmespath": {
                        "kind": "pong",
                        "status": 200,
                        "topic": {"eq": "sensors/1"},
                        "kinds": {"contains": "pong"},
                        "@": {"ne": {"kind": "ping"}},
                        "[kind, topic]": ["pong", "sensors/1"],
                    }
                }
            ),
            subject,
        )
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {"kind": {"ne": "pong"}, "kinds": {"not_contains": "pong"}, "topic": "sensors/2"}}), subject)
        assert str(failure.value).splitlines()[1:] == [
            '  1. JMESPath \'kind\' doesn\'t match: expected ne "pong", got "pong"',
            '  2. JMESPath \'kinds\' doesn\'t match: expected not_contains "pong", got ["pong"]',
            '  3. JMESPath \'topic\' doesn\'t match: expected "sensors/2", got "sensors/1"',
        ]

    @pytest.mark.parametrize(
        ("expression", "reason"),
        [
            pytest.param("abs(status)", "abs() needs number, got 200 (number); JMESPath does not read the class _Code as a number", id="argument"),
            pytest.param("length(kind)", 'length() needs string or array or object, got "pong" (string); JMESPath does not read the class _Kind as a string', id="str-enum"),
            pytest.param(
                "starts_with(topic, 'sensors/')", 'starts_with() needs string, got "sensors/1" (string); JMESPath does not read the class _Topic as a string', id="str-subclass"
            ),
            pytest.param("keys(tags)", 'keys() needs object, got {"a": [1]} (object); JMESPath does not read the class defaultdict as an object', id="dict-subclass"),
            pytest.param("length(items)", "length() needs string or array or object, got [1, 2] (array); JMESPath does not read the class _Items as an array", id="list-subclass"),
            # jmespath knows an OrderedDict by its name, and reads it as an object.
            pytest.param("abs(ordered)", 'abs() needs number, got {"a": 1} (object)', id="class-jmespath-knows"),
            # Given to a function of its elements: a plain list would be taken.
            pytest.param("sum(items)", "sum() needs array-number, got [1, 2] (array); JMESPath does not read the class _Items as an array", id="list-subclass-of-elements"),
            # Of a type the function does not take: its class is not why, and
            # the plain value would fare no better.
            pytest.param("abs(kind)", 'abs() needs number, got "pong" (string)', id="of-another-type"),
            pytest.param("length(status)", "length() needs string or array or object, got 200 (number)", id="of-another-type-than-several"),
            pytest.param("sum(kinds)", 'sum() needs array-number, got an array holding "pong" (string)', id="element-of-another-type"),
            pytest.param("sum(tags)", 'sum() needs array-number, got {"a": [1]} (object)', id="object-for-an-array"),
            # An element of an array argument, which is of no mixed types.
            pytest.param("sum(codes)", "sum() needs array-number, got an array holding 200 (number); JMESPath does not read the class _Code as a number", id="element"),
            pytest.param(
                "max(mixed)", "max() needs array-number or array-string, got an array holding 200 (number); JMESPath does not read the class _Code as a number", id="later-element"
            ),
            # What a *_by() expression gave; `sort_by()` holds the first
            # element in its place, which says nothing of what that gave.
            pytest.param(
                "max_by(rows, &k).k",
                f"max_by() needs its expression to give number or string for every element, {_NO_NAME_FOR_ONE}; JMESPath does not read the class _Code as a number",
                id="by-key",
            ),
            pytest.param(
                "sort_by(unlike, &k)",
                f"sort_by() needs its expression to give number for every element, {_NO_NAME_FOR_ONE}; JMESPath does not read the class _Code as a number",
                id="by-key-unlike-first",
            ),
            pytest.param("sort_by(odd, &k)", f"sort_by() needs its expression to give number for every element, {_NO_NAME_FOR_ONE}", id="by-key-of-another-type"),
            pytest.param("sort_by(rows, &k)", f"sort_by() needs its expression to give string or number for every element, {_NO_NAME_FOR_ONE}", id="by-first-key"),
            pytest.param(
                "sort_by(tagged, &k)", f"sort_by() needs its expression to give string or number for every element, {_NO_NAME_FOR_ONE}", id="by-first-key-of-a-dict-subclass"
            ),
        ],
    )
    def test_function_given_a_subclass_of_a_json_type_says_jmespath_does_not_read_it(self, expression, reason):
        """jmespath knows a value's type by the name of its class, so it takes
        an enum's member, or a library's own text type, for a value of no
        type: the sentence said ``abs() needs number, got 200 (number)``, and
        ``an array of mixed types`` of one that holds numbers alone. It names
        the class, which is what the adapter can change, where the function
        takes the type the class extends."""

        class _Items(list): ...

        message = {
            "status": _Code.OK,
            "kind": _Kind.PONG,
            "topic": _Topic("sensors/1"),
            "tags": collections.defaultdict(list, a=[1]),
            "items": _Items([1, 2]),
            "codes": [_Code.OK],
            "kinds": [1, _Kind.PONG],
            "mixed": [1, _Code.OK],
            "rows": [{"k": _Code.OK}, {"k": _Code.OK}],
            "unlike": [{"k": 1}, {"k": _Code.OK}],
            "odd": [{"k": 1}, {"k": _Kind.PONG}],
            "tagged": [collections.defaultdict(list, k=_Code.OK)],
            "ordered": collections.OrderedDict(a=1),
        }
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {expression: 1}}), MessageSubject(message))
        assert str(failure.value) == f"JMESPath {expression!r} cannot be evaluated against the message: {reason}"

    def test_function_given_a_subclass_names_its_class_where_the_message_hides_something(self):
        """The value by its type alone, as any value is there, and the class."""
        subject = MessageSubject({"status": _Code.OK, "token": "s3cret"})
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {"abs(status)": 1}}), subject)
        assert (
            str(failure.value)
            == "JMESPath 'abs(status)' cannot be evaluated against the message: abs() needs number, got a number; JMESPath does not read the class _Code as a number"
        )

    def test_value_whose_own_length_raises_fails_the_check(self):
        """Whether a value is empty, and so shown whatever its name, is asked
        of the type it is read as: a subclass's own ``__len__`` raised out of
        the step, with a traceback for a failure."""
        subject = MessageSubject({"password": "s3cret", "name": _NoLength("ann")})
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {"name": "bob", "@": {"eq": {"name": "bob"}}}}), subject)
        assert str(failure.value).splitlines()[1:] == [
            '  1. JMESPath \'name\' doesn\'t match: expected "bob", got "ann"',
            '  2. JMESPath \'@\' doesn\'t match: expected eq "[REDACTED]", got {"password": "[REDACTED]", "name": "ann"}'
            '; first difference at name: expected "[REDACTED]", got "ann"',
        ]

    def test_a_violation_in_a_list_whose_own_length_raises(self):
        """The place of a violation is followed through the message by how
        long each list is, as the type it is read as counts it. (Draft 7's
        ``items`` does not ask, where 2020-12's asks the list itself.)"""
        subject = MessageSubject({"password": "s3cret", "names": _NoLengthList(["ann"])})
        schema = {"$schema": "http://json-schema.org/draft-07/schema#", "properties": {"names": {"items": {"type": "integer"}}}}
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"body": {"schema": schema}}), subject)
        assert str(failure.value).splitlines()[0] == "Body schema validation failed: 'ann' is not of type 'integer'"

    @pytest.mark.parametrize(
        ("message", "verify", "lines"),
        [
            pytest.param(
                {"password": _NoLength("s3cret"), "name": "ann"},
                {"jmespath": {"name": "bob", "password": "zz"}},
                ['  1. JMESPath \'name\' doesn\'t match: expected "bob", got "ann"', '  2. JMESPath \'password\' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"'],
                id="text-under-a-secret-name",
            ),
            pytest.param(
                {"password": "s3cret", "names": _NoLengthList(["ann"])},
                {"jmespath": {"names": "bob", "password": "zz"}},
                ['  1. JMESPath \'names\' doesn\'t match: expected "bob", got ["ann"]', '  2. JMESPath \'password\' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"'],
                id="list",
            ),
            pytest.param(
                {"password": "s3cret", "names": _NoLengthList(["ann", "bob"])},
                {"jmespath": {"names": ["ann", "eve"], "@": {"eq": {"password": "s3cret", "names": ["ann", "bob", "eve"]}}}},
                [
                    '  1. JMESPath \'names\' doesn\'t match: expected ["ann", "eve"], got ["ann", "bob"]; first difference at [1]: expected "eve", got "bob"',
                    '  2. JMESPath \'@\' doesn\'t match: expected eq "[REDACTED]", got {"password": "[REDACTED]", "names": ["ann", "bob"]}'
                    '; first difference at names: expected "[REDACTED]", got ["ann", "bob"]',
                ],
                id="first-difference-of-a-list",
            ),
            pytest.param(
                {"password": "s3cret", "user": _NoLengthDict(name="ann")},
                {"jmespath": {"password": "zz"}, "body": {"schema": {"properties": {"user": {"type": "null"}}}}},
                [
                    '  1. JMESPath \'password\' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"',
                    "  2. Body schema validation failed: {'name': 'ann'} is not of type 'null', at $.user",
                    '     Value (object): {"name": "ann"}',
                ],
                id="object",
            ),
            pytest.param(
                {"password": "s3cret", "names": _NoLengthList(["ann"])},
                {"jmespath": {"names": {"length": 2}}, "body": {"schema": {"properties": {"names": {"type": "null"}}}}},
                [
                    "  1. JMESPath 'names' doesn't match: expected length 2, got [\"ann\"] (length 1)",
                    "  2. Body schema validation failed: ['ann'] is not of type 'null', at $.names",
                    '     Value (array): ["ann"]',
                ],
                id="length-and-schema-of-a-list",
            ),
        ],
    )
    def test_value_whose_own_length_raises_where_a_failure_is_worded_fails_the_check(self, message, verify, lines):
        """The same where the copy the report shows is made, under a secret's
        name, where what an expression found is held against that copy, where
        its length is the check, and where jsonschema's own words for a
        violation are tried, which pretty-print the value: the place and the
        value as the plugin writes them stand for that."""
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate(verify), MessageSubject(message))
        assert str(failure.value).splitlines()[1:] == lines

    def test_jmespath_schema_and_functions_read_the_message(self):
        verify = Verify.model_validate(
            {
                "jmespath": {"type": "ack", "raw": b"\x00\xff", "items": {"length": 2}},
                "user_functions": ["tests.unit.response_steps_test_helpers:message_is_ack"],
                "body": {"schema": {"type": "object", "required": ["ack_of"]}},
            }
        )
        process_verify(verify, self.MESSAGE)

    def test_saves_read_the_message(self):
        assert process_save(JMESPathSave(jmespath={"of": "ack_of", "raw": "raw"}), self.MESSAGE, ChainMap()) == {"of": "c1", "raw": b"\x00\xff"}
        saved = process_save(UserFunctionsSave(user_functions=["tests.unit.response_steps_test_helpers:saves_from_message"]), self.MESSAGE, ChainMap())
        assert saved == {"ack_of": "c1"}

    def test_mismatch_names_the_message(self):
        with pytest.raises(VerificationError, match=r"^JMESPath 'length\(missing\)' cannot be evaluated against the message: length\(\) needs"):
            process_verify(Verify.model_validate({"jmespath": {"length(type)": 3, "length(missing)": 0}}), self.MESSAGE)

    def test_http_only_checks_fail_once_per_field_and_are_not_retried(self):
        verify = Verify.model_validate({"status": 200, "headers": {"X-A": "1"}, "body": {"contains": ["a"], "not_matches": ["b"]}})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, self.MESSAGE)
        assert str(excinfo.value) == (
            "4 verification checks failed:\n"
            "  1. verify.status checks an HTTP response, and a connection stage has a message instead\n"
            "  2. verify.headers checks an HTTP response, and a connection stage has a message instead\n"
            "  3. verify.body.contains checks an HTTP response, and a connection stage has a message instead\n"
            "  4. verify.body.not_matches checks an HTTP response, and a connection stage has a message instead"
        )
        assert not excinfo.value.retryable

    @pytest.mark.parametrize("where", [("status",), ("headers", "X-A"), ("body", "contains", 0)], ids=["status", "headers", "body-contains"])
    @pytest.mark.parametrize("raise_it", [lambda: pytest.skip("skipped"), lambda: pytest.fail("failed")], ids=["skip", "fail"])
    def test_http_only_values_are_not_rendered(self, where, raise_it):
        """Their checks fail as they are, reading no value. Rendered, a pytest
        outcome a template raised in one ended the rendering at a value no
        check reads, and the next check found its own value missing: a bare
        KeyError, through the direct API (collection refuses such a step,
        HTTPCHAIN041)."""
        verify = Verify.model_validate({"status": 200, "headers": {"X-A": "1"}, "jmespath": {"type": "ack"}, "body": {"contains": ["a"]}})
        asked: list = []
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, self.MESSAGE, render=_renderer({where: _outcome(raise_it)}, asked))
        assert asked == [[("jmespath", "type")]]
        assert str(excinfo.value) == (
            "3 verification checks failed:\n"
            "  1. verify.status checks an HTTP response, and a connection stage has a message instead\n"
            "  2. verify.headers checks an HTTP response, and a connection stage has a message instead\n"
            "  3. verify.body.contains checks an HTTP response, and a connection stage has a message instead"
        )

    def test_regex_save_fails_on_a_message(self):
        with pytest.raises(SaveError, match="save.regex reads an HTTP response body's text") as excinfo:
            process_save(RegexSave(regex={"a": "(.)"}), self.MESSAGE, ChainMap())
        assert not excinfo.value.retryable

    def test_no_message_fails_what_needs_one(self):
        verify = Verify.model_validate({"jmespath": {"a": 1, "b": 2}, "user_functions": ["tests.unit.response_steps_test_helpers:message_is_ack"]})
        with pytest.raises(VerificationError) as excinfo:
            process_verify(verify, NO_MESSAGE)
        assert str(excinfo.value).splitlines()[1:] == [
            "  1. Cannot check verify.jmespath: the stage took no message (it has no expect, or an absent one, and does not open)",
            "  2. Cannot call user function 'tests.unit.response_steps_test_helpers:message_is_ack' (user_functions[0]): "
            "the stage took no message (it has no expect, or an absent one, and does not open)",
        ]
        assert not excinfo.value.retryable
        with pytest.raises(SaveError, match="Cannot extract variables: the stage took no message"):
            process_save(JMESPathSave(jmespath={"a": "a"}), NO_MESSAGE, ChainMap())


class TestMessageMatches:
    @pytest.mark.parametrize(
        ("value", "matched"),
        [
            pytest.param(True, True, id="true"),
            pytest.param(0, True, id="zero-is-true-in-jmespath"),
            pytest.param("x", True, id="text"),
            pytest.param([0], True, id="array"),
            pytest.param(False, False, id="false"),
            pytest.param(None, False, id="null"),
            pytest.param("", False, id="empty-string"),
            pytest.param([], False, id="empty-array"),
            pytest.param({}, False, id="empty-object"),
            pytest.param(b"", True, id="empty-bytes-are-no-json-to-be-empty"),
            # A subclass is empty as the type it is read as: its own length may raise.
            pytest.param(_NoLength("x"), True, id="text-whose-length-raises"),
            pytest.param(_NoLengthList(), False, id="empty-array-whose-length-raises"),
        ],
    )
    def test_string_form_uses_jmespath_truth(self, value, matched):
        verdict = message_matches("v", None, {"v": value})
        assert isinstance(verdict, Match) is matched

    def test_string_form_miss_says_what_it_gave(self):
        assert message_matches("op == 'pong'", None, {"op": "ping"}) == NoMatch("JMESPath \"op == 'pong'\" gave false")

    def test_evaluation_error_on_one_message_is_no_match(self):
        verdict = message_matches("length(body)", None, {"body": None})
        assert isinstance(verdict, NoMatch)
        assert verdict.error
        assert verdict.reason.startswith("JMESPath 'length(body)' cannot be evaluated against the message: length() needs")

    def test_no_match_object_matches_anything(self):
        assert message_matches(None, None, {}) == MATCH

    def test_object_form_needs_every_expectation(self):
        match = {"op": "pong", "id": JMESPathMatcher(gt=1)}
        assert message_matches(match, match, {"op": "pong", "id": 2}) == MATCH
        assert message_matches(match, match, {"op": "pong", "id": 1}) == NoMatch("JMESPath 'id' doesn't match: expected gt 1, got 1")
        assert message_matches(match, match, {"op": "ping", "id": 2}) == NoMatch('JMESPath \'op\' doesn\'t match: expected "pong", got "ping"')

    def test_object_form_takes_a_subclass_of_text_for_its_text(self):
        """As a verify step does: unequal to its own text, a ``StrEnum``
        member left the stage to wait out its timeout on a message that
        matched."""
        match = {"kind": "pong", "topic": JMESPathMatcher(eq="sensors/1")}
        assert message_matches(match, match, {"kind": _Kind.PONG, "topic": _Topic("sensors/1")}) == MATCH

    def test_object_form_miss_names_no_first_difference(self):
        """A miss's reason shows the message as it is, and is searched for
        what the report hides once it is written (`Redaction.message_text`):
        where two objects first differ, which a verify step reads from the
        copy, is not said of it. A place read from the message itself names
        what stands under a listed key, which that search does not look for."""
        match = {"data": JMESPathMatcher(eq={"id": 1, "tags": ["a"]}), "ids": [1, 2]}
        assert message_matches(match, match, {"data": {"id": 1, "tags": ["b"]}, "ids": [1, 2]}) == NoMatch(
            'JMESPath \'data\' doesn\'t match: expected eq {"id": 1, "tags": ["a"]}, got {"id": 1, "tags": ["b"]}'
        )
        assert message_matches(match, match, {"data": {"id": 1, "tags": ["a"]}, "ids": [1]}) == NoMatch("JMESPath 'ids' doesn't match: expected [1, 2], got [1]")

    def test_object_form_miss_names_no_element(self):
        """Nor the element of an array that reads as a ``contains`` operand
        does, which a verify step names from the copy (``(binary at [0])``):
        said of the message itself, it would tell that a hidden element is
        the operand's text."""
        match = {"frames": JMESPathMatcher(contains="0x00ff")}
        assert message_matches(match, match, {"frames": [b"\x00\xff"]}) == NoMatch('JMESPath \'frames\' doesn\'t match: expected contains "0x00ff", got ["0x00ff"]')
        with pytest.raises(VerificationError) as failure:
            process_verify(Verify.model_validate({"jmespath": {"frames": {"contains": "0x00ff"}}}), MessageSubject({"frames": [b"\x00\xff"]}))
        assert str(failure.value) == 'JMESPath \'frames\' doesn\'t match: expected contains "0x00ff", got ["0x00ff"] (binary at [0])'

    def test_object_form_evaluation_error_is_no_match(self):
        match = {"length(body)": 1}
        verdict = message_matches(match, match, {"body": None})
        assert isinstance(verdict, NoMatch)
        assert verdict.error

    @pytest.mark.parametrize(
        "matcher",
        [
            pytest.param(JMESPathMatcher.model_construct(gt="{{ x }}", _fields_set={"gt"}), id="gt-template-text"),
            pytest.param(JMESPathMatcher.model_construct(matches="(", _fields_set={"matches"}), id="bad-pattern"),
        ],
    )
    def test_unusable_operand_raises_at_once(self, matcher):
        """A scenario mistake fails every message alike: never a wait spent on it."""
        with pytest.raises(VerificationError, match=r"^expect.match: JMESPath 'a': ") as excinfo:
            message_matches({"a": matcher}, {"a": matcher}, {"a": "text"})
        assert not excinfo.value.retryable

    def test_rendered_value_stays_a_value(self):
        """A value declared as a template, rendered to an object with a
        matcher's keys, compares by equality (`validate_rendered_expectations`)."""
        declared = ConnectionExpect.model_validate({"match": {"meta": "{{ shape }}"}}).match
        assert isinstance(declared, dict)
        rendered = validate_rendered_expectations(declared, {"meta": {"type": "object"}})
        assert message_matches(declared, rendered, {"meta": {"type": "object"}}) == MATCH
        assert isinstance(message_matches(declared, rendered, {"meta": {"a": 1}}), NoMatch)


class _LiesAboutItsLength(bytes):
    def __len__(self) -> int:
        return 0


def test_shown_writes_bytes_by_their_real_type():
    """Bytes are written with bytes' own methods, as `shown_bytes` writes
    them and the redaction keeps them: the size a subclass's ``len()`` gives
    is not the one shown. A proxy of bytes is no bytes: it is not JSON either,
    and writing it as bytes raised."""
    assert _shown(_LiesAboutItsLength(bytes(70))).endswith("... (70 bytes)")
    assert _shown(Proxy(b"x")).startswith("(not JSON")
