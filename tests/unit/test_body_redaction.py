"""body_redaction: the redacted copy of an HTTP body, which the report, the HAR
export and the failure messages show in its place."""

import json
import random
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx
import pytest

from pytest_httpchain.body_redaction import BodyCopy, copy_body, copy_response, json_scalars, redacted_value
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, REDACTED, Redaction
from pytest_httpchain.wire_codec import pack_msgpack, unpack_msgpack
from tests.unit.helpers import in_less_than

JWT = "eyJhbGciOiJI.eyJzdWIi.sig"
FORM = "application/x-www-form-urlencoded"
MULTIPART = "multipart/form-data; boundary=XX"


def shown(text: str, redaction: Redaction = DEFAULT_REDACTION, content_type: str = "application/json") -> str:
    return copy_body(text.encode(), content_type, redaction).content.decode()


def multipart(*parts: tuple[str, bytes]) -> bytes:
    """A multipart body of ``(disposition parameters, content)`` parts."""
    return b"".join(f"--XX\r\nContent-Disposition: form-data; {disposition}\r\n\r\n".encode() + content + b"\r\n" for disposition, content in parts) + b"--XX--\r\n"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param('{"password": "p1"}', '{"password": "[REDACTED]"}', id="string"),
        pytest.param('{"password": 1234}', '{"password": "[REDACTED]"}', id="number"),
        # Each field is judged by its own name: an object under a secret one is walked.
        pytest.param('{"token": {"id": 7, "secret": "s"}}', '{"token": {"id": 7, "secret": "[REDACTED]"}}', id="object-walked"),
        # `value` and `input` have none: they take the secret one beside them, wherever
        # it stands, or else the one their object, or its list, is under.
        pytest.param('{"token": {"value": "t1"}}', '{"token": {"value": "[REDACTED]"}}', id="value-of-its-object"),
        pytest.param('{"name": "DB_PASSWORD", "value": "p1"}', '{"name": "DB_PASSWORD", "value": "[REDACTED]"}', id="value-of-a-name"),
        pytest.param('{"value": ["t1", "t2"], "name": "API_TOKEN"}', '{"value": ["[REDACTED]", "[REDACTED]"], "name": "API_TOKEN"}', id="list-value-before-its-name"),
        pytest.param('{"Value": "p1", "Name": "DB_PASSWORD"}', '{"Value": "[REDACTED]", "Name": "DB_PASSWORD"}', id="value-of-a-name-any-case"),
        pytest.param('{"type": "password", "value": "p1"}', '{"type": "password", "value": "[REDACTED]"}', id="value-of-a-type"),
        pytest.param('{"loc": ["body", "password"], "input": "p1"}', '{"loc": ["body", "password"], "input": "[REDACTED]"}', id="input-of-a-loc"),
        pytest.param('{"key": "DB_PASSWORD", "value": "p1"}', '{"key": "DB_PASSWORD", "value": "[REDACTED]"}', id="value-of-a-key"),
        pytest.param('[{"op": "add", "path": "/user/password", "value": "p1"}]', '[{"op": "add", "path": "/user/password", "value": "[REDACTED]"}]', id="value-of-a-path"),
        # An object put at a secret path is walked, as it is under that name.
        pytest.param('{"path": "/token", "value": {"id": 7, "secret": "s"}}', '{"path": "/token", "value": {"id": 7, "secret": "[REDACTED]"}}', id="object-of-a-path"),
        pytest.param('{"path": "/users/3/title", "value": "x"}', None, id="value-of-a-harmless-path"),
        # Valibot's errors, whose path has an object for each step.
        pytest.param(
            '{"issues": [{"input": "p1", "path": [{"type": "object", "input": {"password": "p1"}, "key": "password", "value": "p1"}]}]}',
            '{"issues": [{"input": "[REDACTED]", "path": [{"type": "object", "input": {"password": "[REDACTED]"}, "key": "password", "value": "[REDACTED]"}]}]}',
            id="input-of-a-path-of-objects",
        ),
        # So do the names an error or a change log gives a value, and more members name what one is.
        pytest.param('{"field": "password", "rejectedValue": "p1"}', '{"field": "password", "rejectedValue": "[REDACTED]"}', id="rejected-value-of-a-field"),
        pytest.param('{"field": "title", "rejectedValue": "p1"}', None, id="rejected-value-of-a-harmless-field"),
        pytest.param(
            '{"field": "password", "old_value": "p1", "newValue": ["p2"], "minValue": 8, "value_length": 2}',
            '{"field": "password", "old_value": "[REDACTED]", "newValue": ["[REDACTED]"], "minValue": 8, "value_length": 2}',
            id="values-of-a-field",
        ),
        pytest.param('{"token": {"stringValue": "t1"}}', '{"token": {"stringValue": "[REDACTED]"}}', id="string-value-of-its-object"),
        # What `params` holds is about what the object around it is about.
        pytest.param('{"field": "password", "params": {"value": "p1"}}', '{"field": "password", "params": {"value": "[REDACTED]"}}', id="value-in-params"),
        pytest.param('{"field": "password", "Parameters": {"min": 8}, "params": "a=1"}', None, id="params-that-hold-no-value"),
        pytest.param(
            '{"field": "password", "params": {"name": "min", "value": {"value": 8}}}',
            '{"field": "password", "params": {"name": "min", "value": {"value": "[REDACTED]"}}}',
            id="params-in-depth",
        ),
        pytest.param('{"field": "password", "rule": {"value": 8}}', None, id="value-in-another-member"),
        pytest.param('{"apiKeys": ["k-1", 22, [3]]}', '{"apiKeys": ["[REDACTED]", "[REDACTED]", ["[REDACTED]"]]}', id="lists"),
        pytest.param('{"apiKeys": [{"id": 1, "value": "k-1"}]}', '{"apiKeys": [{"id": 1, "value": "[REDACTED]"}]}', id="value-in-a-list"),
        # In a list, one line with a space in it is a sentence about the field.
        pytest.param('{"password": ["This field is required."]}', None, id="sentence"),
        pytest.param('{"password": ["hunter2 "]}', '{"password": ["[REDACTED]"]}', id="space-at-the-end-is-no-sentence"),
        pytest.param('{"X-Auth-Token": ["Bearer t", "basic t"]}', '{"X-Auth-Token": ["[REDACTED]", "[REDACTED]"]}', id="credentials-are-no-sentence"),
        pytest.param('{"Set-Cookie": ["a=1; Path=/"]}', '{"Set-Cookie": ["[REDACTED]"]}', id="cookies-are-no-sentence"),
        pytest.param('{"private_keys": ["-----BEGIN KEY-----\\n..."]}', '{"private_keys": ["[REDACTED]"]}', id="lines-are-no-sentence"),
        pytest.param('{"password": "is too short"}', '{"password": "[REDACTED]"}', id="sentence-outside-a-list"),
        # What is directly inside `errors` is about the field it is named after.
        pytest.param('{"errors": {"password": "too_short", "token": ["blank"]}}', None, id="errors"),
        pytest.param('{"errors": [{"password": "is too short"}]}', None, id="errors-list"),
        pytest.param('{"fieldErrors": [{"password": "is too short"}], "Field_Errors": {"password": "too_short"}}', None, id="errors-other-names"),
        pytest.param('{"errors": [{"loc": ["password"], "input": "p1"}]}', '{"errors": [{"loc": ["password"], "input": "[REDACTED]"}]}', id="errors-labelled-input"),
        pytest.param(f'{{"errors": {{"token": "{JWT}"}}}}', '{"errors": {"token": "[REDACTED]"}}', id="errors-jwt"),
        pytest.param('{"errors": {"user": {"password": "p1"}}}', '{"errors": {"user": {"password": "[REDACTED]"}}}', id="errors-directly-inside-only"),
        pytest.param('{"errors": [[{"password": "p1"}]]}', '{"errors": [[{"password": "[REDACTED]"}]]}', id="errors-list-in-a-list"),
        pytest.param(
            '{"errors": {"password": {"value": "p1", "msg": "too short"}}}',
            '{"errors": {"password": {"value": "[REDACTED]", "msg": "too short"}}}',
            id="errors-rejected-value",
        ),
        pytest.param(f'{{"access": "{JWT}"}}', '{"access": "[REDACTED]"}', id="jwt"),
        pytest.param(f'"{JWT}"', '"[REDACTED]"', id="jwt-root"),
        pytest.param('{"reset_url": "https://a.test/r?token=t&page=2"}', '{"reset_url": "https://a.test/r?token=[REDACTED]&page=2"}', id="url"),
        pytest.param('{"next": "/cb?access_token=t&page=2"}', '{"next": "/cb?access_token=[REDACTED]&page=2"}', id="url-without-a-scheme"),
        pytest.param('{"note": "see https://a.test/r?token=t now"}', None, id="url-in-a-text"),
        pytest.param('{"password": true, "token": null, "api_key": "", "secret": [], "pwd": {}}', None, id="values-that-say-nothing"),
        pytest.param('{"token": "[REDACTED]", "password": "p1"}', '{"token": "[REDACTED]", "password": "[REDACTED]"}', id="hidden-already"),
        # Edited in place: spacing, repeated keys, escapes and numbers as sent.
        pytest.param(
            '{ "n":1.10,"password":"x",\n"password":"y", "e":"\\u00e9","big":1e400}',
            '{ "n":1.10,"password":"[REDACTED]",\n"password":"[REDACTED]", "e":"\\u00e9","big":1e400}',
            id="edited-in-place",
        ),
        pytest.param('{"pass\\u0077ord": "p1"}', '{"pass\\u0077ord": "[REDACTED]"}', id="escaped-name"),
        # json.loads refuses a number that long, and the report prints the body as text.
        pytest.param(f'{{"id": 1{"0" * 5000}, "password": "p1"}}', f'{{"id": 1{"0" * 5000}, "password": "[REDACTED]"}}', id="number-too-long-to-read"),
        # No JSON: as sent.
        pytest.param('{"token": "a"', None, id="cut-off"),
        pytest.param('{"token": "a"}\n{"token": "b"}', None, id="line-by-line"),
        pytest.param('{"token": "a"]', None, id="wrong-bracket"),
        pytest.param('<a token="x"/>', None, id="xml"),
    ],
)
def test_json(body, expected):
    assert shown(body) == (body if expected is None else expected)


