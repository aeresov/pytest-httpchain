"""What a failure message may show of a body: `pytest_httpchain.failure_text`."""

import json
import math
import tracemalloc
from typing import Any

import httpx
import jmespath
import jsonschema
import msgpack
import pytest

from pytest_httpchain.failure_text import _A_TYPE, BodyView, Shown, _place, _shown, compared, element_written_as, first_difference, json_type, jsonschema_words, replacer
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, Redaction
from pytest_httpchain.redaction import REDACTED as R
from pytest_httpchain.report_formatter import _msgpack_display
from tests.unit.helpers import in_less_than


@pytest.mark.parametrize(
    ("real", "copy", "shown"),
    [
        pytest.param("a", "a", Shown("a", False), id="same"),
        pytest.param("s", R, Shown(R, True), id="hidden"),
        # What a `null`, a boolean or an empty value says is never a secret.
        pytest.param(None, R, Shown(None, False), id="null"),
        pytest.param(True, R, Shown(True, False), id="boolean"),
        pytest.param("", R, Shown("", False), id="empty-string"),
        pytest.param([], [1], Shown([], False), id="empty-list"),
        # Hidden in part: as the copy has it, where its pieces stand in the
        # real value; else whole.
        pytest.param("https://a.test/r?token=t", f"https://a.test/r?token={R}", Shown(f"https://a.test/r?token={R}", True), id="url"),
        pytest.param("s1-x-s2", f"{R}-x-{R}", Shown(f"{R}-x-{R}", True), id="joined"),
        pytest.param("s1-y", f"{R}-x", Shown(R, True), id="other-end"),
        pytest.param("y-s1", f"x-{R}", Shown(R, True), id="other-start"),
        pytest.param("s1-y-s2", f"{R}-x-{R}", Shown(R, True), id="other-middle"),
        pytest.param("ab", f"ab{R}b", Shown(R, True), id="pieces-overlap"),
        pytest.param("terces", "]DETCADER[", Shown(R, True), id="rewritten"),
        pytest.param({"a": 1, "b": "s"}, {"a": 1, "b": R}, Shown({"a": 1, "b": R}, True), id="member"),
        pytest.param([1, ["s"]], [1, [R]], Shown([1, [R]], True), id="item"),
        pytest.param({"a": 1}, {"b": 1}, Shown(R, True), id="other-keys"),
        pytest.param([1, 2], [1], Shown(R, True), id="other-length"),
        pytest.param([1], {"0": 1}, Shown(R, True), id="other-container"),
        pytest.param(1, 1.0, Shown(R, True), id="other-type"),
        pytest.param(b"s", R, Shown(R, True), id="bytes"),
        # A MessagePack extension value is a tuple, and one value: kept, not
        # taken apart as an array is.
        pytest.param([msgpack.ExtType(5, b"abc"), "s"], [msgpack.ExtType(5, b"abc"), R], Shown([msgpack.ExtType(5, b"abc"), R], True), id="extension-beside-a-hidden-value"),
        pytest.param([msgpack.ExtType(5, b"abc"), "s"], [msgpack.ExtType(5, b"abd"), R], Shown([R, R], True), id="another-extension"),
        pytest.param({"v": (1, "s")}, {"v": (1, R)}, Shown({"v": [1, R]}, True), id="tuple"),
    ],
)
def test_compared(real, copy, shown):
    """A value is shown as it is where the copy has it too, else hidden:
    right or hidden, never wrong."""
    assert compared(real, copy) == shown


def test_compared_keeps_an_extension_value():
    """Not as the array of its code and its data, which a line does not name
    an extension."""
    [kept, _] = compared([msgpack.ExtType(5, b"abc"), "s"], [msgpack.ExtType(5, b"abc"), R]).value
    assert type(kept) is msgpack.ExtType


class _NoLength(str):
    """Text whose own length raises: an adapter may hand back any subclass
    of str in a connection's message."""

    def __len__(self) -> int:
        raise RuntimeError("no length")


class _NeverEmpty(list):
    def __len__(self) -> int:
        return 3


def _no_length(_: object) -> int:
    raise RuntimeError("no length")


class _NoLengthBytes(bytes):
    __len__ = _no_length


class _NoLengthList(list):
    __len__ = _no_length


class _NoLengthDict(dict):
    __len__ = _no_length


@pytest.mark.parametrize(
    ("real", "copy", "shown"),
    [
        pytest.param(_NoLength("ann"), _NoLength("ann"), Shown("ann", False), id="own-length-raises"),
        pytest.param(_NoLength(""), R, Shown("", False), id="empty-whatever-its-own-length"),
        pytest.param(_NeverEmpty(), R, Shown([], False), id="empty-list-whatever-its-own-length"),
        pytest.param(_NoLengthBytes(), R, Shown(b"", False), id="empty-bytes-whose-length-raises"),
        pytest.param(_NoLengthDict(), R, Shown({}, False), id="empty-object-whose-length-raises"),
        pytest.param(_NoLengthBytes(b"s"), R, Shown(R, True), id="bytes-whose-length-raises"),
        pytest.param(_NoLengthDict(a="s"), R, Shown(R, True), id="object-whose-length-raises"),
    ],
)
def test_compared_asks_the_type_a_value_is_read_as_whether_it_is_empty(real, copy, shown):
    """An empty value is shown whatever its name, and whether it is empty is
    not asked of a subclass's own ``__len__``, which raised out of the step
    for a text of a connection's message."""
    assert compared(real, copy) == shown


@pytest.mark.parametrize(
    ("real", "copy", "shown"),
    [
        pytest.param(_NoLengthList(["ann", "s"]), ["ann", R], Shown(["ann", R], True), id="a-member-hidden"),
        pytest.param(_NoLengthList(["ann"]), ["ann"], Shown(["ann"], False), id="nothing-hidden"),
        pytest.param(_NoLengthList(["ann", "bob"]), ["ann"], Shown(R, True), id="another-length"),
        # One that says it has none is compared by those it has.
        pytest.param(type("_SaysEmpty", (list,), {"__len__": lambda _: 0})(["ann", "s"]), ["ann", R], Shown(["ann", R], True), id="says-it-is-empty"),
    ],
)
def test_compared_asks_the_type_an_array_is_read_as_how_long_it_is(real, copy, shown):
    """As it asks whether a value is empty: a list of a subclass whose own
    ``__len__`` raises ended the stage with that exception where a failure
    showed what an expression found."""
    assert compared(real, copy) == shown


def test_compared_nan():
    nan = math.nan
    assert compared(nan, float("nan")) == Shown(nan, False)


def _nested(levels: int, innermost: object) -> object:
    value = innermost
    for _ in range(levels):
        value = [value]
    return value


def test_compared_never_recurses():
    shown = compared(_nested(100_000, "s"), _nested(100_000, R))
    assert shown.hidden
    value = shown.value
    for _ in range(100_000):
        [value] = value
    assert value == R

    real: dict[str, Any] = {"token": "s"}
    copy: dict[str, Any] = {"token": R}
    real["self"], copy["self"] = real, copy
    shown = compared(real, copy)
    assert shown.hidden
    assert shown.value["token"] == R
    assert shown.value["self"] is shown.value


def test_many_hidden_parts_finish():
    """No regular expression's job: one tries every way to split the text."""
    assert compared("ab" * 5_000 + "c", f"{R}b" * 5_000) == Shown(R, True)
    assert compared("ab" * 5_000, f"{R}b" * 5_000) == Shown(f"{R}b" * 5_000, True)


@pytest.mark.parametrize(
    "expression",
    [
        "@",
        "*",
        "a.b",
        "a[0]",
        "a[-1:]",
        "a[1:9:2].b",
        "a[]",
        "a[*].b",
        "a.*.b",
        "a[?b == `1` && !c || d].e",
        "[a, b]",
        "{x: a}",
        "a | b",
        "sort_by(a, &b)",
        '`{"x": [1, null]}`',
        "'x'",
    ],
)
def test_expected_reads_any_expression(expression):
    """Whether an expression names a secret is read off its syntax tree,
    whatever its nodes hold (a slice's bounds are none)."""
    view = BodyView.of_response(httpx.Response(200, json={}), DEFAULT_REDACTION)
    assert view.expected(expression, [1], None, view.found("@", None)) == [1]


_FORM = {"content-type": "application/x-www-form-urlencoded"}
_LOGIN = httpx.Request("POST", "https://x.test/login?token=q-secret", headers=_FORM, content=b"user=u&password=p1")
_TOKENS = httpx.Response(200, json={"access_token": "s3cret", "refresh_token": "s3cret-refresh-1", "id_token": "s3cret-refresh-10", "otp": 4711, "id": 1234}, request=_LOGIN)
_COPY = f'{{"access_token":"{R}","refresh_token":"{R}","id_token":"{R}","otp":"{R}","id":1234}}'


