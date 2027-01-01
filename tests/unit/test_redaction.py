"""redaction: the one set of rules the report, the HAR export and the header
verification messages show credentials through, and a connection's messages
by key name."""

import collections
import enum
import json
import subprocess
import sys
import time
from unittest.mock import Mock

import httpx
import pytest

from pytest_httpchain.redaction import (
    DEFAULT_REDACT_HEADERS,
    DEFAULT_REDACT_MESSAGE_KEYS,
    DEFAULT_REDACT_QUERY_PARAMS,
    DEFAULT_REDACTION,
    NO_REDACTION,
    REDACTED,
    Redaction,
    cut,
    is_jwt,
    is_url,
    names_secret,
    shown_bytes,
)
from pytest_httpchain.response_steps import _shown
from tests.unit.helpers import (
    BEYOND_RECURSION_LIMIT,
    BytesAsStr,
    FloatAsInt,
    FloatAsStr,
    IntAsBool,
    IntAsStr,
    ListAsDict,
    LowerKey,
    Proxy,
    ShiftedBytes,
    StrAsBytes,
    StrAsInt,
    Unreadable,
    UpperHexBytes,
)

_EXPIRES = "Expires=Wed, 21 Oct 2026 07:28:00 GMT"
JWT = "eyJhbGciOiJI.eyJzdWIi.sig"


@pytest.mark.parametrize(
    "name",
    [
        "X-Vault-Token",
        "refreshToken",
        "clientSecret",
        "user[password_confirmation]",
        "X-CSRF-Token",
        "X-Amz-Signature",
        "apiKeys",
        "private_keys",
        "API_TOKEN",
        "otp",
        # No place or count: the word before "token" says whose it is, and a
        # password change token is a secret.
        "adminToken",
        "garmin_token",
        "passwordChangeToken",
    ],
)
def test_names_secret(name):
    assert names_secret(name)


@pytest.mark.parametrize(
    "name",
    [
        # What a name says about a secret, and names too vague to say one.
        *("token_type", "accessKeyId", "key", "code", "pin", "tokens", "session_id", "SecretString"),
        # A place in a list of results, or a count.
        *("nextPageToken", "max_token", "nextForwardToken", "nextBackwardToken", "expectedSequenceToken", "resumeToken", "resumptionToken"),
        *("rewriteToken", "cost_per_token", "first_token", "offset_token", "startToken", "startingToken", "beforeToken", "after_token"),
        *("lockToken", "consistencyToken", "idempotency_token"),
    ],
)
def test_names_no_secret(name):
    assert not names_secret(name)


@pytest.mark.parametrize("text", [JWT, "eyJh..", "eyJh.b.c.d.e", f"Bearer {JWT}", f"bEARER {JWT}", f" {JWT}\n"])
def test_is_jwt(text):
    assert is_jwt(text)


@pytest.mark.parametrize("text", ["eyJh.b", "eyJh.b.c.d.e.f", "a.b.c", f"token {JWT}", f"{JWT} x", ""])
def test_is_no_jwt(text):
    assert not is_jwt(text)


@pytest.mark.parametrize("text", ["https://a.test/r?token=t", "redis://:pw@h/0", "/cb?token=t"])
def test_is_url(text):
    assert is_url(text)


@pytest.mark.parametrize("text", ["see https://a.test/r?token=t", "https://a.test/r?token=t now", "a?token=t", "a/b", ""])
def test_is_no_url(text):
    assert not is_url(text)


@pytest.mark.parametrize(
    ("entries", "hidden", "shown"),
    [
        pytest.param(DEFAULT_REDACT_HEADERS, ["Cookie", "X-Vault-Token"], ["X-Trace"], id="default"),
        # A list replaces the default names, never the test of a name's words.
        pytest.param(["X-Tenant"], ["x-tenant", "Authorization", "X-Vault-Token"], ["Cookie"], id="list-replaces-default"),
        pytest.param(["!X-Signature"], ["Cookie", "X-Vault-Token", "X-Hub-Signature"], ["x-signature"], id="only-exceptions"),
        pytest.param(["X-Tenant", "!x-signature"], ["X-Tenant", "Authorization"], ["X-Signature", "Cookie"], id="list-and-exception"),
        pytest.param([], [], ["Authorization", "Cookie", "X-Vault-Token"], id="empty"),
    ],
)
def test_list_entries(entries, hidden, shown):
    redaction = Redaction(headers=entries)
    assert [name for name in hidden if not redaction.redacts_header(name)] == []
    assert [name for name in shown if redaction.redacts_header(name)] == []


@pytest.mark.parametrize("name", ["user[pin]", "user[pin][]", "pin[0]", "PIN"])
def test_nested_names_match_by_their_last_part(name):
    redaction = Redaction(message_keys=["pin"], query_params=["pin"])
    assert redaction.redacts_message_key(name)
    assert redaction.redacts_query_param(name)
    assert not redaction.redacts_message_key("pin[id]")
    assert not redaction.redacts_query_param("pin[id]")


def test_exception_matches_a_nested_name_by_its_last_part():
    redaction = Redaction(message_keys=["!token"], query_params=["!token"])
    assert not redaction.redacts_message_key("user[token]")
    assert not redaction.redacts_query_param("user[token]")
    assert redaction.shows_message_key("user[token]")
    assert not redaction.shows_message_key("password")


@pytest.mark.parametrize(
    ("redaction", "name", "value", "expected"),
    [
        pytest.param(DEFAULT_REDACTION, "Authorization", "Bearer abc", REDACTED, id="authorization-whole-value"),
        pytest.param(DEFAULT_REDACTION, "x-api-key", "k-123", REDACTED, id="api-key"),
        # Names match case-insensitively on both sides.
        pytest.param(DEFAULT_REDACTION, "AUTHORIZATION", "Basic dTpw", REDACTED, id="header-name-case"),
        pytest.param(Redaction(["X-TENANT-SECRET"]), "x-tenant-secret", "s", REDACTED, id="configured-name-case"),
        pytest.param(DEFAULT_REDACTION, "X-Request-Id", "12345", "12345", id="unlisted-header-untouched"),
        # An empty value hides nothing, and shows a template that rendered to "".
        pytest.param(DEFAULT_REDACTION, "Authorization", "", "", id="empty-value-shown"),
        pytest.param(DEFAULT_REDACTION, "Cookie", "a=1; b=2", "a=[REDACTED]; b=[REDACTED]", id="cookie-keeps-names"),
        # An empty cookie stays empty; a pair without "=" is a nameless cookie, all value.
        pytest.param(DEFAULT_REDACTION, "Cookie", "a=; flag", "a=; [REDACTED]", id="cookie-empty-and-nameless"),
        pytest.param(DEFAULT_REDACTION, "Set-Cookie", "sid=abc; Path=/; HttpOnly", "sid=[REDACTED]; Path=/; HttpOnly", id="set-cookie-keeps-attributes"),
        # Headers.get() comma-folds repeated lines; an Expires comma is no separator.
        pytest.param(
            DEFAULT_REDACTION,
            "set-cookie",
            f"a=1; Path=/, b=2; {_EXPIRES}, c=3",
            f"a=[REDACTED]; Path=/, b=[REDACTED]; {_EXPIRES}, c=[REDACTED]",
            id="set-cookie-folded",
        ),
        # A URL-bearing header has its query redacted: a redirect's Location.
        pytest.param(DEFAULT_REDACTION, "Location", "/cb?state=s&access_token=t", "/cb?state=s&access_token=[REDACTED]", id="location-query"),
        pytest.param(Redaction(["Location"]), "location", "/cb?state=s", REDACTED, id="location-listed-whole-value"),
        pytest.param(NO_REDACTION, "Authorization", "Bearer abc", "Bearer abc", id="disabled-authorization"),
        pytest.param(NO_REDACTION, "Cookie", "a=1", "a=1", id="disabled-cookie"),
        pytest.param(NO_REDACTION, "Set-Cookie", "sid=abc; Path=/", "sid=abc; Path=/", id="disabled-set-cookie"),
        pytest.param(NO_REDACTION, "Location", "/cb?access_token=t", "/cb?access_token=t", id="disabled-location"),
        pytest.param(DEFAULT_REDACTION, "X-CSRF-Token", "abc", REDACTED, id="secret-by-its-words"),
        # `true` and `false` are no secret: every CORS response has this one.
        pytest.param(DEFAULT_REDACTION, "Access-Control-Allow-Credentials", "true", "true", id="boolean-shown"),
        pytest.param(DEFAULT_REDACTION, "X-Auth-Token", "False", "False", id="boolean-shown-any-case"),
        pytest.param(DEFAULT_REDACTION, "Cookie", "a=true; false", "a=[REDACTED]; [REDACTED]", id="boolean-cookie-hidden"),
        # A JWT is one whatever its header is called, unless an entry shows it.
        pytest.param(DEFAULT_REDACTION, "X-Session", JWT, REDACTED, id="jwt"),
        pytest.param(Redaction(["!X-Session"]), "X-Session", JWT, JWT, id="jwt-under-an-exception"),
        pytest.param(NO_REDACTION, "X-Session", JWT, JWT, id="disabled-jwt"),
        pytest.param(Redaction(["!Authorization"]), "Authorization", "Bearer abc", "Bearer abc", id="exception-wins-over-the-default"),
        # An entry shows the header as it is, the URL in it included.
        pytest.param(Redaction(["!Location"], ["token"]), "Location", "https://x.test/?token=t", "https://x.test/?token=t", id="exception-shows-a-url"),
    ],
)
def test_header(redaction, name, value, expected):
    assert redaction.header(name, value) == expected