def test_exceptions():
    """A ``!`` entry shows what is under the name as it is, a JWT and a URL
    included; an object under it is judged member by member."""
    redaction = Redaction(message_keys=["!credentials", "!signature", "!link"], query_params=["token"])
    assert shown('{"credentials": {"id": 7, "password": "p1"}}', redaction) == '{"credentials": {"id": 7, "password": "[REDACTED]"}}'
    for body in (f'{{"signature": ["a", 1, "{JWT}"]}}', '{"link": "https://a.test/?token=t"}'):
        assert shown(body, redaction) == body
    labelled = '{"type": "password", "value": "p1"}'
    assert shown(labelled, Redaction(message_keys=["!password"])) == labelled


@pytest.mark.parametrize(
    ("content", "content_type"),
    [
        pytest.param(b'{"id": 1, "user": {"role": "admin"}, "url": "https://a.test/?page=2"}', "application/json", id="json"),
        pytest.param(b"user=u&page=2&x", FORM, id="form"),
        pytest.param(pack_msgpack({"id": 1, "raw": b"\x00"}), "application/msgpack", id="msgpack"),
        pytest.param(b"\xc1", "application/msgpack", id="msgpack-that-does-not-decode"),
        pytest.param(multipart(('name="title"', b"Report"), ('name="raw"', b"\xff")), MULTIPART, id="multipart"),
        pytest.param(b"\xff\xfe\x00\x01", "application/octet-stream", id="binary"),
        pytest.param(b"", "application/json", id="empty"),
    ],
)
def test_nothing_hidden_is_the_body_itself(content, content_type):
    copy = copy_body(content, content_type, DEFAULT_REDACTION)
    assert copy.content is content
    assert copy == BodyCopy(content)


def test_no_redaction_is_the_body_itself():
    content = b'{"password": "p1"}'
    assert copy_body(content, "application/json", NO_REDACTION).content is content


@pytest.mark.parametrize("content_type", ["application/x-amz-json-1.1", "application/vnd.api+json", "text/plain", FORM, "application/msgpack", ""])
def test_json_whatever_its_content_type(content_type):
    assert shown('{"password": "p1"}', content_type=content_type) == '{"password": "[REDACTED]"}'


@pytest.mark.parametrize(
    ("before", "encoding", "content_type"),
    [
        pytest.param(b"\xef\xbb\xbf", "utf-8", "application/json", id="utf-8-sig"),
        pytest.param(b"\xff\xfe", "utf-16-le", "application/json", id="utf-16-le-mark"),
        pytest.param(b"\xfe\xff", "utf-16-be", "application/json", id="utf-16-be-mark"),
        pytest.param(b"\xff\xfe\x00\x00", "utf-32-le", "application/json", id="utf-32-le-mark"),
        pytest.param(b"", "utf-16-le", "application/json", id="utf-16-without-a-mark"),
        pytest.param(b"", "utf-32-be", "application/json", id="utf-32-without-a-mark"),
        pytest.param(b"", "iso-8859-1", "application/json; charset=iso-8859-1", id="charset"),
    ],
)
def test_encodings(before, encoding, content_type):
    copy = copy_body(before + '{"password": "p1", "name": "é"}'.encode(encoding), content_type, DEFAULT_REDACTION)
    assert copy.content == before + '{"password": "[REDACTED]", "name": "é"}'.encode(encoding)


@pytest.mark.parametrize("content_type", ["application/json", "application/json; charset=utf-8", "application/json; charset=x-unknown", "text/plain; charset=ascii"])
def test_bytes_of_another_charset(content_type):
    """No check can read this body, so its stage fails and its report shows
    it, all but the odd bytes readable."""
    content = b'{"password": "p1", "name": "\xe9", "next": "/\xe9?token=t"}'
    assert copy_body(content, content_type, DEFAULT_REDACTION).content == b'{"password": "[REDACTED]", "name": "\xe9", "next": "/\xe9?token=[REDACTED]"}'


def test_text_of_two_bytes_a_character_cut_in_one_is_shown_as_sent():
    content = '{"password": "p1"}'.encode("utf-16-le") + b"x"
    assert copy_body(content, "application/json", DEFAULT_REDACTION).content is content


def test_encoded_surrogate():
    """Read as ``json.loads`` reads it: a stage's checks accept the body."""
    content = b'{"password": "p1", "x": "\xed\xa0\xbd"}'
    json.loads(content)
    assert copy_body(content, "application/json", DEFAULT_REDACTION).content == b'{"password": "[REDACTED]", "x": "\xed\xa0\xbd"}'


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        pytest.param(
            b"user=u&password=b&csrf%5Ftoken=c&remember_token=true&next=https%3A%2F%2Fa.test%2Fr%3Ftoken%3Dt%26page%3D2",
            b"user=u&password=[REDACTED]&csrf%5Ftoken=[REDACTED]&remember_token=true&next=https%3A%2F%2Fa.test%2Fr%3Ftoken%3D[REDACTED]%26page%3D2",
            id="fields",
        ),
        pytest.param(b"name=DB_PASSWORD&value=p1", b"name=DB_PASSWORD&value=[REDACTED]", id="labelled-value"),
        pytest.param(b"password=two words&password=two+words", b"password=[REDACTED]&password=[REDACTED]", id="sentence-is-no-exception"),
        pytest.param(b"user[password]=p1&user[id]=1", b"user[password]=[REDACTED]&user[id]=1", id="nested-name"),
        pytest.param(b"password=p1&x=\xff", b"password=[REDACTED]&x=\xff", id="not-utf-8"),
        pytest.param(b"next=https://a.test/\xff?token=t", b"next=https://a.test/\xff?token=[REDACTED]", id="url-not-utf-8"),
    ],
)
def test_form(body, expected):
    assert copy_body(body, FORM, DEFAULT_REDACTION).content == expected


@pytest.mark.parametrize(("content_type", "codec"), [("application/msgpack", "auto"), ("application/octet-stream", "msgpack")])
def test_msgpack(content_type, codec):
    content = pack_msgpack({"api_key": b"\x01", "raw": b"\x00", "id": 1})
    copy = copy_body(content, content_type, DEFAULT_REDACTION, codec)
    assert unpack_msgpack(copy.content) == {"api_key": REDACTED, "raw": b"\x00", "id": 1}


def test_deep_msgpack_is_redacted():
    """As deep as msgpack unpacks, 1024 levels, it packs."""
    content = b"\x91" * 1023 + pack_msgpack({"password": "p1"})
    copy = copy_body(content, "application/msgpack", DEFAULT_REDACTION)
    assert copy.content == b"\x91" * 1023 + pack_msgpack({"password": REDACTED})


def test_multipart():
    parts = [
        ('name="title"', b"Report"),
        ('name="password"', b"p1"),
        ('name="private_key"; filename="k.pem"', b"\xff\x00"),
        ('name="note"', JWT.encode()),
        ('name="remember_token"', b"true"),
    ]
    copy = copy_body(multipart(*parts), MULTIPART, DEFAULT_REDACTION)
    assert copy.content == multipart(parts[0], *((disposition, REDACTED.encode()) for disposition, _ in parts[1:4]), parts[4])
    assert copy.changes == (("p1", REDACTED), (b"\xff\x00", REDACTED), (JWT, REDACTED))


