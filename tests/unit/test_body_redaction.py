"""body_redaction: the redacted copy of an HTTP body, which the report, the HAR
export and the failure messages show in its place."""

import json
import random
from typing import Any
from urllib.parse import parse_qsl, urlencode

import pytest

from pytest_httpchain.body_redaction import BodyCopy, copy_body, json_scalars, redacted_value
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, REDACTED, Redaction
from pytest_httpchain.wire_codec import pack_msgpack, unpack_msgpack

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
    assert copy_body(content, content_type, DEFAULT_REDACTION).content == b'{"password": "[REDACTED]", "name": "\xe9", "next": "/\\udce9?token=[REDACTED]"}'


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
        pytest.param(b"next=https://a.test/\xff?token=t", b"next=https%3A%2F%2Fa.test%2F%FF%3Ftoken%3D[REDACTED]", id="url-not-utf-8"),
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
