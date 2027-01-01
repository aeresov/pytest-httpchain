"""HAR 1.2 export of a test's httpx request/response pairs.

Unredacted unless a `Redaction` is passed (``httpchain_har_redact``): a HAR is
usually replayed, which needs the real credentials. With one, the bodies are
written as their redacted copies (`body_redaction.copy_body`), like everything
else that can hold a credential, and every size is still the real message's: a
body's as sent or received (`_received_size`), and a response's
``content.size`` as decoded, with ``content.compression`` where that is larger.
"""

import base64
import functools
import hashlib
import json
import re
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse

import httpx

from pytest_httpchain.body_redaction import copy_body, copy_response

# `Exchange` (a request, its response or None, and when it went on the wire)
# is the one errors defines, where a failure carries those it saw; the name is
# importable from here too, as what the HAR export writes.
from pytest_httpchain.errors import Exchange as Exchange  # re-exported: the carrier imports it from here
from pytest_httpchain.redaction import NO_REDACTION, Redaction
from pytest_httpchain.utils import request_content
from pytest_httpchain.wire_codec import RESPONSE_CODEC_EXTENSION


@functools.cache
def _get_version() -> str:
    """Cached: the lookup scans installed-distribution metadata, which cannot
    change in-process."""
    try:
        return version("pytest-httpchain")
    except PackageNotFoundError:
        return "unknown"


def _format_cookies(cookies: httpx.Cookies, redaction: Redaction) -> list[dict[str, Any]]:
    """Serialize jar entries without collapsing cookies by name.

    ``httpx.Cookies.items()`` performs a name-only lookup and raises
    ``CookieConflict`` when the same name exists at different paths/domains — a
    valid and common response. Iterating the jar preserves each scoped cookie.
    """
    result: list[dict[str, Any]] = []
    for cookie in cookies.jar:
        item: dict[str, Any] = {
            "name": cookie.name,
            # The jar is parsed from Set-Cookie, so that header's rule covers it.
            "value": redaction.cookie_value("set-cookie", cookie.value or ""),
            "secure": bool(cookie.secure),
            "httpOnly": cookie.has_nonstandard_attr("HttpOnly"),
        }
        if cookie.path:
            item["path"] = cookie.path
        if cookie.domain:
            item["domain"] = cookie.domain
        if cookie.expires is not None:
            item["expires"] = datetime.fromtimestamp(cookie.expires, UTC).isoformat()
        result.append(item)
    return result


def _parse_cookie_header(cookie_header: str, redaction: Redaction) -> list[dict[str, str]]:
    # An empty header splits to [""], which carries no "=" and so yields nothing.
    pairs = (pair.partition("=") for pair in cookie_header.split(";"))
    return [{"name": name.strip(), "value": redaction.cookie_value("cookie", value.strip())} for name, separator, value in pairs if separator]


def _format_headers(headers: httpx.Headers, redaction: Redaction) -> list[dict[str, str]]:
    # multi_items(), not items(): the latter comma-folds repeated names, which
    # RFC 6265 forbids for Set-Cookie precisely because cookie attributes
    # contain commas — folding two cookies corrupts both.
    return [{"name": name, "value": value} for name, value in redaction.header_items(headers)]


def _format_query_string(url: httpx.URL, redaction: Redaction) -> list[dict[str, str]]:
    # parse_qsl, not parse_qs: the latter groups a repeated name's values under
    # its first occurrence, so `a=1&b=2&a=3` would be recorded as a, a, b.
    return [{"name": name, "value": redaction.query_param(name, value)} for name, value in parse_qsl(urlparse(str(url)).query, keep_blank_values=True)]


def _mime_type(content_type: str) -> str:
    return content_type.split(";")[0].strip() if content_type else "application/octet-stream"


