"""Translation of resolved scenario models into httpx call arguments: the
client's, once per scenario, and a request's, once per iteration.

Both builders take already-resolved models (walking templates is the carrier's
job) and the scenario's directory, which relative paths resolve against.
"""

import base64
import email.message
import email.utils
import mimetypes
import os
import ssl
import threading
from collections.abc import Generator, Iterable, Iterator, Mapping
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Never, override
from urllib.parse import unquote_plus, urlencode

import httpx

from pytest_httpchain.errors import INTERRUPTS, RequestError, StageExecutionError
from pytest_httpchain.models import (
    Auth,
    Base64Body,
    BasicAuth,
    BearerAuth,
    BinaryBody,
    BytesBody,
    ClientConfig,
    DigestAuth,
    FilesBody,
    FileSpec,
    FormBody,
    GraphQLBody,
    JsonBody,
    MsgpackBody,
    MultipartBody,
    Request,
    RequestAuth,
    SSLConfig,
    TextBody,
    UserFunctionKwargs,
    UserFunctionName,
    XmlBody,
    is_relative_url,
)
from pytest_httpchain.redaction import DEFAULT_REDACTION, Redaction
from pytest_httpchain.templates import contains_template
from pytest_httpchain.userfunc import UserFunctionError, call_target, call_user_function, import_function
from pytest_httpchain.utils import resolve_scenario_path
from pytest_httpchain.wire_codec import pack_msgpack


def build_ssl_verify(config: SSLConfig, scenario_dir: Path | None) -> bool | ssl.SSLContext:
    """Translate ``SSLConfig`` into httpx's supported ``verify=`` forms.

    httpx 0.28 deprecates ``verify=<str>`` and ``cert=``: anything beyond a
    plain boolean must arrive as a ready context. A non-bool ``verify`` is a
    scenario-relative CA bundle file or directory; a client cert needs a context
    to load into, so a bool ``verify`` is expanded via
    ``httpx.create_ssl_context``, keeping httpx's own trust-store semantics.

    A client key that is encrypted is refused, naming its file: a scenario has
    nowhere to give a pass phrase, and OpenSSL, left to ask for one, prompts
    on the terminal, a wait that neither Ctrl-C nor SIGTERM ends and that
    names no file, or fails without a terminal as ``[Errno 22] Invalid
    argument``. Given a callable, it asks that instead.
    """
    verify = config.verify
    if not isinstance(verify, bool):
        ca = resolve_scenario_path(scenario_dir, verify)
        ctx = ssl.create_default_context(capath=ca) if ca.is_dir() else ssl.create_default_context(cafile=ca)
    elif config.cert is None:
        return verify
    else:
        ctx = httpx.create_ssl_context(verify=verify)

    if config.cert is not None:
        # The certificate's file and the key's, or the one file holding both.
        cert = config.cert if isinstance(config.cert, list | tuple) else (config.cert,)

        def refuse_pass_phrase() -> Never:
            raise StageExecutionError(f"ssl.cert's private key in '{cert[-1]}' is encrypted, and a scenario has no setting for its pass phrase: use a key without one")

        ctx.load_cert_chain(*(resolve_scenario_path(scenario_dir, p) for p in cert), password=refuse_pass_phrase)
    return ctx


# A scenario without a `client` block: the defaults, for builders called without one.
_DEFAULT_CLIENT = ClientConfig()

# The `client` settings that are not text, with what they must be.
_CLIENT_SETTING_KINDS = {
    "timeout": "a number",
    "follow_redirects": "a boolean",
    "max_redirects": "a whole number",
    "http2": "a boolean",
    "max_connections": "a whole number",
    "max_keepalive_connections": "a whole number",
}


def _client_setting(client: ClientConfig, name: str) -> Any:
    """A resolved ``client`` setting that is not text, or a stage failure.

    Its template branch accepts any complete template, so one that rendered to
    another template arrives here as text, which httpx would take as it is: a
    truthy ``http2``, a timeout failing only on the first request.
    """
    value = getattr(client, name)
    if isinstance(value, str):
        raise StageExecutionError(f"client.{name} must resolve to {_CLIENT_SETTING_KINDS[name]}, got {value!r}")
    return value


def _client_url(client: ClientConfig, name: str) -> str | None:
    """A resolved ``client.base_url`` or ``client.proxy``, or a stage failure.

    As in `_client_setting`, a template that rendered to template text passes
    the field's template branch (the URL branch refuses a template), and httpx
    would then fail it without saying where it came from: a proxy with
    "Unknown scheme", a base URL on every request as missing its protocol. The
    value is not quoted, as the URL fields' own messages do not quote it: it
    can carry credentials (`validate_proxy_url`).
    """
    value = getattr(client, name)
    if value is not None and contains_template(value):
        raise StageExecutionError(f"client.{name} must resolve to a URL, but it rendered to text with a template expression in it (not shown, as it can carry credentials)")
    return value


