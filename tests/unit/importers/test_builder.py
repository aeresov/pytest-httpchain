"""Unit tests for importers/builder.py: recorded requests written as a
scenario in the dialect, with no secret in it."""

import base64
import json
from typing import Any
from urllib.parse import unquote

import pytest
from pydantic import ValidationError

from pytest_httpchain.importers import Base64Data, FileData, ImportSourceError, Part, PartsData, RecordedRequest, TextData, build_scenario, scenario_text, validate_text
from pytest_httpchain.importers.builder import multipart_parts
from pytest_httpchain.redaction import Redaction
from pytest_httpchain.templates import TemplatesError
from tests.unit.helpers import TOO_DEEP_TO_WALK
from tests.unit.importers.helpers import sent_requests


def _valid(scenario: dict[str, Any]) -> bool:
    """Whether the file an import writes for ``scenario`` passes the
    validator, read from disk as ``validate`` reads it."""
    return validate_text(scenario_text(scenario)).valid


def _scenario(*requests: RecordedRequest) -> dict[str, Any]:
    result = build_scenario(list(requests), description="test")
    # Whatever it builds passes the validator.
    assert _valid(result.scenario)
    return result.scenario


def _request(**fields: Any) -> dict[str, Any]:
    """The one stage's request of a scenario built from one request."""
    [stage] = _scenario(RecordedRequest(**{"method": "GET", "url": "https://x.test/a", **fields}))["stages"]
    return stage["request"]


def _basic(credentials: str) -> str:
    return "Basic " + base64.b64encode(credentials.encode()).decode()


def test_no_requests_is_an_error():
    with pytest.raises(ImportSourceError, match="^There are no requests to import$"):
        build_scenario([], description="none")


# --- URLs ---


def test_one_origin_is_the_base_url():
    scenario = _scenario(RecordedRequest("GET", "https://api.test:8443/v1/users?page=2"), RecordedRequest("POST", "https://api.test:8443/v1/users"))
    assert scenario["client"]["base_url"] == "https://api.test:8443"
    assert [stage["request"]["url"] for stage in scenario["stages"]] == ["/v1/users", "/v1/users"]


def test_several_origins_keep_absolute_urls():
    scenario = _scenario(RecordedRequest("GET", "https://a.test/x"), RecordedRequest("GET", "https://b.test/y"))
    assert "client" not in scenario or "base_url" not in scenario["client"]
    assert [stage["request"]["url"] for stage in scenario["stages"]] == ["https://a.test/x", "https://b.test/y"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        pytest.param("https://x.test", {"url": "/"}, id="no-path"),
        # A relative `//a` would name a host: that one URL stays absolute.
        pytest.param("https://x.test//a", {"url": "https://x.test//a"}, id="double-slash-path"),
        # The query as params, a repeated name's values a list, order kept.
        pytest.param("https://x.test/a?b=2&b=3&a=1&e=&f&q=a+b%26", {"url": "/a", "params": {"b": ["2", "3"], "a": "1", "e": "", "f": "", "q": "a b&"}}, id="params"),
        # What params would not send as it was stays in the URL as written:
        # escapes that are not UTF-8, a repeated name apart from its first
        # (params sends a name's values together), a name the file's loader
        # would read as a reference.
        pytest.param("https://x.test/a?q=%E9", {"url": "/a?q=%E9"}, id="query-kept"),
        pytest.param("https://x.test/a?a=1&b=2&a=3", {"url": "/a?a=1&b=2&a=3"}, id="query-kept-interleaved"),
        pytest.param("https://x.test/a?$ref=x&a=1", {"url": "/a?$ref=x&a=1"}, id="query-kept-reference-key"),
        pytest.param("https://x.test/a?$include=x.json", {"url": "/a?$include=x.json"}, id="query-kept-include"),
        pytest.param("https://x.test/a?x=1&&y=2", {"url": "/a?x=1&&y=2"}, id="query-kept-empty-component"),
        pytest.param("https://x.test/a?x=1&", {"url": "/a?x=1&"}, id="query-kept-trailing-ampersand"),
        pytest.param("https://x.test/a?#fragment", {"url": "/a?"}, id="empty-query-kept"),
        # ... its secrets still placeholders, which fail the stage unset.
        pytest.param("https://x.test/a?access_token=S3CRET&q=caf%E9&{{x}}=1", {"url": "/a?access_token={{ quote(access_token) }}&q=caf%E9&\\{{x}}=1"}, id="query-kept-secret"),
        pytest.param("https://x.test/{{x}}?q={{y}}", {"url": "/\\{{x}}", "params": {"q": "\\{{y}}"}}, id="template-syntax"),
        pytest.param("https://x.test/a#frag", {"url": "/a"}, id="fragment"),
    ],
)
def test_url(url, expected):
    assert _request(url=url) == expected


@pytest.mark.parametrize("query", ["?x=1&&y=2", "?x=1&", "?"])
def test_empty_query_components_are_sent_as_recorded(query):
    scenario = _scenario(RecordedRequest("GET", f"https://x.test/a{query}"))
    [sent] = sent_requests(scenario)
    assert sent.url.raw_path == f"/a{query}".encode()


# --- headers ---


def test_transport_headers_are_left_out():
    """What the client writes itself: HTTP/2's pseudo-headers, the body's
    length, the connection's headers, Accept-Encoding, and a Host naming
    the URL's own host (with its default port or without)."""
    headers = [
        (":authority", "x.test"),
        ("Host", "x.test:443"),
        ("Content-Length", "0"),
        ("Connection", "keep-alive"),
        ("Keep-Alive", "300"),
        ("Transfer-Encoding", "chunked"),
        ("TE", "trailers"),
        ("Upgrade", "h2c"),
        ("Accept-Encoding", "gzip"),
        ("Accept", "*/*"),
    ]
    assert _request(headers=headers) == {"url": "/a", "headers": {"Accept": "*/*"}}


def test_host_of_another_host_is_kept():
    assert _request(headers=[("Host", "vhost.test")]) == {"url": "/a", "headers": {"Host": "vhost.test"}}


def test_proxy_authorization_is_left_out_with_a_note():
    result = build_scenario([RecordedRequest("GET", "https://x.test/a", headers=[("Proxy-Authorization", "Basic eA==")])], description="t")
    assert "headers" not in result.scenario["stages"][0]["request"]
    assert result.notes == ["Stage 'get_a': its Proxy-Authorization header is left out: a proxy's credentials go in client.proxy's URL."]


def test_repeated_header_is_one_field():
    assert _request(headers=[("Accept", "a/b"), ("accept", "c/d"), ("X-T", "{{ x }}")]) == {"url": "/a", "headers": {"Accept": "a/b, c/d", "X-T": "\\{{ x }}"}}


def test_headers_every_request_sends_are_the_clients():
    """With several requests, a header each sends with the same value is
    sent by the client; a Content-Type belongs to its body, and stays."""
    shared = [("User-Agent", "UA"), ("Content-Type", "text/plain")]
    scenario = _scenario(
        RecordedRequest("POST", "https://x.test/a", headers=[*shared, ("X-A", "1")], body=TextData("a")),
        RecordedRequest("POST", "https://x.test/b", headers=[("user-agent", "UA"), ("Content-Type", "text/plain")], body=TextData("b")),
    )
    assert scenario["client"]["headers"] == {"User-Agent": "UA"}
    assert [stage["request"]["headers"] for stage in scenario["stages"]] == [{"Content-Type": "text/plain", "X-A": "1"}, {"Content-Type": "text/plain"}]


def test_one_request_keeps_its_headers():
    scenario = _scenario(RecordedRequest("GET", "https://x.test/a", headers=[("User-Agent", "UA")]))
    assert "headers" not in scenario["client"]
    assert scenario["stages"][0]["request"]["headers"] == {"User-Agent": "UA"}


# --- secrets ---

