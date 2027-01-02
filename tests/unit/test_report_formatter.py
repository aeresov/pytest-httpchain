import json
import shlex
import tracemalloc
from urllib.parse import quote

import httpx
import msgpack
import pytest

from pytest_httpchain.body_redaction import copy_body
from pytest_httpchain.connections import Arrival, ConnectionExchange, Connections, ExchangeRecord, Miss, ReaderEnd
from pytest_httpchain.models import ConnectionExpect
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, Redaction
from pytest_httpchain.report_formatter import format_connection_exchange, format_curl, format_request, format_response
from pytest_httpchain.wire_codec import RESPONSE_CODEC_EXTENSION, pack_msgpack
from tests.unit import connections_test_helpers as helpers
from tests.unit.helpers import BEYOND_RECURSION_LIMIT, TOO_DEEP_TO_PARSE, on_bounded_stack

_UNDECODABLE = bytes(range(256))
_BIG_JSON = {"data": ["x" * 50] * 200}
_JSON = {"content-type": "application/json"}
# Parses on every supported interpreter, but pretty-prints in full to 12.5 MB.
_DEEP_JSON = b"[" * 2_500 + b"]" * 2_500
# A multipart body, as the plugin sends one: a field, then a binary file.
_MULTIPART = (
    b'--XyZ\r\nContent-Disposition: form-data; name="title"\r\n\r\nReport\r\n'
    b'--XyZ\r\nContent-Disposition: form-data; name="image"; filename="a.png"\r\nContent-Type: image/png\r\n\r\n\x89PNG\r\n'
    b"--XyZ--\r\n"
)


def test_messagepack_report_shows_binary_values_readably():
    payload = msgpack.packb({"b": b"\x00\xff", "name": "device"}, use_bin_type=True)
    request = httpx.Request("POST", "https://example.com/", content=payload, headers={"content-type": "application/msgpack"})
    response = httpx.Response(200, content=payload, headers={"content-type": "application/octet-stream"})
    response.extensions[RESPONSE_CODEC_EXTENSION] = "msgpack"
    assert '"b": "<bytes: 00ff>"' in format_request(request)
    assert '"b": "<bytes: 00ff>"' in format_response(response)


def _messagepack_bodies(content: bytes) -> list[str]:
    """What the report shows of ``content``, sent and answered as MessagePack."""
    headers = {"content-type": "application/msgpack"}
    sections = [
        format_request(httpx.Request("POST", "https://example.com/", content=content, headers=headers)),
        format_response(httpx.Response(200, content=content, headers=headers)),
    ]
    return [section.split("\n\n", 1)[1] for section in sections]


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        # The timestamp extension: ISO 8601, in UTC, to the nanosecond it holds.
        pytest.param(msgpack.Timestamp(1_700_000_000, 123_456_789), "2023-11-14T22:13:20.123456789Z", id="timestamp"),
        pytest.param(msgpack.Timestamp(1_700_000_000, 500_000_000), "2023-11-14T22:13:20.5Z", id="timestamp-of-half-a-second"),
        pytest.param(msgpack.Timestamp(1_700_000_000), "2023-11-14T22:13:20Z", id="timestamp-of-a-whole-second"),
        pytest.param(msgpack.Timestamp(-1, 1), "1969-12-31T23:59:59.000000001Z", id="timestamp-before-1970"),
        # Its seconds are 64 bits, more than a date has years for: its repr.
        pytest.param(msgpack.Timestamp(2**50), "Timestamp(seconds=1125899906842624, nanoseconds=0)", id="timestamp-past-the-year-9999"),
        pytest.param(msgpack.Timestamp(-(2**62)), "Timestamp(seconds=-4611686018427387904, nanoseconds=0)", id="timestamp-before-the-year-1"),
        # An application's extension value: its code, then its data as bytes are shown.
        pytest.param(msgpack.ExtType(5, b"abc"), "<ext 5: 616263>", id="extension"),
        pytest.param(msgpack.ExtType(127, b"\x01" * 65), f"<ext 127: {'01' * 64}... (65 bytes)>", id="long-extension"),
    ],
)
def test_messagepack_report_shows_a_value_json_has_no_form_for(value, shown):
    """One timestamp hid the whole body behind ``<Binary content>``, and an
    extension value showed as a list of its code and its data."""
    for body in _messagepack_bodies(msgpack.packb({"at": value, "name": "device"})):
        assert body == f'{{\n  "at": "{shown}",\n  "name": "device"\n}}'


def test_messagepack_timestamp_and_extension_under_a_secret_s_name_are_hidden():
    """What is shown is the redacted copy, packed and read again with them in it."""
    content = msgpack.packb({"token": msgpack.ExtType(7, b"s3cret"), "password": msgpack.Timestamp(1), "at": msgpack.Timestamp(1), "kind": msgpack.ExtType(5, b"abc")})
    for body in _messagepack_bodies(content):
        assert body == '{\n  "token": "[REDACTED]",\n  "password": "[REDACTED]",\n  "at": "1970-01-01T00:00:01Z",\n  "kind": "<ext 5: 616263>"\n}'


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(msgpack.packb({1: "a", "password": "s3cret"}), id="int"),
        pytest.param(msgpack.packb({b"password": "s3cret"}), id="binary"),
        pytest.param(b"\x81" + msgpack.packb(msgpack.ExtType(5, b"k")) + msgpack.packb({"password": "s3cret"}), id="extension"),
    ],
)
def test_messagepack_body_with_a_map_key_that_is_not_text_is_shown_by_its_size(content):
    """None of it, for its copy hides nothing: a name is judged where the keys
    are text (`copy_body`). So a value JSON has no form for is shown only in a
    body it could write, and an extension value passes for no key."""
    for body in _messagepack_bodies(content):
        assert body == f"<Binary content: {len(content)} bytes>"


@pytest.mark.parametrize(
    "extension",
    [
        # MessagePack keeps the types -128 to -2 for itself, and msgpack's own
        # extension value takes none of them.
        pytest.param(b"\xc7\x03\xfeabc", id="reserved-type"),
        pytest.param(b"\xd4\x80a", id="lowest-reserved-type-in-a-fixed-length-form"),
        # Type -1 is the timestamp, of 4, 8 or 12 bytes: no hook is asked.
        pytest.param(b"\xc7\x03\xffabc", id="timestamp-of-no-length-one-has"),
    ],
)
@pytest.mark.parametrize("held", ["as-a-member", "in-an-array"])
def test_messagepack_body_with_an_extension_value_msgpack_refuses_is_shown_by_its_size(extension, held):
    """None of it: the body's copy is made from a read that refuses it
    (`copy_body`), and so hides nothing. Read with a hook that took any type,
    the body was shown whole, the password in it."""
    value = extension if held == "as-a-member" else b"\x91" + extension
    content = b"\x82" + msgpack.packb("password") + msgpack.packb("s3cret") + msgpack.packb("kind") + value
    for body in _messagepack_bodies(content):
        assert body == f"<Binary content: {len(content)} bytes>"