def _body_text(content: bytes) -> dict[str, str]:
    """HAR ``text`` for a body: UTF-8 as is, anything else base64 with ``encoding`` set."""
    try:
        return {"text": content.decode("utf-8")}
    except UnicodeDecodeError:
        return {"text": base64.b64encode(content).decode("ascii"), "encoding": "base64"}


def _format_post_data(content: bytes | None, content_type: str, redaction: Redaction) -> dict[str, Any] | None:
    """HAR ``postData`` for a request body as `request_content` captured it,
    sent as ``content_type``, through ``redaction``; None for no body, or one
    not captured."""
    if not content:
        return None

    body_text = _body_text(copy_body(content, content_type, redaction).content)
    post_data: dict[str, Any] = {"mimeType": _mime_type(content_type), **body_text}

    if "application/x-www-form-urlencoded" in content_type.lower() and "encoding" not in body_text:
        # HAR params are repeated scalar name/value records, not one record with
        # an array value. parse_qsl also preserves the body's original ordering.
        post_data["params"] = [{"name": name, "value": value} for name, value in parse_qsl(body_text["text"], keep_blank_values=True)]

    return post_data


def _received_size(response: httpx.Response) -> int:
    """The size of a response's body as received, before its
    ``Content-Encoding`` was decoded: httpx counts the bytes of the stream it
    reads one from. A response read from no stream (one built with its
    content, as a mock transport's is) has none counted, and its size is then
    the content's."""
    return response.num_bytes_downloaded or len(response.content)


def _format_response_content(response: httpx.Response, redaction: Redaction) -> dict[str, Any]:
    content_type = response.headers.get("content-type", "")
    size = len(response.content)
    content: dict[str, Any] = {"size": size}
    # What the encoding saved: left out where that is nothing, or not known.
    if (saved := size - _received_size(response)) > 0:
        content["compression"] = saved
    content["mimeType"] = _mime_type(content_type)
    if response.content:
        codec = response.extensions.get(RESPONSE_CODEC_EXTENSION, "auto")
        content |= _body_text(copy_response(response, redaction, codec).content)
    return content


def _calculate_headers_size(headers: httpx.Headers) -> int:
    # ": " (2) + CRLF (2) per header line; multi_items() so repeated headers are
    # counted as the separate wire lines they are. Always the real values: the
    # size is what went on the wire, which a redacted entry does not change.
    return sum(len(name) + len(value) + 4 for name, value in headers.multi_items())


def _response_elapsed_ms(response: httpx.Response) -> float:
    """Elapsed milliseconds, or 0 when httpx has not recorded them (reading
    ``elapsed`` too early raises, and synthetic responses may lack it)."""
    try:
        elapsed = response.elapsed
    except (RuntimeError, AttributeError):
        return 0
    return elapsed.total_seconds() * 1000