# Every secret below holds "s3cret", which the scenario must not.
SECRETS = [
    pytest.param({"headers": [("Authorization", "Bearer s3cret-tok")]}, {"auth": {"bearer": "{{ api_token }}"}}, [("API_TOKEN", "the bearer token")], id="bearer-header"),
    pytest.param({"bearer": "s3cret-tok"}, {"auth": {"bearer": "{{ api_token }}"}}, [("API_TOKEN", "the bearer token")], id="oauth2-bearer"),
    pytest.param(
        {"headers": [("Authorization", _basic("ann:s3cret-pw"))]},
        {"auth": {"basic": {"username": "ann", "password": "{{ api_password }}"}}},
        [("API_PASSWORD", "the password of user 'ann'")],
        id="basic-header",
    ),
    pytest.param(
        {"user": ("ann", "s3cret-pw")}, {"auth": {"basic": {"username": "ann", "password": "{{ api_password }}"}}}, [("API_PASSWORD", "the password of user 'ann'")], id="-u"
    ),
    pytest.param(
        {"user": ("ann", "s3cret-pw"), "digest": True},
        {"auth": {"digest": {"username": "ann", "password": "{{ api_password }}"}}},
        [("API_PASSWORD", "the password of user 'ann'")],
        id="--digest",
    ),
    # curl asks for a password it was not given.
    pytest.param(
        {"user": ("ann", None)}, {"auth": {"basic": {"username": "ann", "password": "{{ api_password }}"}}}, [("API_PASSWORD", "the password of user 'ann'")], id="-u-no-password"
    ),
    # Without a password the user name is the credential (-u key:).
    pytest.param(
        {"user": ("s3cret-key", "")},
        {"auth": {"basic": {"username": "{{ api_user }}", "password": ""}}},
        [("API_USER", "the user name of credentials without a password")],
        id="-u-key",
    ),
    pytest.param(
        {"url": "https://ann:s3cret%40pw@x.test/a"},
        {"auth": {"basic": {"username": "ann", "password": "{{ api_password }}"}}},
        [("API_PASSWORD", "the password of user 'ann'")],
        id="url-userinfo",
    ),
    # A URL's user name without a password is sent with an empty one, as an
    # API key is (`https://<key>@host`): the user name is the credential.
    pytest.param(
        {"url": "https://s3cret-key@x.test/a"},
        {"auth": {"basic": {"username": "{{ api_user }}", "password": ""}}},
        [("API_USER", "the user name of credentials without a password")],
        id="url-userinfo-key",
    ),
    # Any other scheme, and Basic credentials that are not user:password.
    pytest.param(
        {"headers": [("Authorization", "Token s3cret")]}, {"headers": {"Authorization": "{{ authorization }}"}}, [("AUTHORIZATION", "the Authorization header")], id="other-scheme"
    ),
    pytest.param(
        {"headers": [("Authorization", "Basic s3cret!")]},
        {"headers": {"Authorization": "{{ authorization }}"}},
        [("AUTHORIZATION", "the Authorization header")],
        id="basic-not-base64",
    ),
    # The header wins over -u, as curl sends it in place of its own.
    pytest.param(
        {"headers": [("Authorization", "Bearer s3cret")], "user": ("ann", "s3cret-pw")},
        {"auth": {"bearer": "{{ api_token }}"}},
        [("API_TOKEN", "the bearer token")],
        id="header-over-user",
    ),
    # The cookies are one placeholder: a Cookie header given apart from them
    # too, whose cookies come first.
    pytest.param(
        {"headers": [("Cookie", "sid=s3cret-1; s3cret-anon")], "cookies": [("more", "s3cret-2"), ("sid", "s3cret-1")]},
        {"headers": {"Cookie": "{{ cookie }}"}},
        [("COOKIE", "the cookies more, sid, a nameless cookie")],
        id="cookies",
    ),
    # The headers and query parameters reports redact; an empty one hides
    # nothing. A query holding one stays in the URL, its placeholder a
    # quote() that fails the stage unset, which a params value (sent empty)
    # would not.
    pytest.param(
        {"headers": [("X-API-Key", "s3cret-k"), ("X-Auth-Token", "s3cret-t"), ("API-Key", "")], "url": "https://x.test/a?access_token=s3cret-a&page=1"},
        {
            "url": "/a?access_token={{ quote(access_token) }}&page=1",
            "headers": {"X-API-Key": "{{ x_api_key }}", "X-Auth-Token": "{{ x_auth_token }}", "API-Key": ""},
        },
        [("ACCESS_TOKEN", "query parameter 'access_token'"), ("X_API_KEY", "the X-API-Key header"), ("X_AUTH_TOKEN", "the X-Auth-Token header")],
        id="redacted-names",
    ),
    # The query parameters' names in a form or JSON body, at any depth. A
    # form holding one is its text, as a query is.
    pytest.param(
        {"headers": [("Content-Type", "application/x-www-form-urlencoded")], "body": TextData("grant_type=password&password=s3cret-pw&client_secret=s3cret-s")},
        {
            "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            "body": {"text": "grant_type=password&password={{ quote(password) }}&client_secret={{ quote(client_secret) }}"},
        },
        [("PASSWORD", "form field 'password'"), ("CLIENT_SECRET", "form field 'client_secret'")],
        id="form-fields",
    ),
    pytest.param(
        {"headers": [("Content-Type", "application/json")], "body": TextData('{"user": {"password": "s3cret-pw", "token": 5}, "items": [{"api_key": "s3cret-k"}]}')},
        {"body": {"json": {"user": {"password": "{{ password }}", "token": "{{ json_loads(token) }}"}, "items": [{"api_key": "{{ api_key }}"}]}}},
        [("PASSWORD", "JSON body member 'password'"), ("TOKEN", "JSON body member 'token'"), ("API_KEY", "JSON body member 'api_key'")],
        id="json-members",
    ),
    # A number is read as JSON, to be sent as one; the strings and numbers
    # of a list under the name are each a secret; an object under it is
    # judged by its own members (a JSON Schema's "password": {...} holds
    # none); true, false, null and "" hide nothing.
    pytest.param(
        {
            "headers": [("Content-Type", "application/json")],
            "body": TextData(
                '{"password": 834211, "token": ["s3cret-1", 7.5, ["s3cret-2"]], "api_key": {"type": "string", "default": ""},'
                ' "properties": {"password": {"minLength": 8}}, "access_token": null, "refresh_token": true, "id_token": ""}'
            ),
        },
        {
            "body": {
                "json": {
                    "password": "{{ json_loads(password) }}",
                    "token": ["{{ token }}", "{{ json_loads(token_2) }}", ["{{ token_3 }}"]],
                    "api_key": {"type": "string", "default": ""},
                    "properties": {"password": {"minLength": 8}},
                    "access_token": None,
                    "refresh_token": True,
                    "id_token": "",
                }
            }
        },
        [("PASSWORD", "JSON body member 'password'"), ("TOKEN", "JSON body member 'token'"), ("TOKEN_2", "JSON body member 'token'"), ("TOKEN_3", "JSON body member 'token'")],
        id="json-member-numbers-and-lists",
    ),
    # A URL-valued header carrying a credential the redaction rules hide in
    # a URL (as a report shows a Referer) is a secret as a whole.
    pytest.param(
        {"headers": [("Referer", "https://app.test/cb?code=1&access_token=s3cret-a"), ("Location", "https://app.test/#token=s3cret-t"), ("Content-Location", "/a?page=1")]},
        {"headers": {"Referer": "{{ referer }}", "Location": "{{ location }}", "Content-Location": "/a?page=1"}},
        [("REFERER", "the Referer header, whose URL holds a credential"), ("LOCATION", "the Location header, whose URL holds a credential")],
        id="url-headers",
    ),
    pytest.param(
        {"body": PartsData((Part("password", value="s3cret-pw"), Part("title", value="t")))},
        {"body": {"multipart": {"fields": {"password": "{{ password }}", "title": "t"}}}},
        [("PASSWORD", "multipart field 'password'")],
        id="multipart-fields",
    ),
    # A part with a type or a filename is a file object, its text a
    # placeholder all the same.
    pytest.param(
        {"body": PartsData((Part("password", value="s3cret-pw", content_type="text/plain"), Part("token", content="s3cret-t", filename="t.txt"), Part("doc", path="token")))},
        {
            "body": {
                "multipart": {
                    "files": {
                        "password": {"content": "{{ password }}", "filename": "", "content_type": "text/plain"},
                        "token": {"content": "{{ token }}", "filename": "t.txt"},
                        "doc": "token",
                    }
                }
            }
        },
        [("PASSWORD", "multipart part 'password'"), ("TOKEN", "multipart part 'token'")],
        id="multipart-file-parts",
    ),
    # A part recorded as bytes that are no text ("s3cretAA" decodes to
    # them) is a secret by its name all the same, the placeholder holding it
    # base64-encoded.
    pytest.param(
        {"body": PartsData((Part("password", base64="s3cretAA", filename="p.bin"), Part("avatar", base64="AAE=", filename="a.bin")))},
        {"body": {"multipart": {"files": {"password": {"base64": "{{ password }}", "filename": "p.bin"}, "avatar": {"base64": "AAE=", "filename": "a.bin"}}}}},
        [("PASSWORD", "multipart part 'password', base64-encoded")],
        id="multipart-base64-part",
    ),
    # JSON that curl's -d sends under its default form type is no form: its
    # members are the JSON body's, and the `=` of a URL in it separates no
    # field.
    pytest.param(
        {
            "headers": [("Content-Type", "application/x-www-form-urlencoded")],
            "body": TextData('{"password": "s3cret-pw", "callback": "https://app.test/cb?token=t1", "n": 1}'),
        },
        {
            "headers": {"Content-Type": "application/x-www-form-urlencoded"},
            "body": {"text": '{"password": {{ json_dumps(password) }}, "callback": "https://app.test/cb?token=t1", "n": 1}'},
        },
        [("PASSWORD", "JSON body member 'password'")],
        id="json-as-form",
    ),
    # JSON is told by its text, whatever its type says: each secret is a
    # placeholder where it stood, and the rest is the text as recorded.
    pytest.param(
        {
            "headers": [("Content-Type", "application/x-amz-json-1.1")],
            "body": TextData('{"user":"ann",\n  "password" : "s3cret-pw", "n": 1.50, "auth": [{"token": 12345}]}'),
        },
        {
            "headers": {"Content-Type": "application/x-amz-json-1.1"},
            "body": {"text": '{"user":"ann",\n  "password" : {{ json_dumps(password) }}, "n": 1.50, "auth": [{"token": {{ json_loads(token) }}}]}'},
        },
        [("PASSWORD", "JSON body member 'password'"), ("TOKEN", "JSON body member 'token'")],
        id="json-by-another-type",
    ),
    pytest.param(
        {"body": TextData('[{"password": "s3cret-pw"}, {"api_key": ["s3cret-k"]}]')},
        {"body": {"text": '[{"password": {{ json_dumps(password) }}}, {"api_key": [{{ json_dumps(api_key) }}]}]'}},
        [("PASSWORD", "JSON body member 'password'"), ("API_KEY", "JSON body member 'api_key'")],
        id="json-without-a-type",
    ),
    # JSON no json body can hold, sent as text under its own type: a member
    # that stands twice, a number JSON has not, one past the largest float,
    # a byte-order mark before it, and nesting too deep to write as one.
    *(
        pytest.param(
            {"headers": [("Content-Type", "application/json")], "body": TextData(text)},
            {"headers": {"Content-Type": "application/json"}, "body": {"text": expected}},
            [(env, "JSON body member 'password'") for env in envs],
            id=f"json-text-{name}",
        )
        for name, text, expected, envs in (
            (
                "repeated-member",
                '{"password": "s3cret-1", "a": 1, "password": "s3cret-2"}',
                '{"password": {{ json_dumps(password) }}, "a": 1, "password": {{ json_dumps(password_2) }}}',
                ["PASSWORD", "PASSWORD_2"],
            ),
            # NaN is no secret either: json_loads would send it as `nan`.
            ("nan", '{"token": NaN, "password": "s3cret-pw"}', '{"token": NaN, "password": {{ json_dumps(password) }}}', ["PASSWORD"]),
            ("large-number", '{"a": 1e400, "password": "s3cret-pw"}', '{"a": 1e400, "password": {{ json_dumps(password) }}}', ["PASSWORD"]),
            ("byte-order-mark", '\ufeff{"password": "s3cret-pw"}', '\ufeff{"password": {{ json_dumps(password) }}}', ["PASSWORD"]),
            (
                "too-deep",
                TOO_DEEP_TO_WALK.decode().replace("[]", '[{"password": "s3cret-pw"}]'),
                TOO_DEEP_TO_WALK.decode().replace("[]", '[{"password": {{ json_dumps(password) }}}]'),
                ["PASSWORD"],
            ),
        )
    ),
    # A JSON string that curl's -d sends as a form is read as the form it is
    # labelled as: its text names no JSON member.
    pytest.param(
        {"headers": [("Content-Type", "application/x-www-form-urlencoded")], "body": TextData('"a=1&password=s3cret-pw"')},
        {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": '"a=1&password={{ quote(password) }}'}},
        [("PASSWORD", "form field 'password'")],
        id="json-string-as-form",
    ),
    # A `value` or an `input` names nothing: the secret name is beside it, or
    # that of what it is in, as a report reads one. Where neither is one, it
    # is a value like any other.
    *(
        pytest.param(
            {
                "headers": [("Content-Type", content_type)],
                "body": TextData(
                    '{"credentials": [{"type": "password", "value": "s3cret-1"}], "env": [{"value": ["s3cret-2"], "Name": "DB_PASSWORD"}, {"name": "LOG_LEVEL", "value": "info"}],'
                    ' "token": {"value": "s3cret-3", "kind": "x"}, "pin": {"input": 7}}'
                ),
            },
            {"headers": headers, "body": body} if headers else {"body": body},
            [("PASSWORD", "JSON body member 'password'"), ("DB_PASSWORD", "JSON body member 'DB_PASSWORD'"), ("TOKEN", "JSON body member 'token'")],
            id=f"named-beside-{name}",
        )
        for name, content_type, headers, body in (
            (
                "json",
                "application/json",
                {},
                {
                    "json": {
                        "credentials": [{"type": "password", "value": "{{ password }}"}],
                        "env": [{"value": ["{{ db_password }}"], "Name": "DB_PASSWORD"}, {"name": "LOG_LEVEL", "value": "info"}],
                        "token": {"value": "{{ token }}", "kind": "x"},
                        "pin": {"input": 7},
                    }
                },
            ),
            (
                "text",
                "application/x-amz-json-1.1",
                {"Content-Type": "application/x-amz-json-1.1"},
                {
                    "text": '{"credentials": [{"type": "password", "value": {{ json_dumps(password) }}}],'
                    ' "env": [{"value": [{{ json_dumps(db_password) }}], "Name": "DB_PASSWORD"}, {"name": "LOG_LEVEL", "value": "info"}],'
                    ' "token": {"value": {{ json_dumps(token) }}, "kind": "x"}, "pin": {"input": 7}}'
                },
            ),
        )
    ),
    # A `path` names what is at its end (JSON Patch, SCIM), as a report reads one.
    pytest.param(
        {
            "headers": [("Content-Type", "application/json-patch+json")],
            "body": TextData('[{"op": "replace", "path": "/users/3/password", "value": "s3cret-1"}, {"op": "replace", "path": "/users/3/title", "value": "Dr"}]'),
        },
        {
            "headers": {"Content-Type": "application/json-patch+json"},
            "body": {"json": [{"op": "replace", "path": "/users/3/password", "value": "{{ password }}"}, {"op": "replace", "path": "/users/3/title", "value": "Dr"}]},
        },
        [("PASSWORD", "JSON body member 'password'")],
        id="json-patch",
    ),
    # A change log's old and new value, by the field they were in.
    pytest.param(
        {"headers": [("Content-Type", "application/json")], "body": TextData('[{"field": "user.password", "newValue": "s3cret-1"}, {"key": "title", "params": {"value": "Dr"}}]')},
        {"body": {"json": [{"field": "user.password", "newValue": "{{ password }}"}, {"key": "title", "params": {"value": "Dr"}}]}},
        [("PASSWORD", "JSON body member 'password'")],
        id="new-value-of-a-field",
    ),
    # A body's field named as a header that holds one is a secret too, as a
    # report has it.
    pytest.param(
        {"headers": [("Content-Type", "application/json")], "body": TextData('{"headers": {"Cookie": "s3cret-c", "Set-Cookie": "s3cret-d"}}')},
        {"body": {"json": {"headers": {"Cookie": "{{ cookie }}", "Set-Cookie": "{{ set_cookie }}"}}}},
        [("COOKIE", "JSON body member 'Cookie'"), ("SET_COOKIE", "JSON body member 'Set-Cookie'")],
        id="cookie-members",
    ),
    *(
        pytest.param(
            {"headers": [("Content-Type", "application/x-www-form-urlencoded")], "body": TextData(text)},
            {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": expected}},
            [(env, f"form field {name!r}")],
            id=f"form-{case}",
        )
        for case, text, expected, env, name in (
            # A form whose first name is an index starts as a JSON array does,
            # and curl's -d sends what a form would encode as it is typed.
            ("of-a-list", "[0].Name=ann&[0].Password=s3cret-pw", "[0].Name=ann&[0].Password={{ quote(v_0_password) }}", "V_0_PASSWORD", "[0].Password"),
            ("of-a-list-as-typed", '[a][b]=x y&[a][pwd]=s3cret^"pw', "[a][b]=x y&[a][pwd]={{ quote(a_pwd) }}", "A_PWD", "[a][pwd]"),
            ("named-beside", "key=DB_PASSWORD&value=s3cret-v&masked=true", "key=DB_PASSWORD&value={{ quote(db_password) }}&masked=true", "DB_PASSWORD", "DB_PASSWORD"),
            ("cookie", "cookie=s3cret-c&a=1", "cookie={{ quote(cookie) }}&a=1", "COOKIE", "cookie"),
        )
    ),
    pytest.param(
        {"body": PartsData((Part("value", value="s3cret-v"), Part("key", value="DB_PASSWORD"), Part("cookie", content="s3cret-c", filename="c.txt")))},
        {"body": {"multipart": {"fields": {"value": "{{ db_password }}", "key": "DB_PASSWORD"}, "files": {"cookie": {"content": "{{ cookie }}", "filename": "c.txt"}}}}},
        [("DB_PASSWORD", "multipart field 'DB_PASSWORD'"), ("COOKIE", "multipart part 'cookie'")],
        id="multipart-named-beside",
    ),
    # Names no redaction list holds, but whose words say what they are: a
    # vendor's header, a camelCase member, a nested form field. The URL of a
    # Referer is read by the same names.
    pytest.param(
        {
            "url": "https://x.test/a?X-Amz-Signature=s3cret-s&page=1",
            "headers": [("Private-Token", "s3cret-p"), ("Referer", "https://app.test/cb?accessToken=s3cret-a"), ("Content-Type", "application/json")],
            "body": TextData('{"refreshToken": "s3cret-r", "user": {"newPassword": "s3cret-n", "otp": 834211}, "nextPageToken": "p2"}'),
        },
        {
            "url": "/a?X-Amz-Signature={{ quote(x_amz_signature) }}&page=1",
            "headers": {"Private-Token": "{{ private_token }}", "Referer": "{{ referer }}"},
            "body": {"json": {"refreshToken": "{{ refreshtoken }}", "user": {"newPassword": "{{ newpassword }}", "otp": "{{ json_loads(otp) }}"}, "nextPageToken": "p2"}},
        },
        [
            ("X_AMZ_SIGNATURE", "query parameter 'X-Amz-Signature'"),
            ("PRIVATE_TOKEN", "the Private-Token header"),
            ("REFERER", "the Referer header, whose URL holds a credential"),
            ("REFRESHTOKEN", "JSON body member 'refreshToken'"),
            ("NEWPASSWORD", "JSON body member 'newPassword'"),
            ("OTP", "JSON body member 'otp'"),
        ],
        id="unlisted-names",
    ),
]


@pytest.mark.parametrize(("fields", "expected", "placeholders"), SECRETS)
def test_secrets_become_placeholders(fields, expected, placeholders):
    """Each secret is a ``vars`` entry reading an environment variable, and
    the request refers to it; the value itself is nowhere."""
    result = build_scenario([RecordedRequest(**{"method": "GET", "url": "https://x.test/a", **fields})], description="t")
    assert _valid(result.scenario)
    stage_request = result.scenario["stages"][0]["request"]
    assert {key: value for key, value in stage_request.items() if key != "method" and (key, value) != ("url", "/a")} == expected
    assert [(entry.env, entry.what) for entry in result.placeholders] == placeholders
    assert result.scenario["substitutions"] == [{"vars": {entry.var: f"{{{{ env('{entry.env}') }}}}" for entry in result.placeholders}}]
    assert "s3cret" not in json.dumps(result.scenario)


UNSET = [
    pytest.param(RecordedRequest("GET", "https://x.test/a?access_token=s3cret&page=1"), id="query-parameter"),
    pytest.param(RecordedRequest("GET", "https://x.test/a?password=s3cret&a=1&a=2&b=1"), id="query-parameter-kept-in-url"),
    pytest.param(
        RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "application/x-www-form-urlencoded")], body=TextData("a=1&password=s3cret")),
        id="form-field",
    ),
    pytest.param(RecordedRequest("GET", "https://x.test/a", headers=[("X-API-Key", "s3cret")]), id="header"),
    pytest.param(RecordedRequest("GET", "https://x.test/a", cookies=[("sid", "s3cret")]), id="cookie"),
    pytest.param(RecordedRequest("GET", "https://x.test/a", bearer="s3cret"), id="bearer"),
    pytest.param(RecordedRequest("GET", "https://x.test/a", user=("ann", "s3cret")), id="password"),
    pytest.param(RecordedRequest("POST", "https://x.test/a", body=PartsData((Part("password", value="s3cret"),))), id="multipart-field"),
    pytest.param(RecordedRequest("POST", "https://x.test/a", body=PartsData((Part("password", value="s3cret", content_type="text/plain"),))), id="multipart-typed-field"),
    pytest.param(RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "application/json")], body=TextData('{"token": 5}')), id="json-number"),
]