def _exception_text(text: str, response: httpx.Response = _TOKENS) -> str:
    return BodyView.of_response(response, DEFAULT_REDACTION).exception_text(text)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        pytest.param(f"bad: {_TOKENS.text}", f"bad: {_COPY}", id="body"),
        pytest.param(f"bad: {_TOKENS.text!r}", f"bad: {_COPY!r}", id="repr-of-the-body"),
        pytest.param(f"bad: {_TOKENS.content!r}!", f"bad: {_COPY.encode()!r}!", id="repr-of-its-bytes"),
        pytest.param(f"{_TOKENS.text} or {_TOKENS.text}", f"{_COPY} or {_COPY}", id="body-twice"),
        pytest.param("got 's3cret'", f"got '{R}'", id="quoted"),
        pytest.param('got "s3cret"', f'got "{R}"', id="quoted-as-json"),
        pytest.param("got b's3cret'", f"got b'{R}'", id="quoted-as-bytes"),
        # As likely an equal word of the text's own.
        pytest.param("got s3cret", "got s3cret", id="short-and-bare"),
        pytest.param("got s3cret-refresh-1!", f"got {R}!", id="long-and-bare"),
        # Not the shorter one, with a 0 after it.
        pytest.param("got s3cret-refresh-10", f"got {R}", id="starts-as-another"),
        pytest.param("code 4711, 47110", f"code {R}, 47110", id="number"),
        pytest.param("got 4711.", f"got {R}.", id="number-ending-a-sentence"),
        pytest.param("got 4711.5, 1.4711, x4711, 1234", "got 4711.5, 1.4711, x4711, 1234", id="other-numbers"),
        pytest.param("sent user=u&password=p1", f"sent user=u&password={R}", id="request-body"),
        pytest.param("POST https://x.test/login?token=q-secret", f"POST https://x.test/login?token={R}", id="request-url"),
        pytest.param(repr(_LOGIN.url), f"URL('https://x.test/login?token={R}')", id="repr-of-the-url"),
        pytest.param("no secret in here", "no secret in here", id="nothing"),
        pytest.param("", "", id="empty"),
    ],
)
def test_exception_text(text, shown):
    assert _exception_text(text) == shown


_SESSION = httpx.Response(
    200,
    headers=[("set-cookie", "sid=s3cret-cookie; Path=/"), ("set-cookie", "lang=en"), ("x-api-key", "k1"), ("x-trace", "t1")],
    request=httpx.Request(
        "GET",
        "https://x.test/",
        headers={"authorization": "Bearer s3cret-header", "cookie": "sid=s3cret-sent-1; theme=dark", "x-vault-token": "v1", "referer": "/a?token=t&page=2"},
    ),
)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        pytest.param(
            f"no: {_SESSION.headers}",
            f"no: Headers([('set-cookie', 'sid={R}; Path=/'), ('set-cookie', 'lang={R}'), ('x-api-key', '{R}'), ('x-trace', 't1')])",
            id="response-headers",
        ),
        pytest.param(
            f"no: {_SESSION.request.headers}",
            f"no: Headers({{'host': 'x.test', 'authorization': '[secure]', 'cookie': 'sid={R}; theme={R}', 'x-vault-token': '{R}', 'referer': '/a?token={R}&page=2'}})",
            id="request-headers",
        ),
        pytest.param(f"no: {_SESSION.request.headers.raw[1:3]}", f"no: [(b'authorization', b'{R}'), (b'cookie', b'sid={R}; theme={R}')]", id="as-bytes"),
        pytest.param(f"sent {_SESSION.request.headers['authorization']}!", f"sent {R}!", id="bare"),
        pytest.param("token s3cret-header", f"token {R}", id="without-its-scheme"),
        pytest.param(f"no: {_SESSION.cookies}", f"no: <Cookies[<Cookie sid={R} for x.test />, <Cookie lang=en for x.test />]>", id="cookies"),
        # Many a short cookie is a plain word.
        pytest.param("got 'k1', 'v1', k1, 'en', 'dark'", f"got '{R}', '{R}', k1, 'en', 'dark'", id="short"),
    ],
)
def test_exception_text_hides_what_the_headers_hide(text, shown):
    assert _exception_text(text, _SESSION) == shown


@pytest.mark.parametrize("names", [["!authorization", "!set-cookie"], []], ids=["exceptions", "off"])
def test_exception_text_shows_the_headers_the_report_shows(names):
    text = "no: Bearer s3cret-header, 'sid=s3cret-cookie; Path=/', s3cret-cookie"
    assert BodyView.of_response(_SESSION, Redaction(names)).exception_text(text) == text


def test_exception_text_searches_redirected_requests():
    moved = httpx.Response(302, headers={"location": "/home"}, request=_LOGIN)
    home = httpx.Response(200, json={"id": 1}, request=httpx.Request("GET", "https://x.test/home"), history=[moved])
    assert _exception_text("sent 'p1' to https://x.test/login?token=q-secret", home) == f"sent '{R}' to https://x.test/login?token={R}"


@pytest.mark.parametrize("response", [httpx.Response(200, json={"token": "s3cret"}), httpx.Response(204)], ids=["body", "empty"])
def test_exception_text_without_a_request(response):
    assert _exception_text("got 'x'", response) == "got 'x'"


@pytest.mark.parametrize(
    ("message", "others", "text", "shown"),
    [
        pytest.param({"id": 1}, ({"token": "s3cret"},), "got 's3cret'", f"got '{R}'", id="other-message"),
        pytest.param({"id": 1}, ({"token": "s3cret-pw-123456"},), "t=s3cret-pw-123456", f"t={R}", id="long-and-bare"),
        pytest.param({"token": 47110, "raw": {"key": b"\x01", "api_key": b"\x01\x02"}}, (), "got 47110, b'\\x01\\x02', 0x0102", f"got {R}, {R!r}, {R}", id="taken-message"),
        pytest.param({"secret": True}, (), "got True", "got True", id="boolean"),
    ],
)
def test_exception_text_of_a_message(message, others, text, shown):
    assert BodyView.of_message(message, DEFAULT_REDACTION, others=others).exception_text(text) == shown


def test_exception_text_that_quotes_a_message_about_two_secrets():
    """The server's sentence shows as the copy has it, which hides the value
    it refused, and is still searched for the other secrets, the request's too."""
    refusal = {"path": "newPassword", "value": "oldpass2", "message": "`oldpass2` is too similar to 'oldpass1'"}
    request = httpx.Request("POST", "https://x.test/", json={"currentPassword": "oldpass1", "newPassword": "oldpass2"})
    response = httpx.Response(422, request=request, json=refusal)
    assert _exception_text(f"refused: {refusal['message']}", response) == f"refused: `{R}` is too similar to '{R}'"
    assert _exception_text(f"refused: {json.dumps(refusal['message'])}", response) == f"refused: \"`{R}` is too similar to '{R}'\""


_PASSWORD = "correct-horse-battery"
_SIGN_UP = httpx.Request("POST", "https://x.test/u?token=q-secret", json={"user": "ann", "password": _PASSWORD})


@pytest.mark.parametrize("quoted", [str, repr, lambda text: repr(text.encode()), lambda text: str(json.loads(text))], ids=["text", "repr", "repr-of-bytes", "parsed"])
def test_exception_text_of_a_body_that_repeats_the_request(quoted):
    """What stands for a body, or a sentence of it, is the copy of that alone:
    it is searched for what the request hides, as the rest of the text is."""
    refusal = {"field": "password", "rejectedValue": "p1-x", "message": f"'p1-x' at https://x.test/u?token=q-secret: {_PASSWORD} was leaked"}
    shown = _exception_text(quoted(json.dumps(refusal)), httpx.Response(400, request=_SIGN_UP, text=json.dumps(refusal)))
    assert f"at https://x.test/u?token={R}: {R} was leaked" in shown
    assert "p1-x" not in shown


def test_exception_text_of_a_url_with_a_password():
    """httpx writes ``[secure]`` in its place, in the ``repr()`` of one."""
    request = httpx.Request("GET", "https://ann:p1@x.test/u?token=q-secret")
    shown = _exception_text(f"{request.url!r} {request.url}", httpx.Response(400, request=request))
    assert shown == f"URL('https://ann:{R}@x.test/u?token={R}') https://ann:{R}@x.test/u?token={R}"


@pytest.mark.parametrize("quoted", [str, repr, lambda text: repr(text.encode())], ids=["text", "repr", "repr-of-bytes"])
def test_exception_text_of_a_whole_body_shows_it_as_the_report_does(quoted):
    """Its own names judged each value, a harmless one that equals a secret
    of the same body included."""
    body = '{"hits": {"total": 10000, "took": "s3cret-as-well-1"}, "token": 10000, "password": "s3cret-as-well-1"}'
    copy = f'{{"hits": {{"total": 10000, "took": "s3cret-as-well-1"}}, "token": "{R}", "password": "{R}"}}'
    request = httpx.Request("POST", "https://x.test/", content=body.encode(), headers={"content-type": "application/json"})
    # An echo: twice the same body, none of which hides anything of the other.
    assert _exception_text(quoted(body), httpx.Response(400, text=body, request=request)) == quoted(copy)
    assert _exception_text(quoted(body), httpx.Response(400, request=request)) == quoted(copy)
    # Another body's secret is looked for in it.
    other = httpx.Request("POST", "https://x.test/", json={"password": "s3cret-as-well-1"})
    assert _exception_text(quoted(body), httpx.Response(400, text=body, request=other)) == quoted(copy).replace("s3cret-as-well-1", R)