def _proxy(url: str, ssl_config: SSLConfig, scenario_dir: Path | None) -> str | httpx.Proxy:
    """``client.proxy`` as httpx takes it: an ``https`` proxy's own TLS
    connection checked with the scenario's ``ssl`` settings, once it has any.

    Given a URL, httpx leaves the proxy's TLS to httpcore's default context
    whatever ``verify`` is: a proxy signed by a private CA failed even with
    ``verify: false``, and ``ssl.cert`` never reached it. That default (the
    system's CAs and certifi's bundle) is what httpx checks a proxy from
    ``HTTPS_PROXY`` against, so a scenario with the default ``ssl`` keeps it:
    what ``verify: true`` means for the servers, certifi's bundle alone, would
    refuse a proxy signed by a CA only the system trusts. Otherwise the proxy
    gets a context of its own, built from the same settings as the servers':
    httpcore sets the ALPN protocols on the context of each connection it
    opens, HTTP/1.1 only for a proxy, and with one context for both, another
    thread opening a server connection could offer the proxy HTTP/2.
    """
    # The model has parsed it with httpx already (`validate_proxy_url`).
    if httpx.URL(url).scheme != "https" or (ssl_config.verify is True and ssl_config.cert is None):
        return url
    verify = build_ssl_verify(ssl_config, scenario_dir)
    context = verify if isinstance(verify, ssl.SSLContext) else httpx.create_ssl_context(verify=verify)
    return httpx.Proxy(url, ssl_context=context)


class _BearerAuth(httpx.Auth):
    """``Authorization: Bearer <token>`` on every request, set as httpx's own
    BasicAuth sets its header: over one the request's headers carry."""

    def __init__(self, token: str) -> None:
        self._auth_header = f"Bearer {token}"

    @override
    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        request.headers["Authorization"] = self._auth_header
        yield request


class _DigestAuth(httpx.DigestAuth):
    """httpx's DigestAuth, sending each attempt as a request of its own, and
    safe to share between threads.

    httpx answers a challenge by adding the Authorization header to the
    request it sent first and sending that again, so the 401 in the response's
    history, which the HAR file shows, pointed at a request carrying the
    credentials it had gone out without. The flow is httpx's; what it yields
    goes out as a copy taken then (`_copy`).

    The scenario's digest auth is the shared client's, which a parallel stage's
    threads send through at once. Each step of httpx's flow reads and writes
    the server's last challenge and the count of its nonce's uses, which it
    increments without a lock: two requests could go out with the same ``nc``,
    which a server enforcing RFC 7616's replay protection refuses. So each
    step runs under a lock of the instance's; the exchanges between them do not.

    httpx also restarts the count at 1 for every challenge it answers, the
    nonce already in use included: requests challenged together (a parallel
    stage that is the scenario's first, a server handing one nonce to all of
    them) all answered with ``nc=00000001``, and so did a request challenged
    again after the count had moved on. The count restarts for a new nonce
    only (`_answer_on`).

    That builds on httpx.DigestAuth's private state, which no release promises
    to keep: ``_last_challenge`` (its ``nonce``), ``_nonce_count`` and
    ``_build_auth_header(request, challenge)``, as of httpx 0.28. The digest
    tests in tests/unit/test_request_builder.py fail if a new httpx changes
    them (``test_digest_builds_on_httpx_internals`` first, naming them), and
    pyproject.toml's httpx requirement points here.
    """

    def __init__(self, username: str, password: str) -> None:
        super().__init__(username, password)
        self._lock = threading.Lock()

    @override
    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        flow = super().auth_flow(request)
        with self._lock:
            to_send = next(flow)
        while True:
            response = yield self._copy(to_send)
            with self._lock:
                nonce, count = self._nonce(), self._nonce_count
                try:
                    to_send = flow.send(response)
                except StopIteration:
                    return
                self._answer_on(to_send, nonce, count)

    def _nonce(self) -> bytes | None:
        return self._last_challenge.nonce if self._last_challenge is not None else None

    def _answer_on(self, request: httpx.Request, nonce: bytes | None, count: int) -> None:
        """httpx just answered a challenge in ``request``, restarting ``nc`` at
        1; ``nonce`` and ``count`` are the ones in use before it. For the same
        nonce, the answer is built again on its count."""
        challenge = self._last_challenge
        if challenge is not None and nonce is not None and challenge.nonce == nonce:
            self._nonce_count = count
            request.headers["Authorization"] = self._build_auth_header(request, challenge)

    @staticmethod
    def _copy(request: httpx.Request) -> httpx.Request:
        """``request`` as it is now, sharing its body stream, as httpx's
        redirect follow-ups do. A request built on a stream is not read, so a
        user function's ``response.request.content`` would raise
        ``RequestNotRead``: a ``ByteStream`` is read back, as httpx reads one
        it builds from ``content=`` (plain bytes, replayable). Any other stream
        is left unread, as it is in the request the stage built."""
        copy = httpx.Request(request.method, request.url, headers=request.headers.copy(), stream=request.stream, extensions=dict(request.extensions))
        if isinstance(copy.stream, httpx.ByteStream):
            copy.read()
        return copy