@pytest.mark.parametrize("recorded", UNSET)
def test_an_unset_placeholder_sends_nothing(recorded, monkeypatch):
    """A placeholder whose environment variable is unset fails the request
    rather than send it without its secret: a params value or form field
    would be sent empty, so a query or form holding one is its text, the
    placeholder a quote() that null fails."""
    result = build_scenario([recorded], description="t")
    [placeholder] = result.placeholders
    monkeypatch.delenv(placeholder.env, raising=False)
    with pytest.raises((TemplatesError, ValidationError)):
        sent_requests(result.scenario)
    # Set, it is sent (a JSON number's is read as JSON).
    monkeypatch.setenv(placeholder.env, "5")
    assert len(sent_requests(result.scenario)) == 1


@pytest.mark.parametrize("content_type", ["application/json", "application/x-amz-json-1.1", "text/plain", "application/x-www-form-urlencoded"])
@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"password":"s3cret",  "n": 1.50, "n": 2E+3, "token": 5}\n', id="repeated-member"),
        pytest.param('\t[ {"password": "s3cret"}, "\\u00e9\\/", "{{ x }}", "}}{{", {"a": {"token": -0.5}} ]', id="spelling-and-braces"),
    ],
)
def test_json_kept_as_text_is_sent_as_recorded(text, content_type, monkeypatch):
    """The placeholders filled in, the body goes out byte for byte: a
    repeated member twice, a number and an escape as they were spelled."""
    result = build_scenario([RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", content_type)], body=TextData(text))], description="t")
    assert "s3cret" not in json.dumps(result.scenario)
    for placeholder, value in zip(result.placeholders, ["s3cret", "5" if "2E+3" in text else "-0.5"], strict=True):
        monkeypatch.setenv(placeholder.env, value)
    [sent] = sent_requests(result.scenario)
    if "json" not in result.scenario["stages"][0]["request"]["body"]:
        assert sent.content.decode() == text
    else:
        assert json.loads(sent.content) == json.loads(text)


def test_a_query_goes_by_its_own_names():
    """A URL's parameters are judged as a report judges them: ``cookie`` is
    no secret there, nor does ``value`` take a name from beside it."""
    assert _request(url="https://x.test/a?cookie=accept&key=token&value=x") == {"url": "/a", "params": {"cookie": "accept", "key": "token", "value": "x"}}


def test_one_secret_under_two_spellings_is_one_variable():
    """A key sent as ``X-Api-Key`` and again as ``x_api_key`` is set once."""
    requests = [RecordedRequest("GET", "https://x.test/a", headers=[(name, "s1")]) for name in ("X-Api-Key", "x_api_key")]
    result = build_scenario(requests, description="t")
    assert [entry.var for entry in result.placeholders] == ["x_api_key"]
    assert [list(stage["request"]["headers"].values()) for stage in result.scenario["stages"]] == [["{{ x_api_key }}"]] * 2


def test_url_userinfo_without_either_holds_no_secret():
    """``https://@host`` sends Basic credentials with both empty: nothing to hide."""
    result = build_scenario([RecordedRequest("GET", "https://@x.test/a")], description="t")
    assert result.scenario["stages"][0]["request"]["auth"] == {"basic": {"username": "", "password": ""}}
    assert result.placeholders == []


@pytest.mark.parametrize(
    "recorded",
    [
        pytest.param(RecordedRequest("GET", "https://x.test/a?q={{x&token=s3cret"), id="query"),
        pytest.param(RecordedRequest("GET", "https://x.test/a{{b?token=s3cret"), id="path-before-query"),
        pytest.param(
            RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "application/x-www-form-urlencoded")], body=TextData("q={{x&password=s3cret")),
            id="form-text",
        ),
        pytest.param(
            RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "application/json")], body=TextData('{"$ref": "x", "note": "{{", "password": "s3cret"}')),
            id="json-text",
        ),
        # A `}}` after the placeholder closes no escape before it: an
        # object's end, or text of the JSON's own.
        pytest.param(
            RecordedRequest(
                "POST", "https://x.test/a", headers=[("Content-Type", "application/json")], body=TextData('{"$ref": "#/x", "note": "{{", "creds": {"password": "s3cret"}}')
            ),
            id="json-text-nested",
        ),
        pytest.param(
            RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "application/json")], body=TextData('{"$ref":"x","note":"{{","password":"s3cret","z":"}}"}')),
            id="json-text-closing-braces-after",
        ),
        # A repeated header's values are one field, a placeholder among them.
        pytest.param(
            RecordedRequest("GET", "https://x.test/a", headers=[("Referer", "https://r.test/{{x"), ("Referer", "https://r.test/?access_token=s3cret")]),
            id="repeated-header",
        ),
    ],
)
def test_recorded_braces_leave_a_placeholder_after_them_a_template(recorded, monkeypatch):
    """A recorded ``{{`` that no ``}}`` follows, escaped, would cover the
    text after it up to a placeholder's own ``}}``, which would then be
    sent as its text and the secret never: the request sent is the one
    recorded, the secret filled in."""
    result = build_scenario([recorded], description="t")
    [placeholder] = result.placeholders
    monkeypatch.setenv(placeholder.env, "s3cret")
    [sent] = sent_requests(result.scenario)
    assert "s3cret" not in json.dumps(result.scenario)
    sent_text = unquote(str(sent.url)) + sent.content.decode() + ", ".join(sent.headers.get_list("referer"))
    # The placeholder rendered, not sent as its text; the secret sent.
    assert not any(written in sent_text for written in ("quote(", "json_dumps(", "{{ referer }}"))
    assert "s3cret" in sent_text
    if isinstance(recorded.body, TextData) and "json" in recorded.headers[0][1]:
        assert json.loads(sent.content) == json.loads(recorded.body.text)