@pytest.mark.parametrize(
    "content",
    [
        # Copied as the JSON it is, the password replaced by a marker of another length.
        pytest.param(b'{"password": "s3cret-that-is-longer-than-the-marker", "id": 1}', id="json-text-with-a-longer-secret"),
        pytest.param(b'{"password": "p1", "id": 1}', id="json-text-with-a-shorter-secret"),
    ],
)
def test_messagepack_body_that_does_not_read_is_shown_by_its_own_size(content):
    """A request's as a response's: the size is the body's, not that of a
    copy that hides something in it, and the copy is not decoded in its
    place."""
    copy = copy_body(content, "application/msgpack", DEFAULT_REDACTION).content
    assert len(copy) != len(content)
    assert b"[REDACTED]" in copy
    for body in _messagepack_bodies(content):
        assert body == f"<Binary content: {len(content)} bytes>"


def test_messagepack_body_that_reads_only_as_its_copy_is_shown_by_its_size():
    """A body the MessagePack read refuses is copied as the text it may be,
    where what it quotes of its request's secrets is replaced. That can
    change a length so that the copy reads, with nothing in it hidden by
    name: a string said to be of 12 bytes, which 14 follow, and the 12 of
    ``"[REDACTED]"`` in the copy. Decoded, it was shown whole, the password
    in it."""
    content = b"\x82" + msgpack.packb("password") + msgpack.packb("s3cret") + msgpack.packb("echo") + b'\xd9\x0c"tok-ABCDEFGH"'
    with pytest.raises(msgpack.ExtraData):
        msgpack.unpackb(content)
    request = httpx.Request("GET", "https://example.com/", headers={"authorization": "Bearer tok-ABCDEFGH"})
    response = httpx.Response(200, content=content, headers={"content-type": "application/msgpack"}, request=request)
    assert format_response(response).split("\n\n", 1)[1] == f"<Binary content: {len(content)} bytes>"
    # With nothing hidden, the body is its own copy, and as unreadable.
    assert format_response(response, NO_REDACTION).split("\n\n", 1)[1] == f"<Binary content: {len(content)} bytes>"


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        pytest.param(
            httpx.Request("GET", "https://example.com/api/users", params={"page": "1", "limit": "10"}, headers={"authorization": "Bearer token123", "x-custom": "value"}),
            # Redacted by default: the ini defaults apply without configuration.
            "GET https://example.com/api/users?page=1&limit=10\nhost: example.com\nauthorization: [REDACTED]\nx-custom: value\n",
            id="no-body",
        ),
        pytest.param(
            # Bytes, not json=: httpx's own JSON encoding (and so content-length)
            # differs across the supported httpx range.
            httpx.Request("POST", "https://example.com/api/users", headers={"content-type": "application/json"}, content=json.dumps({"name": "Alice", "age": 30}).encode()),
            'POST https://example.com/api/users\nhost: example.com\ncontent-type: application/json\ncontent-length: 28\n\n{\n  "name": "Alice",\n  "age": 30\n}',
            id="json-pretty-printed",
        ),
        pytest.param(
            httpx.Request("POST", "https://example.com/api/data", headers={"content-type": "text/plain"}, content=b"Hello, World!"),
            "POST https://example.com/api/data\nhost: example.com\ncontent-type: text/plain\ncontent-length: 13\n\nHello, World!",
            id="text",
        ),
        # A body's secrets are hidden as a query's are; its size is the one sent.
        pytest.param(
            httpx.Request("POST", "https://example.com/api/login", data={"username": "alice", "password": "secret"}),
            "POST https://example.com/api/login\nhost: example.com\ncontent-length: 30\ncontent-type: application/x-www-form-urlencoded\n\nusername=alice&password=[REDACTED]",
            id="form",
        ),
        # Declared JSON that fails to parse still decodes as text, so it is
        # shown as text — not mislabeled binary.
        pytest.param(
            httpx.Request("POST", "https://example.com/api/data", headers={"content-type": "application/json"}, content=b"{not valid json"),
            "POST https://example.com/api/data\nhost: example.com\ncontent-type: application/json\ncontent-length: 15\n\n{not valid json",
            id="malformed-json-as-text",
        ),
        # Only genuinely undecodable bytes earn the binary label.
        pytest.param(
            httpx.Request("POST", "https://example.com/api/upload", headers={"content-type": "application/octet-stream"}, content=_UNDECODABLE),
            "POST https://example.com/api/upload\nhost: example.com\ncontent-type: application/octet-stream\ncontent-length: 256\n\n<Binary content: 256 bytes>",
            id="undecodable-as-binary",
        ),
        # A streaming body is consumed on send and never buffered.
        pytest.param(
            httpx.Request("POST", "https://example.com/upload", content=iter([b"chunk"])),
            "POST https://example.com/upload\nhost: example.com\ntransfer-encoding: chunked\n\n<Streaming body: not captured>",
            id="streaming-placeholder",
        ),
        # A multipart body part by part: a binary file stands in for itself
        # alone, where the whole body was one <Binary content>.
        pytest.param(
            httpx.Request("POST", "https://example.com/upload", headers={"content-type": "multipart/form-data; boundary=XyZ"}, content=_MULTIPART),
            "POST https://example.com/upload\nhost: example.com\ncontent-type: multipart/form-data; boundary=XyZ\ncontent-length: 176\n\n"
            '--XyZ\nContent-Disposition: form-data; name="title"\n\nReport\n'
            '--XyZ\nContent-Disposition: form-data; name="image"; filename="a.png"\nContent-Type: image/png\n\n<Binary content: 4 bytes>\n'
            "--XyZ--",
            id="multipart-part-by-part",
        ),
        pytest.param(
            httpx.Request("POST", "https://example.com/upload", headers={"content-type": "multipart/form-data; boundary=XyZ"}, content=b"--XyZ--\r\n"),
            "POST https://example.com/upload\nhost: example.com\ncontent-type: multipart/form-data; boundary=XyZ\ncontent-length: 9\n\n--XyZ--",
            id="multipart-without-parts",
        ),
        # Delimited by another boundary than its header names (a stage's own
        # Content-Type can): shown as any body is.
        pytest.param(
            httpx.Request("POST", "https://example.com/upload", headers={"content-type": "multipart/form-data; boundary=other"}, content=_MULTIPART),
            "POST https://example.com/upload\nhost: example.com\ncontent-type: multipart/form-data; boundary=other\ncontent-length: 176\n\n<Binary content: 176 bytes>",
            id="multipart-other-boundary",
        ),
        # Not a multipart body after all: cut short before its closing
        # delimiter, or a part without the empty line ending its headers.
        *(
            pytest.param(
                httpx.Request("POST", "https://example.com/upload", headers={"content-type": "multipart/form-data; boundary=XyZ"}, content=content),
                f"POST https://example.com/upload\nhost: example.com\ncontent-type: multipart/form-data; boundary=XyZ\ncontent-length: {len(content)}\n\n{content.decode()}",
                id=f"multipart-malformed-{name}",
            )
            for name, content in [("unclosed", b'--XyZ\r\nContent-Disposition: form-data; name="a"\r\n\r\nx'), ("no-headers-end", b"--XyZ\r\nx\r\n--XyZ--\r\n")]
        ),
    ],
)
def test_format_request(request_, expected):
    assert format_request(request_) == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        pytest.param(
            httpx.Response(200, headers={"content-type": "text/plain", "x-request-id": "abc123", "cache-control": "no-cache"}, content=b"OK"),
            "HTTP/1.1 200 OK\ncontent-type: text/plain\nx-request-id: abc123\ncache-control: no-cache\ncontent-length: 2\n\nOK",
            id="text",
        ),
        pytest.param(
            httpx.Response(500, headers={"content-type": "text/html"}, content=b"<html><body>Internal Server Error</body></html>"),
            "HTTP/1.1 500 Internal Server Error\ncontent-type: text/html\ncontent-length: 47\n\n<html><body>Internal Server Error</body></html>",
            id="html",
        ),
        pytest.param(
            httpx.Response(200, headers={"content-type": "application/json"}, content=json.dumps({"id": 1, "name": "Alice"}).encode()),
            'HTTP/1.1 200 OK\ncontent-type: application/json\ncontent-length: 26\n\n{\n  "id": 1,\n  "name": "Alice"\n}',
            id="json-pretty-printed",
        ),
        # Decodable text that fails JSON parsing is malformed TEXT, not binary.
        pytest.param(
            httpx.Response(200, headers={"content-type": "application/json"}, content=b"not valid json"),
            "HTTP/1.1 200 OK\ncontent-type: application/json\ncontent-length: 14\n\nnot valid json",
            id="malformed-json-as-text",
        ),
        # httpx's .json() raises UnicodeDecodeError (not only JSONDecodeError)
        # for undecodable bytes served as JSON; the formatter degrades to .text
        # like the carrier's equivalent call sites do.
        pytest.param(
            httpx.Response(200, headers={"content-type": "application/json"}, content=b"\xff\xfe\x00b\x00a\x00d"),
            "HTTP/1.1 200 OK\ncontent-type: application/json\ncontent-length: 8\n\n��\x00b\x00a\x00d",
            id="undecodable-json-as-text",
        ),
        # A non-textual content type must not dump (possibly mojibake) bytes
        # into the report; it emits a short placeholder instead.
        pytest.param(
            httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b"\xff\xfe\x00\x01\x80\x81\x82"),
            "HTTP/1.1 200 OK\ncontent-type: application/octet-stream\ncontent-length: 7\n\n<Binary content: 7 bytes>",
            id="non-textual-placeholder",
        ),
        pytest.param(
            httpx.Response(204, headers={"content-type": "text/plain"}, content=b""),
            "HTTP/1.1 204 No Content\ncontent-type: text/plain\n",
            id="empty-body",
        ),
        # A response whose transport recorded no HTTP version still gets a start line.
        pytest.param(
            httpx.Response(200, headers={"content-type": "text/plain"}, content=b"OK", extensions={"http_version": b""}),
            "HTTP/1.1 200 OK\ncontent-type: text/plain\ncontent-length: 2\n\nOK",
            id="missing-http-version",
        ),
    ],
)
def test_format_response(response, expected):
    assert format_response(response) == expected