def _names_by_template(declared: RequestAuth | None) -> bool:
    """Whether ``declared``, an auth as written, names a user function with a
    template, whole (``"auth": "{{ creds }}"``) or in part."""
    match declared:
        case UserFunctionName(root=name) | UserFunctionKwargs(name=UserFunctionName(root=name)):
            return contains_template(name)
        case _:
            return False


# How a failure refers to a user function whose name a template rendered.
_RENDERED_NAME = "auth's template rendered a user function name (not shown, as auth can carry a credential)"


def _call_named_by_template(auth: UserFunctionName | UserFunctionKwargs) -> Any:
    """`call_user_function`, for a name a template rendered, which a failure
    does not quote.

    The name was never in the file, and a template renders what it was written
    for: over basic credentials, ``"auth": "{{ creds }}"`` renders
    ``"user:password"``, a valid name, so it is imported as one, and the
    failure named the user name as the module and the password as the
    function. A failure to import says what fails (`import_function`'s
    ``quoted``) and where a credential goes.
    """
    name, kwargs = call_target(auth)
    try:
        func = import_function(name, quoted=False)
    except UserFunctionError as e:
        raise UserFunctionError(f"""{_RENDERED_NAME} that does not import: {e}; a built-in scheme is an object, such as {{"bearer": "<token>"}}""") from None
    try:
        return func(**kwargs)
    except INTERRUPTS:
        raise
    except Exception as e:
        raise UserFunctionError(f"{_RENDERED_NAME}, and calling it failed: {e}") from e


def build_auth(auth: Auth, declared: RequestAuth | None = None) -> Any:
    """What httpx takes as ``auth=`` for a resolved `Auth`: a built-in scheme's
    flow, or whatever the user function returns (any form httpx accepts).

    A new flow per call: a request's digest auth answers its own challenge, and
    only the scenario's, built once for the shared client, carries the server's
    nonce from one request to the next. A failing user function raises
    `UserFunctionError`, and so does one whose result httpx does not take
    (`_checked_auth`). ``declared`` is the auth as written, which ``auth``
    rendered; a user function's name a template in it rendered is not quoted
    (`_call_named_by_template`).
    """
    match auth:
        case BasicAuth(basic=credentials):
            return httpx.BasicAuth(credentials.username, credentials.password)
        case DigestAuth(digest=credentials):
            return _DigestAuth(credentials.username, credentials.password)
        case BearerAuth(bearer=token):
            return _BearerAuth(token)
        case UserFunctionName() | UserFunctionKwargs() if _names_by_template(declared):
            return _checked_auth(_call_named_by_template(auth))
        case UserFunctionName() | UserFunctionKwargs():
            return _checked_auth(call_user_function(auth))
        case _:
            raise RuntimeError(f"Unhandled auth: {type(auth).__name__}")


def _checked_auth(built: Any) -> Any:
    """What an ``auth`` function returned, if httpx takes it: None sends no
    auth, and httpx.USE_CLIENT_DEFAULT the client's.

    Anything else httpx refuses by its value, and what a function returns by
    mistake is the credential itself, the token most often: only its type is
    named."""
    if built is None or built is httpx.USE_CLIENT_DEFAULT or isinstance(built, httpx.Auth) or callable(built) or (isinstance(built, tuple) and len(built) >= 2):
        return built
    raise UserFunctionError(f"the auth function returned a {type(built).__name__}; it must return a (username, password) tuple, an httpx.Auth or a callable")