def test_exception_text_of_a_body_with_a_name_an_entry_shows():
    request = httpx.Request("POST", "https://x.test/", json={"password": "p1-x", "confirm_password": "p1-x"})
    view = BodyView.of_response(httpx.Response(400, request=request), Redaction(message_keys=["!password"]))
    assert view.exception_text(request.content.decode()) == f'{{"password":"p1-x","confirm_password":"{R}"}}'


@pytest.mark.parametrize("ascii_only", [True, False])
@pytest.mark.parametrize(
    "quoted",
    [str, repr, lambda text: repr(text.encode()), json.dumps, lambda text: json.dumps(text, ensure_ascii=False)],
    ids=["text", "repr", "repr-of-bytes", "json", "json-letters"],
)
@pytest.mark.parametrize("secret", ["p\u00e4ssw0rd", 'P@ss"w0', "p4ss\\wd", "pa\u20acs\U0001f511w1", "tw\u00e4lve-chars-x", 'tw"lve-chars-\\x'])
def test_exception_text_of_a_secret_that_is_escaped_twice(secret, quoted, ascii_only):
    """By the body, which has it in a sentence, and by what quotes the body."""
    request = httpx.Request("POST", "https://x.test/", json={"password": secret})
    for sentence in ("'{}' is not valid", *(["{} is not valid"] if len(secret) >= 12 else [])):
        body = json.dumps({"detail": sentence.format(secret)}, ensure_ascii=ascii_only)
        assert _exception_text(quoted(body), httpx.Response(400, text=body, request=request)) == quoted(json.dumps({"detail": sentence.format(R)}))


@pytest.mark.parametrize("quoted", [str, repr, lambda text: repr(text.encode()), json.dumps], ids=["text", "repr", "repr-of-bytes", "json"])
@pytest.mark.parametrize("quotes", ['""', "''", "``", "()"])
def test_exception_text_of_a_body_cut_after_the_secret(quotes, quoted):
    """A sentence that is cut is no string of the body's: the secret in it is
    still in the quotes the sentence has it in, escaped by now."""
    message = f"password with value {quotes[0]}p1-x{quotes[1]} is not " + "x" * 200
    body = json.dumps({"field": "password", "value": "p1-x", "message": message})
    shown = _exception_text(quoted(body[:120]), httpx.Response(400, text=body))
    assert "p1-x" not in shown
    assert shown.count(R) == 2
    assert "is not xxx" in shown


_REFUSAL: dict[str, Any] = {"path": "password", "value": "p1-x", "message": "Path `password` (`p1-x`, length 4) is too short.", "otp": "s3cret", "next": "https://x.test/?token=t1"}
_REFUSAL |= {"id": 3, "oldPassword": "old-pass9", "session_token": 47110, "also": {"field": "otp", "value": 73519}, "code": "code '73519' is wrong"}
_REFUSAL["login"] = {"name": "ann", "api_key": "real-key-1"}


@pytest.mark.parametrize(
    ("expression", "expected", "shown"),
    [
        pytest.param("message", "Path `password` is required.", "Path `password` is required.", id="another-sentence"),
        pytest.param("message", "Path `password` (`p1-x`, length 5) is long.", f"Path `password` (`{R}`, length 5) is long.", id="that-quotes-it"),
        pytest.param("message", "Path `password` (`p2-y`, length 4) is too short.", f"Path `password` (`{R}`, length 4) is too short.", id="the-same-with-another-value"),
        pytest.param("message", "https://x.test/?token=t2", f"https://x.test/?token={R}", id="a-secret-of-its-own"),
        pytest.param("message", "p1-x is too short, not xp1-x or p1-x5", f"{R} is too short, not xp1-x or p1-x5", id="that-has-it-without-quotes"),
        pytest.param("message", "p1-x", R, id="it-alone"),
        pytest.param("code", "7351", R, id="part-of-it"),
        pytest.param("code", "735", "735", id="a-few-characters-of-it"),
        pytest.param("message", ["Path", "p1-x", 5, None, ""], ["Path", R, 5, None, ""], id="a-list"),
        pytest.param("[message]", ["`password` is required"], ["`password` is required"], id="in-a-list"),
        pytest.param("[message]", {"a": ["got `p1-x`"], "b": 4}, {"a": [f"got `{R}`"], "b": 4}, id="in-an-object"),
        pytest.param("[message, otp]", ["`password` is required", "x"], R, id="in-a-list-with-a-secret"),
        pytest.param("{a: message, b: otp}", {"a": "`password` is required", "b": "x"}, R, id="in-an-object-with-a-secret"),
        # What another part of the body hides.
        pytest.param("message", "'old-pass9' is not your password", f"'{R}' is not your password", id="that-quotes-another"),
        pytest.param("id", "'old-pass9' is not your password", f"'{R}' is not your password", id="where-nothing-is-hidden"),
        pytest.param("id", 47110, 47110, id="a-harmless-number-that-is-one-elsewhere"),
        pytest.param("code", 73519, R, id="the-number-a-sentence-quotes"),
        pytest.param("code", 10**5000, 10**5000, id="a-number-too-long-to-write"),
        pytest.param("next", "https://x.test/?token=t2", R, id="a-url-hidden-in-part"),
        pytest.param("join('-', [otp, 'admin'])", "other-user", R, id="made-of-a-secret"),
        pytest.param("""join('', ['"', otp, '-admin'])""", "other-user", R, id="made-of-a-secret-and-a-quote"),
        pytest.param("value", "p2-y", R, id="the-value"),
        # The plugin's text, not a server's sentence.
        pytest.param("to_string(login)", '"api_key":"expected-key-9"', R, id="made-of-an-object"),
        pytest.param("[message, to_string(login)]", ['"api_key":"expected-key-9"'], R, id="made-of-an-object-in-a-list"),
    ],
)
def test_expected_of_a_sentence_that_quotes_a_secret(expression, expected, shown):
    """What the scenario wanted is the point of the message: it is hidden
    where the value found quotes a secret only as far as it does too."""
    view = BodyView.of_response(httpx.Response(200, json=_REFUSAL), DEFAULT_REDACTION)
    actual = jmespath.search(expression, _REFUSAL)
    assert view.expected(expression, expected, actual, view.found(expression, actual)) == shown


@pytest.mark.parametrize(
    ("password", "expected", "shown"),
    [
        pytest.param("short", "Path `password` (`short`, length 5) is shorter than 12.", f"Path `password` (`{R}`, length 5) is shorter than 12.", id="part-of-a-word"),
        pytest.param("password", "The password is too weak", f"The {R} is too weak", id="a-word"),
        pytest.param("!weak", "is it!weak, !weak or !weaker", f"is it{R}, {R} or !weaker", id="starts-with-no-letter"),
        pytest.param("weak?!", "weak?!no, weak?! no, too weak", f"{R}no, {R} no, too weak", id="ends-with-no-letter"),
    ],
)
def test_expected_of_a_sentence_that_quotes_a_common_word(password, expected, shown):
    """What is wanted still says what differs."""
    message = f"Path `password` (`{password}`, length 5) is shorter than 8."
    view = BodyView.of_response(httpx.Response(200, json={"path": "password", "value": password, "message": message}), DEFAULT_REDACTION)
    assert view.expected("message", expected, message, view.found("message", message)) == shown


def test_sentence_that_quotes_what_the_request_hides():
    """Found, and wanted, as the report shows it."""
    request = httpx.Request("POST", "https://x.test/", json={"password": "p1-x"})
    body = {"errors": [{"message": "'p1-x' is not valid"}], "code": "BAD"}
    view = BodyView.of_response(httpx.Response(400, json=body, request=request), DEFAULT_REDACTION)
    found = view.found("errors[0].message", body["errors"][0]["message"])
    assert found == Shown(f"'{R}' is not valid", True)
    assert view.expected("errors[0].message", "'p1-x' is too short", "'p1-x' is not valid", found) == f"'{R}' is too short"
    assert view.found("code", "BAD") == Shown("BAD", False)
    assert view.expected("code", "Password 'p1-x' refused", "BAD", Shown("BAD", False)) == f"Password '{R}' refused"
    assert view.text() == json.dumps(body, separators=(",", ":")).replace("p1-x", R)
    assert _exception_text(f"got {body}", httpx.Response(400, json=body, request=request)) == f"got {body}".replace("p1-x", R)