@pytest.mark.parametrize(
    ("redaction", "url", "expected"),
    [
        pytest.param(
            DEFAULT_REDACTION,
            "https://x.test/p?page=1&access_token=abc&q=a%20b+c",
            "https://x.test/p?page=1&access_token=[REDACTED]&q=a%20b+c",
            id="only-listed-values-rest-as-written",
        ),
        pytest.param(DEFAULT_REDACTION, "https://x.test/p?Token=a&TOKEN=b", "https://x.test/p?Token=[REDACTED]&TOKEN=[REDACTED]", id="key-case-and-repeats"),
        # Keys compare decoded: api%5Fkey is api_key.
        pytest.param(DEFAULT_REDACTION, "https://x.test/p?api%5Fkey=k", "https://x.test/p?api%5Fkey=[REDACTED]", id="encoded-key"),
        pytest.param(DEFAULT_REDACTION, "https://x.test/p?token=&token", "https://x.test/p?token=&token", id="empty-and-bare-shown"),
        # OAuth's implicit flow returns the token in the fragment.
        pytest.param(DEFAULT_REDACTION, "https://x.test/cb#id_token=t&state=s", "https://x.test/cb#id_token=[REDACTED]&state=s", id="fragment"),
        pytest.param(DEFAULT_REDACTION, "https://x.test/p#token", "https://x.test/p#token", id="plain-fragment"),
        # httpx sends userinfo as Authorization's Basic credentials.
        pytest.param(DEFAULT_REDACTION, "https://u:pw@x.test/p", "https://u:[REDACTED]@x.test/p", id="userinfo-password"),
        pytest.param(DEFAULT_REDACTION, "https://u:p@w@x.test/p", "https://u:[REDACTED]@x.test/p", id="userinfo-password-with-at"),
        # Without a password the user name is the credential (a token passed as
        # the user name), sent as Basic "<token>:".
        pytest.param(DEFAULT_REDACTION, "https://ghp_tok@x.test/p", "https://[REDACTED]@x.test/p", id="userinfo-without-password"),
        pytest.param(DEFAULT_REDACTION, "https://ghp_tok:@x.test/p", "https://[REDACTED]:@x.test/p", id="userinfo-empty-password"),
        pytest.param(DEFAULT_REDACTION, "https://:pw@x.test/p", "https://:[REDACTED]@x.test/p", id="userinfo-password-only"),
        pytest.param(DEFAULT_REDACTION, "https://@x.test/p", "https://@x.test/p", id="userinfo-empty"),
        pytest.param(Redaction(query_params=["token"]), "https://u:pw@x.test/p", "https://u:pw@x.test/p", id="userinfo-follows-authorization"),
        pytest.param(DEFAULT_REDACTION, "https://x.test/p", "https://x.test/p", id="no-query"),
        pytest.param(
            DEFAULT_REDACTION,
            "https://x.test/?X-Amz-Signature=a&nextPageToken=p2&token=true",
            "https://x.test/?X-Amz-Signature=[REDACTED]&nextPageToken=p2&token=true",
            id="by-its-words-place-and-boolean-shown",
        ),
        pytest.param(DEFAULT_REDACTION, f"https://x.test/?state={JWT}", "https://x.test/?state=[REDACTED]", id="jwt"),
        pytest.param(Redaction(query_params=["!sig"]), "https://x.test/?sig=a&token=b", "https://x.test/?sig=a&token=[REDACTED]", id="exception"),
        # The userinfo is hidden whenever an Authorization header would be.
        pytest.param(Redaction(["!Authorization"]), "https://u:pw@x.test/", "https://u:pw@x.test/", id="userinfo-follows-an-exception"),
        pytest.param(Redaction(["X-Tenant"]), "https://u:pw@x.test/", "https://u:[REDACTED]@x.test/", id="userinfo-by-the-words"),
        pytest.param(NO_REDACTION, "https://u:pw@x.test/p?token=t#id_token=i", "https://u:pw@x.test/p?token=t#id_token=i", id="disabled"),
    ],
)
def test_url(redaction, url, expected):
    assert redaction.url(url) == expected


def test_url_accepts_an_httpx_url():
    assert DEFAULT_REDACTION.url(httpx.URL("https://x.test/p", params={"token": "t"})) == "https://x.test/p?token=[REDACTED]"


@pytest.mark.parametrize(
    ("redaction", "message", "expected"),
    [
        # h11 refuses a value with a newline (a token read from a file), quoting its bytes.
        pytest.param(DEFAULT_REDACTION, "Illegal header value b'Bearer tok\\n'", "Illegal header value b'[REDACTED]'", id="bytes-repr"),
        pytest.param(DEFAULT_REDACTION, "bad value 'Bearer tok\\n'", "bad value '[REDACTED]'", id="text-repr"),
        # A quoted value is shown as the report shows it: a Cookie keeps its names.
        pytest.param(DEFAULT_REDACTION, "Illegal header value b'sid=c-tok\\r'", "Illegal header value b'sid=[REDACTED]'", id="cookie-names-kept"),
        pytest.param(DEFAULT_REDACTION, "Illegal header value b'/cb?token=l-tok\\n'", "Illegal header value b'/cb?token=[REDACTED]'", id="url-header-query"),
        # Unquoted, a value could be any part of the message (the "1" of 127.0.0.1).
        pytest.param(DEFAULT_REDACTION, "failed at 127.0.0.1", "failed at 127.0.0.1", id="unquoted-left-alone"),
        pytest.param(DEFAULT_REDACTION, "Illegal header value b'trace\\n'", "Illegal header value b'trace\\n'", id="unlisted-header"),
        pytest.param(NO_REDACTION, "Illegal header value b'Bearer tok\\n'", "Illegal header value b'Bearer tok\\n'", id="disabled"),
    ],
)
def test_error_text(redaction, message, expected):
    headers = httpx.Headers(
        [
            ("authorization", "Bearer tok\n"),
            ("cookie", "sid=c-tok\r"),
            ("referer", "/cb?token=l-tok\n"),
            ("x-api-key", "1"),
            ("x-trace", "trace\n"),
        ]
    )
    assert redaction.error_text(message, headers) == expected