@pytest.mark.parametrize(
    ("formatter", "message"),
    [
        (format_request, httpx.Request("POST", "https://x.test/", headers={"content-type": "Application/JSON"}, content=b'{"a":1}')),
        (format_response, httpx.Response(200, headers={"content-type": "Application/JSON"}, content=b'{"a":1}')),
    ],
)
def test_json_content_type_is_case_insensitive(formatter, message):
    assert formatter(message).split("\n\n", 1)[1] == '{\n  "a": 1\n}'


@pytest.mark.parametrize(
    ("formatter", "message", "expected_body"),
    [
        pytest.param(
            format_request,
            httpx.Request("POST", "https://x.test/", headers={"content-type": "text/plain"}, content=b"x" * 2000),
            "x" * 1000 + "... (truncated)",
            id="text-request",
        ),
        pytest.param(format_request, httpx.Request("POST", "https://x.test/", json=_BIG_JSON), json.dumps(_BIG_JSON, indent=2)[:1000] + "... (truncated)", id="json-request"),
        pytest.param(format_response, httpx.Response(200, json=_BIG_JSON), json.dumps(_BIG_JSON, indent=2)[:1000] + "... (truncated)", id="json-response"),
    ],
)
def test_long_bodies_are_truncated(formatter, message, expected_body):
    """Bodies are capped at 1000 characters, and the pretty-printed JSON
    branches honor the cap too, not only plain text."""
    assert formatter(message).split("\n\n", 1)[1] == expected_body


_CREDENTIALED_REQUEST = httpx.Request(
    "GET",
    "https://u:pw@x.test/p?page=1&access_token=q-secret",
    headers={"authorization": "Bearer h-secret", "cookie": "sid=c-secret; theme=dark", "x-trace": "t1"},
)
_CREDENTIALED_RESPONSE = httpx.Response(
    302,
    headers=[("set-cookie", "sid=s-secret; Path=/; HttpOnly"), ("set-cookie", "csrf=k-secret; Path=/"), ("location", "/cb?state=s&token=l-secret")],
)


@pytest.mark.parametrize(
    ("redaction", "expected_request", "expected_response"),
    [
        pytest.param(
            DEFAULT_REDACTION,
            "GET https://u:[REDACTED]@x.test/p?page=1&access_token=[REDACTED]\nhost: x.test\nauthorization: [REDACTED]\ncookie: sid=[REDACTED]; theme=[REDACTED]\nx-trace: t1\n",
            "HTTP/1.1 302 Found\nset-cookie: sid=[REDACTED]; Path=/; HttpOnly\nset-cookie: csrf=[REDACTED]; Path=/\nlocation: /cb?state=s&token=[REDACTED]\n",
            id="default",
        ),
        pytest.param(
            NO_REDACTION,
            "GET https://u:pw@x.test/p?page=1&access_token=q-secret\nhost: x.test\nauthorization: Bearer h-secret\ncookie: sid=c-secret; theme=dark\nx-trace: t1\n",
            "HTTP/1.1 302 Found\nset-cookie: sid=s-secret; Path=/; HttpOnly\nset-cookie: csrf=k-secret; Path=/\nlocation: /cb?state=s&token=l-secret\n",
            id="disabled",
        ),
    ],
)
def test_redaction_covers_start_line_and_headers(redaction, expected_request, expected_response):
    """Names stay visible, values go: the request's URL (query and userinfo
    password) and headers, and the response's headers, a redirect's Location
    included."""
    assert format_request(_CREDENTIALED_REQUEST, redaction) == expected_request
    assert format_response(_CREDENTIALED_RESPONSE, redaction) == expected_response