def test_recorded_text_keeps_its_whitespace():
    """Text a placeholder does not follow is escaped as it is: a form body
    that is whitespace and braces is sent exactly."""
    form = [("Content-Type", "application/x-www-form-urlencoded")]
    for text in (" {{", "{{ ", "\t{{"):
        result = build_scenario([RecordedRequest("POST", "https://x.test/a", headers=form, body=TextData(text))], description="t")
        [sent] = sent_requests(result.scenario)
        assert sent.content == text.encode()


def test_secret_base64_part_is_sent_as_recorded(monkeypatch):
    """The placeholder for a secret part recorded as bytes holds them
    base64-encoded: set to the recorded base64, the part sends the bytes it
    was recorded with; unset, the request fails rather than go without it."""
    secret = b"\xffs3cret-pw"
    recorded = RecordedRequest("POST", "https://x.test/a", body=PartsData((Part("password", base64=base64.b64encode(secret).decode(), filename="p.bin"),)))
    result = build_scenario([recorded], description="t")
    [placeholder] = result.placeholders
    assert base64.b64encode(secret).decode() not in json.dumps(result.scenario)
    monkeypatch.delenv(placeholder.env, raising=False)
    with pytest.raises((TemplatesError, ValidationError)):
        sent_requests(result.scenario)
    monkeypatch.setenv(placeholder.env, base64.b64encode(secret).decode())
    [request] = sent_requests(result.scenario)
    assert secret in request.content


def test_multipart_recorded_as_bytes_is_taken_apart():
    """A multipart body with a part that is no text is recorded whole as
    base64: its fields are judged as a text body's are, a secret one a
    placeholder, and the part that is no text kept as base64."""
    content = (
        b'--b0undary\r\nContent-Disposition: form-data; name="password"\r\n\r\ns3cret\r\n'
        b'--b0undary\r\nContent-Disposition: form-data; name="avatar"; filename="a.bin"\r\nContent-Type: application/octet-stream\r\n\r\n\x00\xff\xfe\r\n'
        b"--b0undary--\r\n"
    )
    recorded = RecordedRequest(
        "POST", "https://x.test/a", headers=[("Content-Type", "multipart/form-data; boundary=b0undary")], body=Base64Data(base64.b64encode(content).decode())
    )
    result = build_scenario([recorded], description="t")
    assert result.scenario["stages"][0]["request"]["body"] == {
        "multipart": {
            "fields": {"password": "{{ password }}"},
            "files": {"avatar": {"base64": base64.b64encode(b"\x00\xff\xfe").decode(), "filename": "a.bin", "content_type": "application/octet-stream"}},
        }
    }
    # Base64 that is no multipart body, or no base64, is sent as it is.
    for data in (base64.b64encode(b"not multipart").decode(), "not base64!"):
        body = build_scenario([RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "multipart/form-data; boundary=b")], body=Base64Data(data))], description="t")
        assert body.scenario["stages"][0]["request"]["body"] == {"base64": data}


def test_multipart_with_half_a_character_is_taken_apart():
    """A HAR file's JSON can hold half of a surrogate pair, which is no text:
    the part it is in is sent as bytes, and the others are read."""
    text = '--b\r\nContent-Disposition: form-data; name="a"\r\n\r\nx\ud800\r\n--b\r\nContent-Disposition: form-data; name="password"\r\n\r\ns3cret\r\n--b--\r\n'
    recorded = RecordedRequest("POST", "https://x.test/a", headers=[("Content-Type", "multipart/form-data; boundary=b")], body=TextData(text))
    result = build_scenario([recorded], description="t")
    assert result.scenario["stages"][0]["request"]["body"] == {
        "multipart": {"fields": {"password": "{{ password }}"}, "files": {"a": {"base64": base64.b64encode(b"x\xed\xa0\x80").decode(), "filename": ""}}}
    }