@pytest.mark.parametrize(
    ("redaction", "name", "value", "expected"),
    [
        pytest.param(DEFAULT_REDACTION, "Client_Secret", "s", REDACTED, id="listed-any-case"),
        pytest.param(DEFAULT_REDACTION, "page", "1", "1", id="unlisted"),
        pytest.param(DEFAULT_REDACTION, "token", "", "", id="empty"),
        pytest.param(NO_REDACTION, "token", "t", "t", id="disabled"),
        # As `url` shows the same parameter: a HAR file has it in both places.
        pytest.param(DEFAULT_REDACTION, "state", JWT, REDACTED, id="jwt"),
        pytest.param(DEFAULT_REDACTION, "token", "true", "true", id="boolean-shown"),
        pytest.param(Redaction(query_params=["!state"]), "state", JWT, JWT, id="jwt-under-an-exception"),
    ],
)
def test_query_param(redaction, name, value, expected):
    assert redaction.query_param(name, value) == expected


def test_by_name_leaves_values_aside():
    """How the importer judges: what a value looks like decides nothing."""
    assert DEFAULT_REDACTION.header("X-Auth-Token", "true", by_name=True) == REDACTED
    assert DEFAULT_REDACTION.header("X-Session", JWT, by_name=True) == JWT
    assert DEFAULT_REDACTION.url(f"https://x.test/?token=true&state={JWT}", by_name=True) == f"https://x.test/?token=[REDACTED]&state={JWT}"
    assert DEFAULT_REDACTION.header("Referer", f"/a?token=true&state={JWT}", by_name=True) == f"/a?token=[REDACTED]&state={JWT}"


@pytest.mark.parametrize(
    ("redaction", "header", "value", "expected"),
    [
        pytest.param(DEFAULT_REDACTION, "Cookie", "s3cret", REDACTED, id="cookie"),
        pytest.param(DEFAULT_REDACTION, "set-cookie", "s3cret", REDACTED, id="set-cookie"),
        pytest.param(DEFAULT_REDACTION, "cookie", "", "", id="empty"),
        pytest.param(Redaction(headers=["Cookie"]), "set-cookie", "s3cret", "s3cret", id="its-own-header-rule"),
        pytest.param(NO_REDACTION, "cookie", "s3cret", "s3cret", id="disabled"),
    ],
)
def test_cookie_value(redaction, header, value, expected):
    """A cookie listed apart from its header, as a HAR entry lists it, goes
    by the rule of the header it came in."""
    assert redaction.cookie_value(header, value) == expected


def test_header_items_keep_repeated_lines_apart():
    """Each Set-Cookie wire line is redacted on its own, never comma-folded."""
    headers = httpx.Headers([("set-cookie", "a=1; Path=/"), ("set-cookie", f"b=2; {_EXPIRES}"), ("x-id", "7")])

    assert DEFAULT_REDACTION.header_items(headers) == [
        ("set-cookie", "a=[REDACTED]; Path=/"),
        ("set-cookie", f"b=[REDACTED]; {_EXPIRES}"),
        ("x-id", "7"),
    ]


def test_defaults_are_the_documented_lists():
    """The ini defaults, which DEFAULT_REDACTION applies too."""
    assert DEFAULT_REDACT_HEADERS == ("Authorization", "Proxy-Authorization", "Cookie", "Set-Cookie", "X-API-Key", "API-Key", "X-Auth-Token")
    assert DEFAULT_REDACT_QUERY_PARAMS == ("access_token", "refresh_token", "id_token", "api_key", "apikey", "client_secret", "password", "token")
    assert DEFAULT_REDACTION.headers == {name.lower() for name in DEFAULT_REDACT_HEADERS}
    assert DEFAULT_REDACTION.query_params == set(DEFAULT_REDACT_QUERY_PARAMS)


def test_message_key_defaults_are_both_lists():
    """`httpchain_redact_message_keys`' default: the header and query-parameter
    defaults, lowercased, as message keys are matched."""
    assert DEFAULT_REDACT_MESSAGE_KEYS == tuple(name.lower() for name in (*DEFAULT_REDACT_HEADERS, *DEFAULT_REDACT_QUERY_PARAMS))
    assert DEFAULT_REDACTION.message_keys == set(DEFAULT_REDACT_MESSAGE_KEYS)
    assert NO_REDACTION.message_keys == frozenset()


def _own(base: type, **methods: object) -> type:
    """A subclass of a JSON type with methods of its own, as an adapter's
    value in a connection's message may be."""
    return type(f"Own{base.__name__.title()}", (base,), methods)


def _no_length(_: object) -> int:
    raise RuntimeError("no length")