def _lines(*lines: str) -> str:
    return "\n".join(lines)


def _curl_arguments(command: str) -> list[str]:
    """What a POSIX shell hands curl for ``command``, comment lines dropped."""
    return shlex.split(command.replace(" \\\n", " "), comments=True)


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        pytest.param(
            _CREDENTIALED_REQUEST,
            # [REDACTED] in the URL would be a curl glob range: --globoff.
            _lines(
                "# [REDACTED] stands for a value this report hides: fill it in before running.",
                "curl -X GET 'https://u:[REDACTED]@x.test/p?page=1&access_token=[REDACTED]' \\",
                "  --globoff \\",
                "  -H 'authorization: [REDACTED]' \\",
                "  -H 'cookie: sid=[REDACTED]; theme=[REDACTED]' \\",
                "  -H 'x-trace: t1'",
            ),
            id="redacted",
        ),
        pytest.param(
            httpx.Request("GET", "https://x.test/p", headers={"x-trace": "t1"}),
            _lines(
                "curl -X GET 'https://x.test/p' \\",
                "  -H 'x-trace: t1'",
            ),
            id="nothing-redacted-no-comment",
        ),
        pytest.param(
            httpx.Request(
                "DELETE",
                "https://x.test/items?filter[id]=1",
                headers=[("connection", "keep-alive"), ("accept-encoding", "gzip, deflate"), ("x-empty", ""), ("x-multi", "a"), ("x-multi", "b")],
            ),
            # curl writes Host and Connection itself, and httpx's own
            # Accept-Encoding with --compressed; `Name;` sends an empty header
            # where `Name:` would remove it; a repeated header stays two lines.
            _lines(
                "curl -X DELETE 'https://x.test/items?filter[id]=1' \\",
                "  --globoff \\",
                "  -H 'x-empty;' \\",
                "  -H 'x-multi: a' \\",
                "  -H 'x-multi: b' \\",
                "  --compressed",
            ),
            id="header-filtering",
        ),
        pytest.param(
            httpx.Request("GET", "https://x.test:8443/", headers={"host": "vhost.test"}),
            # A Host the request set itself is not the URL's: sent as set.
            _lines(
                "curl -X GET 'https://x.test:8443/' \\",
                "  -H 'host: vhost.test'",
            ),
            id="virtual-host",
        ),
        # -X HEAD makes curl wait for a body that never comes, but --head
        # refuses to send one.
        pytest.param(httpx.Request("HEAD", "https://x.test/"), "curl --head 'https://x.test/'", id="head"),
        pytest.param(
            httpx.Request("HEAD", "https://x.test/", headers={"content-type": "text/plain"}, content=b"x"),
            _lines(
                "curl -X HEAD 'https://x.test/' \\",
                "  -H 'content-type: text/plain' \\",
                "  --data-raw 'x'",
            ),
            id="head-with-body",
        ),
        pytest.param(
            httpx.Request("POST", "https://x.test/api", headers={"content-type": "application/json"}, content=b'{"name": "Alice"}'),
            # As sent, not pretty-printed as the request section shows it.
            _lines(
                "curl -X POST 'https://x.test/api' \\",
                "  -H 'content-type: application/json' \\",
                """  --data-raw '{"name": "Alice"}'""",
            ),
            id="json",
        ),
        pytest.param(
            httpx.Request("POST", "https://x.test/login", data={"user": "alice", "password": "s3cret"}),
            # The body's secrets are to be filled in, as a header's are.
            _lines(
                "# [REDACTED] stands for a value this report hides: fill it in before running.",
                "curl -X POST 'https://x.test/login' \\",
                "  -H 'content-type: application/x-www-form-urlencoded' \\",
                "  --data-raw 'user=alice&password=[REDACTED]'",
            ),
            id="form",
        ),
        pytest.param(
            httpx.Request("PUT", "https://x.test/raw", content=b"plain"),
            # Given a body without a Content-Type, curl would label it a form.
            _lines(
                "curl -X PUT 'https://x.test/raw' \\",
                "  -H 'Content-Type:' \\",
                "  --data-raw 'plain'",
            ),
            id="no-content-type",
        ),
        pytest.param(
            httpx.Request("POST", "https://x.test/upload", headers={"content-type": "application/octet-stream"}, content=_UNDECODABLE),
            _lines(
                "# The body is 256 bytes of binary data: save it as body.bin to send it.",
                "curl -X POST 'https://x.test/upload' \\",
                "  -H 'content-type: application/octet-stream' \\",
                "  --data-binary @body.bin",
            ),
            id="binary",
        ),
        pytest.param(
            # Valid UTF-8, but a NUL ends a C string, and so a shell argument.
            httpx.Request("POST", "https://x.test/upload", headers={"content-type": "text/plain"}, content=b"a\x00b"),
            _lines(
                "# The body is 3 bytes of binary data: save it as body.bin to send it.",
                "curl -X POST 'https://x.test/upload' \\",
                "  -H 'content-type: text/plain' \\",
                "  --data-binary @body.bin",
            ),
            id="nul-is-binary",
        ),
        pytest.param(
            # Cut short like the request section's, it would send another body.
            httpx.Request("POST", "https://x.test/bulk", headers={"content-type": "text/plain"}, content=b"x" * 10_001),
            _lines(
                "# The body, 10001 characters, is too long to show: save it as body.txt to send it.",
                "curl -X POST 'https://x.test/bulk' \\",
                "  -H 'content-type: text/plain' \\",
                "  --data-binary @body.txt",
            ),
            id="too-long",
        ),
        pytest.param(
            # The plugin's multipart body is bytes, sent as any other: with
            # the Content-Type naming its boundary.
            httpx.Request("POST", "https://x.test/upload", headers={"content-type": "multipart/form-data; boundary=XyZ"}, content=b"--XyZ--\r\n"),
            _lines(
                "curl -X POST 'https://x.test/upload' \\",
                "  -H 'content-type: multipart/form-data; boundary=XyZ' \\",
                # Its line breaks are CRLF, as sent.
                "  --data-raw '--XyZ--\r",
                "'",
            ),
            id="multipart-captured",
        ),
        pytest.param(
            # Its Content-Type's boundary belongs to the uncaptured body: -F writes its own.
            httpx.Request("POST", "https://x.test/upload", files={"file": ("a.txt", b"abc")}),
            _lines(
                "# The multipart body was not captured: add each part with -F 'name=@file'.",
                "curl -X POST 'https://x.test/upload'",
            ),
            id="multipart",
        ),
        pytest.param(
            httpx.Request("POST", "https://x.test/upload", content=iter([b"chunk"])),
            _lines(
                "# The streamed body was not captured: add it with --data-binary @file.",
                "curl -X POST 'https://x.test/upload'",
            ),
            id="streaming",
        ),
        pytest.param(
            httpx.Request("POST", "https://x.test/empty"),
            # httpx sends a bodyless POST's Content-Length: 0, and curl, given
            # no body, would send none: some servers answer that 411.
            _lines(
                "curl -X POST 'https://x.test/empty' \\",
                "  -H 'content-length: 0'",
            ),
            id="empty-body",
        ),
        pytest.param(
            httpx.Request("GET", "https://x.test/p", headers={"authorization": 'Digest username="u", nonce="n1", response="r1"', "x-trace": "t1"}),
            # Computed from one challenge's nonce, it would not answer another:
            # left out, not a [REDACTED] to fill in.
            _lines(
                "# The Digest Authorization answered one challenge and is left out: add --digest -u 'user:password' to answer a new one.",
                "curl -X GET 'https://x.test/p' \\",
                "  -H 'x-trace: t1'",
            ),
            id="digest-auth",
        ),
    ],
)
def test_format_curl(request_, expected):
    assert format_curl(request_) == expected