def request_response_to_har_entry(
    request: httpx.Request,
    response: httpx.Response | None,
    started_datetime: datetime | None = None,
    redaction: Redaction = NO_REDACTION,
) -> dict[str, Any]:
    """One HAR entry for a request and its response.

    ``response`` is None when none was received (timeout, connection error); the
    entry then carries a synthesized ``status: 0`` response, as browser exports
    do for aborted requests. ``redaction`` applies to the URLs, headers, cookies,
    query string and bodies.
    """
    if started_datetime is None:
        started_datetime = datetime.now(UTC)

    elapsed_ms = _response_elapsed_ms(response) if response is not None else 0

    http_version = (response.http_version if response is not None else None) or "HTTP/1.1"

    if response is not None:
        response_har: dict[str, Any] = {
            "status": response.status_code,
            "statusText": response.reason_phrase or "",
            "httpVersion": http_version,
            "cookies": _format_cookies(response.cookies, redaction),
            "headers": _format_headers(response.headers, redaction),
            "content": _format_response_content(response, redaction),
            "redirectURL": redaction.header("location", response.headers.get("location", "")),
            "headersSize": _calculate_headers_size(response.headers),
            "bodySize": _received_size(response),
        }
    else:
        response_har = {
            "status": 0,
            "statusText": "",
            "httpVersion": http_version,
            "cookies": [],
            "headers": [],
            "content": {"size": 0, "mimeType": "x-unknown"},
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": -1,
        }

    # -1 is HAR's "unknown", for a body request_content does not capture: a
    # stream that is not plain bytes, which the plugin never sends itself (its
    # multipart bodies are encoded to bytes, and captured as any other body).
    content = request_content(request)
    body_size = -1 if content is None else len(content)

    entry: dict[str, Any] = {
        "startedDateTime": started_datetime.isoformat(),
        "time": elapsed_ms,
        "request": {
            "method": request.method,
            "url": redaction.url(request.url),
            "httpVersion": http_version,
            "cookies": _parse_cookie_header(request.headers.get("cookie", ""), redaction),
            "headers": _format_headers(request.headers, redaction),
            "queryString": _format_query_string(request.url, redaction),
            "headersSize": _calculate_headers_size(request.headers),
            "bodySize": body_size,
        },
        "response": response_har,
        "cache": {},
        "timings": {
            "send": -1,
            "wait": elapsed_ms if elapsed_ms > 0 else -1,
            "receive": -1,
        },
    }

    if response is None:
        entry["comment"] = "No response received (request failed or timed out)"

    post_data = _format_post_data(content, request.headers.get("content-type", ""), redaction)
    if post_data:
        entry["request"]["postData"] = post_data  # ty: ignore[invalid-assignment]

    return entry


def create_har_log(entries: list[dict[str, Any]], comment: str | None = None) -> dict[str, Any]:
    """Wrap HAR entries in the log envelope."""
    har: dict[str, Any] = {
        "log": {
            "version": "1.2",
            "creator": {
                "name": "pytest-httpchain",
                "version": _get_version(),
            },
            "entries": entries,
        }
    }

    if comment:
        har["log"]["comment"] = comment

    return har


# A node ID carries path separators, "::", and whatever a parametrize id holds —
# "?", "*", quotes, control characters, all illegal in a Windows filename — so the
# safe set is enumerated instead of chased with a deny-list. Restricting it to
# ASCII also makes the cap below a byte count, which is what filesystems limit.
_UNSAFE_FILENAME_RUN = re.compile(r"[^A-Za-z0-9._-]+")

# Longest single path component ext4/APFS/NTFS accept. A deeply nested scenario
# path plus long parametrize ids reaches it, and an over-long name fails the write.
_MAX_FILENAME_BYTES = 255


def _har_filename(test_name: str) -> str:
    """HAR file name for a pytest node ID: safe on every filesystem, still readable."""
    stem = _UNSAFE_FILENAME_RUN.sub("_", test_name) or "har"
    # Both the substitution and the truncation below are lossy, so a digest of the
    # original node ID is what keeps distinct tests' files from overwriting each other.
    digest = f"-{hashlib.sha1(test_name.encode(), usedforsecurity=False).hexdigest()[:8]}"
    stem = stem[: _MAX_FILENAME_BYTES - len(digest) - len(".har")]
    return f"{stem}.har" if stem == test_name else f"{stem}{digest}.har"


def write_har_file(
    output_dir: Path,
    test_name: str,
    exchanges: list[Exchange],
    redaction: Redaction = NO_REDACTION,
) -> Path:
    """Write one test's exchanges to a HAR file and return its path.

    ``exchanges`` are ``(request, response, started)`` triples in execution
    order — one per iteration for a parallel stage. A ``started`` of None falls
    back to write time.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    filepath = output_dir / _har_filename(test_name)

    entries = [request_response_to_har_entry(request, response, started, redaction) for request, response, started in exchanges]
    har = create_har_log(entries, comment=f"Test: {test_name}")

    filepath.write_text(json.dumps(har, indent=2, ensure_ascii=False), encoding="utf-8")

    return filepath