class TestMessage:
    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            pytest.param({"Token": "t", "id": 1}, {"Token": REDACTED, "id": 1}, id="any-case"),
            pytest.param({"a": {"b": [{"password": "p"}, {"x": 1}]}}, {"a": {"b": [{"password": REDACTED}, {"x": 1}]}}, id="lists-of-dicts"),
            # A listed key's whole value goes, a container included.
            pytest.param({"authorization": {"scheme": "Bearer", "token": "t"}}, {"authorization": REDACTED}, id="container-value"),
            pytest.param({"token": 0, "password": False, "api_key": b"\x00"}, {"token": REDACTED, "password": REDACTED, "api_key": REDACTED}, id="non-string-values"),
            # Empty values hide nothing, and are worth seeing when a template rendered to "".
            pytest.param({"token": "", "password": None, "api_key": b"", "apikey": [], "cookie": {}}, None, id="empty-values-kept"),
            pytest.param({"tokens": "t", "my_token": "t"}, {"tokens": "t", "my_token": REDACTED}, id="ends-in-a-secret-word"),
            pytest.param([{"token": "t"}], [{"token": REDACTED}], id="list-root"),
            pytest.param("token", None, id="not-a-container"),
            pytest.param({"session": JWT}, {"session": REDACTED}, id="jwt"),
            pytest.param([JWT, "x"], [REDACTED, "x"], id="jwt-in-a-list"),
            pytest.param({"url": "https://a.test/r?token=t&page=2"}, {"url": "https://a.test/r?token=[REDACTED]&page=2"}, id="url"),
            # `value` and `input` have no name of their own: they take one beside them.
            pytest.param({"name": "DB_PASSWORD", "value": {"a": 1}}, {"name": "DB_PASSWORD", "value": REDACTED}, id="value-of-a-name"),
            pytest.param({"Value": "p1", "Name": "DB_PASSWORD"}, {"Value": REDACTED, "Name": "DB_PASSWORD"}, id="name-after-its-value-any-case"),
            pytest.param({"key": "DB_PASSWORD", "value": "p1"}, {"key": "DB_PASSWORD", "value": REDACTED}, id="value-of-a-key"),
            pytest.param({"name": "Stripe", "key": "api_key", "value": "k1"}, {"name": "Stripe", "key": "api_key", "value": REDACTED}, id="harmless-name-beside-a-key"),
            pytest.param({"type": "password", "value": "p1"}, {"type": "password", "value": REDACTED}, id="value-of-a-type"),
            pytest.param({"loc": ["body", "password"], "input": "p1"}, {"loc": ["body", "password"], "input": REDACTED}, id="input-of-a-loc"),
            pytest.param({"op": "replace", "path": "/password", "value": "p1"}, {"op": "replace", "path": "/password", "value": REDACTED}, id="value-of-a-path"),
            pytest.param({"field": "password", "rejectedValue": "p1"}, {"field": "password", "rejectedValue": REDACTED}, id="rejected-value-of-a-field"),
            # What an object of `params` holds is about what the object around it is about.
            pytest.param({"field": "password", "params": {"value": "p1", "min": 8}}, {"field": "password", "params": {"value": REDACTED, "min": 8}}, id="value-in-params"),
            pytest.param(
                {"path": "/password", "Parameters": {"params": {"{{ value }}": '"p1"'}, "title": "x"}},
                {"path": "/password", "Parameters": {"params": {"{{ value }}": REDACTED}, "title": "x"}},
                id="value-in-params-in-depth",
            ),
            pytest.param({"field": "password", "params": ["a", {"value": "p1"}], "parameters": "a=1", "rule": {"value": 8}}, None, id="params-that-hold-no-value"),
            pytest.param({"field": "title", "params": {"value": "p1"}}, None, id="params-of-a-harmless-field"),
            pytest.param({"name": "DB_HOST", "type": "text", "loc": [], "path": "/", "value": "h"}, None, id="value-of-nothing-secret"),
            pytest.param(JWT, REDACTED, id="jwt-root"),
            pytest.param("/r?token=t&page=2", "/r?token=[REDACTED]&page=2", id="url-root"),
            # No exception for sentences or errors, as in an HTTP body: what a
            # message hid before these rules stays hidden.
            pytest.param({"password": ["This field is required."]}, {"password": REDACTED}, id="sentence-hidden"),
            pytest.param({"errors": {"password": "too_short"}}, {"errors": {"password": REDACTED}}, id="error-hidden"),
        ],
    )
    def test_listed_keys_at_any_depth(self, message, expected):
        assert DEFAULT_REDACTION.message(message) == (message if expected is None else expected)

    @pytest.mark.parametrize("label", ["path", "loc", "field"])
    @pytest.mark.parametrize(
        ("path", "name"),
        [
            # As JSON Patch, validation errors, JSONPath and SCIM write one.
            ("/users/3/password", "password"),
            ("password", "password"),
            ("user.password", "password"),
            ("users[3].password", "password"),
            ("$['user']['pin']", "pin"),
            ('$["user"]["pin"]', "pin"),
            ("urn:ietf:params:scim:schemas:core:2.0:User:pin", "pin"),
            ("secret/db/pin", "pin"),
            ("user[pin]", "pin"),
            (["body", "user", "pin"], "pin"),
            (("body", "pin"), "pin"),
            # A name is whole where the path marks its ends, whatever is in
            # it, and is judged as a body's field is: `api.key` is a secret,
            # `max.token` a count.
            ("/config/stripe.api.key", "stripe.api.key"),
            ("config/stripe.api.key", "stripe.api.key"),
            ("#/config/Stripe:Api:Key", "Stripe:Api:Key"),
            ("/config/a~1b~0password", "a/b~password"),
            ('config["stripe.api.key"]', "stripe.api.key"),
            ("$['DB PASSWORD']", "DB PASSWORD"),
            ("$.paths['/a.b/pin']['x/api.key']", "x/api.key"),
            (["config", "stripe.api.key"], "stripe.api.key"),
            ("/limits/max.token", None),
            ("limits['max.token']", None),
            # What is no name of its own is passed over: an index, JSON
            # Pointer's end of a list, a `value`, SCIM's filter.
            ("/apiKeys/0", "apiKeys"),
            ("/apiKeys/-", "apiKeys"),
            ("apiKeys[0]", "apiKeys"),
            ("/pin/value", "pin"),
            ('pin[type eq "work"].value', "pin"),
            ('apiKeys[display eq "a]b.c"].value', "apiKeys"),
            ('urn:ietf:params:scim:schemas:core:2.0:User:apiKeys[type eq "a:b"].value', "apiKeys"),
            ("pin[?(@.id=='password')].value", "pin"),
            (["body", "apiKeys", 0], "apiKeys"),
            (["body", "pin", "0", "Input"], "pin"),
            # The last name alone: what a secret one holds has its own.
            ("/password/title", None),
            (["token", "expires"], None),
            ('emails[type eq "pin"].value', None),
            ("/oauth/token/", "token"),
            ("/next/token", "token"),
            ("/access/key", None),
            ("/0/-/value", None),
            ("", None),
            ([], None),
            ([["pin"]], None),
            (7, None),
            # A step may be an object, as Valibot writes it: its `key` is the
            # name, or the index.
            ([{"type": "object", "key": "user"}, {"type": "object", "key": "pin", "value": "x"}], "pin"),
            ([{"type": "object", "key": "pin"}, {"type": "array", "key": 0}], "pin"),
            ([{"key": "pin"}, {"key": "title"}], None),
            ([{"key": "pin"}, {"index": 0}, {"key": ["title"]}], "pin"),
            (["pin", ["key", "title"], ["title"], []], "pin"),
            (None, None),
            ({"pin": 1}, None),
        ],
    )
    def test_label_of_a_path(self, label, path, name):
        redaction = Redaction(message_keys=["pin"])
        assert redaction.label({label: path, "value": "x"}.items()) == name

    @pytest.mark.parametrize(
        "name",
        [
            "field",
            "Field",
            "fieldName",
            "field_name",
            "FailedField",
            "property",
            "propertyName",
            "PropertyPath",
            "property_path",
            "param",
            "paramName",
            "parameter",
            "parameterName",
            "attribute",
            "attributeName",
            "location",
        ],
    )
    def test_label_in_the_words_of_a_validation_error(self, name):
        assert DEFAULT_REDACTION.label({"value": "p1", name: "user.credentials[0].password"}.items()) == "password"

    def test_params_that_an_entry_names(self):
        message = {"field": "password", "params": {"value": "p1"}}
        assert Redaction(message_keys=["params"]).message(message) == {"field": "password", "params": REDACTED}
        assert Redaction(message_keys=["!params"]).message(message) == message

    def test_shared_params_are_judged_by_each_object_around_them(self):
        params = {"value": "p1"}
        assert DEFAULT_REDACTION.message([{"field": "title", "params": params}, {"field": "password", "params": params}]) == [
            {"field": "title", "params": {"value": "p1"}},
            {"field": "password", "params": {"value": REDACTED}},
        ]

    def test_message_secrets_in_params(self):
        """What a failure line is searched for is what the copy hides."""
        params = {"value": "p1-x"}
        assert DEFAULT_REDACTION.message_secrets([{"field": "title", "params": params}]) == []
        assert DEFAULT_REDACTION.message_secrets([{"field": "title", "params": params}, {"field": "password", "params": {"params": params, "min": "x"}}]) == ["p1-x"]
        assert DEFAULT_REDACTION.message_secrets([{"field": "password", "params": [params]}]) == []

    @pytest.mark.parametrize("name", ["field-name", "field name", "FIELD_NAME", "property-path"])
    def test_label_however_its_words_are_joined(self, name):
        assert DEFAULT_REDACTION.message({name: "password", "value": "p1"}) == {name: "password", "value": REDACTED}

    def test_label_of_a_path_to_a_value(self):
        """The name before it says what the value is."""
        assert DEFAULT_REDACTION.label({"path": "password.newValue"}.items()) == "password"

    def test_label_that_is_a_str_of_its_own_kind(self):
        class Name(str):
            pass

        message = {Name("field"): Name("password"), "value": "p1"}
        assert DEFAULT_REDACTION.message(message) == {"field": "password", "value": REDACTED}

    def test_label_that_names_the_secret_where_several_do(self):
        """The importers name the placeholder after it."""
        assert DEFAULT_REDACTION.label({"field": "api_key", "type": "password", "path": "/token", "name": "DB_PASSWORD"}.items()) == "DB_PASSWORD"
        assert DEFAULT_REDACTION.label({"field": "api_key", "type": "password", "path": "/token"}.items()) == "token"
        assert DEFAULT_REDACTION.label({"type": "password", "field": "api_key"}.items()) == "api_key"

    def test_label_of_a_field_whose_name_has_dots(self):
        """A setting's name is one (``stripe.api.key``), which a path's would
        be read as three. What an entry shows at its end stays shown."""
        setting = {"property": "stripe.api.key", "value": "p1"}
        assert DEFAULT_REDACTION.message(setting) == {"property": "stripe.api.key", "value": REDACTED}
        assert DEFAULT_REDACTION.message({"property": "limits[api].key", "value": 8}) == {"property": "limits[api].key", "value": 8}
        nested = {"field": "user.password", "value": "p1"}
        assert Redaction(message_keys=["!password"]).message(nested) == nested

    @pytest.mark.parametrize(
        ("name", "nothing"),
        [
            *(
                (name, True)
                for name in ("value", "Input", "{{ value }}", "{{value}}", "{{ compared_value }}", "Rejected Value", "rejected_value", "rejected-value", "BadValue", "NEW_VALUE")
            ),
            *((f"{word}Value", True) for word in ("attempted", "attribute", "bad", "compared", "comparison", "current", "dupe", "invalid", "new", "old", "original")),
            *((f"{word}Value", True) for word in ("param", "parameter", "previous", "property", "rejected", "string", "submitted")),
            # A secret by its own words, a name that says more, which a count or a
            # setting may have, and one an entry lists.
            *((name, False) for name in ("tokenValue", "valueLength", "values", "valueType", "inputs", "userInput", "minValue", "usd_value", "validator_value", "value2", "")),
            *((name, False) for name in ("fieldValue", "rawValue")),
        ],
    )
    def test_name_that_says_a_value_is_one_and_no_more(self, name, nothing):
        assert Redaction(message_keys=["fieldValue", "!rawvalue"]).names_nothing(name) is nothing
        assert DEFAULT_REDACTION.names_nothing(name) is (nothing or name in ("fieldValue", "rawValue"))

    def test_label_of_a_path_that_ends_in_what_an_exception_shows(self):
        patch = {"path": "/user/password", "value": "p1"}
        assert Redaction(message_keys=["!password"]).message(patch) == patch
        assert Redaction(message_keys=["!value"]).message(patch) == patch
        dotted = {"path": "/config/db.password", "value": "p1"}
        assert Redaction(message_keys=["!db.password"]).message(dotted) == dotted
        assert Redaction(message_keys=["db.pin"]).message({"path": "/config/db.pin", "value": "p1"})["value"] == REDACTED

    @pytest.mark.parametrize("path", [["body", "554"], "/fields/554", "fields[554]", [{"key": "554"}]])
    def test_label_of_a_path_that_ends_in_a_listed_number(self, path):
        """A number an entry names is that name (a FIX tag), and no index."""
        message = {"loc": path, "input": "p1"}
        assert Redaction(message_keys=["554"]).message(message) == {"loc": path, "input": REDACTED}
        assert DEFAULT_REDACTION.message(message) == message

    def test_label_of_a_path_compares_no_bytes_with_a_string(self):
        """MessagePack's map can have a key of bytes, and comparing one with a
        string raises in an interpreter started with -bb: a failure's message
        became that error."""
        message = {"path": [{b"id": 1, "key": "password"}], "input": "p1"}
        code = f"from pytest_httpchain.redaction import DEFAULT_REDACTION as R\nprint(R.message({message!r})['input'])"
        done = subprocess.run([sys.executable, "-bb", "-c", code], capture_output=True, text=True, check=False)
        assert (done.returncode, done.stdout) == (0, f"{REDACTED}\n"), done.stderr

    def test_label_of_a_long_path_is_read_from_its_end(self):
        """A ``path`` can be a text of any length, and an unclosed bracket
        would be looked for again from each one before it."""
        started = time.perf_counter()
        assert DEFAULT_REDACTION.label({"path": "[" * 100_000 + ".password"}.items()) == "password"
        assert time.perf_counter() - started < 1

    def test_is_a_copy(self):
        message = {"token": "t", "body": {"items": [1]}}
        shown = DEFAULT_REDACTION.message(message)
        assert message == {"token": "t", "body": {"items": [1]}}
        assert shown["body"] is not message["body"]
        assert shown["body"]["items"] is not message["body"]["items"]

    def test_configured_keys(self):
        """A list's names replace the default ones; a key whose words say
        secret stays hidden without being listed."""
        redaction = Redaction(message_keys=["Session-ID"])
        assert redaction.message({"session-id": "s", "token": "t"}) == {"session-id": REDACTED, "token": REDACTED}
        assert redaction.message({"cookie": "c"}) == {"cookie": "c"}

    def test_exception_opens_what_it_names(self):
        """A ``!`` entry shows a string, a number or a list of them as it is;
        an object under it is judged member by member."""
        message = {"credentials": {"id": 7, "password": "p1"}, "session": [JWT]}
        assert Redaction(message_keys=["!credentials", "!session"]).message(message) == {"credentials": {"id": 7, "password": REDACTED}, "session": [JWT]}
        labelled = {"type": "password", "value": "p1"}
        assert Redaction(message_keys=["!password"]).message(labelled) == labelled

    def test_shared_list_is_shown_and_hidden_by_where_it_is(self):
        shared = [JWT]
        assert Redaction(message_keys=["!opened"]).message({"opened": shared, "other": shared}) == {"opened": [JWT], "other": [REDACTED]}

    def test_many_names_are_each_judged(self):
        """More different keys than a redaction remembers the verdicts of."""
        shown = DEFAULT_REDACTION.message({f"{name}{i}": "s" for i in range(5000) for name in ("id_", "token_")})
        assert {key.partition("_")[0] for key, value in shown.items() if value == REDACTED} == {"token"}
        assert list(shown.values()).count(REDACTED) == 5000

    def test_no_keys_is_the_value_itself(self):
        message = {"token": "t"}
        assert NO_REDACTION.message(message) is message
        assert NO_REDACTION.message(JWT) == JWT
        assert Redaction(["Authorization"], ["token"]).message(message) is message, "message keys are a list of their own"

    def test_deep_message_is_no_recursion_error(self):
        message: dict = {}
        current = message
        for _ in range(BEYOND_RECURSION_LIMIT):
            current["next"] = current = {}
        current["token"] = "t"
        shown = DEFAULT_REDACTION.message(message)
        for _ in range(BEYOND_RECURSION_LIMIT):
            shown = shown["next"]
        assert shown == {"token": REDACTED}

    def test_shared_and_cyclic_containers_are_copied_once(self):
        shared = {"token": "t"}
        message: dict = {"a": shared, "b": shared}
        message["self"] = message
        shown = DEFAULT_REDACTION.message(message)
        assert shown["a"] is shown["b"]
        assert shown["a"] == {"token": REDACTED}
        assert shown["self"] is shown

    @pytest.mark.parametrize(
        ("value", "written"),
        [
            pytest.param(_own(str, __len__=_no_length)("s3cret"), '"[REDACTED]"', id="text-whose-length-raises"),
            pytest.param(_own(bytes, __len__=_no_length)(b"s3cret"), '"[REDACTED]"', id="bytes-whose-length-raises"),
            pytest.param(_own(list, __len__=_no_length)(["s3cret"]), '"[REDACTED]"', id="list-whose-length-raises"),
            pytest.param(_own(dict, __len__=_no_length)(pin="s3cret"), '"[REDACTED]"', id="object-whose-length-raises"),
            pytest.param(_own(str, __len__=lambda _: 0)("s3cret"), '"[REDACTED]"', id="text-that-says-it-is-empty"),
            pytest.param(_own(str, __bool__=lambda _: False)("s3cret"), '"[REDACTED]"', id="text-that-says-it-is-false"),
            pytest.param(_own(list, __len__=lambda _: 0)(["s3cret"]), '"[REDACTED]"', id="list-that-says-it-is-empty"),
            pytest.param(_own(dict, __len__=lambda _: 0)(pin="s3cret"), '"[REDACTED]"', id="object-that-says-it-is-empty"),
            pytest.param(_own(str, __len__=_no_length)(""), '""', id="empty-text-whose-length-raises"),
            pytest.param(_own(list, __len__=lambda _: 3)(), "[]", id="empty-list-that-says-it-is-not"),
        ],
    )
    def test_value_under_a_secret_name_is_empty_as_the_type_it_is_read_as(self, value, written):
        """A connection's message may hold a subclass of a JSON type, whose
        ``__len__`` and ``__bool__`` are the adapter's code. Whether its value
        under a secret's name is empty, and so shown, is asked of the type it
        is read as, by which the report writes it: asked of the value, one
        that said it was empty was shown, and one whose length raised ended
        the stage with pytest's traceback, which prints the value."""
        assert json.dumps(DEFAULT_REDACTION.message({"password": value})) == f'{{"password": {written}}}'


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param('JMESPath \'body\' gave {"token": "s3cret"}', 'JMESPath \'body\' gave {"token": "[REDACTED]"}', id="json-quoted"),
        pytest.param("got 's3cret'", "got '[REDACTED]'", id="repr-quoted"),
        pytest.param("got 0x00ff", f"got {REDACTED}", id="bytes-hex"),
        pytest.param('got "nested-pw"', f'got "{REDACTED}"', id="under-a-listed-key"),
        # Unquoted, a value could be any part of the line.
        pytest.param("s3cret appears", "s3cret appears", id="unquoted-left-alone"),
        pytest.param('got "visible"', 'got "visible"', id="unlisted-key"),
    ],
)
def test_message_text(text, expected):
    message = {"body": {"token": "s3cret", "blob": {"api_key": b"\x00\xff"}, "auth": {"password": {"inner": ["nested-pw"]}}, "name": "visible"}}
    assert DEFAULT_REDACTION.message_text(text, message) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A long value is shown cut: the start of it that is shown is hidden.
        pytest.param(f'expected "{("A1b2" * 80)[:199]}... (322 characters), got 1', 'expected "[REDACTED]... (322 characters), got 1', id="cut-json"),
        pytest.param(f"got '{'A1b2' * 10}... (322 characters)", "got '[REDACTED]... (322 characters)", id="cut-repr"),
        pytest.param(f'gave {{"user": {{"jwt": "{"A1b2" * 30}... (400 characters)', 'gave {"user": {"jwt": "[REDACTED]... (400 characters)', id="cut-inside-an-object"),
        # Another value's cut is left alone.
        pytest.param('got "something else... (300 characters)', 'got "something else... (300 characters)', id="cut-of-another-value"),
        # A number where it stands alone, if long enough not to be an index.
        pytest.param("expected gt 987654321, got 1234", "expected gt 987654321, got [REDACTED]", id="number"),
        pytest.param("items[1234] is 12345, 1234.5 or x1234", "items[[REDACTED]] is 12345, 1234.5 or x1234", id="number-alone-only"),
        pytest.param("items[7] gave 7", "items[7] gave 7", id="short-number-left-alone"),
    ],
)
def test_message_text_hides_cut_strings_and_numbers(text, expected):
    message = {"token": "A1b2" * 80, "pin": {"password": 1234}, "count": {"api_key": 7}, "flag": {"token": True}}
    assert DEFAULT_REDACTION.message_text(text, message) == expected


