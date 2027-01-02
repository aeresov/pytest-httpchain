"""HTTP request/response formatting for the report sections, and a
connection stage's exchange (`format_connection_exchange`).

Headers, URLs, bodies and a connection's messages are shown through a
`Redaction`, which defaults to the ``httpchain_redact_*`` ini defaults: a body
as its redacted copy (`body_redaction`), which is the body itself where nothing
is hidden, and a message as `Redaction.message` shows it. A size
is always that of what was sent.
"""

import codecs
import json
import shlex
from dataclasses import dataclass
from typing import Any

import httpx
import msgpack

from pytest_httpchain.body_redaction import Multipart, MultipartPart, copy_body, copy_response, split_multipart
from pytest_httpchain.connections import LATE_WINDOW, Arrival, ConnectionExchange, count, dumped_match
from pytest_httpchain.redaction import DEFAULT_REDACTION, REDACTED, Redaction
from pytest_httpchain.utils import JSON_PARSE_ERRORS, request_content, response_text, seconds_text
from pytest_httpchain.wire_codec import MSGPACK_DECODE_ERRORS, RESPONSE_CODEC_EXTENSION, is_msgpack_content_type, selected_codec, timestamp_text, unpack_msgpack

_MAX_BODY_CHARS = 1000

# How much of a multipart part `_part_text` decodes at a time.
_DECODE_CHUNK = 1 << 20