def _require_ascii_headers(headers: Mapping[str, str], where: str, redaction: Redaction) -> None:
    """Refuse a header of ``where`` (``request.headers`` or
    ``client.headers``) that httpx cannot send.

    httpx encodes a header's name and value as ASCII, and text holding
    anything else failed inside the client with the codec's error ("'ascii'
    codec can't encode character ..."), which names neither the header nor
    the rule: as an unexpected error of the request, or as the scenario's
    initialization failure for a client's header. It is refused here, naming
    the header and where in it the character is. The character itself is part
    of the value, and is quoted only where the report would show that value
    (`Redaction.header`).
    """
    for name, value in headers.items():
        if name.isascii() and value.isascii():
            continue
        part, text = ("value", value) if name.isascii() else ("name", name)
        at = next(i for i, character in enumerate(text) if not character.isascii())
        if part == "value" and redaction.header(name, value) != value:
            found = "a character outside ASCII (not shown, as the report hides this header's value)"
        else:
            found = repr(text[at])
        message = f"Header {name!r} in {where} cannot be sent: its {part} holds {found} at position {at}, and httpx sends a header as ASCII"
        # Concatenated: an f-string would collapse the braces.
        raise RequestError(message + ". Encode it as the server reads it, as in {{ quote(value) }}" if part == "value" else message)


def build_client_kwargs(client: ClientConfig, ssl_config: SSLConfig, auth: Any, scenario_dir: Path | None, redaction: Redaction = DEFAULT_REDACTION) -> dict[str, Any]:
    """Arguments for the scenario's shared client, from its resolved
    ``client`` and ``ssl``, and its ``auth`` as built (`build_auth`): a
    scenario's client may be built more than once, its auth is not. A header
    httpx cannot send is refused, its value shown through ``redaction``
    (`_require_ascii_headers`).

    ``client.params`` is not among them: httpx would merge it into every URL's
    query by decoding and re-encoding the whole query, which is what
    `build_request_kwargs` merges params without. The pool has no connection
    limit unless ``max_connections`` sets one: httpx's default of 100 silently
    capped a parallel stage's ``max_concurrency``, which bounds it already.
    That is HTTP/1.1's cap. Over HTTP/2 httpcore sends all the requests to an
    origin down one connection and holds it to 100 streams, which no pool
    setting lifts; ``http2: false`` does (docs/advanced/parallel.md). An
    ``https`` proxy's TLS takes ``ssl`` too (`_proxy`).
    """
    setting = partial(_client_setting, client)
    kwargs: dict[str, Any] = {
        "verify": build_ssl_verify(ssl_config, scenario_dir),
        "headers": client.headers,
        "timeout": setting("timeout"),
        "follow_redirects": setting("follow_redirects"),
        "max_redirects": setting("max_redirects"),
        "http2": setting("http2"),
        "limits": httpx.Limits(max_connections=setting("max_connections"), max_keepalive_connections=setting("max_keepalive_connections")),
    }
    if (base_url := _client_url(client, "base_url")) is not None:
        kwargs["base_url"] = base_url
    if (proxy := _client_url(client, "proxy")) is not None:
        kwargs["proxy"] = _proxy(proxy, ssl_config, scenario_dir)
    if auth is not None:
        kwargs["auth"] = auth
    _require_ascii_headers(client.headers, "client.headers", redaction)
    return kwargs


def _read_file(path: Path, declared: Any, missing: str, unreadable: str) -> bytes:
    """Read a scenario-referenced file, reporting I/O failures as `RequestError`
    against ``declared``, the path the scenario gives rather than where it
    resolved to. The model holds a literal one as a `Path`, which tidies it
    (``./report.pdf`` is named ``report.pdf``), as `validate --deep` names it
    too. A path no filesystem call
    takes (a NUL in it, a lone surrogate a template rendered) raises a
    ValueError, reported the same way."""
    try:
        return path.read_bytes()
    except FileNotFoundError as e:
        raise RequestError(f"{missing}: {declared}") from e
    except (OSError, ValueError) as e:
        raise RequestError(f"{unreadable} '{declared}': {e}") from e


# One part of a multipart body, as httpx's ``files=`` takes it: the field
# name, and the filename (None for a form field), content and content type
# (None for none).
type _Part = tuple[str, tuple[str | None, bytes, str | None]]


def _utf8(text: str, what: str) -> bytes:
    """``text`` encoded as a multipart part carries it; a lone surrogate a
    template rendered cannot be, which fails the stage naming ``what``."""
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError as e:
        raise RequestError(f"Cannot encode {what} as UTF-8: {e}") from e


def _b64decode(text: str, what: str) -> bytes:
    """Base64 ``text`` decoded. The model validated it, unless a template
    rendered it to template text, which its template branch accepts: that
    fails the stage, naming ``what``, instead of escaping as the decoder's
    error: binascii's, or the plain ValueError text holding a character
    outside ASCII raises (worded here as the ``b64decode`` helper words it)."""
    if not text.isascii():
        raise RequestError(f"{what} is not valid base64: it holds a character outside ASCII")
    try:
        return base64.b64decode(text, validate=True)
    except ValueError as e:  # binascii.Error is one
        raise RequestError(f"{what} is not valid base64: {e}") from e