def test_redacted_url_header_is_a_placeholder():
    """A report shows a Referer's credential as ``[REDACTED]``, which stands
    for the value it hid: a placeholder, never sent as written."""
    result = build_scenario([RecordedRequest("GET", "https://x.test/a", headers=[("Referer", "https://app.test/cb?token=[REDACTED]")])], description="t")
    assert result.scenario["stages"][0]["request"]["headers"] == {"Referer": "{{ referer }}"}


def test_secrets_in_text_render_as_recorded(monkeypatch):
    """Where recorded text is kept as written (a query params would not send
    as it was, a form or JSON body a mapping would not), its secrets are
    placeholders inside it, which render, once filled in, to the request
    recorded: a query parameter and form field URL-encoded, a JSON member as
    JSON."""
    monkeypatch.setenv("ACCESS_TOKEN", "t/ok en")
    monkeypatch.setenv("PASSWORD", 'p"w')
    monkeypatch.setenv("TOKEN", "12")
    recorded = [
        RecordedRequest("GET", "https://x.test/a?access_token=t%2Fok+en&q=caf%E9"),
        RecordedRequest("POST", "https://x.test/f", headers=[("Content-Type", "application/x-www-form-urlencoded")], body=TextData("a=1&password=p%22w&a=2")),
        RecordedRequest(
            "POST", "https://x.test/j", headers=[("Content-Type", "application/json")], body=TextData('{"$ref": "#/x", "password": "p\\"w", "token": 12, "nul": "\\u0000"}')
        ),
    ]
    result = build_scenario(recorded, description="t")
    assert "p%22w" not in json.dumps(result.scenario)
    query, form, body = sent_requests(result.scenario)
    assert query.url.query == b"access_token=t%2Fok%20en&q=caf%E9"
    assert form.content == b"a=1&password=p%22w&a=2"
    # (A string holding a NUL, which the placeholders' own markers are made of.)
    assert json.loads(body.content) == {"$ref": "#/x", "password": 'p"w', "token": 12, "nul": "\x00"}


def test_one_secret_is_one_placeholder():
    """The same value under the same name is one placeholder, whatever stages
    send it; another value under that name is another."""
    result = build_scenario(
        [
            RecordedRequest("GET", "https://x.test/a", cookies=[("sid", "1")]),
            RecordedRequest("GET", "https://x.test/b", cookies=[("sid", "1")]),
            RecordedRequest("GET", "https://x.test/c", cookies=[("sid", "2")]),
        ],
        description="t",
    )
    assert [(entry.var, entry.stages) for entry in result.placeholders] == [("cookie", ["get_a", "get_b"]), ("cookie_2", ["get_c"])]


def test_redacted_values_are_placeholders_of_their_own():
    """A redacted source hides every secret as `[REDACTED]`: one placeholder
    per name, never one for all of them."""
    result = build_scenario([RecordedRequest("GET", "https://x.test/a?token=[REDACTED]", headers=[("X-API-Key", "[REDACTED]"), ("Authorization", "[REDACTED]")])], description="t")
    assert [entry.var for entry in result.placeholders] == ["token", "x_api_key", "authorization"]


def _text(text: str, content_type: str) -> dict[str, Any]:
    return {"method": "POST", "headers": [("Content-Type", content_type)], "body": TextData(text)}


_HTML = '<a href="https://a.test/">x</a> [REDACTED]'
_JSON = "application/json"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        pytest.param({"headers": [("X-Session", "[REDACTED]")]}, {"headers": {"X-Session": "{{ x_session }}"}}, id="header"),
        pytest.param({"headers": [("Referer", "https://app.test/cb?state=[REDACTED]")]}, {"headers": {"Referer": "{{ referer }}"}}, id="url-header"),
        pytest.param({"headers": [("X-Next", "https://app.test/cb?state=[REDACTED]")]}, {"headers": {"X-Next": "{{ x_next }}"}}, id="header-holding-a-url"),
        pytest.param({"url": "https://x.test/a?state=[REDACTED]&page=2"}, {"url": "/a?state={{ quote(state) }}&page=2"}, id="url-parameter"),
        pytest.param(_text('{"access": "[REDACTED]", "id": 1}', _JSON), {"body": {"json": {"access": "{{ access }}", "id": 1}}}, id="json-member"),
        pytest.param(_text('{"codes": ["[REDACTED]"]}', _JSON), {"body": {"json": {"codes": ["{{ codes }}"]}}}, id="json-list"),
        pytest.param(_text('{"callback": "https://a.test/r?token=[REDACTED]"}', _JSON), {"body": {"json": {"callback": "{{ callback }}"}}}, id="json-url"),
        pytest.param(_text('"[REDACTED]"', _JSON), {"body": {"json": "{{ body }}"}}, id="json-root"),
        pytest.param(_text("code=[REDACTED]", "application/x-www-form-urlencoded"), {"body": {"text": "code={{ quote(code) }}"}}, id="form-field"),
        pytest.param({"method": "POST", "body": PartsData((Part("code", value="[REDACTED]"),))}, {"body": {"multipart": {"fields": {"code": "{{ code }}"}}}}, id="multipart-field"),
        pytest.param(_text("[REDACTED]", "text/plain"), {"body": {"text": "{{ body }}"}}, id="whole-text"),
        pytest.param(_text("[REDACTED]", "application/x-www-form-urlencoded"), {"body": {"text": "{{ body }}"}}, id="whole-form"),
        # A body whose text is JSON is judged value by value, whatever its type.
        pytest.param(_text('{"access": "[REDACTED]"}', "application/x-amz-json-1.1"), {"body": {"text": '{"access": {{ json_dumps(access) }}}'}}, id="json-by-another-type"),
        pytest.param(_text('{"x": "[REDACTED] "}', "text/plain"), {"body": {"text": '{"x": "[REDACTED] "}'}}, id="json-by-another-type-hiding-nothing"),
        pytest.param(_text('"[REDACTED]"', "text/plain"), {"body": {"text": "{{ json_dumps(body) }}"}}, id="json-root-by-another-type"),
        # A text around it is a text: what it hides is nowhere to be sent.
        pytest.param(_text("see [REDACTED]", "text/plain"), {"body": {"text": "see [REDACTED]"}}, id="inside-a-text"),
        pytest.param(_text(_HTML, "text/html"), {"body": {"text": _HTML}}, id="inside-html"),
    ],
)
def test_a_hidden_value_is_a_placeholder_whatever_its_name(fields, expected):
    """A report or a HAR file hides more than the import would by name (a
    JWT, a labelled value): the text it left is no value to send."""
    request = _request(**fields)
    assert {key: request.get(key) for key in expected} == expected


def test_a_hidden_body_is_named_as_one():
    result = build_scenario(
        [RecordedRequest("POST", "https://x.test/a", **{key: value for key, value in _text('"[REDACTED]"', _JSON).items() if key != "method"})], description="t"
    )
    assert [(entry.env, entry.what) for entry in result.placeholders] == [("BODY", "the JSON body")]


_LONG_WORD = "accountSecuritySettingsPersonalAccessManagementUserDefined"
_LONG = "ctl00$MainContent$ChangeUserPassword$ChangePasswordContainerID"


@pytest.mark.parametrize(
    ("fields", "placeholders"),
    [
        # An ASP.NET page's names say what they hold last.
        pytest.param(
            {"method": "POST", "body": PartsData((Part(f"{_LONG}$CurrentPassword", value="s1"), Part(f"{_LONG}$NewPassword", value="s2")))},
            [
                ("changeuserpassword_changepasswordcontainerid_currentpassword", "multipart field ...'$ChangeUserPassword$ChangePasswordContainerID$CurrentPassword'"),
                ("changeuserpassword_changepasswordcontainerid_newpassword", "multipart field ...'$ChangeUserPassword$ChangePasswordContainerID$NewPassword'"),
            ],
            id="field",
        ),
        # What is beside a `value` can be a text of any length.
        pytest.param(
            _text(json.dumps({"name": "x" * 80 + " " + "y" * 80 + "password", "value": "s1"}), _JSON),
            [("y" * 52 + "password", "JSON body member ...'" + "y" * 52 + "password'")],
            id="one-long-word",
        ),
        # The word that says it is itself longer than the cut.
        pytest.param(
            {"method": "POST", "body": PartsData((Part(f"user[{_LONG_WORD}CurrentPassword]", value="s1"), Part(f"user[{_LONG_WORD}NewPassword]", value="s2")))},
            [
                ("tysettingspersonalaccessmanagementuserdefinedcurrentpassword", "multipart field ...'ySettingsPersonalAccessManagementUserDefinedCurrentPassword]'"),
                ("curitysettingspersonalaccessmanagementuserdefinednewpassword", "multipart field ...'uritySettingsPersonalAccessManagementUserDefinedNewPassword]'"),
            ],
            id="long-word-in-brackets",
        ),
        # Punctuation or a number after it says nothing.
        pytest.param(
            _text(json.dumps({"0" * 64 + "Password[]": "s1", "1" * 64 + "Password_1": "s2"}), _JSON),
            [
                ("v_" + "0" * 52 + "password", "JSON body member ...'" + "0" * 50 + "Password[]'"),
                ("v_" + "1" * 50 + "password_1", "JSON body member ...'" + "1" * 50 + "Password_1'"),
            ],
            id="number-after-a-long-word",
        ),
        # A variable's name takes the ASCII words, wherever they are.
        pytest.param(
            _text(json.dumps({"name": "Password (введите пароль, который вы получили по почте при регистрации)", "value": "s1"}), _JSON),
            [("password", "JSON body member ...' пароль, который вы получили по почте при регистрации)'")],
            id="another-alphabet",
        ),
        # Two names that end alike are two secrets, though a report hid what
        # they hold alike.
        pytest.param(
            {"method": "POST", "body": PartsData((Part(f"a$Login$Password${_LONG}$Password", value="[REDACTED]"), Part(f"b$Login$Password${_LONG}$Password", value="[REDACTED]")))},
            [
                ("changeuserpassword_changepasswordcontainerid_password", "multipart field ...'$ChangeUserPassword$ChangePasswordContainerID$Password'"),
                ("changeuserpassword_changepasswordcontainerid_password_2", "multipart field ...'$ChangeUserPassword$ChangePasswordContainerID$Password'"),
            ],
            id="names-ending-alike",
        ),
    ],
)
def test_a_long_name_is_cut_to_its_end(fields, placeholders):
    """The end of a name is what says which secret it is: a placeholder is
    named after that, from a word on, and its note quotes it."""
    result = build_scenario([RecordedRequest(**{"url": "https://x.test/a", **fields})], description="t")
    assert [(entry.var, entry.what) for entry in result.placeholders] == placeholders
    assert _valid(result.scenario)