@pytest.mark.parametrize(
    "quoted",
    ["https://b.test/in?a[b]=\u00e9&token={}", "https://b.test/in?a[b]=%C3%A9&token={}", "/in?a[b]=\u00e9&token={}", "https://ann:{}@b.test/in?a[b]=\u00e9&token={}#top"],
    ids=["read", "without-login-and-fragment", "path", "as-written"],
)
def test_exception_text_that_quotes_the_url_of_the_request(quoted):
    """As the server has it, or as the scenario does."""
    request = httpx.Request("GET", "https://ann:p1-x@b.test/in?a[b]=\u00e9&token=t-1#top")
    text = f"no page {quoted} here"
    values = ("p1-x", "t-1") if quoted.count("{}") == 2 else ("t-1",)
    assert _exception_text(text.format(*values), httpx.Response(404, request=request)) == text.format(*[R] * len(values))


def test_exception_text_that_quotes_the_password_of_a_basic_login():
    request = httpx.Request("GET", "https://x.test/", headers={"Authorization": httpx.BasicAuth("ann", "p1-x")._auth_header})
    assert _exception_text("'p1-x' of 'ann' is wrong", httpx.Response(401, request=request)) == f"'{R}' of 'ann' is wrong"
    same = httpx.Request("GET", "https://x.test/", headers={"Authorization": httpx.BasicAuth("p1-x", "p1-x")._auth_header})
    assert _exception_text("'p1-x' is wrong", httpx.Response(401, request=same)) == f"'{R}' is wrong"
    key = httpx.Request("GET", "https://x.test/", headers={"Authorization": httpx.BasicAuth("p1-x", "")._auth_header})
    assert _exception_text("key &#39;p1-x&#39; is wrong", httpx.Response(401, request=key)) == f"key &#39;{R}&#39; is wrong"


def test_expected_of_a_sentence_that_quotes_secrets_that_are_quotes():
    """Where one ends and the next starts is not told, but both are hidden."""
    body = [{"field": "password", "value": "''ab", "message": "bad: '''ab''p2-y'"}, {"field": "password", "value": "p2-y"}]
    view = BodyView.of_response(httpx.Response(200, json=body), DEFAULT_REDACTION)
    message = body[0]["message"]
    assert view.found("[0].message", message).value == f"bad: '{R}''{R}'"
    assert view.expected("[0].message", f"not {message}", message, view.found("[0].message", message)) == f"not bad: '{R}''{R}'"


def test_expected_of_sentences_that_quote_a_secret_that_starts_like_another():
    errors = [{"field": "password", "value": value, "message": f"'{value}' is bad"} for value in ("p1-x", "p1-x-y")]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [error["message"] for error in errors]
    assert view.expected("[].message", "neither p1-x nor p1-x-y", actual, view.found("[].message", actual)) == f"neither {R} nor {R}"


def test_expected_of_a_text_made_of_what_the_body_holds():
    """What JSON puts in quotes is a member or an item, not what a sentence
    is about: the secret expected in its place has nothing else to hide it."""
    body = {"user": {"api_key": "k-1234"}, "api_keys": ["k-1234"], "field": "password", "value": "p1-x", "nested": "[" * 100_000 + "'p1-x'", "message": "[p1-x] is bad"}
    view = BodyView.of_response(httpx.Response(200, json=body), DEFAULT_REDACTION)
    for expression, actual, expected in (
        ("to_string(api_keys)", '["k-1234"]', '["other-key"]'),
        ("join(' ', [message, to_string(user)])", '[p1-x] is bad {"api_key":"k-1234"}', '[p1-x] is bad {"api_key":"other-key"}'),
    ):
        assert view.expected(expression, expected, actual, view.found(expression, actual)) == R
    for name in ("message", "nested"):
        assert view.expected(name, "p1-x is fine", body[name], view.found(name, body[name])) == f"{R} is fine"


def test_expected_of_a_sentence_that_quotes_very_many_secrets():
    errors: list[Any] = [{"field": "password", "value": f"p1-{n}"} for n in range(5_000)]
    message = " ".join(f"'{error['value']}'" for error in errors)
    view = BodyView.of_response(httpx.Response(200, json=[*errors, {"message": message}]), DEFAULT_REDACTION)
    assert view.expected("[-1].message", "none", message, view.found("[-1].message", message)) == R


@pytest.mark.parametrize(
    ("expected", "shown"),
    [
        # What differs is after the password, or is another text in quotes.
        pytest.param(
            "Path `password` (`p1-x`) is short., name: Path `name` (`ab`) is short.", f"Path `password` (`{R}`) is short., name: Path `name` (`ab`) is short.", id="and-more"
        ),
        pytest.param(
            "Path `password` (`p2-y`) is short., name: Path `name` (`ab`) is short.",
            f"Path `password` (`{R}`) is short., name: Path `name` (`ab`) is short.",
            id="another-value-and-more",
        ),
        pytest.param("Path `password` (`p2-y`) is short.", f"Path `password` (`{R}`) is short.", id="another-value"),
        pytest.param("Path `password` (`p`2`) is short.", f"Path `password` (`{R}`) is short.", id="another-value-with-the-quote"),
        pytest.param("Path `password` (`p2\ny`) is short.", f"Path `password` (`{R}`) is short.", id="another-value-of-two-lines"),
        pytest.param("Path `password` (`p1-x`) is short. Not p1-x", f"Path `password` (`{R}`) is short. Not {R}", id="the-value-again"),
        pytest.param("Path `password` (`p2`-y`) is short.", f"Path `password` (`{R}`) is short.", id="another-value-with-the-quote-and-a-sign"),
        pytest.param("Path `password` (`p2-y``) is short.", f"Path `password` (`{R}`) is short.", id="another-value-that-ends-in-the-quote"),
        pytest.param("Path `password` (`p1-x-y`) is short.", f"Path `password` (`{R}`) is short.", id="another-value-that-starts-with-it"),
        pytest.param(
            "Path `password` (`p2-y`) is short., again: Path `again` (`p2-y`) is short.",
            f"Path `password` (`{R}`) is short., again: Path `again` (`{R}`) is short.",
            id="another-value-twice",
        ),
        pytest.param("Path `password` (``) is short.", "Path `password` (``) is short.", id="no-value"),
        pytest.param(
            "Path `password` (``) is short., name: Path `name` (`ab`) is short.", "Path `password` (``) is short., name: Path `name` (`ab`) is short.", id="no-value-and-more"
        ),
        # Not the same sentence: only its end is.
        pytest.param(
            "Path `password` (`ab`) is odd, name: Path `name` (`cd`) is short.", "Path `password` (`ab`) is odd, name: Path `name` (`cd`) is short.", id="more-of-another-kind"
        ),
    ],
)
def test_expected_of_the_same_sentence(expected, shown):
    message = "Path `password` (`p1-x`) is short."
    view = BodyView.of_response(httpx.Response(200, json={"path": "password", "value": "p1-x", "message": message}), DEFAULT_REDACTION)
    assert view.expected("message", expected, message, view.found("message", message)) == shown


@pytest.mark.parametrize(
    ("expected", "shown"),
    [
        pytest.param("not allowed: 'p2-y'", f"not allowed: '{R}'", id="another-value"),
        pytest.param("not allowed: 'p2'-y'", f"not allowed: '{R}'", id="another-value-with-the-quote-and-a-sign"),
        pytest.param("not allowed: 'p2-y'!'", f"not allowed: '{R}'", id="another-value-that-ends-in-the-quote"),
        pytest.param("not allowed: 'p2-y', 'ab'", f"not allowed: '{R}', 'ab'", id="another-value-and-more"),
        pytest.param("not allowed: 'p1-x',not allowed: 'ab'", f"not allowed: '{R}',not allowed: 'ab'", id="and-more-without-a-space"),
        pytest.param("not allowed: 'it's me'", f"not allowed: '{R}'", id="another-value-with-an-apostrophe"),
    ],
)
def test_expected_of_the_same_sentence_that_ends_in_quotes(expected, shown):
    message = "not allowed: 'p1-x'"
    view = BodyView.of_response(httpx.Response(200, json={"path": "password", "value": "p1-x", "message": message}), DEFAULT_REDACTION)
    assert view.expected("message", expected, message, view.found("message", message)) == shown


@pytest.mark.parametrize("password", ["password", "short"])
def test_expected_of_the_same_sentence_that_has_the_password_as_a_word(password):
    errors = [{"field": "password", "value": password, "message": f"The password '{password}' is short"}, {"field": "name", "value": "ab", "message": "'ab' is odd"}]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [error["message"] for error in errors]
    shown = f"The password '{R}' is short"
    found = view.found("[].message", actual)
    assert found.value == [shown, "'ab' is odd"]
    assert view.expected("[].message", ["The password 'p2-y' is short", "'cd' is odd"], actual, found) == [shown, "'cd' is odd"]
    assert view.expected("[].message", [actual[0], "'cd' is odd"], actual, found) == [shown, "'cd' is odd"]