def _primitive_text(value: Any) -> str:
    """A form value as httpx turns one into text (its
    ``primitive_value_to_str``): a boolean as ``true`` or ``false``, None as
    nothing, anything else with ``str()``, whose failure each caller words."""
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return ""
    return str(value)


def _form_text(name: str, value: str | int | float) -> str:
    """A multipart field's value as the text its part carries
    (`_primitive_text`). An int past Python's digit limit has no text form,
    and fails the stage naming its field (see `_encode_param`)."""
    try:
        return _primitive_text(value)
    except ValueError as e:
        raise RequestError(f"Cannot convert multipart field '{name}' to text: {e}") from e


def _field_parts(fields: Mapping[str, Any]) -> Iterator[_Part]:
    """A part per form field, a list's items each a field of the same name."""
    for name, value in fields.items():
        for item in value if isinstance(value, list) else [value]:
            yield name, (None, _utf8(_form_text(name, item), f"multipart field '{name}'"), None)


def _file_part(name: str, entry: Path | str | FileSpec, scenario_dir: Path | None) -> tuple[str, bytes, str]:
    """The ``(filename, content, content type)`` of one file sent under
    ``name``: read from its path, which resolves against the scenario's
    directory, or given as text or as base64. Not given, the filename is the
    path's last component, or the field's name, and the content type is
    guessed from the filename's extension, else ``application/octet-stream``.
    An empty filename is sent as none (httpx leaves an empty one out)."""
    spec = entry if isinstance(entry, FileSpec) else FileSpec(path=entry)
    if spec.path is not None:
        content = _read_file(resolve_scenario_path(scenario_dir, spec.path), spec.path, "File not found for upload", "Cannot read file for upload")
        filename = Path(spec.path).name
    elif spec.content is not None:
        content = _utf8(spec.content, f"the content of file '{name}'")
        filename = name
    else:
        content = _b64decode(str(spec.base64), f"The base64 of file '{name}'")
        filename = name
    if spec.filename is not None:
        filename = spec.filename
    # guess_type() takes a URL, or a path, which "./" makes of any name: one with
    # a colon ("data:,x.txt") would be the URL. (Python 3.12 has no
    # guess_file_type().)
    content_type = spec.content_type or mimetypes.guess_type(f"./{filename}")[0] or "application/octet-stream"
    return filename, content, content_type


def _file_parts(files: Mapping[str, Any], scenario_dir: Path | None) -> Iterator[_Part]:
    """A part per file, a list's items each a file of the same name."""
    for name, entries in files.items():
        for entry in entries if isinstance(entries, list) else [entries]:
            yield name, _file_part(name, entry, scenario_dir)


def _multipart_headers(headers: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    """The boundary a multipart body's parts are delimited by, and the
    stage's ``headers`` with a Content-Type that names it.

    Without a Content-Type of the stage's own, the body's is
    multipart/form-data with a fresh boundary, set over a client's too, which
    cannot name it. The stage's own is the stage's to send, and a boundary it
    names delimits the parts, for any type (httpx took the boundary of
    multipart/form-data alone). A multipart type naming none, as
    ``multipart/form-data`` written out of habit does, has a fresh one
    appended: sent as written, it would leave the server no boundary to find
    the parts by. An empty boundary delimits nothing, so a multipart type
    naming one fails the stage. Any other type is sent as written.

    A boundary reaches httpx's encoder through a Content-Type of its own,
    unquoted, which httpx reads back cut at a ``;``, without whitespace at its
    end and without a quote at either end: the parts of ``boundary="a;b"``
    would be delimited by ``a``, and a server finding none of ``a;b`` would
    see no fields. A boundary httpx cannot carry as declared fails the stage,
    as an empty one does (RFC 2046 allows none of those characters there).
    """
    fresh = os.urandom(16).hex()
    for name, value in headers.items():
        if name.lower() != "content-type":
            continue
        message = email.message.Message()
        message["content-type"] = value
        # As declared: get_boundary() would drop whitespace at its end.
        param = message.get_param("boundary")
        boundary = None if param is None else email.utils.collapse_rfc2231_value(param)
        if boundary is not None and boundary.strip():
            if ";" in boundary or boundary != boundary.rstrip() or boundary[0] == '"' or boundary[-1] == '"':
                raise RequestError(
                    f"The stage's Content-Type {value!r} names the boundary {boundary!r}, which cannot delimit the parts as declared:"
                    " a boundary holds no ';', does not end in whitespace, and does not start or end with a quote"
                )
            return boundary, dict(headers)
        if message.get_content_maintype() != "multipart":
            return fresh, dict(headers)
        if boundary is not None:
            raise RequestError(f"The stage's Content-Type {value!r} names an empty boundary, which cannot delimit the parts: name one, or leave it out for one of the body's own")
        declared = value.rstrip("; \t")
        return fresh, {**headers, name: f"{declared}; boundary={fresh}"}
    return fresh, {**headers, "Content-Type": f"multipart/form-data; boundary={fresh}"}


def _multipart_content(parts: list[_Part], headers: Mapping[str, str]) -> tuple[bytes, dict[str, str]]:
    """``parts`` as a multipart body, and the stage's ``headers`` with the
    Content-Type naming its boundary (`_multipart_headers`).

    Encoded here, and sent as ``content=``: handed to httpx as ``files=``, the
    body is a stream httpx never buffers, which the report section, the HAR
    export and the curl command could not show (`utils.request_content`). The
    encoding is httpx's still, by a request built only to be read, so names
    and filenames are escaped as it escapes them. Every part goes through
    ``files=``, a form field as one without a filename: with ``data=`` and no
    files, httpx would URL-encode the fields instead.
    """
    boundary, headers = _multipart_headers(headers)
    if not parts:
        # httpx would send no body at all for no files, where a multipart
        # body without parts is its closing delimiter alone.
        return f"--{boundary}--\r\n".encode(), headers
    try:
        content = httpx.Request("POST", "http://multipart.invalid/", files=parts, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}).read()
    except (TypeError, ValueError) as e:
        # A name or boundary httpx cannot encode (a lone surrogate, a non-ASCII boundary).
        raise RequestError(f"Cannot encode the multipart body: {e}") from e
    return content, headers