@pytest.mark.parametrize(
    ("name", "var"),
    [
        pytest.param("X-Api-Key", "x_api_key", id="words"),
        # Never a keyword, a built-in or `response`, which a template would
        # read as the engine's own.
        pytest.param("type", "type_value", id="soft-keyword"),
        pytest.param("class", "class_value", id="keyword"),
        pytest.param("str", "str_value", id="built-in"),
        # The shell sets PWD and OLDPWD to directories: a placeholder reading
        # one would send the path as the password.
        pytest.param("pwd", "pwd_value", id="shell-variable"),
        pytest.param("oldPwd", "oldpwd_value", id="shell-variable-old"),
        pytest.param("response", "response_value", id="response"),
        pytest.param("2fa", "v_2fa", id="leading-digit"),
        pytest.param("---", "secret", id="no-word"),
    ],
)
def test_placeholder_names(name, var):
    """A placeholder is named after what it stands for, as a variable a
    template can read; its environment variable is that name uppercased."""
    result = build_scenario([RecordedRequest("GET", f"https://x.test/a?{name}=v")], description="t", redaction=Redaction(query_params=[name]))
    assert [(entry.var, entry.env) for entry in result.placeholders] == [(var, var.upper())]


@pytest.mark.parametrize(
    ("name", "secret"),
    [
        *(
            (name, True)
            for name in (
                *(
                    "X-Admin-Token",
                    "garminToken",
                    "X-Statuspage-Token",
                    "adminToken",
                    "async_token",
                    "X-Vault-Token",
                    "X-Amz-Security-Token",
                    "X-Access-Token",
                    "X-Session-Token",
                    "X-CSRF-Token",
                    "X-XSRF-TOKEN",
                    "csrfmiddlewaretoken",
                    "__RequestVerificationToken",
                ),
                *("X-Client-Secret", "clientSecret", "secret", "secret_key", "awsSecretAccessKey", "private_key", "accessKey", "X-Auth-Key"),
                *("x-goog-api-key", "Ocp-Apim-Subscription-Key", "X-RapidAPI-Key", "X-MBX-APIKEY", "apikey", "APIKey", "DD-APPLICATION-KEY", "X-Functions-Key"),
                *("accessToken", "idToken", "x-api-token", "tokenValue", "jwt", "id_jwt", "client_assertion", "credentials", "sig", "X-Hub-Signature-256"),
                *("currentPassword", "password_confirmation", "passwordConfirm", "password2", "api_keys", "user[password]", "passwd", "pwd", "pass", "passphrase", "passcode"),
            )
        ),
        *(
            (name, False)
            for name in (
                # A place in a list of results, or a count.
                *(
                    "nextPageToken",
                    "page_token",
                    "NextToken",
                    "continuationToken",
                    "pagination_token",
                    "nextSyncToken",
                    "$skiptoken",
                    "$deltatoken",
                    "nextpagetoken",
                    "x-next-token",
                ),
                *("max_tokens", "maxToken", "minToken", "tokens"),
                # What is said about a secret, not the secret.
                *(
                    "token_type",
                    "tokenExpiry",
                    "password_hint",
                    "secretName",
                    "X-Amz-SignedHeaders",
                    "signature_version",
                    "accessKeyId",
                    "credential_id",
                    "assertions",
                    "signatures",
                ),
                # Other keys, and words that merely end alike.
                *("key", "public_key", "Idempotency-Key", "Sec-WebSocket-Key", "sort_key", "monkey", "bypass", "design", "laptop", "code", "email"),
            )
        ),
    ],
)
def test_names_that_say_secret(name, secret):
    """A name's own words tell a secret no redaction list names, however it
    is cased or joined; what is said about one, and a page's token, stay as
    recorded."""
    result = build_scenario([RecordedRequest("GET", f"https://x.test/a?{name}=v")], description="t")
    assert [entry.what for entry in result.placeholders] == ([f"query parameter {name!r}"] if secret else [])


def test_secrets_are_judged_by_name_alone():
    """A report shows `true` under a secret's name and hides a JWT under any:
    the import does neither. A recorded header it left out so far it still
    leaves out, and what a value looks like makes no variable to set. A token
    that marks a place (``nextForwardToken``) is copied."""
    jwt = "eyJhbGciOiJI.eyJzdWIi.sig"
    request = _request(url="https://x.test/a?nextForwardToken=p2", headers=[("X-Auth-Token", "true"), ("X-Session", jwt)])
    assert (request["params"], request["headers"]) == ({"nextForwardToken": "p2"}, {"X-Auth-Token": "{{ x_auth_token }}", "X-Session": jwt})


@pytest.mark.parametrize(
    "text",
    [
        pytest.param('{"callback":"https://app.test/cb?token=t1"}', id="json"),
        pytest.param('{"a":1,"a":"https://app.test/cb?a=1&token=t1"}', id="json-with-a-duplicate-member"),
        pytest.param('<req><auth token="t1"/></req>', id="xml"),
    ],
)
def test_a_body_that_is_no_form_is_sent_as_recorded(text):
    """curl's -d sends any text under the form type. Read as fields, text with
    a `token=` in it had all that follows taken for the value, its quotes and
    braces URL-encoded as it was sent."""
    form = [("Content-Type", "application/x-www-form-urlencoded")]
    result = build_scenario([RecordedRequest("POST", "https://x.test/a", headers=form, body=TextData(text))], description="t")
    assert result.scenario["stages"][0]["request"]["body"] == {"text": text}


# --- reference keys ---


def test_json_body_with_a_reference_key_is_text():
    """A member named ``$ref`` (a JSON Schema, a Mongo DBRef) would be read
    as a reference by the file's loader: the body is the text it was, its
    Content-Type kept, and a note says why."""
    text = '{"properties": {"a": {"$ref": "#/definitions/a"}}, "definitions": {"a": {"type": "string"}}, "x": "{{y}}"}'
    result = build_scenario([RecordedRequest("POST", "https://x.test/schemas", headers=[("Content-Type", "application/json")], body=TextData(text))], description="t")
    request = result.scenario["stages"][0]["request"]
    assert request["body"] == {"text": text.replace("{{y}}", "\\{{y}}")}
    assert request["headers"] == {"Content-Type": "application/json"}
    assert result.notes == [
        "Stage 'post_schemas': its JSON body is written as text: a json body could not hold its member '$ref', which the scenario file would read as a reference"
    ]
    # The file, read back as collection reads it, sends what was recorded.
    [sent] = sent_requests(result.scenario)
    assert sent.content == text.encode()


@pytest.mark.parametrize("key", ["$ref", "$include", "$merge"])
def test_reference_keys_never_reach_a_mapping(key, tmp_path):
    """Wherever a recorded name becomes a key of the scenario, one the
    file's loader would resolve is kept out: the file passes ``validate``,
    and sends what was recorded (a multipart part of that name, which no
    form can carry, is left out, with a note)."""
    requests = [
        RecordedRequest("GET", f"https://x.test/a?{key}=x.json&b=1", headers=[(key, "v")]),
        RecordedRequest("POST", "https://x.test/f", headers=[("Content-Type", "application/x-www-form-urlencoded")], body=TextData(f"{key}=x.json")),
        RecordedRequest("POST", "https://x.test/j", headers=[("Content-Type", "application/json")], body=TextData(json.dumps({"a": [{key: "x.json"}]}))),
        RecordedRequest("POST", "https://x.test/m", body=PartsData((Part(key, value="x.json"), Part("b", value="1")))),
    ]
    result = build_scenario(requests, description="t")
    assert _valid(result.scenario)
    query, form, body, multipart = sent_requests(result.scenario, tmp_path)
    assert query.url.query == f"{key}=x.json&b=1".encode()
    assert query.headers[key] == "v"
    assert form.content == f"{key}=x.json".encode()
    assert json.loads(body.content) == {"a": [{key: "x.json"}]}
    assert f'name="{key}"'.encode() not in multipart.content
    assert result.notes[-1] == f"Stage 'post_m': left out the multipart part named {key!r}, which the scenario file would read as a reference ($ref, $include, $merge)"


def test_header_named_as_a_reference_key_changes_case():
    """A header's name says nothing by its case: ``$ref`` is written ``$Ref``."""
    assert _request(headers=[("$ref", "1"), ("$merge", "2")]) == {"url": "/a", "headers": {"$Ref": "1", "$Merge": "2"}}


# --- stage names ---