def test_format_curl_recognizes_multipart_media_type_case_insensitively():
    request = httpx.Request("POST", "https://x.test/upload", files={"file": ("a.txt", b"abc")})
    request.headers["content-type"] = request.headers["content-type"].replace("multipart/", "Multipart/")

    assert format_curl(request) == _lines(
        "# The multipart body was not captured: add each part with -F 'name=@file'.",
        "curl -X POST 'https://x.test/upload'",
    )


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        # httpx's own, whichever of br and zstd it lists: curl asks for what
        # it decodes.
        pytest.param("gzip, deflate", False, id="httpx-default"),
        pytest.param("gzip, deflate, br, zstd", False, id="httpx-default-all-decoders"),
        pytest.param("GZIP,deflate", False, id="default-spelled-otherwise"),
        # Set on purpose: sent as set, which curl sends in place of its own.
        pytest.param("identity", True, id="identity"),
        pytest.param("br", True, id="one-coding"),
        pytest.param("gzip", True, id="gzip-alone"),
        pytest.param("", True, id="empty"),
        pytest.param("gzip;q=1.0, identity; q=0.5", True, id="weighted"),
        pytest.param("gzip, deflate, compress", True, id="coding-httpx-does-not-send"),
        pytest.param("gzip, gzip, deflate", True, id="repeated-coding"),
    ],
)
def test_format_curl_keeps_an_accept_encoding_the_request_set(value, kept):
    """--compressed is there either way: httpx decodes the answer whatever it
    asked for, curl only with it. Without a header of its own, curl asks for
    every coding it decodes, which a request for ``identity`` refused."""
    arguments = _curl_arguments(format_curl(httpx.Request("GET", "https://x.test/", headers={"accept-encoding": value})))
    header = ["-H", f"accept-encoding: {value}" if value else "accept-encoding;"] if kept else []
    assert arguments == ["curl", "-X", "GET", "https://x.test/", *header, "--compressed"]


def test_format_curl_without_redaction_shows_the_values():
    assert format_curl(_CREDENTIALED_REQUEST, NO_REDACTION) == _lines(
        "curl -X GET 'https://u:pw@x.test/p?page=1&access_token=q-secret' \\",
        "  -H 'authorization: Bearer h-secret' \\",
        "  -H 'cookie: sid=c-secret; theme=dark' \\",
        "  -H 'x-trace: t1'",
    )


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("it's", id="single-quote"),
        pytest.param('say "hi"', id="double-quotes"),
        pytest.param("line 1\nline 2\r\n\ttabbed", id="newlines"),
        pytest.param("Zoë 日本 🙂", id="unicode"),
        pytest.param("$HOME `id` $(id) \\n !! *", id="shell-syntax"),
        pytest.param("'", id="only-a-quote"),
        pytest.param("-d", id="looks-like-an-option"),
    ],
)
def test_format_curl_quotes_every_value_as_one_shell_word(text):
    """A shell hands curl each value as it was sent: quotes, newlines, non-ASCII
    text and shell syntax neither end the word nor run anything."""
    # A header value as bytes: httpx takes str values as ASCII only.
    request = httpx.Request("POST", "https://x.test/p?q=" + quote(text), headers={"content-type": "text/plain", "x-value": text.encode()}, content=text.encode())
    arguments = _curl_arguments(format_curl(request, NO_REDACTION))
    assert arguments == ["curl", "-X", "POST", str(request.url), "-H", "content-type: text/plain", "-H", f"x-value: {text}", "--data-raw", text]


@pytest.mark.parametrize(
    ("formatter", "message", "start_line"),
    [
        pytest.param(format_request, httpx.Request("POST", "https://x.test/", headers=_JSON, content=TOO_DEEP_TO_PARSE), "POST https://x.test/\nhost: x.test", id="request"),
        pytest.param(format_response, httpx.Response(200, headers=_JSON, content=TOO_DEEP_TO_PARSE), "HTTP/1.1 200 OK", id="response"),
    ],
)
def test_json_too_deep_to_parse_shows_as_text(formatter, message, start_line):
    """Like malformed JSON, rather than an error placeholder that drops the
    start line and headers too: the decoder raises RecursionError, which is
    not a ValueError."""
    expected = f"{start_line}\ncontent-type: application/json\ncontent-length: 2000000\n\n" + "[" * 1000 + "... (truncated)"
    assert on_bounded_stack(formatter, message) == expected


@pytest.mark.parametrize(
    ("formatter", "message"),
    [
        pytest.param(format_request, httpx.Request("POST", "https://x.test/", headers=_JSON, content=_DEEP_JSON), id="request"),
        pytest.param(format_response, httpx.Response(200, headers=_JSON, content=_DEEP_JSON), id="response"),
    ],
)
def test_deep_json_renders_only_what_is_shown(formatter, message):
    """Indentation grows with depth, so a deep body pretty-prints in full to a
    size quadratic in its own, only to be cut to 1,000 characters. Rendering
    must stop at the cap (the whole parsed body is about 0.2 MB)."""
    tracemalloc.start()
    try:
        body = formatter(message).split("\n\n", 1)[1]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert body == "\n".join("  " * level + "[" for level in range(40))[:1000] + "... (truncated)"
    assert peak < 2_000_000