_SESSION_KEY = bytes.fromhex("00112233445566778899aabbccddeeff")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A cut falls inside a value: what the line shows of it is hidden, as a string's start is.
        pytest.param(
            'got {"user": "bob", "token": "0x00112233445566778899aabbccddeef... (203 characters)',
            'got {"user": "bob", "token": "[REDACTED]... (203 characters)',
            id="bytes-cut-in-their-hex",
        ),
        pytest.param(f"got b'{'k' * 12}... (73 characters)", "got '[REDACTED]... (73 characters)", id="bytes-cut-in-their-repr"),
        pytest.param(f'got {{"password": "0x{"6b" * 40}... (240 characters)', 'got {"password": "[REDACTED]... (240 characters)', id="long-bytes-cut-in-their-hex"),
        pytest.param('got {"user": "bob", "api_key": 41111111... (253 characters)', 'got {"user": "bob", "api_key": [REDACTED]... (253 characters)', id="number-cut-in-its-digits"),
        # The dot the cut marker starts with is no part of the number before it.
        pytest.param(
            'got {"user": "bob", "api_key": 4111111111111111... (253 characters)',
            'got {"user": "bob", "api_key": [REDACTED]... (253 characters)',
            id="number-ending-at-the-cut",
        ),
        pytest.param('got {"client_secret": 1234.56... (212 characters)', 'got {"client_secret": [REDACTED]... (212 characters)', id="float"),
        pytest.param('got {"client_secret": 1234.... (212 characters)', 'got {"client_secret": [REDACTED]... (212 characters)', id="float-cut-after-its-point"),
        pytest.param('got {"access_token": -987... (207 characters)', 'got {"access_token": [REDACTED]... (207 characters)', id="negative-number"),
        pytest.param('got {"refresh_token": 1.5e-0... (210 characters)', 'got {"refresh_token": [REDACTED]... (210 characters)', id="exponent"),
        # Before a cut, another value that starts as a secret does cannot be told from it.
        pytest.param('got {"order": 4111... (230 characters)', 'got {"order": [REDACTED]... (230 characters)', id="start-of-another-number-too"),
        # Bytes longer than a line shows are followed by a marker of their own, whole: hidden once.
        pytest.param(f"got 0x{'6b' * 64}... (70 bytes) (binary)", "got [REDACTED]... (70 bytes) (binary)", id="long-bytes-whole"),
        pytest.param(f'got {{"password": "0x{"6b" * 64}... (7... (240 characters)', 'got {"password": "[REDACTED]... (7... (240 characters)', id="long-bytes-cut-in-their-length"),
        # Fewer than four characters of a value are as likely another value's start.
        pytest.param('got {"token": "0x0... (203 characters)', 'got {"token": "0x0... (203 characters)', id="bytes-start-too-short"),
        pytest.param('got {"api_key": 411... (253 characters)', 'got {"api_key": 411... (253 characters)', id="number-start-too-short"),
        # Another value's cut is left alone, and a longer number or a word that ends in a secret's digits.
        pytest.param('got {"blob": "0xffee... (230 characters)', 'got {"blob": "0xffee... (230 characters)', id="cut-of-other-bytes"),
        pytest.param('got {"id": 4222... (230 characters)', 'got {"id": 4222... (230 characters)', id="cut-of-another-number"),
        pytest.param('got {"order": 94111111111111111... (230 characters)', 'got {"order": 94111111111111111... (230 characters)', id="end-of-a-longer-number"),
        pytest.param('got {"ref": "sku4111... (230 characters)', 'got {"ref": "sku4111... (230 characters)', id="end-of-a-word"),
    ],
)
def test_message_text_hides_cut_bytes_and_numbers(text, expected):
    message = {
        "session": {"token": _SESSION_KEY, "api_key": 4111111111111111},
        "upload": {"password": b"k" * 70},
        "account": {"client_secret": 1234.5678, "access_token": -98765, "refresh_token": 1.5e-07},
    }
    assert DEFAULT_REDACTION.message_text(text, message) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The shorter secret, replaced whole where the longer one starts, would leave the rest of what is shown of that one.
        pytest.param('got {"token": "0x00112233445... (203 characters)', 'got {"token": "[REDACTED]... (203 characters)', id="bytes"),
        pytest.param('got {"api_key": 41111111... (253 characters)', 'got {"api_key": [REDACTED]... (253 characters)', id="number"),
        # Whichever of the two these four digits are.
        pytest.param('got {"api_key": 4111... (253 characters)', 'got {"api_key": [REDACTED]... (253 characters)', id="number-either"),
    ],
)
def test_message_text_hides_a_cut_secret_that_starts_as_a_shorter_one(text, expected):
    message = {"token": _SESSION_KEY, "api_key": 4111111111111111, "previous": {"token": _SESSION_KEY[:5], "api_key": 4111}}
    assert DEFAULT_REDACTION.message_text(text, message) == expected