def test_expected_of_the_same_sentence_without_spaces():
    message = "密码'p1-x'太短"
    view = BodyView.of_response(httpx.Response(200, json={"path": "password", "value": "p1-x", "message": message}), DEFAULT_REDACTION)
    found = view.found("message", message)
    assert view.expected("message", "密码'p1-x'太长;密码'p1-x'太短", message, found) == f"密码'{R}'太长;密码'{R}'太短"
    assert view.expected("message", "密码'p2-y'太短", message, found) == f"密码'{R}'太短"


@pytest.mark.parametrize("password", ["rock 'n' roll", "dogs' life", "P@ss 'w0rd'! 1"])
def test_expected_of_the_same_sentence_whose_password_has_its_quotes(password):
    errors = [{"field": "password", "value": password, "message": f"not allowed: '{password}'"}, {"field": "name", "value": "ab", "message": "'ab' is odd"}]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [error["message"] for error in errors]
    found = view.found("[].message", actual)
    assert found.value == [f"not allowed: '{R}'", "'ab' is odd"]
    assert view.expected("[].message", [actual[0], "'cd' is odd"], actual, found) == [f"not allowed: '{R}'", "'cd' is odd"]


def test_expected_of_one_of_the_same_sentences():
    """Each is known by its own password, and by the longest that is there."""
    values = ["p1-x", "p2-y", "p2-y', 'z"]
    errors = [{"field": "password", "value": value, "message": f"not allowed: '{value}'"} for value in values]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [error["message"] for error in errors]
    found = view.found("[].message", actual)
    for value in values:
        assert view.expected("[].message", [f"not allowed: '{value}',not allowed: 'ab'"], actual, found) == [f"not allowed: '{R}',not allowed: 'ab'"]


@pytest.mark.parametrize("order", [1, -1])
def test_expected_of_a_sentence_that_starts_like_a_shorter_one(order):
    errors = [{"field": "password", "value": "p1-x", "message": "'p1-x' is bad"}, {"field": "password", "value": "p2-y", "message": "'p1-x' is bad: must equal 'p2-y'"}][::order]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [error["message"] for error in errors]
    found = view.found("[].message", actual)
    assert view.expected("[].message", ["'p1-x' is bad: must equal 'p3-z'"], actual, found) == [f"'{R}' is bad: must equal '{R}'"]


def test_expected_of_the_same_sentence_that_goes_on():
    """In its last word, and with another secret of the body."""
    body = {"path": "password", "value": "p1-x", "message": "'p1-x' is bad", "token": "tok-9-z"}
    view = BodyView.of_response(httpx.Response(200, json=body), DEFAULT_REDACTION)
    found = view.found("message", body["message"])
    assert view.expected("message", "'p2-y' is badly formed", body["message"], found) == f"'{R}' is badly formed"
    assert view.expected("message", "'p2-y' is bad for 'tok-9-z'", body["message"], found) == f"'{R}' is bad for '{R}'"


def test_expected_of_the_same_sentence_that_quotes_two():
    """One is the value itself, in brackets as the marker is, the other is not."""
    message = "[p1-x] is not [p1-x]"
    view = BodyView.of_response(httpx.Response(200, json={"path": "password", "value": "p1-x", "message": message}), DEFAULT_REDACTION)
    assert view.expected("message", "[p1-x] is not [p2-y]", message, view.found("message", message)) == f"[{R}] is not [{R}]"


def test_expected_of_what_is_found_and_equals_a_secret():
    value = "twelve-chars-x"
    view = BodyView.of_response(httpx.Response(200, json={"password": value, "name": value}), DEFAULT_REDACTION)
    assert view.found("name", value) == Shown(value, False)
    assert view.expected("name", value, value, view.found("name", value)) == value
    assert view.expected("name", f"not {value}", value, view.found("name", value)) == f"not {R}"


def test_expected_of_what_is_found_beside_a_sentence():
    """A text the message shows as found tells nothing where it is expected."""
    errors = [
        {"field": "password", "value": "password123", "message": "'password123' is short"},
        {"field": "name", "value": "ab", "message": "'ab' is short"},
    ]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [[error["field"], error["message"]] for error in errors]
    found = view.found("[].[field, message]", actual)
    assert found.value == [["password", f"'{R}' is short"], ["name", "'ab' is short"]]
    assert view.expected("[].[field, message]", [["name", "'ab' is short"], ["password", "too common"]], actual, found) == [["name", "'ab' is short"], ["password", "too common"]]
    assert view.expected("[].[field, message]", [["word1", "'cd' is short"]], actual, found) == [[R, f"'{R}' is short"]]


def test_expected_of_very_many_sentences():
    """No message shows that many. Each compared with each took a minute."""
    errors = [{"field": "password", "value": f"p1-{n}", "message": f"{n}: 'p1-{n}' is bad"} for n in range(10_000)]
    view = BodyView.of_response(httpx.Response(200, json=errors), DEFAULT_REDACTION)
    actual = [error["message"] for error in errors]
    with in_less_than(10):
        assert view.expected("[].message", actual[1:], actual, view.found("[].message", actual)) == R
        assert view.expected("[:9].message", actual[:2], actual[:9], view.found("[:9].message", actual[:9])) == [f"0: '{R}' is bad", f"1: '{R}' is bad"]


def test_exception_text_of_a_secret_that_is_all_quotes():
    request = httpx.Request("POST", "https://x.test/", json={"password": "'" * 5_000})
    assert _exception_text("got nothing", httpx.Response(400, request=request)) == "got nothing"


def test_expected_of_a_message():
    message = {"password": "p1-x", "note": "n", "next": "https://x.test/?token=t1"}
    view = BodyView.of_message(message, DEFAULT_REDACTION)
    assert view.expected("note", "got 'p1-x'", "n", view.found("note", "n")) == f"got '{R}'"
    # One that holds itself ends too, on either side.
    message["self"] = message
    view = BodyView.of_message(message, DEFAULT_REDACTION)
    wanted: list[Any] = ["got 'p1-x'"]
    wanted.append(wanted)
    shown = view.expected("note", wanted, "n", view.found("note", "n"))
    assert shown[0] == f"got '{R}'"
    assert shown[1] is shown
    assert view.expected("@", wanted, message, view.found("@", message)) == R


def test_exception_text_of_a_value_in_quotes_of_its_own():
    """Symfony puts the value it refused in quotes."""
    response = httpx.Response(422, json={"propertyPath": "password", "parameters": {"{{ value }}": '"p1-x"'}})
    assert _exception_text("refused \"p1-x\", sent 'p1-x', not p1-x", response) == f"refused \"{R}\", sent '{R}', not p1-x"
    long = httpx.Response(422, json={"propertyPath": "password", "parameters": {"{{ value }}": '"twelve-chars"'}})
    assert _exception_text("sent twelve-chars", long) == f"sent {R}"


def test_exception_text_of_other_bodies():
    packed = httpx.Response(200, headers={"content-type": "application/msgpack"}, content=msgpack.packb({"token": "s3cret", "api_key": b"\x01\x01"}))
    assert _exception_text("got 's3cret' and b'\\x01\\x01'", packed) == f"got '{R}' and '{R}'"

    def answered(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request)

    form = httpx.Request("POST", "https://x.test/", headers=_FORM, content=b"password=p%40ss")
    assert _exception_text("got 'p@ss'", answered(form)) == f"got '{R}'"

    multipart = httpx.Request("POST", "https://x.test/", data={"password": "p1", "id": "7"}, files={"f": b"text"})
    content = multipart.read()
    assert _exception_text("got 'p1'", answered(multipart)) == f"got '{R}'"
    assert _exception_text(f"sent {content!r}", answered(multipart)) == f"sent {content.replace(b'p1', R.encode())!r}"

    # Part by part, for a body the text is too short to quote whole.
    upload = httpx.Request("POST", "https://x.test/", data={"value": "p1", "key": "DB_PASSWORD"}, files={"f": b"x" * 10_000})
    upload.read()
    assert _exception_text("got 'p1' for 'DB_PASSWORD'", answered(upload)) == f"got '{R}' for 'DB_PASSWORD'"
    opened = BodyView.of_response(answered(upload), Redaction(message_keys=["!DB_PASSWORD"]))
    assert opened.exception_text("got 'p1' for 'DB_PASSWORD'") == "got 'p1' for 'DB_PASSWORD'"


@pytest.mark.parametrize("quoted", [str, repr, lambda text: repr(text.encode())], ids=["text", "repr", "repr-of-bytes"])
def test_exception_text_of_part_of_a_body(quoted):
    """What a function cuts from a body holds its secrets as the body writes
    them, not as they are parsed."""
    body = '{"access_token":"s3cret\\/K9+abc\\/def123","password":"p\\/1","items":[' + "0," * 200 + "0]}"
    shown = _exception_text(quoted(body[:80]), httpx.Response(200, text=body))
    assert "s3cret" not in shown
    assert "def123" not in shown
    assert "p\\/1" not in shown
    assert "p\\\\/1" not in shown
    assert shown.count(R) == 2

    form = "password=s3cret%2FK9%2Babc%2Fdef123&user=" + "u" * 200
    request = httpx.Request("POST", "https://x.test/", headers=_FORM, content=form.encode())
    shown = _exception_text(quoted(form[:60]), httpx.Response(200, request=request))
    assert "s3cret" not in shown
    assert R in shown