# What libraries answer, or give an application to answer with, when they refuse
# a password, cut down from real bodies: each repeats it, by a name of its own,
# and many in a sentence too.
_REJECTED = {
    "spring": """{"status": 400, "errors": [{"codes": ["Size.c.password"], "arguments": [{"codes": ["password"], "code": "password"}, 64, 12],
        "defaultMessage": "size must be between 12 and 64", "objectName": "c", "field": "credentials[0].password", "rejectedValue": "hunter2xx", "code": "Size"}]}""",
    "spring-wrong-type": r"""{"errors": [{"defaultMessage": "Failed to convert property value of type 'java.lang.String'; For input string: \"hunter2xx\"",
        "objectName": "f", "field": "password", "rejectedValue": "hunter2xx", "bindingFailure": true, "code": "typeMismatch"}], "path": "/f"}""",
    "spring-data-rest": """{"errors": [{"entity": "Account", "property": "password", "invalidValue": "hunter2xx", "message": "size must be between 12 and 64"}]}""",
    "class-validator": """[{"target": {"password": "hunter2xx"}, "value": "hunter2xx", "property": "password", "children": [],
        "constraints": {"minLength": "password must be longer than 12 characters", "weak": "'hunter2xx' is weak"}}]""",
    "express-validator-6": """{"errors": [{"value": "hunter2xx", "msg": "Invalid value", "param": "user.password", "location": "body"}]}""",
    "yup": r"""{"value": {"password": "hunter2xx"}, "path": "password", "type": "typeError",
        "params": {"value": null, "originalValue": "hunter2xx", "path": "password", "type": "number"},
        "errors": ["password must be a `number` type, but the final value was: `NaN` (cast from the value `\"hunter2xx\"`)."]}""",
    "mongoose": """{"errors": {"password": {"name": "ValidatorError", "message": "Path `password` (`hunter2xx`, length 9) is shorter than the minimum allowed length (12).",
        "properties": {"message": "Path `password` (`hunter2xx`, length 9) is shorter than the minimum allowed length (12).", "type": "minlength",
        "minlength": 12, "path": "password", "value": "hunter2xx"},
        "kind": "minlength", "path": "password", "value": "hunter2xx"}},
        "message": "U1 validation failed: password: Path `password` is invalid (hunter2xx)."}""",
    "mongoose-cast": r"""{"stringValue": "\"hunter2xx\"", "valueType": "string", "kind": "Number", "value": "hunter2xx", "path": "password", "name": "CastError",
        "message": "Cast to Number failed for value \"hunter2xx\" (type string) at path \"password\" for model \"U2\""}""",
    "joi": r"""{"details": [{"message": "\"user.password\" with value \"hunter2xx\" fails to match the required pattern: /[A-Z]/", "path": ["user", "password"],
        "type": "string.pattern.base", "context": {"regex": {}, "value": "hunter2xx", "label": "user.password", "key": "password"}}]}""",
    "valibot": r"""[{"kind": "validation", "type": "regex", "input": "hunter2xx", "expected": "/[A-Z]/", "received": "\"hunter2xx\"",
        "message": "Invalid format: Expected /[A-Z]/ but received \"hunter2xx\"", "path": [{"type": "object", "key": "password", "value": "hunter2xx"}]}]""",
    "fluent-validation": """[{"propertyName": "credentials[0].password", "errorMessage": "'hunter2xx' is weak", "attemptedValue": "hunter2xx", "severity": 0,
        "formattedMessagePlaceholderValues": {"PropertyName": "password", "PropertyValue": "hunter2xx", "PropertyPath": "credentials[0].password", "CollectionIndex": 0}}]""",
    "aspnet-model-state": """{"password": {"rawValue": "hunter2xx", "attemptedValue": "hunter2xx", "validationState": 1,
        "errors": [{"exception": null, "errorMessage": "The value 'hunter2xx' is not valid for password."}]}}""",
    "symfony": r"""{"title": "Validation Failed", "detail": "[user][password]: \"\"hunter2xx\"\" is weak", "violations": [{"propertyPath": "[user][password]",
        "title": "\"\"hunter2xx\"\" is weak", "template": "\"{{ value }}\" is weak",
        "parameters": {"{{ value }}": "\"hunter2xx\"", "{{ limit }}": "12", "{{ value_length }}": "9"}}]}""",
    "rust-validator": """{"credentials": {"0": {"password": [{"code": "length", "message": null, "params": {"value": "hunter2xx", "min": 12}}]}}}""",
    "go-validator": """[{"Error": true, "FailedField": "C.Credentials[0].Password", "Tag": "min", "Value": "hunter2xx"}]""",
    "huma": """{"title": "Unprocessable Entity", "errors": [{"message": "expected length >= 12", "location": "body.user.password", "value": "hunter2xx"}]}""",
    "kubernetes": """[{"Type": "FieldValueInvalid", "Field": "spec.credentials[0].password", "BadValue": "hunter2xx", "Detail": "must be at least 12 characters"}]""",
}


@pytest.mark.parametrize("body", [pytest.param(body, id=library) for library, body in _REJECTED.items()])
def test_rejected_password_that_an_error_repeats(body):
    """Nothing but the password is hidden. A value that is a text in quotes of
    its own is hidden with them, and a sentence keeps the ones it has."""
    quoted_value = r': "\"hunter2xx\""'
    expected = body.replace(quoted_value, ': "[REDACTED]"', 1) if '"stringValue"' in body or '"parameters"' in body else body
    assert shown(body) == expected.replace("hunter2xx", REDACTED)


# By a name each: a test's id is something `-k` can select.
_QUOTES = {
    "double": ('"', '"'),
    "single": ("'", "'"),
    "backticks": ("`", "`"),
    "backtick-and-single": ("`", "'"),
    "parentheses": ("(", ")"),
    "brackets": ("[", "]"),
    "braces": ("{", "}"),
    "angle-brackets": ("<", ">"),
    "english-double": ("\u201c", "\u201d"),
    "swedish-double": ("\u201d", "\u201d"),
    "german-double": ("\u201e", "\u201c"),
    "polish-double": ("\u201e", "\u201d"),
    "english-single": ("\u2018", "\u2019"),
    "swedish-single": ("\u2019", "\u2019"),
    "german-single": ("\u201a", "\u2018"),
    "polish-single": ("\u201a", "\u2019"),
    "french-double": ("\u00ab", "\u00bb"),
    "danish-double": ("\u00bb", "\u00ab"),
    "french-single": ("\u2039", "\u203a"),
    "danish-single": ("\u203a", "\u2039"),
    "corner-brackets": ("\u300c", "\u300d"),
    "white-corner-brackets": ("\u300e", "\u300f"),
    "full-width-parentheses": ("\uff08", "\uff09"),
    # As a JSON text, or a `repr()`, has the quotes in it.
    "escaped-double": ('\\"', '\\"'),
    "escaped-single": ("\\'", "\\'"),
    "double-escaped-twice": ('\\\\"', '\\\\"'),
}


@pytest.mark.parametrize(
    ("value", "text", "expected"),
    [
        *(pytest.param("p1-x", f"got {opening}p1-x{closing}!", f"got {opening}{REDACTED}{closing}!", id=f"in-{name}") for name, (opening, closing) in _QUOTES.items()),
        pytest.param("p1-x", "'p1-x', 'p1-x'p1-x' and 'p1-xy'", "'[REDACTED]', '[REDACTED]'[REDACTED]' and 'p1-xy'", id="each"),
        # Bare, it is as likely a text of the body's own: the same name in two fields.
        pytest.param("Jane Example-Smith", "Jane Example-Smith", None, id="same-text"),
        pytest.param("Jane Example-Smith", "by Jane Example-Smith", None, id="bare"),
        pytest.param("admin", "'admin2', \"admin', (admin", None, id="not-in-quotes"),
        pytest.param("off", "turned (off)", None, id="too-short-to-tell"),
        pytest.param("False", "answered (False)", None, id="boolean"),
        # A code sent as a number, as yup and mongoose write one.
        pytest.param(73519, "Path `otp` (73519) is not `73519`, but 73519", "Path `otp` ([REDACTED]) is not `[REDACTED]`, but 73519", id="number"),
        pytest.param(-1234.5, "'-1234.5'", "'[REDACTED]'", id="fraction"),
        pytest.param(735, "(735)", None, id="number-too-short-to-tell"),
        # As written in the sentence: raw, or as JSON or Python's repr() write it.
        pytest.param('p"1\\x', 'got "p"1\\x"', 'got "[REDACTED]"', id="raw"),
        pytest.param('p"1\\x', 'got "p\\"1\\\\x"', 'got "[REDACTED]"', id="escaped"),
        pytest.param("p1\x1bx", "got 'p1\\x1bx'", "got '[REDACTED]'", id="repr"),
        pytest.param("caf\u00e9", 'got "caf\\u00e9" or "caf\u00e9"', 'got "[REDACTED]" or "[REDACTED]"', id="escaped-letter"),
        pytest.param('"\u00e9"x', 'got "\\"\u00e9\\"x"', 'got "[REDACTED]"', id="escaped-but-for-letters"),
        # In quotes of its own, which the sentence may leave out.
        pytest.param('"p1-x"', "got 'p1-x' for \"p1-x\"", "got '[REDACTED]' for \"[REDACTED]\"", id="quotes-of-its-own"),
        pytest.param("'p1-x'", "got (p1-x)", "got ([REDACTED])", id="single-quotes-of-its-own"),
        pytest.param('"p1-x"', 'got "\\"p1-x\\""', 'got "\\"[REDACTED]\\""', id="quotes-of-its-own-escaped"),
        pytest.param('"', 'got """', None, id="a-quote-alone"),
    ],
)
def test_sentence_that_quotes_a_rejected_value(value, text, expected):
    body = {"message": text, "errors": [{"field": "password", "rejectedValue": value, "why": [text]}]}
    hidden = {"message": expected or text, "errors": [{"field": "password", "rejectedValue": REDACTED, "why": [expected or text]}]}
    assert json.loads(shown(json.dumps(body))) == hidden
    assert unpack_msgpack(copy_body(pack_msgpack(body), "application/msgpack", DEFAULT_REDACTION).content) == hidden
    assert redacted_value(body, DEFAULT_REDACTION) == hidden


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('{"db.password": {"value": "postgres"}, "db.user": {"value": "postgres"}}', id="named-around"),
        pytest.param('[{"path": "/oauth/token", "value": 5000}, {"metric": "requests", "value": 5000}]', id="named-by-another-member"),
        pytest.param('{"issues": [{"path": ["password"], "input": "p1-x", "issues": [{"input": "p1-x"}]}]}', id="named-by-nothing"),
    ],
)
def test_equal_value_that_no_secret_names_is_shown(body):
    """It may be another field's own, and a check on it would say nothing."""
    [first, *others] = re.split(r"postgres|5000|p1-x", body)
    assert json.loads(shown(body))
    assert shown(body).count("[REDACTED]") == 1
    assert len(others) == 2
    assert shown(body).startswith(first.rstrip('"'))