def test_message_text_looks_for_no_cut_secret_inside_one_quoted_whole():
    """A string under a listed key that holds a cut marker of its own, after
    what another key's bytes start as: it is hidden whole. Its marker is no
    cut to hide a start of those bytes before, which would leave its end."""
    message = {"token": _SESSION_KEY, "password": "0x00... (key)"}
    text = 'got {"token": "0x00112233445566778899aabbccddeeff", "password": "0x00... (key)"}'
    assert DEFAULT_REDACTION.message_text(text, message) == 'got {"token": "[REDACTED]", "password": "[REDACTED]"}'


@pytest.mark.parametrize(
    ("messages", "text", "expected"),
    [
        # A shorter secret that is all but the last byte of the one cut:
        # hidden whole, then what the cut shows after it goes too.
        pytest.param(
            ({"token": _SESSION_KEY}, {"password": _SESSION_KEY[:15]}),
            'got {"token": "0x00112233445566778899aabbccddeef... (203 characters)',
            'got {"token": "[REDACTED]... (203 characters)',
            id="start-of-the-cut-one-byte-shorter",
        ),
        # After a secret hidden whole inside another value's hex, the rest
        # stays: it is no longer secret's tail unless the hidden one is that
        # secret's start.
        pytest.param(
            ({"token": b"\xaa", "password": bytes.fromhex("1122334455667788")},),
            'got {"blob": "0xaa22334455667788... (230 characters)',
            'got {"blob": "[REDACTED]22334455667788... (230 characters)',
            id="tail-of-no-secret-after-one-hidden",
        ),
        # Bytes cut in their repr: from four characters on, as written.
        pytest.param(({"token": b"kkkkkk"},), "got b'kk... (73 characters)", "got '[REDACTED]... (73 characters)", id="repr-start-of-four"),
        pytest.param(({"token": b"kkkkkk"},), "got b'k... (73 characters)", "got b'k... (73 characters)", id="repr-start-of-three"),
        # A number's digits after a point or a sign are another number's.
        pytest.param(({"api_key": 41111111},), "ratio: 0.41111111... (200 characters)", "ratio: 0.41111111... (200 characters)", id="digits-after-a-point"),
        pytest.param(({"api_key": 41111111},), "delta: -41111111... (200 characters)", "delta: -41111111... (200 characters)", id="digits-after-a-minus"),
        pytest.param(({"api_key": 41111111},), "delta: +41111111... (200 characters)", "delta: +41111111... (200 characters)", id="digits-after-a-plus"),
        pytest.param(({"api_key": 41111111},), "value: 41111111... (200 characters)", "value: [REDACTED]... (200 characters)", id="digits-standing-alone"),
        # The secret's first characters twice before the cut: the earlier
        # are no start of it, the later are.
        pytest.param(({"token": bytes.fromhex("12121234")},), 'got "0x120x1212... (9 characters)', 'got "0x12[REDACTED]... (9 characters)', id="start-after-a-false-one"),
        # A string shorter than a start: what the line shows of it stays.
        pytest.param(({"token": "ab"},), 'got "ab... (9 characters)', 'got "ab... (9 characters)', id="string-shorter-than-a-start"),
        # Two cuts, close together: each is hidden.
        pytest.param(
            ({"token": _SESSION_KEY},),
            '"0x00112233445566778899aabbccddeef... (1) "0x0011223344... (2)',
            '"[REDACTED]... (1) "[REDACTED]... (2)',
            id="two-cuts-close-together",
        ),
    ],
)
def test_message_text_holds_the_cut_rules_to_their_bounds(messages, text, expected):
    assert DEFAULT_REDACTION.message_text(text, *messages) == expected