def test_exception_text_of_a_redirect():
    response = httpx.Response(302, headers={"location": "/cb?token=l-secret&page=2"}, request=_LOGIN)
    with pytest.raises(httpx.HTTPStatusError) as failure:
        response.raise_for_status()
    shown = _exception_text(str(failure.value), response)
    assert f"for url 'https://x.test/login?token={R}'" in shown
    assert f"Redirect location: '/cb?token={R}&page=2'" in shown


def test_exception_text_does_not_copy_an_upload():
    request = httpx.Request("POST", "https://x.test/", data={"password": "p1"}, files={"file": bytes(16_000_000)})
    request.read()
    response = httpx.Response(400, request=request)
    tracemalloc.start()
    try:
        shown = _exception_text("got 'p1'", response)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert shown == f"got '{R}'"
    assert peak < 4_000_000


def test_exception_text_off():
    text = f"{_TOKENS.text} 's3cret' s3cret-refresh-1 4711 https://x.test/login?token=q-secret"
    assert BodyView.of_response(_TOKENS, NO_REDACTION).exception_text(text) == text
    assert BodyView.of_message({"token": "s3cret"}, NO_REDACTION).exception_text("got 's3cret'") == "got 's3cret'"


def _tokens() -> tuple[bytes, str, str]:
    body = [{"id": n, "access_token": f"{n:05}".ljust(50, "x")} for n in range(16_000)]
    return json.dumps(body).encode(), repr(body), "xxxxx"


def _codes() -> tuple[bytes, str, str]:
    body = {"id": 0, "items": [{"id": n, "otp": 123456} for n in range(60_000)]}
    return json.dumps(body, separators=(",", ":")).encode(), json.dumps(body), " 123456"


def _refusals() -> tuple[bytes, str, str]:
    body = [{"field": "password", "value": f"p1-{n}-xxxxx", "why": f"'p1-{n}-xxxxx' is weak"} for n in range(5_000)]
    return json.dumps(body).encode(), repr(body), "xxxxx"


def _audit_log() -> tuple[bytes, str, str]:
    """JSON texts, which start alike and have a length each."""
    body = [{"field": "credentials", "oldValue": f'{{"id": {n}, "scopes": "{"y" * n}"}}'} for n in range(1500)]
    body.append({"field": "menu", "oldValue": '[{"id": 1}, [{"id": 2}]]' * 30_000})
    return json.dumps(body).encode(), repr(body), "yyyyy"


def _one_letter() -> tuple[bytes, str, str]:
    """What a test of a length sends, and a field one shorter."""
    body = {"password": "a" * 400_000, "bio": "a" * 399_999, "error": "bio is too long"}
    return json.dumps(body).encode(), str(body), " '" + "a" * 400_000


@pytest.mark.parametrize("made", [_tokens, _codes, _refusals, _audit_log, _one_letter])
def test_search_does_not_grow_with_the_secrets(made):
    """One pass over the text, not one for each secret or its length: that took 20 s and more."""
    content, text, secret = made()
    with in_less_than(10):
        shown = _exception_text(text, httpx.Response(200, content=content))
    assert secret in text
    assert secret not in shown


@pytest.mark.parametrize(
    ("text", "forms", "replaced"),
    [
        pytest.param("abcd abc", {"abc": "1", "abcd": "2"}, "2 1", id="longest-first"),
        # What is put in is not searched again.
        pytest.param("abc", {"abc": "abcd", "bcd": "1"}, "abcd", id="once"),
        pytest.param("xabc", {"abc": "1"}, "x1", id="at-the-end"),
        pytest.param("ab", {"abc": "1"}, "ab", id="short-text"),
        pytest.param("abc", {}, "abc", id="no-forms"),
    ],
)
def test_replacer(text, forms, replaced):
    assert replacer(forms)(text) == replaced


def _violation(schema: dict, instance: object) -> jsonschema.ValidationError:
    [error] = jsonschema.Draft202012Validator(schema).iter_errors(instance)
    return error


def test_jsonschema_words_are_its_own():
    error = _violation({"type": "string"}, 5)
    assert jsonschema_words(error) == "5 is not of type 'string'\n\nFailed validating 'type' in schema:\n    {'type': 'string'}\n\nOn instance:\n    5"


@pytest.mark.parametrize(
    ("schema", "instance"),
    [
        # jsonschema's sentence quotes the value: `[0, 1, ...] is too long`.
        pytest.param({"maxItems": 3}, list(range(400)), id="message"),
        pytest.param({"required": ["phone"]}, {"items": list(range(400))}, id="value"),
        pytest.param({"type": "string", "description": "An identifier. " * 80}, 5, id="schema"),
    ],
)
def test_jsonschema_words_with_a_part_too_long_are_not_pretty_printed(monkeypatch, schema, instance):
    """Pretty-printing a body of megabytes takes seconds, for a text that is
    not used."""
    error = _violation(schema, instance)
    monkeypatch.setattr(jsonschema.ValidationError, "__str__", lambda _: pytest.fail("pretty-printed"))
    assert jsonschema_words(error) is None


@pytest.mark.parametrize(
    "instance",
    [
        # Each part is short enough, the text is not: its lines are indented,
        # and one item stands on each.
        pytest.param({"items": list(range(150))}, id="pretty-printed-too-long"),
        pytest.param({"deep": _nested(450, [])}, id="too-deep-to-pretty-print"),
        pytest.param({"count": 10**5000}, id="int-past-the-digit-limit"),
        # jsonschema's pretty-printing asks a value whether it is empty, and
        # for its ``repr()``: the adapter's code, in a connection's message.
        pytest.param({"user": _NoLengthDict(name="ann")}, id="object-whose-length-raises"),
        pytest.param({"names": _NoLengthList(["ann"])}, id="list-whose-length-raises"),
        pytest.param({"user": type("_NoRepr", (dict,), {"__repr__": _no_length})(name="ann")}, id="object-whose-repr-raises"),
    ],
)
def test_jsonschema_words_that_cannot_be_printed(instance):
    assert jsonschema_words(_violation({"required": ["phone"]}, instance)) is None


def test_jsonschema_words_let_an_interrupt_of_the_adapters_code_through():
    """A value's own ``repr()`` that calls ``pytest.exit()`` ends the run, as
    it does anywhere else: it is not taken for a value that cannot be printed."""
    with pytest.raises(pytest.exit.Exception, match="enough"):
        jsonschema_words(_violation({"required": ["phone"]}, {"user": type("_Exits", (dict,), {"__repr__": lambda _: pytest.exit("enough")})(name="ann")}))


class _Loud(str):
    """A key whose own text is not what it is keyed by."""

    def __str__(self) -> str:
        return "LOUD"


@pytest.mark.parametrize(
    ("path", "place"),
    [
        pytest.param([], "$", id="the-body"),
        pytest.param(["items", 0, "name"], "$.items[0].name", id="keys-and-indexes"),
        pytest.param(["a_1", "Z9"], "$.a_1.Z9", id="digits-and-underscores-after-a-letter"),
        # A key that JSONPath reads in brackets only.
        pytest.param(["a b", "", "_x", "it's", "a\\b"], "$['a b']['']['_x']['it\\'s']['a\\\\b']", id="quoted-keys"),
        pytest.param(["content-type"], "$['content-type']", id="hyphen"),
        pytest.param(["0a", "1"], "$['0a']['1']", id="digit-first"),
        pytest.param(["größe", "a.b"], "$['größe']['a.b']", id="not-ascii-and-a-dot"),
        # jsonschema's own pattern ends in ``$``, which a final newline
        # passes: it writes this one after a dot, the newline with it.
        pytest.param(["A\n"], "$['A\n']", id="ends-in-a-newline"),
        # The text a key is, not what a subclass's ``__str__`` makes of it.
        pytest.param([_Loud("id"), _Loud("a b")], "$.id['a b']", id="str-subclass"),
        # A MessagePack map's binary key, as a failure's line shows bytes.
        pytest.param([b"raw", "id"], "$[0x726177].id", id="binary-key"),
        pytest.param([b"\x01" * 70, 0], f"$[0x{'01' * 64}... (70 bytes)][0]", id="long-binary-key"),
        # What else a connection's message may be keyed by.
        pytest.param([5, None, 1.5, "id"], "$[5][null][1.5].id", id="keys-of-a-message-that-are-no-text"),
    ],
)
def test_place(path, place):
    assert _place(path) == place