@pytest.mark.parametrize("blank", ['""', "''", "null"])
def test_text_for_a_value_that_is_blank(blank):
    """As Symfony and mongoose write one: often the reason, and no secret."""
    body = json.dumps({"propertyPath": "password", "parameters": {"{{ value }}": blank}, "title": f"{blank} is blank"})
    assert shown(body) == body
    secret = json.dumps({"password": blank})
    assert shown(secret) == secret.replace(json.dumps(blank), '"[REDACTED]"')


def test_longest_of_the_values_that_fit_is_hidden():
    """Whatever their lengths: one holds the quote that closes another."""
    for size in range(5, 40):
        longer = "hunter2' " + "x" * size
        body = [{"field": "password", "value": "hunter2"}, {"field": "password", "value": longer}, f"'{longer}' or 'hunter2'"]
        assert json.loads(shown(json.dumps(body)))[2] == "'[REDACTED]' or '[REDACTED]'"


def test_values_that_overlap():
    body = [{"field": "password", "value": "ab'p1-x'cd"}, {"field": "password", "value": "p1-x"}, "'ab'p1-x'cd' bad"]
    assert json.loads(shown(json.dumps(body)))[2] == "'[REDACTED]' bad"


def test_number_too_long_to_write():
    value = {"field": "password", "value": 10**5000, "message": "'1' is wrong"}
    assert redacted_value(value, DEFAULT_REDACTION) == {**value, "value": REDACTED}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("\"\u5bc6\u7801 'p1-x' \u592a\u77ed\"", "\"\u5bc6\u7801 '[REDACTED]' \u592a\u77ed\"", id="letters"),
        pytest.param("\"\\u5bc6\\/ \\u0027p1-x\\u0027 \\ud83d\\ude00\\n'p1-x'\\t\"", "\"\\u5bc6\\/ \\u0027[REDACTED]\\u0027 \\ud83d\\ude00\\n'[REDACTED]'\\t\"", id="escapes"),
        pytest.param("\"'\\u0070\\u0031-x'\\/\"", "\"'[REDACTED]'\\/\"", id="escaped-value"),
        pytest.param("\"\\uD83D\\uDE00 'p1-x' bad\"", "\"\\uD83D\\uDE00 '[REDACTED]' bad\"", id="escapes-in-capitals"),
        pytest.param("\"'p1-x\\u0027 'p1-x' 'p1-x'\"", "\"'[REDACTED]\\u0027 '[REDACTED]' '[REDACTED]'\"", id="same-text-around-each"),
        pytest.param('"https:\\/\\/a.test\\/\\u00e9?token=t&n=\u00e9"', '"https:\\/\\/a.test\\/\\u00e9?token=[REDACTED]&n=\u00e9"', id="url"),
    ],
)
def test_string_hidden_in_part_keeps_its_spelling(text, expected):
    body = '{"message": %s, "field": "password", "value": "p1-x"}'
    assert shown(body % text) == body.replace('"p1-x"', '"[REDACTED]"') % expected


def test_string_hidden_in_part_keeps_the_bytes_that_are_no_text():
    body = b'{"message": "caf\xe9 \'p1-x\'", "field": "password", "value": "p1-x"}'
    assert copy_body(body, "application/json", DEFAULT_REDACTION).content == body.replace(b"p1-x", b"[REDACTED]")


def test_form_field_hidden_in_part_keeps_its_spelling():
    body = b"message=it's%20%27p1-x%27+caf%c3%a9\xe9%e9~&field=password&value=p1-x&url=https://a.test/%7e?token=t%26n=(1)"
    expected = b"message=it's%20%27[REDACTED]%27+caf%c3%a9\xe9%e9~&field=password&value=[REDACTED]&url=https://a.test/%7e?token=[REDACTED]%26n=(1)"
    assert copy_body(body, FORM, DEFAULT_REDACTION).content == expected


def test_form_field_that_says_nothing_is_not_looked_for():
    body = "name=remember_token&value=false&note=answered+(false)"
    assert shown(body, content_type=FORM) == body


def test_value_that_holds_itself_and_quotes_a_rejected_one():
    value: dict[str, Any] = {"field": "password", "value": "p1-x", "why": "'p1-x' is weak"}
    value["self"] = value
    copy = redacted_value(value, DEFAULT_REDACTION)
    assert copy["self"] is copy
    assert (copy["value"], copy["why"]) == (REDACTED, "'[REDACTED]' is weak")


def test_params_that_an_entry_names():
    body = '{"field": "password", "params": {"value": "p1"}}'
    assert shown(body, Redaction(message_keys=["!params"])) == body


def test_sentence_is_searched_for_rejected_values_alone():
    """A secret with a name of its own is no refused one: a login's answer
    keeps the role ``admin`` beside the password ``admin``."""
    assert shown('{"password": "admin", "why": "role \'admin\'"}') == '{"password": "[REDACTED]", "why": "role \'admin\'"}'
    harmless = '{"field": "role", "value": "admin", "why": "role \'admin\'"}'
    assert shown(harmless) == harmless


def test_sentence_is_shown_by_an_exception():
    body = '{"field": "password", "value": "p1-x", "why": "\'p1-x\'", "url": "/r?token=t#\'p1-x\'"}'
    hidden = '{"field": "password", "value": "[REDACTED]", "why": "\'p1-x\'", "url": "/r?token=[REDACTED]#\'[REDACTED]\'"}'
    assert shown(body, Redaction(message_keys=["!why"], query_params=["token"])) == hidden


def test_changes_of_a_sentence():
    """In the body's order, each with what it shows as, for a failure message
    that quotes it."""
    copy = copy_body(b'{"why": "\'p1-x\' is weak", "field": "password", "value": "p1-x"}', "application/json", DEFAULT_REDACTION)
    assert copy.changes == (("'p1-x' is weak", "'[REDACTED]' is weak"), ("p1-x", REDACTED))
    assert copy.written == (("\"'p1-x' is weak\"", "\"'[REDACTED]' is weak\""), ('"p1-x"', '"[REDACTED]"'))


_REFUSED = "hunter2xx"


def answered(answer: Any, redaction: Redaction = DEFAULT_REDACTION, *, history: tuple[httpx.Response, ...] = (), **request: Any) -> Any:
    """What shows of ``answer``, a JSON value or a text, to a ``request``."""
    sent = httpx.Request("POST", **({"url": "https://a.test/"} | request))
    sent.read()  # a multipart body, which httpx makes as it sends one
    body = {"text": answer, "headers": {"content-type": "text/html"}} if isinstance(answer, str) else {"json": answer}
    response = httpx.Response(400, request=sent, history=list(history), **body)
    copy = copy_response(response, redaction).content
    return copy.decode() if isinstance(answer, str) else json.loads(copy)