def test_message_text_compares_no_bytes_with_a_string():
    """A listed string and listed bytes holding the same ASCII text hash
    alike, so a set holding both compares them, and so does a lookup of one
    among the other: a BytesWarning, which an interpreter started with -bb
    raises. A failure line became that error, cut or not: where one value's
    text was the other's, and where a bytes value's start was a string's,
    looked up among every secret. Only such an interpreter shows it, so the
    lines are redacted in one."""
    lines = [
        ('got "bob"... (9 characters)', {"password": "s3cret", "token": b"s3cret"}),
        ('got "bob" whole', {"password": "s3cret", "token": b"s3cret"}),
        ('got "bob"... (9 characters)', {"password": "s3cret", "token": b"s3cret!", "api_key": b"other!"}),
    ]
    code = f"from pytest_httpchain.redaction import DEFAULT_REDACTION as R\nfor text, message in {lines!r}:\n    print(R.message_text(text, message))\n"
    done = subprocess.run([sys.executable, "-bb", "-c", code], capture_output=True, text=True, check=False)
    assert (done.returncode, done.stdout) == (0, "".join(f"{text}\n" for text, _ in lines)), done.stderr


@pytest.mark.parametrize(
    ("text", "message", "expected"),
    [
        # Equal as numbers, written each its own way: they were one secret,
        # only the first found hidden, here the float, the int's digits shown.
        pytest.param("got 1234 and 1234.0", {"api_key": 1234, "token": 1234.0}, "got [REDACTED] and [REDACTED]", id="int-and-float"),
        # 0.0 is written in three characters, too few to hide, and -0.0 in
        # four: found after 0.0, it was merged into it and shown.
        pytest.param("got 0.0 and -0.0", {"token": -0.0, "api_key": 0.0}, "got 0.0 and [REDACTED]", id="zero-and-minus-zero"),
    ],
)
def test_message_text_hides_each_number_in_its_own_written_form(text, message, expected):
    assert DEFAULT_REDACTION.message_text(text, message) == expected


@pytest.mark.parametrize("message", [{"api_key": 1234, "token": -1234}, {"token": -1234, "api_key": 1234}], ids=["int-found-last", "int-found-first"])
def test_message_text_hides_numbers_written_one_after_the_other_whatever_their_order(message):
    """Hidden, the first leaves the second standing alone: the order the
    message holds them in decided whether that one was hidden too."""
    assert DEFAULT_REDACTION.message_text("got 1234-1234", message) == "got [REDACTED][REDACTED]"


def test_message_text_passes_over_a_number_too_long_to_write():
    """An int past Python's digit limit cannot be turned into text, so no
    line shows its digits (a dump shows ``(a number too long to show)``).
    Writing it to look for it raised, and the line became that error."""
    text = "JMESPath 'token' doesn't match: expected 1, got (a number too long to show)"
    assert DEFAULT_REDACTION.message_text(text, {"token": 10**5000}) == text


@pytest.mark.parametrize(
    "posing",
    [
        *(Proxy(1234), Mock(spec=int), Proxy(12.5), Proxy("s3cret"), Mock(spec=str), Mock(spec=bytes), Mock(spec=dict), Mock(spec=list)),
        # A proxy forwards len() and iterating, which reading bytes or a list
        # needs, so these two read through before as well: they pin that
        # passing over a posing value does not make them raise either.
        *(Proxy(b"s3cret"), Proxy([1234])),
    ],
    ids=["posing-int", "mock-int", "posing-float", "posing-str", "mock-str", "mock-bytes", "mock-dict", "mock-list", "posing-bytes", "posing-list"],
)
def test_message_text_passes_over_a_value_posing_as_one_it_hides(posing):
    """A value a listed key holds that poses as a string, bytes, a number or
    a container (a proxy, a ``Mock(spec=...)``), passing isinstance, is not
    read as one. Read as one, the line raised in its place: json.dumps and a
    str method refuse a proxy by its real type, and a Mock forwards nothing
    reading it calls (len(), iterating it). No message holds one, as
    `connections.checked_message` goes by the real type too, and the line
    quoting one a template rendered is pydantic's, with its input hidden.
    The real values beside it are hidden as ever."""
    text = "JMESPath 'kind' doesn't match: expected 1, got 5678"
    assert DEFAULT_REDACTION.message_text(text, {"token": posing, "api_key": 5678}) == "JMESPath 'kind' doesn't match: expected 1, got [REDACTED]"


def test_message_text_passes_over_a_value_whose_class_cannot_be_read():
    """Nor is one read whose ``__class__`` raises. No row above: pytest reads
    a parametrized value's itself."""
    text = "JMESPath 'kind' doesn't match: expected 1, got 5678"
    assert DEFAULT_REDACTION.message_text(text, {"token": Unreadable(), "api_key": 5678}) == "JMESPath 'kind' doesn't match: expected 1, got [REDACTED]"