def test_stage_names_are_unique():
    scenario = _scenario(
        RecordedRequest("GET", "https://x.test/users/42"),
        RecordedRequest("GET", "https://x.test/users/42"),
        RecordedRequest("GET", "https://x.test/users/42"),
        RecordedRequest("GET", "https://x.test/"),
        RecordedRequest("PROPFIND", "https://x.test/caf%C3%A9/a.b-c"),
        RecordedRequest("GET", "https://x.test/" + "segment/" * 20),
    )
    assert [stage["name"] for stage in scenario["stages"]] == [
        "get_users_42",
        "get_users_42_2",
        "get_users_42_3",
        "get_root",
        "propfind_caf_a_b_c",
        "get_segment_segment_segment_segment_segment_segment_segment",
    ]


def test_stage_names_skip_names_taken():
    """A name the numbering would give that another request already has
    (``/a/2`` is ``get_a_2``) is skipped."""
    scenario = _scenario(*(RecordedRequest("GET", f"https://x.test{path}") for path in ["/a", "/a/2", "/a", "/a", "/a/2"]))
    assert [stage["name"] for stage in scenario["stages"]] == ["get_a", "get_a_2", "get_a_3", "get_a_4", "get_a_2_2"]


def test_repeated_requests_build_in_linear_time():
    """A page polling one URL thousands of times: each repeat finds its
    stage name, and its placeholder's, at once, not by counting up through
    the names taken (which took seconds at 8000 requests)."""
    requests = [RecordedRequest("GET", f"https://x.test/poll?access_token=t{number}") for number in range(20_000)]
    result = build_scenario(requests, description="t")
    assert result.scenario["stages"][-1]["name"] == "get_poll_20000"
    assert result.placeholders[-1].var == "access_token_20000"


# --- bodies ---