def _require_scalars(what: str, name: str, value: Any) -> None:
    """Refuse what ``what`` (a query parameter, a urlencoded form field) named
    ``name`` cannot carry: it takes a scalar, or a list of them, each sent
    under the one name.

    httpx turns whatever it is given into text with ``str()``, so an object, a
    ``vars`` object a whole-string template rendered, a list inside the list
    or a set went out as its Python repr, and a method read without its
    parentheses as ``<built-in method ...>``. They are refused by the rule the
    ``urlencode()`` helper and a multipart field apply. Anything else has a
    text form of its own, and is sent as before: None as the empty value,
    bytes as they are, a fixture's UUID or Decimal as ``str()`` writes it.
    """
    for item in value if isinstance(value, list | tuple) else (value,):
        match item:
            case Mapping() | SimpleNamespace():
                held, json_text = "an object", True
            case list() | tuple():
                held, json_text = "a list inside its list", True
            case set() | frozenset():
                # Its order is arbitrary, and JSON has no set either.
                held, json_text = "a set", False
            case _ if callable(item):
                raise RequestError(f"{what} '{name}' holds a function, not a value: call it for its value")
            case _:
                continue
        message = f"{what} '{name}' holds {held}: a {what.lower()} takes text, a number, a boolean or null, or a list of them"
        # Concatenated: an f-string would collapse the braces.
        raise RequestError(message + ". To send its JSON text, write {{ json_dumps(value) }}" if json_text else message)


def _encode_param(key: str, value: Any) -> str:
    """``key``'s ``key=value`` segment(s), encoded as httpx encodes params.

    httpx turns each value into text with ``str()``, which a whole-string
    template's raw value can refuse: an int past Python's digit limit, or an
    object whose ``__str__`` raises. That runs before the request is sent, so
    it is caught here and reported against the parameter as a `RequestError`,
    instead of escaping as the raw exception. A value with no text form to
    send is refused first (`_require_scalars`).
    """
    _require_scalars("Query parameter", key, value)
    try:
        if isinstance(value, list) and any(isinstance(item, bytes | bytearray) for item in value):
            return "&".join(_encode_param(key, item) for item in value)
        if isinstance(value, bytes | bytearray):
            return urlencode({key: bytes(value)})
        return str(httpx.QueryParams({key: value}))
    except RequestError:
        raise
    except Exception as e:
        raise RequestError(f"Cannot convert query parameter '{key}' to text: {type(e).__name__}: {e}") from e


def _encoded_binary_form(data: Mapping[str, Any]) -> bytes | None:
    """URL-encode form data ourselves only when a field holds bytes.

    httpx stringifies bytes in ``data=``, losing the packet. For forms without
    bytes, its own encoder remains in use. Its scalar spellings and repeated
    fields are kept here for the mixed binary/text case.
    """
    fields = [(key, item) for key, value in data.items() for item in (value if isinstance(value, list | tuple) else (value,))]
    if not any(isinstance(value, bytes | bytearray) for _, value in fields):
        return None

    def scalar(value: Any) -> str | bytes:
        return bytes(value) if isinstance(value, bytes | bytearray) else _primitive_text(value)

    try:
        return urlencode([(key, scalar(value)) for key, value in fields]).encode("ascii")
    except Exception as e:
        raise RequestError(f"Cannot encode form data: {type(e).__name__}: {e}") from e