def _json_path(path: list) -> str:
    """How the installed jsonschema writes the place ``path`` leads to."""
    schema: dict = {"type": "null"}
    instance: object = 5
    for step in reversed(path):
        schema = {"items": schema} if isinstance(step, int) else {"properties": {step: schema}}
        instance = [5] * step + [instance] if isinstance(step, int) else {step: instance}
    return _violation(schema, instance).json_path


# Since 4.24.1 jsonschema writes in brackets a key that is no plain name;
# before, every key after a dot (``$.content-type``).
_JSONSCHEMA_BRACKETS = _json_path(["a-b"]) == "$['a-b']"


@pytest.mark.skipif(not _JSONSCHEMA_BRACKETS, reason="this jsonschema writes every key after a dot, which the place does for a plain name alone")
@pytest.mark.parametrize(
    "path",
    [
        pytest.param(["items", 0, "name"], id="keys-and-indexes"),
        pytest.param(["a_1", "Z9", 2, 0], id="digits-and-underscores-after-a-letter"),
        pytest.param(["content-type"], id="hyphen"),
        pytest.param(["0a", "1"], id="digit-first"),
        pytest.param(["_x", "a b", ""], id="underscore-first-space-and-empty"),
        pytest.param(["it's", "a\\b", "\\'"], id="quote-and-backslash"),
        pytest.param(["größe", "a.b", "a\nb"], id="not-ascii-dot-and-newline-inside"),
    ],
)
def test_place_of_text_keys_and_indexes_is_as_jsonschema_writes_it(path):
    """The form is JSONPath's, which `ValidationError.json_path` writes too
    since jsonschema 4.24.1: the two agree on text keys and indexes there, but
    for a plain name that ends in a newline (`test_place`). The place is not
    asked of jsonschema all the same: its ``json_path`` raises a TypeError
    for a key that is no text, and before 4.24.1 wrote every key after a dot,
    so the place reads the same whatever jsonschema is installed."""
    assert _place(path) == _json_path(path)


def test_place_of_plain_names_is_as_every_jsonschema_writes_it():
    assert _place(["items", 0, "name"]) == _json_path(["items", 0, "name"]) == "$.items[0].name"


@pytest.mark.parametrize(
    "timestamp",
    [
        pytest.param(msgpack.Timestamp(0, 0), id="epoch"),
        pytest.param(msgpack.Timestamp(1700000000, 5), id="nanoseconds"),
        pytest.param(msgpack.Timestamp(1700000000, 120_000_000), id="milliseconds"),
        pytest.param(msgpack.Timestamp(-1, 999_999_999), id="before-the-epoch"),
        pytest.param(msgpack.Timestamp(2**40, 0), id="after-the-years-a-date-has"),
        pytest.param(msgpack.Timestamp(-(2**40), 0), id="before-the-years-a-date-has"),
        pytest.param(msgpack.Timestamp(2**62, 0), id="more-days-than-a-difference-has"),
    ],
)
def test_timestamp_is_shown_as_the_report_shows_it(timestamp):
    """A MessagePack timestamp reads the same in a failure's line and in the
    body the report prints under it: each writes it through its own JSON
    encoder, from the one text (`wire_codec.timestamp_text`)."""
    assert _shown(timestamp) == json.dumps(_msgpack_display(timestamp))
    assert _shown({"at": [timestamp]}) == json.dumps({"at": [_msgpack_display(timestamp)]})


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        pytest.param(10**5000, "(a number too long to show)", id="number"),
        pytest.param([1, 10**5000], "(an array too long to show)", id="array"),
        pytest.param({"count": 10**5000}, "(an object too long to show)", id="object"),
    ],
)
def test_value_no_conversion_to_text_takes_is_named_by_its_type(value, shown):
    """An int past Python's digit limit, alone or in what holds it, by the
    type with the article it takes: it read ``(a array too long to show)``."""
    assert _shown(value) == shown


def test_every_json_type_is_said_with_its_article():
    """Each name `json_type` gives, as a sentence says it in a value's place."""
    values = [None, True, 1.5, "s", b"b", [1], {"a": 1}, msgpack.Timestamp(0), msgpack.ExtType(5, b"x"), jmespath.search("to_array(&a)", {})[0]]
    assert {json_type(value): _A_TYPE[json_type(value)] for value in values} == {
        "null": "null",
        "boolean": "a boolean",
        "number": "a number",
        "string": "a string",
        "binary": "binary",
        "array": "an array",
        "object": "an object",
        "timestamp": "a timestamp",
        "extension": "an extension value",
        "expref": "an expression reference",
    }
    for said in set(_A_TYPE.values()) - {"null", "binary"}:
        article, noun = said.split(" ", 1)
        assert article == ("an" if noun[0] in "aeiou" else "a"), said


def test_timestamp_shown():
    assert _shown(msgpack.Timestamp(1700000000, 120_000_000)) == '"2023-11-14T22:13:20.12Z"'
    assert _shown(msgpack.Timestamp(2**40, 7)) == '"Timestamp(seconds=1099511627776, nanoseconds=7)"'


@pytest.mark.parametrize(
    ("expected", "actual", "difference"),
    [
        pytest.param({"a": 1, "b": 2}, {"a": 1, "b": 3}, "b: expected 2, got 3", id="member"),
        pytest.param({"items": [{"n": 0}, {"n": [1, 2]}]}, {"items": [{"n": 0}, {"n": [1, 9]}]}, "items[1].n[1]: expected 2, got 9", id="nested"),
        pytest.param([[1], [2]], [[1], [3]], "[1][0]: expected 2, got 3", id="array-of-arrays"),
        # JSON equality, as the check's own: 1 is 1.0, true is not 1.
        pytest.param({"a": 1, "b": True}, {"a": 1.0, "b": 1}, "b: expected true, got 1", id="json-equality"),
        # In the order the expected value has its keys, then the keys it has not.
        pytest.param({"b": 1, "a": 1}, {"a": 2, "b": 2}, "b: expected 1, got 2", id="expected-order"),
        pytest.param({"a": 1, "b": None}, {"a": 1}, "b: expected null, got no such key", id="missing-key"),
        pytest.param({"a": 1}, {"z": 0, "a": 1}, "z: expected no such key, got 0", id="unexpected-key"),
        pytest.param({"a": 1, "b": 2}, {"z": 0, "a": 1}, "b: expected 2, got no such key", id="missing-before-unexpected"),
        pytest.param({"a": [1, 2]}, {"a": [1]}, "a[1]: expected 2, got no such element", id="shorter"),
        pytest.param([1], [1, {"b": 2}], '[1]: expected no such element, got {"b": 2}', id="longer"),
        # An element that differs comes before one the other array has not.
        pytest.param([1, 2, 3], [1, 9], "[1]: expected 2, got 9", id="differs-before-the-end"),
        # A key JMESPath reads in quotes only.
        pytest.param({"content-type": {"a b": 1, "": 1}}, {"content-type": {"a b": 2, "": 1}}, '"content-type"."a b": expected 1, got 2', id="quoted-keys"),
        # Written as it is, not as the escapes JSON may write in its place.
        pytest.param({"naïve key": 1, "größe": 1}, {"naïve key": 1, "größe": 2}, '"größe": expected 1, got 2', id="key-that-is-not-ascii"),
        pytest.param({"größe": {"naïve key": 1}}, {"größe": {"naïve key": 2}}, '"größe"."naïve key": expected 1, got 2', id="quoted-key-that-is-not-ascii"),
        pytest.param({"a": {"b": 1}}, {"a": [1]}, 'a: expected {"b": 1}, got [1]', id="other-kind"),
        pytest.param({"a": "x" * 300}, {"a": None}, f'a: expected "{"x" * 199}... (302 characters), got null', id="long-value"),
        # A key that is no text has no place in a path: the object it is in does.
        pytest.param({"a": {"x": 1}}, {"a": {"x": 1, 2: 0}}, 'a: expected {"x": 1}, got {"x": 1, "2": 0}', id="key-that-is-no-text"),
        # What a MessagePack body holds and a line writes as JSON writes
        # another value is named, where it is found.
        pytest.param(
            {"at": "2023-11-14T22:13:20Z"},
            {"at": msgpack.Timestamp(1700000000, 0)},
            'at: expected "2023-11-14T22:13:20Z", got "2023-11-14T22:13:20Z" (timestamp)',
            id="timestamp-found",
        ),
        pytest.param({"v": [5, "0x616263"]}, {"v": msgpack.ExtType(5, b"abc")}, 'v: expected [5, "0x616263"], got [5, "0x616263"] (extension)', id="extension-found"),
        pytest.param({"a": 1}, {"a": 1, "at": msgpack.Timestamp(0, 0)}, 'at: expected no such key, got "1970-01-01T00:00:00Z" (timestamp)', id="timestamp-unexpected"),
    ],
)
def test_first_difference(expected, actual, difference):
    assert first_difference(expected, actual, expected, actual) == f"; first difference at {difference}"