def _multipart_request(*parts: tuple[bytes, bytes], closing: bytes = b"--XyZ--\r\n") -> httpx.Request:
    """A request whose body is ``parts``, each its headers and content, delimited by XyZ."""
    content = b"".join(b"--XyZ\r\n" + headers + b"\r\n\r\n" + data + b"\r\n" for headers, data in parts) + closing
    return httpx.Request("POST", "https://x.test/", headers={"content-type": "multipart/form-data; boundary=XyZ"}, content=content)


_CHUNK = 1 << 20  # report_formatter._DECODE_CHUNK


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        # Text throughout, but for its last byte: binary, as a body would be,
        # though the report shows none of the text past its first chunk.
        pytest.param(_multipart_request((b"H: 1", b"t" * (2 * _CHUNK) + b"\xff")), f"--XyZ\nH: 1\n\n<Binary content: {2 * _CHUNK + 1} bytes>\n--XyZ--", id="binary-at-its-end"),
        # A character split between two chunks is still one character.
        pytest.param(_multipart_request((b"H: 1", b"t" * (_CHUNK - 1) + "é".encode())), ("--XyZ\nH: 1\n\n" + "t" * 1000)[:1000] + "... (truncated)", id="character-across-chunks"),
        pytest.param(_multipart_request((b"H: 1", "é".encode() * 10)), "--XyZ\nH: 1\n\n" + "é" * 10 + "\n--XyZ--", id="multibyte-text"),
        # Malformed past what the report shows (a part without the empty line
        # ending its headers): not multipart, shown as any body is.
        pytest.param(
            _multipart_request((b"H: 1", b"t" * 2000), closing=b"--XyZ\r\nx\r\n--XyZ--\r\n"),
            ("--XyZ\r\nH: 1\r\n\r\n" + "t" * 2000)[:1000] + "... (truncated)",
            id="malformed-past-what-is-shown",
        ),
        # Parts past what is shown are found, not decoded, and not shown.
        pytest.param(
            _multipart_request((b"H: 1", b"t" * 2000), (b"H: 2", b"\xff" * 10)),
            ("--XyZ\nH: 1\n\n" + "t" * 2000)[:1000] + "... (truncated)",
            id="part-past-what-is-shown",
        ),
        # A `value` takes the secret name beside it, past what is shown too.
        pytest.param(
            _multipart_request((b'Content-Disposition: form-data; name="value"', b"p1"), (b"H: 1", b"t" * 2000), (b'Content-Disposition: form-data; name="key"', b"DB_PASSWORD")),
            ('--XyZ\nContent-Disposition: form-data; name="value"\n\n[REDACTED]\n--XyZ\nH: 1\n\n' + "t" * 2000)[:1000] + "... (truncated)",
            id="value-named-past-what-is-shown",
        ),
        # Headers are shown as far as the report shows them.
        pytest.param(_multipart_request((b"H: " + "é".encode() * 3000, b"x")), ("--XyZ\nH: " + "é" * 3000)[:1000] + "... (truncated)", id="long-headers"),
    ],
)
def test_format_request_multipart_body(request_, expected):
    assert format_request(request_).split("\n\n", 1)[1] == expected


def test_multipart_body_is_shown_by_the_rules_given():
    request = _multipart_request((b'Content-Disposition: form-data; name="key"', b"pin"), (b'Content-Disposition: form-data; name="value"', b"p1"))
    assert "\n\np1\n" in format_request(request)
    assert "\n\n[REDACTED]\n" in format_request(request, Redaction(message_keys=["pin"]))


def test_large_multipart_body_is_decoded_only_as_far_as_it_is_shown():
    """A failing stage's report shows 1,000 characters of a body, so a large
    upload is found through part by part and decoded a chunk at a time,
    keeping only what is shown: split and decoded whole, the 16 MB here was
    copied four times over."""
    request = _multipart_request((b'Content-Disposition: form-data; name="a"', b"t" * 8_000_000), (b'Content-Disposition: form-data; name="b"', b"\xff" * 8_000_000))
    tracemalloc.start()
    try:
        body = format_request(request).split("\n\n", 1)[1]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert body == ('--XyZ\nContent-Disposition: form-data; name="a"\n\n' + "t" * 1000)[:1000] + "... (truncated)"
    assert peak < 4 * _CHUNK


_LOGIN = {"password": "s3cret", "id": 1}
_LOGIN_BODIES = [
    pytest.param("application/json", json.dumps(_LOGIN).encode(), id="json"),
    pytest.param("application/vnd.api+json", json.dumps(_LOGIN).encode(), id="json-by-another-type"),
    pytest.param("text/plain", json.dumps(_LOGIN).encode(), id="json-as-text"),
    pytest.param("application/msgpack", pack_msgpack(_LOGIN), id="msgpack"),
]


@pytest.mark.parametrize(("content_type", "content"), _LOGIN_BODIES)
def test_bodies_hide_secrets(content_type, content):
    request = httpx.Request("POST", "https://x.test/login", headers={"content-type": content_type}, content=content)
    response = httpx.Response(401, headers={"content-type": content_type}, content=content)
    sections = [format_request(request), format_response(response)]
    for section in sections:
        assert "s3cret" not in section
        assert '"password": "[REDACTED]"' in section
        assert '"id": 1' in section
    assert "s3cret" not in format_curl(request)
    if "msgpack" not in content_type:
        for section in (format_request(request, NO_REDACTION), format_response(response, NO_REDACTION), format_curl(request, NO_REDACTION)):
            assert "s3cret" in section


def test_response_that_quotes_what_the_request_hides():
    """By no name of its own, which only the request can tell."""
    request = httpx.Request("POST", "https://x.test/login", json=_LOGIN)
    refusal = {"errors": [{"message": "Login failed: 's3cret' is not valid"}]}
    for body in (
        {"json": refusal},
        {"text": json.dumps(refusal)},
        {"html": "<p>'s3cret' is not valid</p>"},
        {"content": pack_msgpack(refusal), "headers": {"content-type": "application/msgpack"}},
    ):
        response = httpx.Response(400, request=request, **body)
        assert "'[REDACTED]' is not valid" in format_response(response)
        assert "'s3cret' is not valid" in format_response(response, NO_REDACTION)


def test_response_codec_decides_what_is_read():
    """A mislabelled body is read as the stage's checks read it."""
    response = httpx.Response(
        200, headers={"content-type": "application/octet-stream"}, content=pack_msgpack({"token": "s3cret"}), extensions={RESPONSE_CODEC_EXTENSION: "msgpack"}
    )
    assert '"token": "[REDACTED]"' in format_response(response)


def test_binary_body_is_shown_by_the_size_sent():
    response = httpx.Response(200, headers={"content-type": "application/octet-stream"}, content=b'{"token": "s3cret"}')
    assert format_response(response).endswith("<Binary content: 19 bytes>")