def _merge_query(query: str, params: dict[str, Any], defaults: Mapping[str, Any]) -> str:
    """The URL's raw ``query`` with ``params`` merged in, and ``defaults``
    (``client.params``) for the keys neither sets.

    Key order and precedence are httpx's ``URL.copy_merge_params``: the URL's
    parameters first, then new keys in declared order, and a key in both takes
    the params value(s) at its first place in the URL, its other occurrences
    dropped. The merge works on the raw ``&``-separated segments, though: a
    segment whose key params does not name goes out as written, and only keys
    are decoded, to match. copy_merge_params decodes the whole query into a
    dict and encodes it again, which changed parameters params never names:
    ``q=%E9`` (not UTF-8) went out as ``q=%EF%BF%BD``, ``a=1&b=2&a=3`` as
    ``a=1&a=3&b=2``, and ``a=1;b=2`` as ``a=1%3Bb%3D2``.

    A default fills in a key only: whatever the stage says about it, in its
    URL or its params, wins. It goes ahead of params' new keys, where httpx
    puts a client's params.
    """
    url_keys = {unquote_plus(segment.partition("=")[0]) for segment in query.split("&") if segment}
    params = {**{key: value for key, value in defaults.items() if key not in url_keys}, **params}
    pending = {key: _encode_param(key, value) for key, value in params.items()}
    segments = []
    for segment in query.split("&"):
        key = unquote_plus(segment.partition("=")[0])
        if key not in params:
            segments.append(segment)
        elif key in pending:
            segments.append(pending.pop(key))
    segments.extend(pending.values())
    # Empty segments (from `&&`, a bare `?`, or an empty list value) carry no parameter.
    return "&".join(segment for segment in segments if segment)


def _declares_content_type(headers: Iterable[str]) -> bool:
    return any(name.lower() == "content-type" for name in headers)


def _request_url(request_model: Request, client: ClientConfig, redaction: Redaction) -> str:
    """The URL a request is sent to: the stage's, ``client.params`` and its
    own params merged into its query (`_merge_query`). A message quoting it
    shows it through ``redaction``, as the report does."""
    url = request_model.url
    if client.base_url is None and is_relative_url(url):
        # Sent anyway, httpx would fail it as missing its protocol, which does
        # not say where the URL was meant to come from.
        raise RequestError(f"Request URL {redaction.url(url)!r} is relative, but the scenario sets no client.base_url to resolve it against")
    if not (request_model.params or client.params):
        return url
    # httpx's params= *replaces* the URL's own query, so `/items?page=2`
    # with params {"limit": 10} went out as `/items?limit=10`. Merged into
    # the URL instead, which moves parsing — and its InvalidURL — here
    # from client.request. httpx.URL has already normalized the query to
    # what it would send without params, so the kept segments match that.
    try:
        parsed = httpx.URL(url)
        query = _merge_query(parsed.query.decode("ascii"), request_model.params, client.params)
        return str(parsed.copy_with(query=query.encode("ascii") if query else None))
    except httpx.InvalidURL as e:
        raise RequestError(f"Invalid request URL: {e}") from e


def _auth_kwargs(auth: RequestAuth | None, declared_auth: RequestAuth | None) -> dict[str, Any]:
    """The request's ``auth=``, if the stage sets one: a mapping, as leaving
    the argument out and passing None mean different things to httpx."""
    match auth:
        case None:
            # Left out: httpx applies the client's, the scenario's auth.
            return {}
        case False:
            # httpx takes None as "no auth for this request", where leaving
            # the argument out (its USE_CLIENT_DEFAULT) takes the client's. A
            # URL's userinfo still applies, as it does on a client without one.
            return {"auth": None}
        case auth:
            try:
                return {"auth": build_auth(auth, declared_auth)}
            except UserFunctionError as e:
                raise RequestError(f"Failed to configure authentication: {e}") from e