@pytest.mark.parametrize(
    ("message", "text", "shown"),
    [
        ({"token": IntAsStr(1234)}, "got 1234", "got [REDACTED]"),
        ({"token": StrAsBytes("s3cret")}, 'got "s3cr... (300 characters)', 'got "[REDACTED]... (300 characters)'),
        ({"token": BytesAsStr(b"s3cret-key")}, f"expected {shown_bytes(b's3cret-key')}, got 1", "expected [REDACTED], got 1"),
        ({"token": ListAsDict([1234])}, "got 1234", "got [REDACTED]"),
        ({StrAsInt("token"): "s3cret"}, 'got "s3cret"', 'got "[REDACTED]"'),
        ({"token": IntAsBool(98765432)}, "got 98765432", "got [REDACTED]"),
        ({"token": FloatAsInt(98765432.5)}, "got 98765432.5", "got [REDACTED]"),
        ({"token": FloatAsStr(98765432.5)}, "got 98765432.5", "got [REDACTED]"),
    ],
    ids=["int-as-str", "str-as-bytes", "bytes-as-str", "list-as-dict", "key-str-as-int", "int-as-bool", "float-as-int", "float-as-str"],
)
def test_message_text_hides_a_value_whose_class_is_not_its_type_as_its_real_type(message, text, shown):
    """A real int, str, bytes or list whose ``__class__`` names another type
    is hidden as what it is, as the line writes it by its real type. Read
    as what it claims, json.dumps refused an int as a str and a str had no
    ``.hex()`` for bytes where the line cuts a value, so the line raised;
    skipped, a bytes subclass ``expect.match`` keeps as it is was shown."""
    assert DEFAULT_REDACTION.message_text(text, message) == shown


def test_message_text_reads_a_key_whose_class_is_not_its_type_as_no_listed_one():
    """A real int key whose ``__class__`` says str: read as the str it
    claims, asking whether it is listed (``.lower()``) raised."""
    assert DEFAULT_REDACTION.message_text("got 5678", {IntAsStr(5): "x", "api_key": 5678}) == "got [REDACTED]"


@pytest.mark.parametrize("cls", [UpperHexBytes, ShiftedBytes])
@pytest.mark.parametrize("size", [9, 70], ids=["short", "cut"])
def test_message_text_hides_bytes_of_a_subclass_in_the_form_the_line_writes(cls, size):
    """A failure line writes bytes with bytes' own methods (`shown_bytes`),
    as the redaction keeps them (an exact copy), whatever a subclass's
    slicing or ``hex()`` would write: the two agree, and the value is hidden."""
    value = cls(bytes(range(0xA0, 0xA0 + size)))
    assert DEFAULT_REDACTION.message_text(f"got {_shown(value)}", {"token": value}) == f"got [REDACTED]{'... (70 bytes)' if size > 64 else ''}"


def test_listed_keys_are_read_with_str_s_own_lower():
    """A key is listed or not as str's own ``lower()`` says, in a failure line
    and in the report's copy alike, whatever a subclass's ``lower()`` says."""
    message = {LowerKey("Token"): "s3cret"}
    assert DEFAULT_REDACTION.message_text('got "s3cret"', message) == 'got "[REDACTED]"'
    assert DEFAULT_REDACTION.message(message) == {"Token": REDACTED}
    # A key posing as a str is no listed one, whose lower() str's own would refuse.
    assert DEFAULT_REDACTION.message({IntAsStr(5): "x"}) == {5: "x"}


class _Token(str):
    """A real subclass of str, as a message may hold one."""


class _Pin(enum.IntEnum):
    CARD = 4111


@pytest.mark.parametrize(
    ("message", "text", "shown"),
    [
        ({"token": _Token("s3cret")}, 'got "s3cret"', 'got "[REDACTED]"'),
        ({"api_key": _Pin.CARD}, "got 4111", "got [REDACTED]"),
        ({"token": [_Token("s3cret")]}, "got ['s3cret']", "got ['[REDACTED]']"),
        (collections.OrderedDict(password="hunter22"), 'got "hunter22"', 'got "[REDACTED]"'),
        ({"auth": collections.OrderedDict(token="s3cret")}, 'got "s3cret"', 'got "[REDACTED]"'),
    ],
    ids=["str-subclass", "int-enum", "in-a-list", "ordered-dict", "nested-ordered-dict"],
)
def test_message_text_hides_a_value_of_a_subclass_of_what_it_reads(message, text, shown):
    """A value is read by its real type, and a subclass of str, bytes, int,
    float or a container is one of those: hidden, and walked, as they are."""
    assert DEFAULT_REDACTION.message_text(text, message) == shown


# Where a failure line cuts a value it shows (`failure_text._shown`).
_SHOWN_MAX = 200


@pytest.mark.parametrize(
    ("key", "secret", "written", "others"),
    [
        pytest.param("token", _SESSION_KEY, "0x00112233445566778899aabbccddeeff", {}, id="bytes"),
        pytest.param("password", b"k" * 70, "0x" + "6b" * 64, {}, id="long-bytes"),
        pytest.param("api_key", 4111111111111111, "4111111111111111", {}, id="integer"),
        pytest.param("client_secret", -1234.5678, "-1234.5678", {}, id="negative-float"),
        pytest.param("refresh_token", 1.5e-07, "1.5e-07", {}, id="exponent"),
        # Other secrets that are the start of the one cut, hidden whole where the line shows them.
        pytest.param("token", _SESSION_KEY, "0x00112233445566778899aabbccddeeff", {"token": [_SESSION_KEY[:1], _SESSION_KEY[:5]]}, id="bytes-starting-as-shorter-ones"),
        pytest.param("api_key", 4111111111111111, "4111111111111111", {"api_key": [4111, 41111111]}, id="integer-starting-as-shorter-ones"),
    ],
)
def test_message_text_hides_bytes_and_numbers_wherever_the_cut_falls(key, secret, written, others):
    """A message's JSON, cut (`cut`) after each number of the characters a
    listed key's value is written in, in turn. Fewer than four are as likely
    another value's start and stay, as a string's do; from four on, nothing
    of the value is left between its key and the cut marker. A report shows
    a miss reason through the same redaction again, which changes nothing."""
    for shown in range(len(written) + 1):
        message = {"pad": "", key: secret}
        message["pad"] = "p" * (_SHOWN_MAX - json.dumps(message, default=shown_bytes).index(written) - shown)
        line = cut(json.dumps(message, default=shown_bytes), _SHOWN_MAX)
        assert line[_SHOWN_MAX - shown :].startswith(f"{written[:shown]}... ("), "the cut falls where this test means it to"
        expected = line if shown < 4 else f"{line[: _SHOWN_MAX - shown]}[REDACTED]{line[_SHOWN_MAX:]}"
        assert DEFAULT_REDACTION.message_text(line, message, others) == expected, f"{shown} of the {len(written)} characters shown"
        assert DEFAULT_REDACTION.message_text(expected, message, others) == expected


@pytest.mark.parametrize(
    ("text", "message", "expected"),
    [
        pytest.param(f'got "{JWT}"', {"session": JWT}, 'got "[REDACTED]"', id="jwt"),
        pytest.param('got "p1-long"', {"name": "DB_PASSWORD", "value": "p1-long"}, 'got "[REDACTED]"', id="labelled-value"),
        pytest.param('got "/r?token=t"', {"next": "/r?token=t"}, 'got "[REDACTED]"', id="url-hidden-in-part"),
        pytest.param('got "/r?page=2"', {"next": "/r?page=2"}, 'got "/r?page=2"', id="url-with-nothing-hidden"),
        pytest.param('got "/r?token=t"', "/r?token=t", 'got "[REDACTED]"', id="root-string"),
    ],
)
def test_message_text_hides_what_the_message_hides(text, message, expected):
    assert DEFAULT_REDACTION.message_text(text, message) == expected


def test_message_text_shows_what_an_exception_opens():
    text = f'got "{JWT}" and "p1"'
    assert Redaction(message_keys=["!session"]).message_text(text, {"session": [JWT, {"token": "p1"}]}) == f'got "{JWT}" and "[REDACTED]"'


def test_message_text_takes_several_messages_and_skips_empty_values():
    assert DEFAULT_REDACTION.message_text('"a" "b" ""', {"token": "a"}, {"password": "b", "api_key": ""}) == '"[REDACTED]" "[REDACTED]" ""'
    assert NO_REDACTION.message_text('"a"', {"token": "a"}) == '"a"'