_PRETTY_JSON = json.JSONEncoder(indent=2, ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class _Extension:
    """An application's MessagePack extension value, as `_msgpack_body` reads
    one. Not msgpack's own ``ExtType``, a tuple, which JSON writes as a list;
    and no text, which a map could be keyed by: a map keyed by an extension
    value stays refused, as it is where the body's copy is made. One that
    ``ExtType`` refuses, of a type MessagePack keeps for itself, is refused
    here too: the copy is made from a read with ``ExtType``, and a body that
    read refused comes back as sent, nothing in it hidden."""

    code: int
    data: bytes

    def __post_init__(self) -> None:
        msgpack.ExtType(self.code, self.data)


def _hex(value: bytes) -> str:
    shown = value[:64].hex()
    return f"{shown}... ({len(value)} bytes)" if len(value) > 64 else shown


def _msgpack_display(value: Any) -> Any:
    """A MessagePack value JSON has no form for: bytes as hex, an extension
    value as its code and its data in hex, a timestamp as a failure's line
    writes one too (`timestamp_text`). Anything else is its repr: one value
    hides no body."""
    if isinstance(value, bytes):
        return f"<bytes: {_hex(value)}>"
    if isinstance(value, _Extension):
        return f"<ext {value.code}: {_hex(value.data)}>"
    if isinstance(value, msgpack.Timestamp):
        return timestamp_text(value)
    return repr(value)


_PRETTY_MSGPACK = json.JSONEncoder(indent=2, ensure_ascii=False, default=_msgpack_display)


def _is_textual_content_type(content_type: str) -> bool:
    """True when the Content-Type looks like text we can safely display."""
    ct = content_type.lower()
    return ct.startswith("text/") or "json" in ct or "xml" in ct or "x-www-form-urlencoded" in ct


def _message_lines(start_line: str, headers: httpx.Headers, body: str | None, redaction: Redaction) -> str:
    """Assemble one HTTP message: start line, headers, blank line, optional body."""
    lines = [start_line, *(f"{name}: {value}" for name, value in redaction.header_items(headers)), ""]
    if body is not None:
        lines.append(body)
    return "\n".join(lines)


def format_request(request: httpx.Request, redaction: Redaction = DEFAULT_REDACTION) -> str:
    """Format an httpx Request for display."""
    content = request_content(request)
    content_type = request.headers.get("content-type", "")
    body = None
    if content is None:
        body = "<Streaming body: not captured>"
    elif (parts := _format_multipart(content, content_type, redaction)) is not None:
        body = _format_body_text(parts)
    elif content:
        shown = copy_body(content, content_type, redaction).content
        if is_msgpack_content_type(content_type):
            body = _msgpack_body(content, shown)
        else:
            try:
                decoded = shown.decode()
            except UnicodeDecodeError:
                body = _binary(len(content))
            else:
                body = _format_body_text(decoded)
                if "application/json" in content_type.lower():
                    try:
                        body = _format_encoded(_PRETTY_JSON, json.loads(decoded))
                    except JSON_PARSE_ERRORS:
                        # A JSON body that fails to parse is malformed text, not binary.
                        pass

    return _message_lines(f"{request.method} {redaction.url(request.url)}", request.headers, body, redaction)


def _format_multipart(content: bytes, content_type: str, redaction: Redaction) -> str | None:
    """A multipart body shown part by part: each part's headers, then its
    content as text, or in place of binary content its size, which would
    otherwise hide the text parts too behind one ``<Binary content>``. A part
    ``redaction`` hides (`Multipart.shown`) shows as that, binary or not.

    None for a body that `split_multipart` finds to be none, which is then
    shown as any other body is.

    Read by its parts' offsets rather than split: the report shows ``_MAX_BODY_CHARS``
    of it, so a part past them is only found, not decoded (whether the body
    is multipart is still a question of all of it), and a part shown is
    decoded no further than it is shown (`_part_text`). Split and decoded, a
    large upload was copied four times over for a report of a thousand
    characters.
    """
    multipart = split_multipart(content, content_type, redaction)
    if multipart is None:
        return None
    lines: list[str] = []
    shown = 0  # the lines' length so far, a newline after each
    for part in multipart.parts:
        # Each line of the part starts past `shown`, so its first `room`
        # characters reach past what is shown, and a part after them is not.
        room = _MAX_BODY_CHARS + 1 - shown
        if room <= 0:
            break
        # Cut past any character shown: one takes 4 bytes at most, and one
        # the cut splits (3 bytes at most) is replaced.
        headers = content[part.headers : min(part.headers_end, part.headers + 4 * room + 8)]
        part_lines = [f"--{multipart.boundary}", headers.decode(errors="replace").replace("\r\n", "\n"), "", _part_text(multipart, part, room)]
        lines += part_lines
        shown += sum(len(line) + 1 for line in part_lines)
    lines.append(f"--{multipart.boundary}--")
    return "\n".join(lines)


def _part_text(multipart: Multipart, part: MultipartPart, room: int) -> str:
    """A multipart part's content as its first ``room`` characters of text, or
    in place of binary content its size, or what redaction leaves of it.

    Whether it is text is still a question of all of it, as for any body, so
    it is decoded throughout, but a chunk at a time and keeping no more than
    it shows: decoded whole, a large file would be copied as a whole again.
    """
    if (shown := multipart.shown(part)) is not None:
        return shown
    content = multipart.content
    decoder = codecs.getincrementaldecoder("utf-8")()
    text = ""
    try:
        for offset in range(part.start, part.end, _DECODE_CHUNK):
            text += decoder.decode(content[offset : min(offset + _DECODE_CHUNK, part.end)])[: room - len(text)]
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return _binary(part.end - part.start)
    return text


def format_response(response: httpx.Response, redaction: Redaction = DEFAULT_REDACTION) -> str:
    """Format an httpx Response for display."""
    body = None
    if response.content:
        content_type = response.headers.get("Content-Type", "")
        codec = response.extensions.get(RESPONSE_CODEC_EXTENSION, "auto")
        is_msgpack = selected_codec(codec, content_type) == "msgpack"
        if not is_msgpack and not _is_textual_content_type(content_type):
            body = _binary(len(response.content))
        else:
            shown = copy_response(response, redaction, codec).content
            if is_msgpack:
                body = _msgpack_body(response.content, shown)
            else:
                body = _format_body_text(response_text(response, shown))
                if "application/json" in content_type.lower():
                    try:
                        body = _format_encoded(_PRETTY_JSON, json.loads(shown))
                    except JSON_PARSE_ERRORS:
                        # Undecodable or too deeply nested bodies show as text.
                        pass

    http_version = response.http_version or "HTTP/1.1"
    return _message_lines(f"{http_version} {response.status_code} {response.reason_phrase}", response.headers, body, redaction)


def _msgpack_body(content: bytes, shown: bytes) -> str:
    """The copy ``shown`` of a MessagePack body, a request's or a response's,
    as pretty JSON (what JSON has no form for as `_msgpack_display` shows
    it), or the size of the body, ``content``, where it does not decode, or
    JSON cannot write it: a map keyed by binary, which names nothing for the
    copy to hide by.

    A copy that is not the body itself is decoded only where the body reads
    too, as its copy is made from it (`unpack_msgpack`): one that read
    refuses is copied as the text it may be, nothing in it hidden by name,
    and what is replaced in the text can leave bytes that read."""
    try:
        if shown is not content:
            unpack_msgpack(content)
        return _format_encoded(_PRETTY_MSGPACK, unpack_msgpack(shown, ext_hook=_Extension))
    except MSGPACK_DECODE_ERRORS:
        return _binary(len(content))


def _binary(size: int) -> str:
    """What a report shows in place of a body, or a multipart part, that is not text."""
    return f"<Binary content: {size} bytes>"


def _format_encoded(encoder: json.JSONEncoder, value: Any) -> str:
    """``value`` pretty-printed by ``encoder``, rendering only as much as the
    report shows.

    Indentation grows with depth, so a deeply nested body renders in full to
    a size quadratic in its own (a 10 kB body 5,000 levels deep renders to
    50 MB) only to be cut to ``_MAX_BODY_CHARS``. The encoder streams, so stop
    once past the cap.
    """
    chunks: list[str] = []
    length = 0
    for chunk in encoder.iterencode(value):
        chunks.append(chunk)
        length += len(chunk)
        if length > _MAX_BODY_CHARS:
            break
    return _format_body_text("".join(chunks))


def _format_body_text(text: str) -> str:
    if len(text) > _MAX_BODY_CHARS:
        return f"{text[:_MAX_BODY_CHARS]}... (truncated)"
    return text


# How many of the messages a wait considered, or saw late, a report lists: the last ones.
_MAX_LISTED_MESSAGES = 20


def _message_display(value: Any) -> Any:
    """A message value JSON has no form for: bytes as hex, as a MessagePack
    body shows them, anything else as its repr."""
    if isinstance(value, bytes | bytearray):
        return _msgpack_display(bytes(value))
    return repr(value)


_PRETTY_MESSAGE = json.JSONEncoder(indent=2, ensure_ascii=False, default=_message_display)


def _format_message(message: Any, redaction: Redaction) -> str:
    """One message, pretty JSON through ``redaction``, cut as a body is. One
    JSON cannot show (a key that is no string, a container holding itself) is
    its repr; one neither can (a value whose repr raises), a line saying so:
    the section shows the rest."""
    shown = redaction.message(message)
    try:
        return _format_encoded(_PRETTY_MESSAGE, shown)
    except Exception:
        pass
    try:
        return _format_body_text(repr(shown))
    except Exception as e:
        return f"<message cannot be shown: {type(e).__name__}>"


def _declared(match: Any) -> str:
    """An ``expect.match`` as the scenario declares it: an expression as
    written, an object of expectations as JSON, its templates unrendered."""
    if match is None:
        return "any message"
    if isinstance(match, str):
        return match
    return _format_encoded(_PRETTY_JSON, dumped_match(match))


def _arrivals(title: str, arrivals: tuple[Arrival, ...], relative_to: str, redaction: Redaction, *, late: bool = False) -> list[str]:
    """A list of messages a wait saw, the last `_MAX_LISTED_MESSAGES` of
    them, each with its place, its arrival time and why it did not match."""
    lines = [f"{title}:"]
    if len(arrivals) > _MAX_LISTED_MESSAGES:
        lines.append(f"({len(arrivals) - _MAX_LISTED_MESSAGES} earlier not shown)")
        arrivals = arrivals[-_MAX_LISTED_MESSAGES:]
    for arrival in arrivals:
        heading = f"#{arrival.seq} at {arrival.at:+.3f} s {relative_to}"
        if late:
            heading += " (late)"
        if arrival.miss is not None:
            heading += f": {redaction.message_text(arrival.miss.reason, arrival.message)}"
        lines.extend((heading, _format_message(arrival.message, redaction)))
    return lines


# How each way a wait can end reads in the report (`connections.ExpectResult`).
_RESULTS = {
    "taken": "took a message",
    "seen": "a message matched, where none should",
    "timeout": "timed out, no message matched",
    "absent": "no message matched, as expected",
    "closed": "the connection ended, as expected",
    "ended": "the connection ended while the stage waited",
}


def format_connection_exchange(exchange: ConnectionExchange, redaction: Redaction = DEFAULT_REDACTION) -> str:
    """A connection stage's report section: the connection and its session;
    what ``connect()`` returned when the stage opened it; the message sent and
    what ``send()`` returned; the wait, its match as declared, its timeout
    and how long it took, and how it ended: the message taken or, when none
    matched, the messages considered and why each did not match, those that
    arrived just after the deadline, and how many were left out; how the
    session's reader ended, if it has; and the adapter's ``debug_info()``,
    verbatim.

    Each message is shown through ``redaction`` (`Redaction.message`), as
    pretty JSON cut at the body cap, bytes as hex.
    """
    if exchange.generation is not None and exchange.session_age is not None:
        session = f", open {exchange.generation}, {exchange.session_age:.3f} s old"
    else:
        # A stage that failed before it had one, or only closes a connection never opened.
        session = ", not open"
    lines = [f"Connection '{exchange.connection}' (adapter {exchange.adapter}){session}"]
    if exchange.opened:
        if exchange.connected is None:
            lines.append("Opened: connect() returned nothing")
        else:
            lines.extend(("Opened: connect() returned", _format_message(exchange.connected, redaction)))
    if exchange.sent is not None:
        lines.extend(("Sent:", _format_message(exchange.sent, redaction)))
        if exchange.sent_return is not None:
            lines.extend(("send() returned:", _format_message(exchange.sent_return, redaction)))
    relative_to = "after the send" if exchange.sent is not None else "from the wait"
    if exchange.mode is not None:
        declared = _declared(exchange.match)
        match exchange.mode:
            case "closed":
                lines.append("Expect: the connection to end")
            case "absent":
                lines.extend(("Expect: no message matching", declared) if "\n" in declared else (f"Expect: no message matching {declared}",))
            case _:
                lines.extend(("Expect:", declared) if "\n" in declared else (f"Expect: {declared}",))
        timing = f"Timeout: {seconds_text(exchange.timeout)} s" if exchange.timeout is not None else "Timeout: not rendered"
        if exchange.waited is not None:
            timing += f", waited {exchange.waited:.3f} s"
        lines.append(timing)
        if exchange.result is None:
            lines.append("Result: the wait did not finish (see the failure message)")
        elif exchange.result == "timeout" and exchange.mode == "closed":
            lines.append("Result: timed out, the connection did not end")
        elif exchange.result == "absent" and exchange.unseen:
            lines.append(f"Result: no message it looked at matched, but {count(exchange.unseen, 'message')} dropped before it could: it cannot tell")
        else:
            lines.append(f"Result: {_RESULTS[exchange.result]}")
        if (taken := exchange.taken) is not None:
            lines.extend((f"#{taken.seq} at {taken.at:+.3f} s {relative_to}", _format_message(taken.message, redaction)))
        if exchange.considered:
            lines.extend(_arrivals(f"Considered, not matching ({count(len(exchange.considered), 'message')})", exchange.considered, relative_to, redaction))
        if exchange.late:
            lines.extend(_arrivals(f"Late, within {LATE_WINDOW:g} s after the deadline, left queued", exchange.late, relative_to, redaction, late=True))
        if exchange.result is not None:
            left_out = [f"{count(exchange.earlier, 'message')} queued before the send"] if exchange.sent is not None else []
            left_out.append(f"{exchange.dropped} dropped by inbox_limit" + (f" ({exchange.unseen} of them before the wait could look at them)" if exchange.unseen else ""))
            lines.append(f"Not considered: {', '.join(left_out)}")
    elif exchange.dropped:
        lines.append(f"Not considered: {exchange.dropped} dropped by inbox_limit")
    if exchange.end is not None and not exchange.end.after_stop:
        lines.append(f"Reader: {exchange.end.describe()}")
    if exchange.debug_info is not None:
        lines.extend(("debug_info():", exchange.debug_info))
    return "\n".join(lines)


# The codings of the Accept-Encoding httpx sends unless told otherwise: gzip
# and deflate, then br and zstd where their decoders are installed. curl's
# --compressed asks for those of them it was built to decode.
_DEFAULT_CODINGS = frozenset({"gzip", "deflate", "br", "zstd"})

# An Authorization header answering a Digest challenge: its response is
# computed from that challenge's nonce, so it is good for that request alone.
_DIGEST_SCHEME = "digest "

# The longest textual body a command spells out. Not `_MAX_BODY_CHARS`: a
# command cannot cut a body short, or it would send another one.
_MAX_CURL_BODY_CHARS = 10_000


def format_curl(request: httpx.Request, redaction: Redaction = DEFAULT_REDACTION) -> str:
    """A curl command sending ``request`` again, for a POSIX shell: its method,
    its URL and headers as `format_request` shows them, and the copy of its
    body that one shows, spelled as it was sent (`copy_body`).

    Every value (the URL, each header, a body) is quoted with ``shlex.quote``,
    in single quotes even where it would leave a word bare, so that quotes,
    newlines and non-ASCII text in it reach curl as they are. There is always
    ``--compressed`` beside an ``Accept-Encoding``, for curl to decode the
    answer as httpx does, and it stands for httpx's own list of codings
    (`_is_default_accept_encoding`); one the request set is kept as set,
    which curl then sends in place of its own. A value the redaction hides stays
    ``[REDACTED]``, and a comment above the command says to fill it in: a
    report is no place for a working credential. What the command cannot hold
    gets a comment too: a binary body or one longer than
    `_MAX_CURL_BODY_CHARS`, which the command reads from a file instead, and
    one httpx streamed, which `request_content` does not capture (the plugin
    sends none: its multipart bodies are bytes, sent with their boundary as
    any other body is); and a Digest ``Authorization``, which answered one
    challenge and is left out, with a comment to have curl answer a new one.

    The client's settings are not part of a request, so none are given: no
    TLS options (the command checks certificates as curl does by default), no
    proxy (curl reads the proxy environment variables, not ``client.proxy``).
    """
    notes: list[str] = []
    shown_url = redaction.url(request.url)
    redacted = shown_url != str(request.url)
    content = request_content(request)
    content_type = request.headers.get("content-type")

    options: list[str] = []
    if any(bracket in shown_url for bracket in "[]{}"):
        # curl reads [1-3] and {a,b} in a URL as ranges to request each of:
        # a query's filter[id]=1, or the [REDACTED] above.
        options.append("--globoff")

    # httpx decodes whatever encoding the answer comes in; curl only with
    # --compressed, which asks for its own list unless -H gives one.
    compressed = "accept-encoding" in request.headers
    for name, value in request.headers.multi_items():
        match name.lower():
            case "host" if value == request.url.netloc.decode("ascii"):
                # A header curl writes itself is left to it: Host from the URL,
                # unless the request set its own, for a virtual host.
                continue
            case "content-length" if content != b"":
                # Content-Length for the body it sends, or the one a comment
                # says to add; for none at all (a bodyless POST's 0) it writes
                # none.
                continue
            case "transfer-encoding" | "connection":
                # Transfer-Encoding for the body it sends, Connection for its
                # own connection.
                continue
            case "accept-encoding" if _is_default_accept_encoding(value):
                # Accept-Encoding with --compressed, where it is httpx's own
                # (`_DEFAULT_CODINGS`).
                continue
            case "authorization" if value[: len(_DIGEST_SCHEME)].lower() == _DIGEST_SCHEME:
                notes.append("The Digest Authorization answered one challenge and is left out: add --digest -u 'user:password' to answer a new one.")
                continue
            case "content-type" if content is None and value.lower().startswith("multipart/"):
                # Its boundary is the uncaptured body's: -F writes its own.
                continue
        shown = redaction.header(name, value)
        redacted = redacted or shown != value
        # `Name:` would remove a header curl writes, `Name;` sends it empty.
        options.append(f"-H {_shell_word(f'{name}: {shown}' if shown else f'{name};')}")

    data, body_note, body_redacted = _curl_body(content, content_type, redaction)
    redacted = redacted or body_redacted
    if body_note is not None:
        notes.append(body_note)
    if data is not None and content_type is None:
        # Given a body without one, curl labels it a form.
        options.append(f"-H {_shell_word('Content-Type:')}")
    if compressed:
        options.append("--compressed")
    if data is not None:
        options.append(data)

    if redacted:
        notes.insert(0, f"{REDACTED} stands for a value this report hides: fill it in before running.")
    # -X HEAD leaves curl waiting for a body; --head refuses one to send.
    method = "--head" if request.method == "HEAD" and data is None else f"-X {shlex.quote(request.method)}"
    command = " \\\n  ".join([f"curl {method} {_shell_word(shown_url)}", *options])
    return "\n".join([*(f"# {note}" for note in notes), command])


def _curl_body(content: bytes | None, content_type: str | None, redaction: Redaction) -> tuple[str | None, str | None, bool]:
    """The option sending a body, and a note on what the command cannot hold,
    each None where there is none, and whether the body given hides anything:
    a body `request_content` did not capture gets a note alone, a binary one
    or one longer than `_MAX_CURL_BODY_CHARS`, as sent, an option reading it
    from a file and a note to save it there."""
    if content is None:
        if content_type is not None and content_type.lower().startswith("multipart/"):
            return None, "The multipart body was not captured: add each part with -F 'name=@file'.", False
        return None, "The streamed body was not captured: add it with --data-binary @file.", False
    if not content:
        return None, None, False
    text = _curl_text(content)
    if text is None:
        return "--data-binary @body.bin", f"The body is {len(content)} bytes of binary data: save it as body.bin to send it.", False
    if len(text) > _MAX_CURL_BODY_CHARS:
        return "--data-binary @body.txt", f"The body, {len(text)} characters, is too long to show: save it as body.txt to send it.", False
    shown = copy_body(content, content_type or "", redaction).content
    if shown is content:
        return f"--data-raw {_shell_word(text)}", None, False
    return f"--data-raw {_shell_word(shown.decode())}", None, True


def _is_default_accept_encoding(value: str) -> bool:
    """Whether an Accept-Encoding is the one httpx sends on its own: which of
    `_DEFAULT_CODINGS` it lists depends on what is installed, gzip and deflate
    always among them. Any other was set on purpose (``identity`` to test an
    uncompressed answer, ``br`` alone, an empty one) and is sent as set:
    `--compressed` would ask for every coding curl decodes instead."""
    codings = [coding.strip().lower() for coding in value.split(",")]
    return len(codings) == len(set(codings)) and {"gzip", "deflate"} <= set(codings) <= _DEFAULT_CODINGS


def _curl_text(content: bytes) -> str | None:
    """A body as the text a shell argument can carry, or None: not UTF-8, or
    holding a NUL, which ends a C string and so an argument."""
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return None
    return None if "\x00" in text else text


def _shell_word(text: str) -> str:
    """``text`` as one single-quoted shell word."""
    quoted = shlex.quote(text)
    # Bare only when every character is safe outside quotes, so inside too.
    return quoted if quoted.startswith("'") else f"'{quoted}'"