def _body_kwargs(request_model: Request, client: ClientConfig, scenario_dir: Path | None) -> dict[str, Any]:
    """The arguments that send the stage's body (``content=``, ``json=`` or
    ``data=``), and ``headers=`` where the body has a say in their
    Content-Type. A file it names is read relative to ``scenario_dir``."""
    body_kwargs: dict[str, Any] = {}
    # The Content-Type of a body that keeps its own, unless the stage declares
    # one (see below), and the parts of a multipart one.
    own_type: str | None = None
    multipart_parts: list[_Part] | None = None

    match request_model.body:
        case None:
            pass

        case JsonBody(json=None):
            # httpx reads json=None as "no body", so a declared null — literal,
            # or a template that rendered to None — went out exactly like an
            # undeclared body. Sent as the JSON document it is instead.
            body_kwargs["content"] = b"null"
            if not _declares_content_type((*client.headers, *request_model.headers)):
                body_kwargs["headers"] = {**request_model.headers, "Content-Type": "application/json"}

        case JsonBody(json=data):
            body_kwargs["json"] = data

        case MsgpackBody(msgpack=data):
            try:
                body_kwargs["content"] = pack_msgpack(data)
            except (TypeError, ValueError, OverflowError, RecursionError) as e:
                raise RequestError(f"Cannot encode MessagePack body: {e}") from e
            own_type = "application/msgpack"

        case GraphQLBody(graphql=gql):
            # operationName only when declared: a scenario without one sends
            # what it always has.
            body_kwargs["json"] = {"query": gql.query, "variables": gql.variables} | ({} if gql.operation_name is None else {"operationName": gql.operation_name})

        case FormBody(form=data):
            for name, value in data.items():
                _require_scalars("Form field", name, value)
            encoded = _encoded_binary_form(data)
            if encoded is None:
                body_kwargs["data"] = data
            else:
                body_kwargs["content"] = encoded
            if data and (encoded is not None or _declares_content_type(client.headers)):
                # httpx labels a urlencoded form itself where nothing declares
                # a type, but only one it encodes (data=), not bytes encoded here.
                own_type = "application/x-www-form-urlencoded"

        case XmlBody(xml=data) | TextBody(text=data):
            body_kwargs["content"] = data

        case Base64Body(base64=encoded_data):
            body_kwargs["content"] = _b64decode(encoded_data, "The base64 body")

        case BinaryBody(binary=file_path):
            path = resolve_scenario_path(scenario_dir, file_path)
            body_kwargs["content"] = _read_file(path, file_path, "Binary file not found", "Cannot read binary file")

        case BytesBody(bytes=data):
            if not isinstance(data, bytes):
                raise RequestError("The bytes body must resolve to bytes")
            body_kwargs["content"] = data

        case FilesBody(files=files):
            multipart_parts = list(_file_parts(files, scenario_dir))

        case MultipartBody(multipart=multipart):
            multipart_parts = [*_field_parts(multipart.fields), *_file_parts(multipart.files, scenario_dir)]

        case _:
            raise RuntimeError(f"Unhandled request body type: {type(request_model.body).__name__}")

    if multipart_parts is not None:
        # httpx gives `content=` no type, and the boundary is this body's.
        body_kwargs["content"], body_kwargs["headers"] = _multipart_content(multipart_parts, request_model.headers)

    if own_type and not _declares_content_type(request_model.headers):
        # httpx gives a body's own Content-Type only to a request that has
        # none, and a client header counts: a scenario-wide
        # `Content-Type: application/json` labelled every form body JSON. A
        # body encoded one way keeps its type, as a multipart one does (see
        # above); a stage's own header still wins.
        body_kwargs["headers"] = {**request_model.headers, "Content-Type": own_type}

    return body_kwargs


def build_request_kwargs(
    request_model: Request,
    scenario_dir: Path | None = None,
    client: ClientConfig | None = None,
    redaction: Redaction = DEFAULT_REDACTION,
    *,
    declared_auth: RequestAuth | None = None,
) -> dict[str, Any]:
    """Arguments for one ``client.request(...)`` call from a resolved `Request`,
    sent on the shared client that the resolved ``client`` configured.

    The client applies its own ``base_url``, ``headers``, ``timeout`` and
    ``follow_redirects``, so the request carries a timeout or a redirect
    setting only where the stage declared one (``model_fields_set``, which a
    value from ``$include``/``$merge`` is in): the model's defaults would
    override the client's. ``client.params`` is merged here (`_request_url`).
    A message quoting the URL or a header shows it through ``redaction``, as
    the report does. ``declared_auth`` is the stage's ``auth`` as written
    (`build_auth`).

    Built in this order, which decides the failure when several apply: the
    URL, then the auth (a user function runs), then the body (files are read),
    and last the headers, for one httpx would refuse (`_require_ascii_headers`).
    """
    client = client if client is not None else _DEFAULT_CLIENT
    request_kwargs: dict[str, Any] = {
        "method": request_model.method,
        "url": _request_url(request_model, client, redaction),
        "headers": request_model.headers,
    }
    declared = request_model.model_fields_set
    if "timeout" in declared:
        request_kwargs["timeout"] = request_model.timeout
    if "allow_redirects" in declared:
        request_kwargs["follow_redirects"] = request_model.allow_redirects
    request_kwargs |= _auth_kwargs(request_model.auth, declared_auth)
    request_kwargs |= _body_kwargs(request_model, client, scenario_dir)
    _require_ascii_headers(request_kwargs["headers"], "request.headers", redaction)
    return request_kwargs