def test_response_text_is_decoded_by_its_charset():
    response = httpx.Response(200, headers={"content-type": "text/plain; charset=iso-8859-1"}, content='{"token": "s3cret", "name": "\u00e9"}'.encode("iso-8859-1"))
    assert format_response(response).endswith('{"token": "[REDACTED]", "name": "\u00e9"}')


def test_multipart_parts_hide_secrets():
    request = _multipart_request(
        (b'Content-Disposition: form-data; name="password"', b"s3cret"),
        (b'Content-Disposition: form-data; name="private_key"; filename="k"', b"\xff\x00s3cret"),
        (b'Content-Disposition: form-data; name="image"; filename="i"', b"\xff\xd8\xff\xe0"),
    )
    body = format_request(request).split("\n\n", 1)[1]
    assert body == _lines(
        "--XyZ",
        'Content-Disposition: form-data; name="password"',
        "",
        "[REDACTED]",
        "--XyZ",
        'Content-Disposition: form-data; name="private_key"; filename="k"',
        "",
        "[REDACTED]",
        "--XyZ",
        'Content-Disposition: form-data; name="image"; filename="i"',
        "",
        "<Binary content: 4 bytes>",
        "--XyZ--",
    )


def test_secret_on_the_cut_is_not_half_shown():
    """Hidden before the report cuts the body."""
    form = "a=" + "x" * 985 + "&password=" + "s3cret" * 20
    request = httpx.Request("POST", "https://x.test/login", headers={"content-type": "application/x-www-form-urlencoded"}, content=form.encode())
    assert format_request(request).endswith("&password=[RE... (truncated)")
    command = format_curl(request)
    assert "&password=[REDACTED]'" in command
    assert "s3c" not in command


def test_curl_body_sizes_are_those_sent():
    form = "password=" + "s" * 12_000
    request = httpx.Request("POST", "https://x.test/login", headers={"content-type": "application/x-www-form-urlencoded"}, content=form.encode())
    command = format_curl(request)
    assert "The body, 12009 characters, is too long to show: save it as body.txt to send it." in command
    assert "[REDACTED]" not in command