_LOGIN = {"username": "ann", "password": _REFUSED}


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param({"json": _LOGIN}, id="json"),
        pytest.param({"json": {"query": "mutation($p: String!) { login(password: $p) }", "variables": {"password": _REFUSED}}}, id="graphql"),
        pytest.param({"data": _LOGIN}, id="form"),
        pytest.param({"content": pack_msgpack(_LOGIN), "headers": {"content-type": "application/msgpack"}}, id="msgpack"),
        pytest.param({"files": {"password": (None, _REFUSED), "photo": ("a.png", b"\x00\xff")}}, id="multipart"),
        pytest.param({"json": {"name": "DB_PASSWORD", "value": _REFUSED}}, id="named-beside-it"),
        pytest.param({"headers": {"X-Api-Key": _REFUSED}}, id="header"),
        pytest.param({"headers": {"Authorization": f"Bearer {_REFUSED}"}}, id="bearer"),
        pytest.param({"headers": {"Authorization": httpx.BasicAuth("ann", _REFUSED)._auth_header}}, id="basic"),
        # The whole credential, as an API key often is.
        pytest.param({"headers": {"Authorization": httpx.BasicAuth(_REFUSED, "")._auth_header}}, id="basic-user-alone"),
        # The request shows neither: the header is hidden whole.
        pytest.param({"headers": {"Authorization": httpx.BasicAuth(_REFUSED, _REFUSED)._auth_header}}, id="basic-user-as-well"),
        pytest.param({"headers": {"Authorization": f"Bearer  {_REFUSED} "}}, id="bearer-after-two-spaces"),
        pytest.param({"url": f"https://{_REFUSED}@a.test/"}, id="url-user-alone"),
        pytest.param({"url": f"https://ann:{_REFUSED}@a.test/"}, id="url-password"),
        # Hidden in part of a value.
        pytest.param({"json": {"callback": f"https://b.test/in?token={_REFUSED}&page=2"}}, id="url-in-a-body"),
        pytest.param({"files": {"callback": (None, f"https://b.test/in?token={_REFUSED}&page=2")}}, id="url-in-a-part"),
        pytest.param({"headers": {"Referer": f"https://b.test/in?token={_REFUSED}&page=2"}}, id="url-in-a-header"),
        pytest.param({"headers": {"Cookie": "theme=dark; sid=hunter2xx"}, "answers": False}, id="cookie-that-may-be-a-word"),
        pytest.param({"url": "https://a.test/", "params": {"api_key": _REFUSED, "page": 2}}, id="url"),
    ],
)
def test_sentence_that_quotes_what_the_request_hides(request_):
    """No name says what it quotes: only the request, which this answers."""
    hidden = REDACTED if request_.pop("answers", True) else _REFUSED
    for sentence in ('"{}" is not a valid choice.', "Invalid value '{}'.", "'dark' or ({})"):
        body = {"password": [sentence.format(_REFUSED)], "errors": [{"message": sentence.format(_REFUSED), "code": 7}]}
        assert answered(body, **request_) == {"password": [sentence.format(hidden)], "errors": [{"message": sentence.format(hidden), "code": 7}]}
        page = f"<p>caf\u00e9: {sentence.format(_REFUSED)}</p>"
        assert answered(page, **request_) == page.replace(_REFUSED, hidden)


@pytest.mark.parametrize("quote", ["&quot;", "&QUOT;", "&grave;", "&#34;", "&#x27;", "&#39;", "&#039;", "&#X27;", "&apos;", '"'])
@pytest.mark.parametrize("secret", [_REFUSED, "p&a<s>s", """p"a's""", "caf\u00e9-x", "a&amp;b", "hunter2!"])
def test_sentence_that_a_page_escapes(secret, quote):
    """As every template engine writes one, each in a way of its own. What is
    not hidden keeps its spelling."""
    escaped = (
        secret.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&#62;").replace('"', "&#34;").replace("'", "&#x27;").replace("\u00e9", "&eacute;").replace("!", "&excl;")
    )
    sentence = "<li class='e'>&#8220;Name&#8221; &amp; password&nbsp;{0}{1}{0} don&#39;t match&hellip; &nosuch; &#0; &#x110000;</li>"
    login = {"username": "ann", "password": secret}
    page = sentence.format(quote, escaped)
    assert answered(page, json=login) == sentence.format(quote, REDACTED)
    assert answered({"html": page}, json=login) == {"html": sentence.format(quote, REDACTED)}


@pytest.mark.parametrize(
    ("charset", "secret", "sentence"),
    [("utf-16", _REFUSED, "'{}' bad"), ("latin-1", "p\u00e4ssw\u00f6rt", "'{}' b\u00e4d"), ("cp1252", _REFUSED, "\u201c{}\u201d bad")],
    ids=["utf-16", "latin-1", "cp1252"],
)
def test_sentence_in_the_charset_of_a_page(charset, secret, sentence):
    """As the report shows the page."""
    request = httpx.Request("POST", "https://a.test/", json={"password": secret})
    response = httpx.Response(400, request=request, content=sentence.format(secret).encode(charset), headers={"content-type": f"text/plain; charset={charset}"})
    assert copy_response(response, DEFAULT_REDACTION) == (sentence.format(REDACTED).encode(charset), ((response.text, sentence.format(REDACTED)),), ())


@pytest.mark.parametrize(
    ("charset", "sentence"),
    [
        # As a server labels each page it has, whatever wrote it.
        ("iso-8859-1", "\u2018{}\u2019 is bad".encode()),
        ("windows-1252", "\u00ab{}\u00bb is bad".encode()),
        # Each with a byte its charset has no character for, in Python's reading.
        ("shift_jis", "\u300c{}\u300d \u2460".encode("cp932")),
        ("gb2312", "\u201c{}\u201d \u9555".encode("gbk")),
        ("windows-1252", b"\x93{}\x94 \x81"),
        # What browsers take each of these for.
        ("iso-8859-1", b"\x93{}\x94 is bad"),
        ("utf-8", b"\x91{}\x92 is bad"),
        # Python reads this charset's text, and cannot write it again.
        ("iso-2022-jp", "\x1b[31m'{}' caf\u00e9".encode()),
        # It is all ASCII, to a reader that does not know better.
        ("iso-2022-jp", "\u300c{}\u300d".encode("iso-2022-jp")),
    ],
    ids=["utf-8-as-latin-1", "utf-8-as-cp1252", "cp932", "gbk", "cp1252", "cp1252-as-latin-1", "cp1252-as-utf-8", "colour", "iso-2022-jp"],
)
def test_sentence_in_a_page_not_quite_in_its_charset(charset, sentence):
    request = httpx.Request("POST", "https://a.test/", json=_LOGIN)
    response = httpx.Response(400, request=request, content=sentence.replace(b"{}", _REFUSED.encode()), headers={"content-type": f"text/plain; charset={charset}"})
    assert copy_response(response, DEFAULT_REDACTION).content == sentence.replace(b"{}", REDACTED.encode())


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('data: {"error":"%s is bad"}\n\ndata: {"id":"a\\/b\\u0026c"}\n\n', id="event-stream"),
        pytest.param('{"error":"%s is bad"}\n{"ok":true}\n', id="json-lines"),
        pytest.param('{"path":"a\\/b","error":"%s is ba', id="cut-off"),
        pytest.param('<script>var s={"error":"%s is bad"}</script>', id="in-a-page"),
    ],
)
@pytest.mark.parametrize(
    ("secret", "quote", "written"),
    [
        (_REFUSED, r"\u0027", _REFUSED),
        (_REFUSED, r"\u0022", _REFUSED),
        ("p&ss<w0rd", r"\"", r"p\u0026ss\u003Cw0rd"),
        ("p/ss/w0rd", r"\"", r"p\/ss\/w0rd"),
        ("p'ss/w\"rd", r"\u0027", r"p\u0027ss\/w\"rd"),
        ("caf\u00e9-x", r"\u0027", r"caf\u00e9-x"),
    ],
    ids=["single-quotes", "double-quotes", "ampersand", "slash", "both-ways", "accent"],
)
def test_sentence_in_json_that_is_part_of_a_text(text, secret, quote, written):
    """.NET, Go and PHP write more by escapes than `json.dumps` does."""
    login = {"password": secret}
    assert answered(text % (quote + written + quote), json=login) == text % (quote + REDACTED + quote)
    assert answered({"body": text % (quote + written + quote)}, json=login) == {"body": text % (quote + REDACTED + quote)}