_STAMP = msgpack.Timestamp(1700000000, 0)
_STAMP_TEXT = "2023-11-14T22:13:20Z"


@pytest.mark.parametrize(
    ("array", "operand", "said"),
    [
        pytest.param([1, _STAMP, _STAMP], _STAMP_TEXT, " (a timestamp at [1])", id="timestamp"),
        pytest.param([msgpack.ExtType(5, b"abc")], [5, "0x616263"], " (an extension value at [0])", id="extension"),
        pytest.param([b"\x00\xff"], "0x00ff", " (binary at [0])", id="binary"),
        pytest.param([{"at": _STAMP, "n": 1}], {"at": _STAMP_TEXT, "n": 1}, " (a timestamp at [0].at)", id="in-an-object"),
        pytest.param([[0, [_STAMP]]], [0, [_STAMP_TEXT]], " (a timestamp at [0][1][0])", id="in-an-array"),
        pytest.param([{"content-type": {"größe": b"\x01"}}], {"content-type": {"größe": "0x01"}}, ' (binary at [0]."content-type"."größe")', id="quoted-keys"),
        # An element that shows as the operand does, a sentence's secret
        # hidden in both, is not the one: the next may be.
        pytest.param(
            [{"at": _STAMP_TEXT, "error": f"'{R}' is too short"}, {"at": _STAMP, "error": f"'{R}' is too short"}],
            {"at": _STAMP_TEXT, "error": f"'{R}' is too short"},
            " (a timestamp at [1].at)",
            id="after-one-that-shows-the-same",
        ),
        # Two long values are cut to the same text: no place is named where
        # the two differ by a key.
        pytest.param([{"a": "x" * 300, "b": 1}], {"a": "x" * 300, "c": 1}, "", id="cut-alike"),
        # Nor where they differ by what JSON has: the first that is written as
        # the operand is the one told of, or none.
        pytest.param([{"a": "x" * 300, "b": "y" * len(_STAMP_TEXT)}, {"a": "x" * 300, "b": _STAMP}], {"a": "x" * 300, "b": _STAMP_TEXT}, "", id="first-of-two-cut-alike"),
        # No path names a binary key.
        pytest.param([{b"k": _STAMP}], {b"k": _STAMP_TEXT}, "", id="under-a-binary-key"),
        # Written otherwise than the operand: nothing to tell apart.
        pytest.param([_STAMP], "2023", "", id="another-text"),
        pytest.param([{"at": _STAMP}], {"at": _STAMP_TEXT, "n": 1}, "", id="another-object"),
        pytest.param([b"\x00\xff"], "0X00FF", "", id="another-hex"),
        pytest.param(["a", 1], "b", "", id="json-alone"),
        # Hidden: the marker is a string, and says nothing of what it hides.
        pytest.param([R], R, "", id="hidden"),
        pytest.param([{"at": _STAMP, "token": R}], R, "", id="operand-hidden"),
        # No array: the value is the difference.
        pytest.param(_STAMP, _STAMP_TEXT, "", id="no-array"),
        pytest.param({"at": _STAMP}, "at", "", id="object"),
    ],
)
def test_element_written_as(array, operand, said):
    """What a failed ``contains`` says of the first element its line writes
    as it writes the operand: the type of the value that is none, and its
    place."""
    assert element_written_as(array, operand) == said


def test_element_written_as_cuts_a_long_place():
    deep_stamp, deep_text = _nested(200, _STAMP), _nested(200, _STAMP_TEXT)
    assert element_written_as([deep_stamp], deep_text) == f" (a timestamp at [0]{'[0]' * 65}[0... (603 characters))"


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        pytest.param(1, 2, id="numbers"),
        pytest.param("a", {"a": 1}, id="text-and-object"),
        pytest.param({"a": 1}, [1], id="object-and-array"),
        pytest.param({"a": 1}, {"a": 1, 2: 0}, id="key-that-is-no-text"),
        # Nothing to look for.
        pytest.param({"a": [1, {}]}, {"a": [1.0, {}]}, id="equal"),
    ],
)
def test_first_difference_of_values_with_no_place_to_name(expected, actual):
    """The two values are the difference, and the message has them."""
    assert first_difference(expected, actual, expected, actual) == ""


def test_first_difference_at_a_long_path_is_cut():
    expected, actual = _nested(200, 1), _nested(200, 2)
    assert first_difference(expected, actual, expected, actual) == f"; first difference at {'[0]' * 66}[0... (600 characters): expected 1, got 2"


def test_first_difference_never_recurses():
    expected, actual = _nested(100_000, {"a": 1}), _nested(100_000, {"a": 2})
    assert first_difference(expected, actual, expected, actual) == f"; first difference at {'[0]' * 66}[0... (300002 characters): expected 1, got 2"


def test_first_difference_compares_what_stands_before_it_once():
    """Not once more for each object the place is in, which grows with the
    square of the depth: a minute here."""

    def comb(end: int) -> object:
        value: object = end
        for _ in range(300):
            value = {"same": list(range(2_000)), "other": value}
        return value

    expected, actual = comb(1), comb(2)
    # Under half a second of processor time for the one walk, over twenty
    # for one that compares at every level again.
    with in_less_than(3):
        difference = first_difference(expected, actual, expected, actual)
    assert difference == f"; first difference at {'other.' * 33}ot... (1799 characters): expected 1, got 2"


@pytest.mark.parametrize(
    ("expected", "actual", "shown_expected", "shown_actual", "difference"),
    [
        pytest.param({"t": "a", "n": 1}, {"t": "b", "n": 1}, {"t": R, "n": 1}, {"t": R, "n": 1}, f't: expected "{R}", got "{R}"', id="hidden-members"),
        pytest.param({"t": "a", "n": 1}, {"t": "a", "n": 2}, {"t": R, "n": 1}, {"t": R, "n": 2}, "n: expected 1, got 2", id="after-a-hidden-member"),
        pytest.param(
            {"url": "https://a.test/?token=a"},
            {"url": "https://b.test/?token=b"},
            {"url": "https://a.test/?token=a"},
            {"url": f"https://b.test/?token={R}"},
            f'url: expected "https://a.test/?token=a", got "https://b.test/?token={R}"',
            id="hidden-in-part",
        ),
        # The expected value is hidden whole: so is what it has at the place.
        pytest.param({"user": "bob", "n": [1, 2]}, {"user": "bob", "n": [1, 3]}, R, {"user": "bob", "n": [1, 3]}, f'n[1]: expected "{R}", got 3', id="expected-hidden-whole"),
        pytest.param({"a": {"b": 1}}, {"a": {"b": 2}}, {"a": R}, {"a": {"b": 2}}, f'a.b: expected "{R}", got 2', id="expected-hidden-below"),
        # No key or length of a hidden value is told: the place is as far as
        # the two hold the same keys.
        pytest.param({"a": {"b": 1, "c": 2}}, {"a": {"b": 1}}, R, {"a": {"b": 1}}, f'a: expected "{R}", got {{"b": 1}}', id="expected-hidden-with-another-key"),
        pytest.param({"a": {"b": 1}}, {"a": {"b": 1, "c": 2}}, R, {"a": {"b": 1, "c": 2}}, f'a: expected "{R}", got {{"b": 1, "c": 2}}', id="expected-hidden-without-a-key"),
        pytest.param({"a": [1]}, {"a": [1, 2]}, R, {"a": [1, 2]}, f'a: expected "{R}", got [1, 2]', id="expected-hidden-of-another-length"),
        # What the message hides whole of the value found, no path leads into.
        pytest.param({"user": {"id": 1}}, {"user": {"id": 2}}, {"user": {"id": 1}}, {"user": R}, f'user: expected {{"id": 1}}, got "{R}"', id="found-hidden-below"),
        pytest.param({"user": {"id": 1}}, {"user": {"id": 2}}, R, {"user": R}, f'user: expected "{R}", got "{R}"', id="both-hidden-below"),
    ],
)
def test_first_difference_shows_what_the_message_shows(expected, actual, shown_expected, shown_actual, difference):
    """The place is where the values differ. What stands there is read from
    the two as the message shows them: hidden where they are."""
    assert first_difference(expected, actual, shown_expected, shown_actual) == f"; first difference at {difference}"


@pytest.mark.parametrize(
    ("expected", "actual", "shown_expected", "shown_actual"),
    [
        pytest.param({"id": 1}, {"id": 2}, {"id": 1}, R, id="found-hidden-whole"),
        pytest.param({"id": 1}, {"id": 2}, R, R, id="both-hidden-whole"),
        pytest.param({"id": 1, "x": 0}, {"id": 1}, R, {"id": 1}, id="expected-hidden-with-another-key"),
        pytest.param([1, 2], [1], R, [1], id="expected-hidden-of-another-length"),
    ],
)
def test_first_difference_in_a_hidden_value_is_not_named(expected, actual, shown_expected, shown_actual):
    assert first_difference(expected, actual, shown_expected, shown_actual) == ""