class TestConnectionExchange:
    """format_connection_exchange: a connection stage's report section, from
    the carrier's snapshot (`connections.ConnectionExchange`)."""

    ADAPTER = "tests.unit.connections_test_helpers:FakeAdapter"

    def _exchange(self, **fields) -> ConnectionExchange:
        return ConnectionExchange(**{"connection": "device", "adapter": self.ADAPTER, "generation": 2, "session_age": 1.5, **fields})

    def test_taken(self):
        exchange = self._exchange(
            sent={"op": "ping", "id": 1},
            sent_return={"seq": 7},
            match={"op": "pong", "id": "{{ sent.seq }}"},
            timeout=5.0,
            mode="message",
            waited=0.0123,
            result="taken",
            taken=Arrival(4, 0.01, {"op": "pong", "id": 7}),
        )
        assert format_connection_exchange(exchange) == "\n".join(
            [
                f"Connection 'device' (adapter {self.ADAPTER}), open 2, 1.500 s old",
                "Sent:",
                '{\n  "op": "ping",\n  "id": 1\n}',
                "send() returned:",
                '{\n  "seq": 7\n}',
                "Expect:",
                # As declared: the template, never what it rendered to.
                '{\n  "op": "pong",\n  "id": "{{ sent.seq }}"\n}',
                "Timeout: 5 s, waited 0.012 s",
                "Result: took a message",
                "#4 at +0.010 s after the send",
                '{\n  "op": "pong",\n  "id": 7\n}',
                "Not considered: 0 messages queued before the send, 0 dropped by inbox_limit",
            ]
        )

    @pytest.mark.parametrize(
        ("timeout", "written"), [(5.0, "5"), (0.05, "0.05"), (1000000.0, "1000000"), (0.1234567, "0.1234567")], ids=["whole", "fraction", "a-million", "seven-decimals"]
    )
    def test_the_timeout_is_written_as_the_scenario_writes_it(self, timeout, written):
        """As the stage's failure writes it (`utils.seconds_text`): ``:g``
        wrote a million as 1e+06, and six digits of any other."""
        section = format_connection_exchange(self._exchange(timeout=timeout, mode="message", waited=0.5, result="timeout"))
        assert f"Timeout: {written} s, waited 0.500 s" in section.splitlines()

    def test_timeout_lists_what_was_considered_late_and_left_out(self):
        match = ConnectionExpect.model_validate({"match": {"id": 2, "n": {"gt": 1}}}).match
        exchange = self._exchange(
            sent={"op": "ping"},
            match=match,
            timeout=0.3,
            mode="message",
            waited=0.301,
            result="timeout",
            considered=(Arrival(3, 0.004, {"id": 1}, Miss("JMESPath 'id' doesn't match: expected 2, got 1")),),
            late=(Arrival(4, 0.35, {"id": 2}),),
            earlier=2,
            dropped=5,
        )
        text = format_connection_exchange(exchange)
        assert 'Expect:\n{\n  "id": 2,\n  "n": {\n    "gt": 1\n  }\n}' in text
        assert "Result: timed out, no message matched" in text
        assert "Considered, not matching (1 message):\n#3 at +0.004 s after the send: JMESPath 'id' doesn't match: expected 2, got 1\n{\n  \"id\": 1\n}" in text
        assert 'Late, within 0.2 s after the deadline, left queued:\n#4 at +0.350 s after the send (late)\n{\n  "id": 2\n}' in text
        assert text.endswith("Not considered: 2 messages queued before the send, 5 dropped by inbox_limit")

    def test_messages_dropped_unseen_during_the_wait_are_said(self):
        exchange = self._exchange(sent={"op": "x"}, match="n == `0`", timeout=1.0, mode="absent", waited=1.0, result="absent", unseen=3, dropped=5)
        text = format_connection_exchange(exchange)
        assert text.endswith("Not considered: 0 messages queued before the send, 5 dropped by inbox_limit (3 of them before the wait could look at them)")
        # The wait failed the stage: its result does not read as a pass.
        assert "Result: no message it looked at matched, but 3 messages dropped before it could: it cannot tell" in text
        assert "as expected" not in text

    def test_considered_list_is_capped_at_the_last_ones(self):
        considered = tuple(Arrival(seq, -1.0, {"n": seq}, Miss("no")) for seq in range(1, 26))
        text = format_connection_exchange(self._exchange(match="n == `0`", timeout=1.0, mode="message", waited=1.0, result="timeout", considered=considered))
        assert "Expect: n == `0`" in text, "an expression is shown as written"
        assert "Considered, not matching (25 messages):\n(5 earlier not shown)\n#6 at -1.000 s from the wait: no" in text
        assert "#5 " not in text
        assert "#25 at" in text
        # Nothing was sent, so nothing was left out as older than a send.
        assert text.endswith("Not considered: 0 dropped by inbox_limit")

    @pytest.mark.parametrize(
        ("fields", "lines"),
        [
            pytest.param(
                {"mode": "absent", "match": "op == 'push'", "result": "seen", "taken": Arrival(1, 0.2, {"op": "push"})},
                ["Expect: no message matching op == 'push'", "Result: a message matched, where none should", "#1 at +0.200 s from the wait"],
                id="absent-hit",
            ),
            pytest.param({"mode": "absent", "result": "absent"}, ["Expect: no message matching any message", "Result: no message matched, as expected"], id="absent-passed"),
            pytest.param(
                {"mode": "closed", "result": "closed", "end": ReaderEnd(ConnectionResetError("reset"))},
                ["Expect: the connection to end", "Result: the connection ended, as expected", "Reader: failed: ConnectionResetError: reset"],
                id="closed",
            ),
            pytest.param({"mode": "closed", "result": "timeout"}, ["Result: timed out, the connection did not end"], id="closed-timeout"),
            pytest.param(
                {"mode": "message", "result": "ended", "end": ReaderEnd(None)},
                ["Result: the connection ended while the stage waited", "Reader: closed by the other side"],
                id="reader-ended",
            ),
            # An error before the wait (a match that did not render) leaves no outcome.
            pytest.param({"mode": "message"}, ["Result: the wait did not finish (see the failure message)"], id="no-outcome"),
        ],
    )
    def test_how_the_wait_ended(self, fields, lines):
        text = format_connection_exchange(self._exchange(timeout=1.0, waited=1.0, **fields)).split("\n")
        for line in lines:
            assert line in text

    def test_open_and_reader_end_without_a_wait(self):
        exchange = self._exchange(opened=True, connected={"greeting": "hello", "token": "t"}, end=ReaderEnd(None), dropped=3)
        assert format_connection_exchange(exchange) == "\n".join(
            [
                f"Connection 'device' (adapter {self.ADAPTER}), open 2, 1.500 s old",
                "Opened: connect() returned",
                '{\n  "greeting": "hello",\n  "token": "[REDACTED]"\n}',
                "Not considered: 3 dropped by inbox_limit",
                "Reader: closed by the other side",
            ]
        )

    def test_open_returning_nothing_and_no_session(self):
        assert format_connection_exchange(self._exchange(opened=True)).endswith("Opened: connect() returned nothing")
        # A stage that failed before it had a session, or only closes a connection never opened.
        assert format_connection_exchange(ConnectionExchange("device", self.ADAPTER)) == f"Connection 'device' (adapter {self.ADAPTER}), not open"

    def test_reader_end_the_plugin_caused_is_not_shown(self):
        assert "Reader" not in format_connection_exchange(self._exchange(end=ReaderEnd(OSError("closed"), after_stop=True)))

    @pytest.mark.parametrize(
        ("debug", "shown"),
        [
            pytest.param("raw: 00ff\nline two", "debug_info():\nraw: 00ff\nline two", id="verbatim"),
            # A token in it is shown: it is the adapter's own text.
            pytest.param("token=abc", "debug_info():\ntoken=abc", id="never-redacted"),
            pytest.param(RuntimeError("no buffer"), "debug_info():\n<debug_info() failed: RuntimeError: no buffer>", id="raising-captured"),
        ],
    )
    def test_debug_info(self, debug, shown):
        """Taken by the snapshot (`connections.debug_text`), which a raising one cannot fail."""
        helpers.peer("report", debug=debug)
        registry = Connections()
        try:
            session, _ = registry.open("device", self.ADAPTER, {"peer": "report"}, 1.0, 10, label="Report")
            snapshot = ExchangeRecord("device", self.ADAPTER, session=session).freeze()
        finally:
            registry.close_all()
        assert format_connection_exchange(snapshot).endswith(shown)

    def test_without_debug_info(self):
        assert "debug_info" not in format_connection_exchange(self._exchange())

    def test_values_json_has_no_form_for(self):
        """Bytes as hex, as a MessagePack body's; anything else as its repr."""
        text = format_connection_exchange(self._exchange(sent={"raw": b"\x00\xff", "long": b"\x01" * 70, "when": {1, 2}}))
        assert '"raw": "<bytes: 00ff>"' in text
        assert f'"long": "<bytes: {"01" * 64}... (70 bytes)>"' in text
        assert '"when": "{1, 2}"' in text

    def test_message_json_cannot_show_is_its_repr(self):
        cyclic: dict = {"a": 1}
        cyclic["self"] = cyclic
        text = format_connection_exchange(self._exchange(sent=cyclic, sent_return={(1, 2): "tuple key"}))
        assert "Sent:\n{'a': 1, 'self': {...}}" in text
        assert "send() returned:\n{(1, 2): 'tuple key'}" in text

    def test_deep_message_is_cut_not_a_recursion_error(self):
        message: dict = {}
        current = message
        for _ in range(BEYOND_RECURSION_LIMIT):
            current["next"] = current = {}
        text = format_connection_exchange(self._exchange(sent=message))
        assert text.endswith("... (truncated)")
        assert len(text) < 1200

    def test_message_neither_json_nor_repr_can_show_is_a_line_saying_so(self):
        """A value whose repr raises (what a template rendered ``send`` to):
        the rest of the section is still shown."""

        class Unshowable:
            def __repr__(self) -> str:
                raise RuntimeError("no repr")

        text = format_connection_exchange(self._exchange(sent={"v": Unshowable()}, debug_info="still here"))
        assert "Sent:\n<message cannot be shown: RuntimeError>\ndebug_info():\nstill here" in text

    def test_long_message_is_cut_at_the_body_cap(self):
        text = format_connection_exchange(self._exchange(sent={"data": "x" * 5000}))
        assert text.endswith("... (truncated)")
        assert text.count("x") == 1000 - len('{\n  "data": "')

    def test_messages_are_redacted_by_key(self):
        """Each message the section shows, and each miss reason's quote of one;
        the declared match is shown as declared."""
        exchange = self._exchange(
            sent={"op": "login", "Password": "pw-sent"},
            sent_return={"auth": {"token": "tok-returned"}},
            match={"user.token": "{{ token }}"},
            timeout=1.0,
            mode="message",
            waited=1.0,
            result="timeout",
            considered=(Arrival(1, 0.1, {"user": {"token": "tok-considered"}}, Miss('JMESPath \'user.token\' doesn\'t match: expected "x", got "tok-considered"')),),
            late=(Arrival(2, 1.1, {"items": [{"api_key": b"\x01"}]}),),
        )
        text = format_connection_exchange(exchange)
        for secret in ("pw-sent", "tok-returned", "tok-considered", "<bytes: 01>"):
            assert secret not in text
        assert text.count("[REDACTED]") == 5
        assert '"user.token": "{{ token }}"' in text
        assert "pw-sent" in format_connection_exchange(exchange, redaction=NO_REDACTION)