@pytest.mark.parametrize(
    ("secret", "quote", "written"),
    [
        # `json.dumps` in a page, which writes a character by two escapes.
        ("p1\U0001f600x", "&quot;", r"p1\ud83d\ude00x"),
        # PHP's JSON in an attribute, and a page in Go's.
        ("p&ss/w0rd", "&#039;", r"p&amp;ss\/w0rd"),
        ("p&ss/w0rd", r"\u0026#39;", r"p\u0026amp;ss/w0rd"),
        # A secret that looks like either is read as it is.
        (r"p\u0041\/x", "&#39;", r"p\u0041\/x"),
        ("p&amp;x", r"\u0027", "p&amp;x"),
    ],
    ids=["emoji", "json-in-html", "html-in-json", "like-an-escape", "like-a-reference"],
)
def test_sentence_written_by_references_and_escapes(secret, quote, written):
    text = r"<p>a\/b &amp; {}{}{} \u0026c</p>"
    assert answered(text.format(quote, written, quote), json={"password": secret}) == text.format(quote, REDACTED, quote)


@pytest.mark.parametrize("body", [b'The value "hunter2xx" is bad\0', b'{"password":"hunter2xx"}\0\0'])
def test_sentence_in_a_text_that_ends_as_in_c(body):
    request = httpx.Request("POST", "https://a.test/", json=_LOGIN)
    response = httpx.Response(400, request=request, content=body, headers={"content-type": "application/json"})
    assert copy_response(response, DEFAULT_REDACTION).content == body.replace(b"hunter2xx", b"[REDACTED]")


@pytest.mark.parametrize("charset", ["utf-8", "no-such-charset", "utf-16"])
def test_sentence_among_bytes_that_are_no_text(charset):
    request = httpx.Request("POST", "https://a.test/", json=_LOGIN)
    response = httpx.Response(400, request=request, content=b"caf\xe9 'hunter2xx'!", headers={"content-type": f"text/plain; charset={charset}"})
    assert copy_response(response, DEFAULT_REDACTION).content == b"caf\xe9 '[REDACTED]'!"


def test_sentence_in_a_part():
    """A batch's answer: one part per request, none a field."""
    parts = [b'{"detail": "\\"hunter2xx\\" is wrong"}', b"no 'hunter2xx' \xff", b"\x00'hunter2xx'", b"fine"]
    body = b"".join(b"--XX\r\nContent-Type: application/json\r\n\r\n" + part + b"\r\n" for part in parts) + b"--XX--\r\n"
    response = httpx.Response(200, request=httpx.Request("POST", "https://a.test/", json=_LOGIN), content=body, headers={"content-type": "multipart/mixed; boundary=XX"})
    copy = copy_response(response, DEFAULT_REDACTION)
    assert copy.content == body.replace(b'"hunter2xx\\"', b'"[REDACTED]\\"').replace(b"no 'hunter2xx'", b"no '[REDACTED]'")
    assert len(copy.changes) == 2
    shown = httpx.Response(200, request=response.request, content=multipart(('name="note"', b"'hunter2xx'")), headers={"content-type": MULTIPART})
    assert copy_response(shown, Redaction(message_keys=["!note"])).content == shown.content


@pytest.mark.parametrize(
    "request_",
    [
        pytest.param({"json": {"callback": "https://b.test/in?token=t-secret&page=2"}}, id="in-a-body"),
        pytest.param({"data": {"callback": "https://b.test/in?token=t-secret&page=2"}}, id="in-a-form"),
        pytest.param({"url": "https://b.test/in?token=t-secret&page=2"}, id="its-own"),
    ],
)
def test_sentence_that_quotes_a_url_of_the_request(request_):
    """It says which one, as the request does."""
    page = "<a href=\"https://b.test/in?token=t-secret&amp;page=2\">'t-secret'</a>"
    assert answered(page, **request_) == page.replace("t-secret", REDACTED)
    answer = {"detail": "'https://b.test/in?token=t-secret&page=2' is not reachable"}
    assert answered(answer, **request_) == {"detail": f"'https://b.test/in?token={REDACTED}&page=2' is not reachable"}


@pytest.mark.parametrize(
    ("url", "quoted"),
    [
        # A server never sees either.
        pytest.param("https://ann:p1-x@b.test/in?token=t-secret#top", "https://b.test/in?token={}", id="without-login-and-fragment"),
        pytest.param("https://b.test/caf\u00e9?a[b]=1&token=t-secret", "https://b.test/caf\u00e9?a[b]=1&token={}", id="read"),
        pytest.param("https://b.test/caf\u00e9?a[b]=1&token=t-secret", "/caf\u00e9?a[b]=1&token={}", id="path-read"),
    ],
)
def test_sentence_that_quotes_the_url_of_the_request_as_the_server_has_it(url, quoted):
    assert answered({"detail": f"No page '{quoted.format('t-secret')}'"}, url=url) == {"detail": f"No page '{quoted.format(REDACTED)}'"}


@pytest.mark.parametrize("size", [4096, 4097, 20_000])
def test_sentence_that_quotes_a_long_part(size):
    """A key with its chain is as long."""
    key = "k" * size
    assert answered({"detail": f"'{key}' is no key"}, files={"private_key": (None, key), "photo": ("a.png", b"\x01" * 9000)}) == {"detail": f"'{REDACTED}' is no key"}


def test_sentence_that_quotes_what_a_file_happens_to_hold():
    """A report shows a binary body as its size: none of it is before the
    reader. Nor is it searched for texts, which takes a second for each 8 MB."""
    key, answer = {"X-API-Key": "key-1"}, {"detail": "Unknown key 'key-1'"}
    assert answered(answer, headers=key, content=b"k=key-1&") == answer
    assert answered(answer, headers=key, content=b"\xff\x00k=key-1&") == {"detail": f"Unknown key '{REDACTED}'"}


@pytest.mark.parametrize("written", [r"o\'neil-pw", "o''neil-pw"], ids=["backslash", "doubled"])
def test_sentence_that_quotes_as_sql_does(written):
    sentence = "Data too long: insert into users values ('ann@x.test', '{}')"
    assert answered({"detail": sentence.format(written)}, json={"password": "o'neil-pw"}) == {"detail": sentence.format(REDACTED)}


def test_a_url_too_long_for_httpx_to_read_again():
    """It measures one as written, and escaped this is six times as long."""
    url = "https://a.test/?token=" + "\u0436" * 12_000
    assert answered({"detail": f"'{url}' is too long"}, url=url) == {"detail": f"'https://a.test/?token={REDACTED}' is too long"}


def test_sentence_that_quotes_the_path_of_the_request():
    assert answered({"detail": "No page '/in?token=t-secret&page=2'"}, url="https://b.test/in?token=t-secret&page=2") == {"detail": f"No page '/in?token={REDACTED}&page=2'"}


def test_sentence_that_quotes_a_token_a_url_escapes():
    assert answered({"detail": "'t/secret' or 't%2Fsecret'"}, url="https://b.test/?token=t%2Fsecret") == {"detail": f"'{REDACTED}' or '{REDACTED}'"}


def test_sentence_that_quotes_a_long_cookie():
    session = "s1-0123456789"
    assert answered({"detail": f"Session '{session}' has expired"}, headers={"Cookie": f"a=b; sid={session}"}) == {"detail": f"Session '{REDACTED}' has expired"}
    # One that is long only as it is sent is as likely a plain word.
    words = {"detail": "Unknown time zone 'Asia/Tokyo'"}
    assert answered(words, headers={"Cookie": "tz=Asia%2FTokyo"}) == words
    # As the server reads it, too.
    signed = {"Cookie": "sid=s%3A0123456789.xx%2B9"}
    assert answered({"detail": "'s:0123456789.xx+9' or 's%3A0123456789.xx%2B9'"}, headers=signed) == {"detail": f"'{REDACTED}' or '{REDACTED}'"}


def test_sentence_that_quotes_a_code_sent_as_a_number():
    assert answered({"detail": "Code '73519' is wrong, not '735'"}, json={"otp": 73519, "passcode": 735}) == {"detail": f"Code '{REDACTED}' is wrong, not '735'"}


def test_sentence_that_quotes_what_a_redirected_request_hides():
    """The one that was answered at last had no body."""
    first = httpx.Response(303, request=httpx.Request("POST", "https://a.test/login", json=_LOGIN))
    assert answered({"detail": f"'{_REFUSED}' is wrong"}, history=(first,)) == {"detail": f"'{REDACTED}' is wrong"}