@pytest.mark.parametrize(
    ("content_type", "body", "expected"),
    [
        # The body form sets this very type: the header goes without saying.
        pytest.param("application/json", TextData('{"a": [1, "{{x}}"]}'), {"body": {"json": {"a": [1, "\\{{x}}"]}}}, id="json"),
        pytest.param(
            "application/json; charset=utf-8", TextData("[1]"), {"headers": {"Content-Type": "application/json; charset=utf-8"}, "body": {"json": [1]}}, id="json-charset"
        ),
        pytest.param("application/vnd.api+json", TextData("null"), {"headers": {"Content-Type": "application/vnd.api+json"}, "body": {"json": None}}, id="json-suffix"),
        # What would not come back as sent is text.
        pytest.param("application/json", TextData("{bad"), {"headers": {"Content-Type": "application/json"}, "body": {"text": "{bad"}}, id="json-invalid"),
        pytest.param(
            "application/json", TextData('{"a": 1, "a": 2}'), {"headers": {"Content-Type": "application/json"}, "body": {"text": '{"a": 1, "a": 2}'}}, id="json-duplicate-member"
        ),
        pytest.param("application/json", TextData("[NaN]"), {"headers": {"Content-Type": "application/json"}, "body": {"text": "[NaN]"}}, id="json-nan"),
        # Too large for a float: infinity, which httpx would refuse to send.
        pytest.param("application/json", TextData('{"n": 1e400}'), {"headers": {"Content-Type": "application/json"}, "body": {"text": '{"n": 1e400}'}}, id="json-out-of-range"),
        pytest.param("application/x-www-form-urlencoded", TextData("a=1&a=2&b=x+y&c="), {"body": {"form": {"a": ["1", "2"], "b": "x y", "c": ""}}}, id="form"),
        # curl's -d sends a space as typed, which a server reads as one.
        pytest.param("application/x-www-form-urlencoded", TextData("scope=read write"), {"body": {"form": {"scope": "read write"}}}, id="form-space"),
        # What a form body would not send as it was is the text it was, its
        # secrets placeholders there: a repeated name apart from its first,
        # a name the file's loader would read as a reference.
        pytest.param(
            "application/x-www-form-urlencoded",
            TextData("a=1&b={{x}}&a=2&password=s3cret+pw"),
            {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": "a=1&b=\\{{x}}&a=2&password={{ quote(password) }}"}},
            id="form-interleaved",
        ),
        pytest.param(
            "application/x-www-form-urlencoded",
            TextData("$merge=a.json"),
            {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": "$merge=a.json"}},
            id="form-reference-key",
        ),
        # JSON sent with curl's default form type is no form.
        pytest.param(
            "application/x-www-form-urlencoded",
            TextData('{"a": "b=c"}'),
            {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": '{"a": "b=c"}'}},
            id="form-not-a-form",
        ),
        pytest.param("application/x-www-form-urlencoded", TextData(""), {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": ""}}, id="form-empty"),
        pytest.param(
            "application/x-www-form-urlencoded",
            TextData("a=1&&b"),
            {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": "a=1&&b"}},
            id="form-empty-piece",
        ),
        # Nested deeper than the import walks: sent as the text it is.
        pytest.param(
            "application/json",
            TextData(TOO_DEEP_TO_WALK.decode()),
            {"headers": {"Content-Type": "application/json"}, "body": {"text": TOO_DEEP_TO_WALK.decode()}},
            id="json-too-deep",
        ),
        # Half of a surrogate pair is text as JSON spells it, and none in the
        # scenario file: sent as it was spelled, a secret beside it hidden.
        pytest.param(
            "application/json",
            TextData(r'{"title": "nice \ud83d", "password": "s3cret"}'),
            {"headers": {"Content-Type": "application/json"}, "body": {"text": r'{"title": "nice \ud83d", "password": {{ json_dumps(password) }}}'}},
            id="json-with-half-a-character",
        ),
        pytest.param("application/json", TextData(r'{"title": "nice \ud83d\ude00"}'), {"body": {"json": {"title": "nice \U0001f600"}}}, id="json-with-a-spelled-character"),
        # What `curl -d` sends of a text that starts as a list's form does.
        pytest.param(
            "application/x-www-form-urlencoded",
            TextData("[docs](http://x/?a=b)"),
            {"headers": {"Content-Type": "application/x-www-form-urlencoded"}, "body": {"text": "[docs](http://x/?a=b)"}},
            id="text-in-brackets",
        ),
        pytest.param("text/plain", TextData("hi {{ x }}"), {"headers": {"Content-Type": "text/plain"}, "body": {"text": "hi \\{{ x }}"}}, id="text"),
        pytest.param(None, TextData("raw"), {"body": {"text": "raw"}}, id="text-untyped"),
        pytest.param(
            "multipart/form-data; boundary=zz",
            TextData('--zz\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n--zz--\r\n'),
            {"body": {"multipart": {"fields": {"a": "1"}}}},
            id="multipart-text",
        ),
        pytest.param(
            "multipart/form-data; boundary=zz",
            TextData("not multipart"),
            {"headers": {"Content-Type": "multipart/form-data; boundary=zz"}, "body": {"text": "not multipart"}},
            id="multipart-malformed",
        ),
        pytest.param("image/png", Base64Data("AAE="), {"headers": {"Content-Type": "image/png"}, "body": {"base64": "AAE="}}, id="base64"),
        pytest.param(
            "application/octet-stream",
            FileData("data/{{x}}.bin"),
            {"headers": {"Content-Type": "application/octet-stream"}, "body": {"binary": "data/\\{{x}}.bin"}},
            id="binary-file",
        ),
        pytest.param(
            "multipart/form-data",
            PartsData(
                (
                    Part("t", value="1"),
                    Part("t", value="2"),
                    Part("f", path="a.png"),
                    Part("g", path="b.txt", filename="c.txt", content_type="text/x"),
                    Part("h", path="n.txt", filename=""),
                    Part("i", value="v", content_type="text/y"),
                    Part("j", content="c", filename="j.txt"),
                    Part("k", base64="AA==", filename="k.bin"),
                    Part("f", path="d.png"),
                )
            ),
            {
                "body": {
                    "multipart": {
                        "fields": {"t": ["1", "2"]},
                        "files": {
                            "f": ["a.png", "d.png"],
                            "g": {"path": "b.txt", "filename": "c.txt", "content_type": "text/x"},
                            "h": {"path": "n.txt", "filename": ""},
                            "i": {"content": "v", "filename": "", "content_type": "text/y"},
                            "j": {"content": "c", "filename": "j.txt"},
                            "k": {"base64": "AA==", "filename": "k.bin"},
                        },
                    }
                }
            },
            id="parts",
        ),
        pytest.param("multipart/form-data", PartsData(()), {"body": {"multipart": {"fields": {}}}}, id="no-parts"),
    ],
)
def test_bodies(content_type, body, expected):
    headers = [("Content-Type", content_type)] if content_type else []
    assert _request(method="POST", headers=headers, body=body) == {"method": "POST", "url": "/a", **expected}


def test_files_read_are_listed():
    result = build_scenario(
        [
            RecordedRequest("POST", "https://x.test/a", body=FileData("body.bin")),
            RecordedRequest("POST", "https://x.test/b", body=PartsData((Part("f", path="a.png"), Part("g", path="body.bin")))),
        ],
        description="t",
    )
    assert result.files == ["body.bin", "a.png"]


def test_multipart_parts_keep_bytes_that_are_not_text():
    content = b'--zz\r\nContent-Disposition: form-data; name="f"; filename="b.bin"\r\nContent-Type: application/octet-stream\r\n\r\n\xff\x00\r\n--zz--\r\n'
    assert multipart_parts(content, "multipart/form-data; boundary=zz") == (Part("f", base64="/wA=", filename="b.bin", content_type="application/octet-stream"),)


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b'--zz\r\nContent-Disposition: attachment; name="a"\r\n\r\n1\r\n--zz--\r\n', id="not-form-data"),
        pytest.param(b"--zz\r\nContent-Disposition: form-data\r\n\r\n1\r\n--zz--\r\n", id="nameless"),
        pytest.param(b"--zz--\r\n", id="no-part"),
    ],
)
def test_multipart_parts_refuse_what_is_no_form(content):
    assert multipart_parts(content, "multipart/form-data; boundary=zz") is None


def _graphql_post(recorded: Any) -> Any:
    """What an import of one GraphQL POST of ``recorded`` writes, sends and notes."""
    result = build_scenario(
        [RecordedRequest("POST", "https://x.test/graphql", headers=[("Content-Type", "application/json")], body=TextData(json.dumps(recorded)))], description="t"
    )
    assert _valid(result.scenario)
    return result


@pytest.mark.parametrize(
    ("recorded", "graphql"),
    [
        pytest.param({"query": "query Me { me { id } }", "variables": {"id": 1}}, {"query": "query Me { me { id } }", "variables": {"id": 1}}, id="query-and-variables"),
        pytest.param(
            {"operationName": "Users", "query": "query Me { me { id } } query Users { users { id } }", "variables": {}},
            {"query": "query Me { me { id } } query Users { users { id } }", "variables": {}, "operation_name": "Users"},
            id="operation-name",
        ),
        # Written literally: a recorded {{ is escaped, and sent as recorded.
        pytest.param({"query": 'query { echo(text: "{{x}}") }', "variables": {}}, {"query": 'query { echo(text: "\\{{x}}") }', "variables": {}}, id="braces-in-a-string"),
    ],
)
def test_graphql_request_is_a_graphql_body(recorded, graphql):
    """Its query checked as the scenario loads, it sends what was recorded,
    the Content-Type the one a graphql body sets."""
    result = _graphql_post(recorded)
    request = result.scenario["stages"][0]["request"]
    assert request["body"] == {"graphql": graphql}
    assert "headers" not in request
    assert result.notes == []
    [sent] = sent_requests(result.scenario)
    assert json.loads(sent.content) == recorded
    assert sent.headers["content-type"] == "application/json"


def test_graphql_request_variables_keep_their_secrets_out(monkeypatch):
    recorded = {"query": "mutation Login($password: String!) { login(password: $password) }", "variables": {"password": "s3cret"}}
    result = _graphql_post(recorded)
    assert result.scenario["stages"][0]["request"]["body"]["graphql"]["variables"] == {"password": "{{ password }}"}
    assert [placeholder.env for placeholder in result.placeholders] == ["PASSWORD"]
    assert "s3cret" not in json.dumps(result.scenario)
    monkeypatch.setenv("PASSWORD", "s3cret")
    [sent] = sent_requests(result.scenario)
    assert json.loads(sent.content) == recorded


@pytest.mark.parametrize(
    ("recorded", "note"),
    [
        # What a graphql body would not send as recorded: it sends
        # variables always, an operationName text, and nothing else.
        pytest.param({"query": "{ me { id } }"}, None, id="no-variables"),
        pytest.param({"query": "{ me { id } }", "variables": None}, None, id="null-variables"),
        pytest.param({"query": "{ me { id } }", "variables": {}, "operationName": None}, None, id="null-operation-name"),
        pytest.param({"query": "{ me { id } }", "variables": {}, "extensions": {"persistedQuery": {"version": 1}}}, None, id="extensions"),
        pytest.param([{"query": "{ me { id } }", "variables": {}}], None, id="batch"),
        # A query the check refuses, and no GraphQL request at all, or one
        # some graphql-core versions parse and others do not: no note.
        pytest.param({"query": "SELECT * FROM users", "variables": {}}, None, id="not-graphql"),
        pytest.param({"query": "type User { id: ID }", "variables": {}}, None, id="type-definition"),
        pytest.param({"query": "{ me { } }", "variables": {}}, None, id="empty-selection-set"),
        pytest.param({"query": "{ a " * 200 + "{ id }" + " }" * 200, "variables": {}}, None, id="nested-past-the-limit"),
        # What graphql-core 3.2.10 to 3.2.13 raise IndexError on: no crash,
        # no note.
        pytest.param({"query": 'query Q { a(s: "\\', "variables": {}}, None, id="string-ending-in-a-backslash"),
        # GraphQL whose operations the check refuses, as every server does,
        # whatever graphql-core is installed: a note says why.
        pytest.param(
            {"query": "query Me { me { id } } query Users { users { id } }", "variables": {}},
            "the query defines several operations ('Me', 'Users'): name the one to execute in operation_name",
            id="several-operations-unnamed",
        ),
        pytest.param(
            {"query": "query Me { me { id } }", "variables": {}, "operationName": "Users"},
            "operation_name 'Users' names no operation in the query (it defines 'Me')",
            id="unknown-operation-name",
        ),
        # No operation has a name the name grammar refuses.
        pytest.param(
            {"query": "query Me { me { id } }", "variables": {}, "operationName": "get-me"},
            "Invalid GraphQL operation name 'get-me': a name is ASCII letters, digits and underscores, not starting with a digit",
            id="no-graphql-name",
        ),
        pytest.param(
            {"query": "query Me { me { id } } query Me { users { id } }", "variables": {}},
            "Invalid GraphQL query: There can be only one operation named 'Me'.",
            id="two-operations-of-one-name",
        ),
        # Noted from the error's message: printing it would fail on some
        # graphql-core versions after this line separator.
        pytest.param(
            {"query": 'query Me { me(t: "\u2028") } query Me { b }', "variables": {}},
            "Invalid GraphQL query: There can be only one operation named 'Me'.",
            id="after-a-line-separator",
        ),
        pytest.param(
            {"query": "{ me { id } } query Users { users { id } }", "variables": {}},
            "Invalid GraphQL query: This anonymous operation must be the only defined operation.",
            id="anonymous-beside-another",
        ),
    ],
)
def test_graphql_request_a_graphql_body_would_not_hold_is_json(recorded, note):
    """Sent as recorded; a note says why GraphQL that is refused is no
    graphql body."""
    result = _graphql_post(recorded)
    assert result.scenario["stages"][0]["request"]["body"] == {"json": recorded}
    assert result.notes == (
        [] if note is None else [f"Stage 'post_graphql': its GraphQL request is written as a json body, sent as recorded: as a graphql body it would not load: {note}"]
    )
    [sent] = sent_requests(result.scenario)
    assert json.loads(sent.content) == recorded


def test_lone_surrogate_a_body_spells_is_imported_and_one_it_holds_is_refused():
    """JSON's escape of half a surrogate pair is text, which a body is sent
    as, a GraphQL request's too. The half itself is none: writing the file
    refuses it, naming it."""
    spelled = json.dumps({"query": '{ a(s: "\ud800") }', "variables": {}})
    texts = {}
    for text in (spelled, "held \ud800"):
        result = build_scenario([RecordedRequest("POST", "https://x.test/graphql", headers=[("Content-Type", "application/json")], body=TextData(text))], description="t")
        assert result.notes == []
        assert result.scenario["stages"][0]["request"]["body"] == {"text": text}
        texts[text] = result.scenario
    assert _valid(texts[spelled])
    with pytest.raises(ImportSourceError, match="a lone surrogate, which is no text"):
        scenario_text(texts["held \ud800"])


# --- client settings ---


def test_client_settings_every_request_agrees_on():
    scenario = _scenario(
        RecordedRequest("GET", "https://x.test/a", timeout=5.0, follow_redirects=False, verify_tls=False),
        RecordedRequest("GET", "https://x.test/b", timeout=5.0, follow_redirects=False, verify_tls=False),
    )
    assert scenario["client"] == {"base_url": "https://x.test", "follow_redirects": False, "timeout": 5.0}
    assert scenario["ssl"] == {"verify": False}
    assert [set(stage["request"]) for stage in scenario["stages"]] == [{"url"}, {"url"}]


def test_client_settings_requests_disagree_on():
    """Redirects are followed by the requests that did; a timeout stays each
    request's own; TLS verification is the scenario's, so off for all once
    any turned it off, with a note."""
    result = build_scenario(
        [
            RecordedRequest("GET", "https://x.test/a", timeout=5.0, follow_redirects=False, verify_tls=False),
            RecordedRequest("GET", "https://x.test/b", follow_redirects=True),
        ],
        description="t",
    )
    scenario = result.scenario
    assert scenario["client"] == {"base_url": "https://x.test", "follow_redirects": False}
    assert [stage["request"] for stage in scenario["stages"]] == [{"url": "/a", "timeout": 5.0}, {"url": "/b", "allow_redirects": True}]
    assert scenario["ssl"] == {"verify": False}
    assert result.notes == ["TLS certificates go unchecked for every request (ssl.verify is the scenario's), though only some of them turned the check off."]


def test_auth_every_request_sends_is_the_scenarios():
    scenario = _scenario(
        RecordedRequest("GET", "https://x.test/a", headers=[("Authorization", "Bearer t")]),
        RecordedRequest("GET", "https://x.test/b", bearer="t"),
    )
    assert scenario["auth"] == {"bearer": "{{ api_token }}"}
    assert all("auth" not in stage["request"] for stage in scenario["stages"])


def test_auth_some_requests_send_stays_theirs():
    scenario = _scenario(RecordedRequest("GET", "https://x.test/a", bearer="t"), RecordedRequest("GET", "https://x.test/health"))
    assert "auth" not in scenario
    assert [stage["request"].get("auth") for stage in scenario["stages"]] == [{"bearer": "{{ api_token }}"}, None]


def test_scenario_layout():
    """What is sent where, then what it says, then how: the order a person
    reads a scenario in."""
    scenario = _scenario(
        RecordedRequest("POST", "https://x.test/a?q=1", headers=[("X", "1"), ("Content-Type", "text/plain")], body=TextData("b"), bearer="t", timeout=1.0, verify_tls=False),
        RecordedRequest("GET", "https://x.test/b", follow_redirects=True),
    )
    assert list(scenario) == ["description", "substitutions", "ssl", "client", "stages"]
    assert list(scenario["stages"][0]["request"]) == ["method", "url", "params", "headers", "auth", "body", "timeout"]
    assert list(scenario["stages"][0]) == ["name", "request", "response"]
    assert scenario["stages"][0]["response"] == [{"verify": {"status": "2xx"}}]