@pytest.mark.parametrize(
    ("request_", "sentence"),
    [
        pytest.param({"json": {"username": "admin", "password": "admin"}}, "User 'admin' is locked", id="a-user-name-as-well"),
        pytest.param({"data": {"username": "admin", "password": "admin"}}, "User 'admin' is locked", id="a-form-field-as-well"),
        pytest.param({"files": {"username": (None, "admin"), "password": (None, "admin")}}, "User 'admin' is locked", id="a-part-as-well"),
        pytest.param({"url": "https://a.test/admin?api_key=admin"}, "No page 'admin'", id="a-path-beside-a-parameter"),
        # However the request spells it.
        pytest.param({"data": {"email": "ann@b.test", "password": "ann@b.test"}}, "User 'ann@b.test' is locked", id="a-form-field-that-is-escaped"),
        pytest.param({"data": {"name": "Ann Lee", "password": "Ann Lee"}}, "User 'Ann Lee' is locked", id="a-form-field-with-a-space"),
        pytest.param({"params": {"email": "ann@b.test", "token": "ann@b.test"}}, "User 'ann@b.test' is locked", id="a-parameter-that-is-escaped"),
        pytest.param({"url": "https://a.test/ann%20lee?token=ann%20lee"}, "No page 'ann lee'", id="a-path-that-is-escaped"),
        pytest.param({"json": {"username": "CORP/ann", "password": "CORP/ann"}}, "User 'CORP/ann' is locked", id="with-a-slash"),
        pytest.param({"json": {"username": "CORP\\ann", "password": "CORP\\ann"}}, "User 'CORP\\ann' is locked", id="with-a-backslash"),
        pytest.param({"json": {"order": 73519, "passcode": "73519"}}, "No order '73519'", id="a-number-as-well"),
        pytest.param({"json": {"orders": [1, [73519]], "passcode": "73519"}}, "No order '73519'", id="a-number-in-a-list"),
        pytest.param({"json": {"query": '{ user(name: "test") { id } }'}, "headers": {"X-Api-Key": "test"}}, "No user 'test'", id="in-a-query"),
        pytest.param({"json": {"password": "admin"}, "headers": {"X-User": "admin"}}, "User 'admin' is locked", id="a-header-as-well"),
        pytest.param({"url": "https://admin:admin@a.test/"}, "User 'admin' is locked", id="a-url-user-as-well"),
        pytest.param(
            {"content": pack_msgpack({"user": ["admin"], "password": "admin"}), "headers": {"content-type": "application/msgpack"}}, "User 'admin' is locked", id="in-msgpack"
        ),
        pytest.param({"json": {"password": "password"}}, "Field 'password' is too short", id="the-name-of-its-field"),
        # In the kinds of text that have no names to judge.
        pytest.param({"content": "<env>test</env>", "headers": {"X-Api-Key": "test"}}, "No plan for 'test'", id="in-xml"),
        pytest.param({"content": "env: test\nid: 1", "headers": {"X-Api-Key": "test"}}, "No plan for 'test'", id="in-yaml"),
        pytest.param({"content": "live,test;1", "headers": {"X-Api-Key": "test"}}, "No plan for 'test'", id="in-csv"),
        pytest.param({"headers": {"X-Envs": "live, test", "X-Api-Key": "test"}}, "No plan for 'test'", id="in-a-list-of-a-header"),
        pytest.param({"url": "https://a.test/users/ann@b.test?token=ann@b.test"}, "No user 'ann@b.test'", id="an-email-in-a-path"),
        pytest.param({"data": {"password": "password"}}, "Field 'password' is too short", id="the-name-of-its-form-field"),
        # As a sentence that quotes a value the response names.
        pytest.param({"json": {"password": "off"}}, "It is 'off'", id="too-short-to-tell"),
        pytest.param({"json": {"password": "false"}}, "It is 'false'", id="boolean"),
        pytest.param({"json": _LOGIN}, f"{_REFUSED} is wrong", id="bare"),
        pytest.param({"json": {"passphrase_hint": _REFUSED, "note": _REFUSED}}, f"'{_REFUSED}' is wrong", id="shown-in-the-request"),
    ],
)
def test_sentence_that_quotes_what_the_request_shows(request_, sentence):
    """Hiding it there would take the reason of a failure out of its report,
    and keep nothing from a reader who has the request beside it."""
    assert answered({"detail": sentence}, **request_) == {"detail": sentence}


def test_only_sentences_are_searched_for_what_the_request_hides():
    """A text that is the value and no more may be another field's own."""
    assert answered({"id": 7, "received": _REFUSED}, json=_LOGIN) == {"id": 7, "received": _REFUSED}


def test_a_secret_of_the_request_and_one_of_the_response():
    refusal = {"field": "password", "value": "p1-x", "message": f"'p1-x' was '{_REFUSED}'"}
    assert answered(refusal, json=_LOGIN) == {"field": "password", "value": REDACTED, "message": f"'{REDACTED}' was '{REDACTED}'"}


@pytest.mark.parametrize(
    ("redaction", "request_"),
    [
        pytest.param(NO_REDACTION, {"json": _LOGIN}, id="nothing"),
        pytest.param(Redaction(message_keys=["password"]), {"headers": {"X-Api-Key": _REFUSED}, "params": {"api_key": _REFUSED}}, id="message-keys-alone"),
        pytest.param(Redaction(message_keys=["!password"]), {"json": _LOGIN}, id="an-exception-in-the-request"),
        pytest.param(Redaction(message_keys=["!detail"]), {"json": _LOGIN}, id="an-exception-in-the-response"),
    ],
)
def test_a_request_that_hides_nothing(redaction, request_):
    answer = {"detail": f"'{_REFUSED}' is wrong"}
    assert answered(answer, redaction, **request_) == answer


def test_a_response_to_no_request():
    """Built by hand, as a test of a user function does."""
    response = httpx.Response(400, json={"password": "p1", "detail": "'p1-x'"})
    assert json.loads(copy_response(response, DEFAULT_REDACTION).content) == {"password": REDACTED, "detail": "'p1-x'"}


def test_a_response_with_nothing_to_hide_is_its_own_body():
    request = httpx.Request("POST", "https://a.test/", json=_LOGIN)
    for body in ({"json": {"detail": "'no'"}}, {"text": "<p title='no'>"}, {"content": b"\x89PNG\x00'hunter2xx'"}):
        response = httpx.Response(400, request=request, **body)  # type: ignore[arg-type]
        assert copy_response(response, DEFAULT_REDACTION).content is response.content


def test_text_of_another_charset_keeps_its_bytes():
    request = httpx.Request("POST", "https://a.test/", json=_LOGIN)
    response = httpx.Response(400, request=request, content=b"caf\xe9 'hunter2xx'", headers={"content-type": "text/plain; charset=latin-1"})
    copy = copy_response(response, DEFAULT_REDACTION)
    assert copy.content == b"caf\xe9 '[REDACTED]'"
    assert copy.changes == (("caf\u00e9 'hunter2xx'", "caf\u00e9 '[REDACTED]'"),)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param([{"field": "password", "value": f"value-number-{n}", "why": f"'value-number-{n}' is weak"} for n in range(5000)], id="many-values"),
        # A length test's: one long value, and a longer text that starts like it.
        pytest.param([{"field": "password", "value": "a" * 300_000 + "1!A"}, {"field": "bio", "value": "a" * 600_000}], id="long-near-match"),
        pytest.param([{"field": "password", "value": "-" * n + "x"} for n in range(5, 1000)] + ["-" * 80] * 5000, id="many-lengths"),
        # An audit log's, each a JSON text.
        pytest.param(
            [{"field": "password", "value": f'{{"id": {n}, "x": "{"y" * n}"}}'} for n in range(1500)] + ['[{"id": 1}, [{"id": 2}]]' * 30_000], id="many-lengths-that-start-alike"
        ),
        pytest.param([{"field": "password", "value": "(" * 60_000}] + ["(" * 180_000], id="long-run-of-brackets"),
    ],
)
def test_search_for_rejected_values_does_not_grow_with_them(body):
    """Each of these took 10 s and more where every place of a text was
    compared with every value that starts as it does."""
    text = json.dumps(body)
    with in_less_than(5):
        copy = json.loads(shown(text))
    assert copy == [
        ({**item, "value": REDACTED} | ({"why": "'[REDACTED]' is weak"} if "why" in item else {})) if isinstance(item, dict) and item["field"] == "password" else item
        for item in body
    ]


@pytest.mark.parametrize(
    ("disposition", "content", "expected"),
    [
        pytest.param('name="link"', b"https://a.test/?token=t", b"https://a.test/?token=[REDACTED]", id="url"),
        pytest.param('name="password"', b"", b"", id="empty"),
        pytest.param('name="session"', JWT.encode(), JWT.encode(), id="exception"),
        pytest.param("filename=x", b"p1", b"p1", id="no-name"),
        pytest.param("name*=utf-8''pass%77ord", b"p1", b"[REDACTED]", id="encoded-name"),
    ],
)
def test_multipart_part(disposition, content, expected):
    redaction = Redaction(message_keys=["!session"], query_params=["token"])
    assert copy_body(multipart((disposition, content)), MULTIPART, redaction).content == multipart((disposition, expected))


@pytest.mark.parametrize(
    ("fields", "hidden"),
    [
        pytest.param({"key": "DB_PASSWORD", "value": "p1"}, {"value"}, id="key"),
        pytest.param({"input": "p1", "id": "7", "Name": "DB_PASSWORD"}, {"input"}, id="after-its-value"),
        pytest.param({"type": "password", "Value": "p1", "value": "p2"}, {"Value", "value"}, id="type"),
        pytest.param({"path": "/user/password", "value": "p1"}, {"value"}, id="path"),
        pytest.param({"field": "password", "newValue": "p1"}, {"newValue"}, id="field"),
        pytest.param({"name": "Report", "value": "p1"}, set(), id="harmless"),
        pytest.param({"value": "p1"}, set(), id="none"),
        pytest.param({"key": "DB_PASSWORD", "value": "true"}, set(), id="boolean"),
        pytest.param({"key": "DB_PASSWORD", "value": ""}, set(), id="empty"),
    ],
)
def test_multipart_value_takes_the_secret_name_beside_it(fields, hidden):
    """As a form's of the same fields does."""

    def body(values: dict[str, str]) -> bytes:
        return multipart(*((f'name="{name}"', value.encode()) for name, value in values.items()))

    expected = {name: REDACTED if name in hidden else value for name, value in fields.items()}
    copy = copy_body(body(fields), MULTIPART, DEFAULT_REDACTION)
    assert copy.content == body(expected)
    assert copy.changes == tuple((fields[name], REDACTED) for name in fields if name in hidden)
    assert parse_qsl(copy_body(urlencode(fields).encode(), FORM, DEFAULT_REDACTION).content.decode(), keep_blank_values=True) == list(expected.items())


def test_multipart_label_is_looked_for_once():
    """Each look reads every part's headers: one for each ``value`` of a body
    that has thousands would take minutes."""

    class Counted(Redaction):
        looks = 0

        def label(self, members):
            self.looks += 1
            return super().label(members)

    redaction = Counted(message_keys=["pin"])
    values = [('name="value"', b"p%d" % i) for i in range(50)]
    copy = copy_body(multipart(*values, ('name="key"', b"pin")), MULTIPART, redaction)
    assert (len(copy.changes), redaction.looks) == (50, 1)


def test_multipart_value_that_is_a_file():
    """A file sent as ``value`` is named so too, text or not; a file that is
    larger than any name is not searched for one, which takes a while."""
    named = ('name="key"', b"SIGNING_KEY")
    assert copy_body(multipart(named, ('name="value"; filename="k.der"', b"\xff\x00")), MULTIPART, DEFAULT_REDACTION).content == multipart(
        named, ('name="value"; filename="k.der"', REDACTED.encode())
    )
    upload = multipart(('name="key"; filename="a.txt"', b"x" * 5_000 + b" password"), ('name="value"', b"p1"))
    assert copy_body(upload, MULTIPART, DEFAULT_REDACTION).content is upload


@pytest.mark.parametrize("content_type", ["text/plain", FORM])
def test_whole_body_jwt(content_type):
    assert shown(JWT, content_type=content_type) == REDACTED


@pytest.mark.parametrize(
    ("content", "content_type", "changes"),
    [
        pytest.param(
            b'{"password": "p1", "otp": 1234, "u": "https://a.test/?token=t"}',
            "application/json",
            (("p1", REDACTED), (1234, REDACTED), ("https://a.test/?token=t", "https://a.test/?token=[REDACTED]")),
            id="json",
        ),
        pytest.param(b'{"a": [{"token": "t1"}, 1], "token": "t2", "b": {"token": "t3"}}', "", (("t1", REDACTED), ("t2", REDACTED), ("t3", REDACTED)), id="in-the-body-s-order"),
        pytest.param(b"password=p%40ss", FORM, (("p@ss", REDACTED),), id="form"),
        pytest.param(pack_msgpack({"api_key": b"\x01"}), "application/msgpack", ((b"\x01", REDACTED),), id="msgpack"),
        pytest.param(JWT.encode(), "text/plain", ((JWT, REDACTED),), id="whole-body-jwt"),
    ],
)
def test_changes(content, content_type, changes):
    assert copy_body(content, content_type, DEFAULT_REDACTION).changes == changes


@pytest.mark.parametrize(
    ("content", "content_type", "written"),
    [
        pytest.param(rb'{"token": "abc\/def", "otp": 1234}', "application/json", ((r'"abc\/def"', '"[REDACTED]"'),), id="json"),
        pytest.param(b"password=p%40ss", FORM, (("p%40ss", REDACTED),), id="form"),
    ],
)
def test_written(content, content_type, written):
    assert copy_body(content, content_type, DEFAULT_REDACTION).written == written


def test_deep_body_is_redacted():
    assert "p1" not in shown("[" * 100_000 + '{"password": "p1"}' + "]" * 100_000)


def _document(rng: random.Random, depth: int = 0) -> Any:
    kind = rng.randrange(8 if depth < 4 else 6)
    if kind == 6:
        return [_document(rng, depth + 1) for _ in range(rng.randrange(4))]
    if kind == 7:
        return {rng.choice("abc"): _document(rng, depth + 1) for _ in range(rng.randrange(4))}
    return [None, True, rng.randrange(-99, 99), rng.random() * 10 ** rng.randrange(-20, 20), "", rng.choice(['a"b', "\\", "é\n", "\ud83d", "x y"])][kind]


def test_takes_for_json_what_json_loads_takes():
    """What a body's checks can read is redacted, and what is no JSON is left
    as sent, by 5,000 documents, half of them damaged."""
    rng = random.Random(1)
    outcomes = set()
    for i in range(5000):
        text = json.dumps(_document(rng), ensure_ascii=rng.random() < 0.5, indent=rng.choice([None, 1]))
        if i % 2:
            at = rng.randrange(len(text) + 1)
            if rng.random() < 0.5:
                text = text[:at] + text[at + rng.randrange(1, 4) :]
            else:
                text = text[:at] + rng.choice([" ", '"', "\\", ",", "1", "\u00a0", "\x01", "NaN", "-"]) + text[at:]
        body = f'{{"password": "p1", "x": {text}}}'.encode("utf-8", "surrogatepass")
        try:
            json.loads(body)
            accepted = True
        except ValueError:
            accepted = False
        outcomes.add(accepted)
        hidden = copy_body(body, "application/json", DEFAULT_REDACTION).content
        assert hidden == (body.replace(b'"p1"', b'"[REDACTED]"') if accepted else body)
    assert outcomes == {True, False}


def test_json_scalars():
    """Every value that is no container, in the text's order: the member it
    stands under, through the lists between them, what it is, and where."""

    def scalars(text: str) -> list[tuple[str | None, Any, str]]:
        return [(name, value, text[start:end]) for name, value, start, end in json_scalars(text, DEFAULT_REDACTION) or ()]

    assert scalars(' {"a": ["x", {"b": 1.50}, [-2]], "c": {}, "a": null, "\\u0064": "\\"" } ') == [
        ("a", "x", '"x"'),
        ("b", 1.5, "1.50"),
        ("a", -2, "-2"),
        ("a", None, "null"),
        ("d", '"', '"\\""'),
    ]
    assert scalars("7") == [(None, 7, "7")]
    # What an object of `params` holds goes by the name around it, as in a copy.
    assert scalars('{"field": "password", "params": {"value": "p1", "min": 8}}') == [("field", "password", '"password"'), ("password", "p1", '"p1"'), ("min", 8, "8")]
    assert scalars('{"token": {"params": {"value": "t1"}, "parameters": "a=1"}}') == [("token", "t1", '"t1"'), ("parameters", "a=1", '"a=1"')]
    assert json_scalars("[]", DEFAULT_REDACTION) == []
    assert json_scalars('{"a": 1} {"a": 2}', DEFAULT_REDACTION) is None
    # A value that names nothing goes by the secret name beside it, else by
    # that of what it is in, else by its own.
    assert scalars('{"value": "x", "key": "pin_token", "value": [1]}') == [("pin_token", "x", '"x"'), ("key", "pin_token", '"pin_token"'), ("pin_token", 1, "1")]
    assert scalars('{"token": [{"input": "x"}], "a": {"value": "y"}, "value": 2}') == [("token", "x", '"x"'), ("value", "y", '"y"'), ("value", 2, "2")]


def test_redacted_value():
    value = {"id": 7, "password": "x", "items": [{"api_key": b"k"}, ("a", {"token": 1})]}
    assert redacted_value(value, DEFAULT_REDACTION) == {"id": 7, "password": REDACTED, "items": [{"api_key": REDACTED}, ["a", {"token": REDACTED}]]}
    assert value == {"id": 7, "password": "x", "items": [{"api_key": b"k"}, ("a", {"token": 1})]}
    assert redacted_value(JWT, DEFAULT_REDACTION) == REDACTED


def test_redacted_value_with_nothing_hidden_is_itself():
    value = {"id": 7, "items": [{"name": "x"}]}
    assert redacted_value(value, DEFAULT_REDACTION) is value
    secret = {"password": "x"}
    assert redacted_value(secret, NO_REDACTION) is secret


def test_redacted_value_holding_itself():
    value: dict[str, Any] = {"password": "x"}
    value["self"] = value
    copy = redacted_value(value, DEFAULT_REDACTION)
    assert copy["password"] == REDACTED
    assert copy["self"] is copy
