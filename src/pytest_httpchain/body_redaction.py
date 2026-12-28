"""The redacted copy of an HTTP body (`copy_body`): the body's own text or
bytes, with the values its field names call secret replaced by ``[REDACTED]``.
The report, the HAR export and the failure messages show it in the body's
place; checks, saves and user functions see the body.

A field is judged by its own name, by the rules a connection's messages go by
(`Redaction`), with what an HTTP body needs besides:

- an object under a secret name is walked, its members judged by their own
  names, and so is a list, whose strings and numbers take its name;
- a ``value`` and the like, which name nothing (`Redaction.names_nothing`),
  take the secret name beside them (`Redaction.label`), a multipart part's
  from the parts beside it, or else the one of the object or list they are in;
- a secret hidden that way is hidden too where another string of the body
  quotes it, as a server's sentence about a value it refused does
  (`Repeated`); and so is, in a response's, what the report hides of the
  request (`copy_response`), for many a server names that nowhere else;
- a sentence in a list under a secret name (``{"password": ["This field is
  required."]}``), and what is directly inside ``errors``, says why the field
  was refused, and is shown.

The kind of a body is told by what it is where that is possible: JSON by its
text, whatever its Content-Type, a form and a multipart body by theirs, and
MessagePack as the stage's codec reads it. Any other body is shown as sent,
but for what a response's text quotes of the request.

JSON is edited in place (`_scan` keeps where each value stands), so all that is
not hidden keeps its spelling, in a string hidden in part too (`_spelled`):
parsed and written again, a repeated key would lose its first value, unseen, and
a number its digits. No walk here recurses, so a deeply nested body raises
nothing.
"""

import base64
import codecs
import contextlib
import email
import email.message
import email.utils
import html
import json
import re
from collections.abc import Collection, Iterable, Iterator, Mapping
from functools import cached_property
from itertools import chain, repeat
from types import MappingProxyType
from typing import Any, NamedTuple
from urllib.parse import unquote, unquote_plus

import httpx

from pytest_httpchain.redaction import REDACTED, URL_HEADERS, Redaction, is_boolean_text, is_jwt
from pytest_httpchain.utils import request_content
from pytest_httpchain.wire_codec import MSGPACK_DECODE_ERRORS, ResponseCodec, pack_msgpack, selected_codec, unpack_msgpack

# The largest text without a name of its own (a whole body, a multipart part)
# that is read to see whether it is a JWT or a URL.
_MAX_UNNAMED_TEXT = 1 << 16
# The largest multipart part that is read to see whether it names a secret.
_MAX_LABEL = 1 << 12
# The shortest value the rest of a body is searched for (`Repeated`): a
# shorter one is as likely a word or a count of its own, ``(off)``, ``(8)``.
_MIN_REPEATED = 4
# The shortest cookie the rest of an exchange is searched for: many a shorter
# one is a plain word (``theme=dark``).
_MIN_COOKIE = 12
# What a request that hides nothing, or a body that answers none, is searched for.
_NOTHING_SENT: Mapping[str, str] = MappingProxyType({})
# What stands around the names and values of a form or a URL's query, and what
# around those that any text of a request holds: a path's, a quoted one.
_AROUND_FIELDS = re.compile(r"[?#&=]")
_AROUND_VALUES = re.compile(r"""["'\\/?#&=:@,;<>(){}\[\]\r\n]""")
# How a text writes one character by others, with what starts each: HTML by a
# reference, by name or by number, and JSON that is part of a longer text by an
# escape. The quotes of JSON are `_closing`'s, and what else `json.dumps`
# escapes is `writings`'.
_SPELLINGS = (
    ("&", re.compile(r"&(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")),
    ("\\", re.compile(r"\\u[dD][89abAB][0-9A-Fa-f]{2}\\u[dD][c-fC-F][0-9A-Fa-f]{2}|\\u[0-9A-Fa-f]{4}|\\/")),
)
# The quotes and brackets a sentence puts a value in, and what closes each:
# also those of other languages, one of which opens with what another closes with.
_QUOTES: dict[str, tuple[str, ...]] = {
    pairs[0]: tuple(pairs[1:])
    for pairs in (
        "\"\" '' ``' () [] {} <> \u201c\u201d \u201d\u201d \u201e\u201c\u201d \u2018\u2019 \u2019\u2019 \u201a\u2018\u2019"
        " \u00ab\u00bb \u00bb\u00ab \u2039\u203a \u203a\u2039 \u300c\u300d \u300e\u300f \uff08\uff09".split()
    )
}
# How a validation error writes an empty value, or none, as text: Symfony's
# ``{{ value }}``, mongoose's ``stringValue``.
_BLANK_TEXTS = frozenset({'""', "''", "null"})
_OPENING = re.compile(f"[{re.escape(''.join(_QUOTES))}]")
# How much of its start a text is looked for by, where it has that much.
_HEADS = (4096, 1024, 256, 64, 16)


class BodyCopy(NamedTuple):
    """A body as it may be shown, and what was hidden in it."""

    # The body's own object when nothing is hidden.
    content: bytes
    # Each hidden value and what it shows as, in the body's order: the value as
    # parsed (a form's decoded, MessagePack's bytes as bytes, a multipart
    # part's as text, or as bytes when it is not UTF-8).
    changes: tuple[tuple[Any, Any], ...] = ()
    # The same for each string of JSON or a form, as text: how the body writes
    # it (a JSON string with its quotes, a form's value as encoded), and what
    # the copy has there.
    written: tuple[tuple[str, str], ...] = ()


def copy_body(content: bytes, content_type: str, redaction: Redaction, codec: ResponseCodec = "auto", *, sent: Mapping[str, str] = _NOTHING_SENT) -> BodyCopy:
    """``content``, sent as ``content_type``, as it may be shown. For a
    response, ``codec`` is the stage's ``response_codec``, and ``sent`` what
    its request hides (`sent_secrets`). With message keys switched off, the
    body itself."""
    if not content or not redaction.message_keys:
        return BodyCopy(content)
    if selected_codec(codec, content_type) == "msgpack":
        try:
            value = unpack_msgpack(content)
        except MSGPACK_DECODE_ERRORS:
            pass  # mislabelled: it may be any other body
        else:
            return _msgpack_copy(content, value, redaction, sent)
    if (copy := _json_copy(content, content_type, redaction, sent)) is not None:
        return copy
    if len(content) <= _MAX_UNNAMED_TEXT and b"eyJ" in content and is_jwt(text := content.decode(errors="replace")):
        return BodyCopy(REDACTED.encode(), ((text.strip(), REDACTED),))
    if content_type.partition(";")[0].strip().lower() == "application/x-www-form-urlencoded":
        return _form_copy(content, redaction, sent)
    if (multipart := split_multipart(content, content_type, redaction)) is not None:
        return _multipart_copy(multipart, sent)
    return _text_copy(content, content_type, Repeated(sent))


def copy_response(response: httpx.Response, redaction: Redaction, codec: ResponseCodec = "auto") -> BodyCopy:
    """The body of ``response`` as it may be shown (`copy_body`), what its
    request hides hidden too where it quotes that."""
    if not response.content or not redaction.message_keys:
        return BodyCopy(response.content)
    return copy_body(response.content, response.headers.get("content-type", ""), redaction, codec, sent=sent_secrets(response, redaction))


def sent_secrets(response: httpx.Response, redaction: Redaction) -> dict[str, str]:
    """What the report hides of the request that ``response`` answers, and of
    those that were redirected to it, as text, with what each text shows as:
    values of the body, and what a text may quote of the headers and the URL.

    Not what the same request shows elsewhere, as a user name that is the
    password too, or a field's: whoever reads the report has it before them,
    and a sentence that quotes it is most likely about that."""
    secrets: dict[str, str] = {}
    for answer in (*response.history, response):
        try:
            request = answer.request
        except RuntimeError:
            continue  # built by hand: it answers none
        hidden, texts = _request_texts(request, redaction)
        if hidden:
            # At each "/" alone as well, for an email address in a path.
            shown = {piece.strip() for text in texts for piece in (text, *text.split("/"), *_AROUND_VALUES.split(text))}
            secrets |= {text: as_shown for text, as_shown in hidden.items() if text not in shown}
    return secrets


def _request_texts(request: httpx.Request, redaction: Redaction) -> tuple[dict[str, str], Iterable[str]]:
    """What is hidden of a request, with what it shows as, and the texts it
    shows, each as it reads, whatever way the request writes it."""
    hidden: dict[str, str] = {}

    def hide(real: str, as_shown: str) -> None:
        hidden[real] = as_shown
        if as_shown != REDACTED:
            # Its secrets too, as a URL's token: a text may quote one alone.
            cuts = shown_parts(real, as_shown)
            for start, end in zip(cuts[1:-1:2], cuts[2:-1:2], strict=True):
                hidden.update(dict.fromkeys((real[start:end], unquote_plus(real[start:end])), REDACTED))

    for url, as_shown in url_forms(request.url, redaction):
        hide(url, as_shown)
    texts = [unquote_plus(piece) for piece in _AROUND_FIELDS.split(redaction.url(request.url))]
    for name, value in request.headers.multi_items():
        as_shown = redaction.header(name, value)
        if as_shown == value:
            texts.append(value)
        elif as_shown == REDACTED or name in URL_HEADERS:
            hide(value, as_shown)
        hidden.update(dict.fromkeys(header_secrets(name, value, redaction), REDACTED))
    content, content_type = request_content(request), request.headers.get("content-type", "")
    if not content:
        return hidden, texts
    if (multipart := split_multipart(content, content_type, redaction)) is None:
        copy = copy_body(content, content_type, redaction)
        for real, as_shown in copy.changes:
            hide(text_of(real), as_shown)
        return hidden, chain(texts, _body_texts(copy.content, content_type))
    # Not copied, for the fields beside a large upload.
    for part in multipart.parts:
        texts.append(multipart.name(part) or "")
        if (shown := multipart.shown(part)) is not None:
            hide(content[part.start : part.end].decode(errors="replace"), shown)
        elif part.end - part.start <= _MAX_LABEL:
            texts.append(content[part.start : part.end].decode(errors="replace"))
    return hidden, texts


def url_forms(url: httpx.URL, redaction: Redaction) -> Iterator[tuple[str, str]]:
    """How a text may write a request's ``url``, with what each form shows as,
    where that hides something: as it is, as the server has it, without the
    login and the fragment, its path and query alone, and each of these read."""
    path = url.raw_path.decode("ascii")
    # Not by `copy_with`, which refuses a long one.
    for form in dict.fromkeys((str(url), f"{url.scheme}://{url.netloc.decode('ascii')}{path}", path)):
        if (shown := redaction.url(form)) != form:
            yield form, shown
            if (read := unquote(form)) != form:
                yield read, unquote(shown)


def _body_texts(content: bytes, content_type: str) -> Iterator[str]:
    """The names and the values of a request's body, or of its copy, as text:
    none of a binary one, which a report shows as its size."""
    value: Any = None
    if selected_codec("auto", content_type) == "msgpack":
        with contextlib.suppress(*MSGPACK_DECODE_ERRORS):
            value = unpack_msgpack(content)
    elif (decoded := _json_text(content, content_type)) is not None:
        value = _scan(decoded.text)
    if value is None:  # a form, or a text
        with contextlib.suppress(UnicodeDecodeError):
            yield from (unquote_plus(piece) for piece in _AROUND_FIELDS.split(content.decode()))
    pending = [value]
    while pending:
        value = pending.pop()
        if isinstance(value, Mapping):
            pending.extend((*value.keys(), *value.values()))
        elif isinstance(value, list | tuple):  # `_Object` too, of pairs
            pending.extend(value)
        else:
            yield text_of(value)


def header_secrets(name: str, value: str, redaction: Redaction) -> list[str]:
    """What a text may quote of a header's ``value`` without the rest of it,
    where `Redaction.header` hides that: a cookie of some length, a login's
    credentials without the word before them (``Bearer``), and the password
    in a Basic one's, or the user name where that is all there is, as it is of
    an API key."""
    if redaction.header(name, value) == value or (lowered := name.lower()) in URL_HEADERS:
        return []
    if lowered in ("cookie", "set-cookie"):
        pairs = value.split(";") if lowered == "cookie" else [value.partition(";")[0]]
        cookies = [pair.partition("=")[2].strip() for pair in pairs]
        # As the server reads it too: one that is signed is often escaped.
        return [cookie for cookie in dict.fromkeys((*cookies, *map(unquote, cookies))) if len(cookie) >= _MIN_COOKIE]
    scheme, _, credentials = value.partition(" ")
    secrets = [credentials] if (credentials := credentials.strip()) else []
    if scheme.lower() == "basic":
        try:
            user, _, password = base64.b64decode(credentials).decode().partition(":")
        except ValueError:
            return secrets
        secrets += [secret] if (secret := password or user) else []
    return secrets


def redacted_value(value: Any, redaction: Redaction) -> Any:
    """A plain value (what a check expects, a part of a parsed body) as a
    body's would show: a copy with what is secret in it hidden, or ``value``
    itself when nothing is."""
    if not redaction.message_keys:
        return value
    holder = _fresh(value)
    changes = _changes(holder, redaction, shared=True)
    if not changes:
        return value
    _apply(changes)
    return holder[0]


# --- the walk ---


class _Array(list[Any]):
    """A scanned JSON array, and where each item that is no container stands
    in the text (`_scan`)."""

    __slots__ = ("places",)
    places: list[tuple[int, int] | None]


class _Object(list[Any]):
    """An object as its ``(name, value)`` members, in order, a repeated name kept: a scanned
    JSON object (with ``places``, as `_Array`), or a form's fields."""

    __slots__ = ("places",)
    places: list[tuple[int, int] | None]


class _Name(NamedTuple):
    """What a field's name says of its value."""

    hidden: bool = False
    # A ``!`` entry shows it, whatever it looks like.
    shown: bool = False
    # A ``value`` or the like: named by what is around it.
    unnamed: bool = False
    # What an object under it holds is about what the object around it is
    # about: a rule's ``params``, which Symfony puts the refused value in.
    details: bool = False
    # An unnamed value's, which the rest of the body may repeat.
    borrowed: bool = False
    # Its members say what is wrong with the field each is named after.
    errors: bool = False
    # A sentence in a list under it is about the field, not its value: no
    # header that holds one is (``Digest username="u", ...``, ``a=1; Path=/``).
    sentences: bool = True


class _Change(NamedTuple):
    """One hidden value: where it is (``holder[slot]``), and what it shows as."""

    holder: Any
    slot: Any
    real: Any
    shown: Any


_NO_NAME = _Name()
_ERRORS = frozenset({"errors", "field_errors", "fielderrors"})


def _named(name: str, redaction: Redaction) -> _Name:
    lowered = name.lower()
    return _Name(
        hidden=redaction.redacts_message_key(name),
        shown=redaction.shows_message_key(name),
        unnamed=redaction.names_nothing(name),
        details=redaction.names_details(name),
        errors=lowered in _ERRORS,
        sentences="authorization" not in lowered and "cookie" not in lowered,
    )


def _changes(holder: list[Any], redaction: Redaction, *, shared: bool = False, sent: Mapping[str, str] = _NOTHING_SENT) -> list[_Change]:
    """What is hidden in ``holder``'s one item, a body's value, in order. The
    holder gives the value a place to be replaced in, as any value inside it
    has. ``shared`` is for a value that is no body's: a container met again in
    it, or one holding itself, is walked once by each name it is met under.

    The sentences that quote one of ``sent`` are hidden in part. A second walk
    where the first hid a value that took its name from what is around it, for
    those that quote one of these."""
    borrowed: set[str] = set()
    changes = _walked(holder, redaction, shared, borrowed, Repeated(sent))
    if not Repeated(refused := dict.fromkeys(borrowed, REDACTED)):
        return changes
    return _walked(holder, redaction, shared, set(), Repeated({**sent, **refused}))


class ByStart:
    """What to look for in a text, none shorter than ``least``, by how it
    starts: by as much of that as there is, for thousands may start alike, as
    JSON texts do, each of a length of its own."""

    def __init__(self, texts: Collection[str], least: int) -> None:
        self._least = least
        self._starts = {text[:least] for text in texts}
        # The lengths by the start, and how those of each length end.
        by_head: dict[int, dict[str, dict[int, set[str]]]] = {}
        for text in texts:
            head = next((head for head in _HEADS if head <= len(text)), least)
            by_head.setdefault(head, {}).setdefault(text[:head], {}).setdefault(len(text), set()).add(text[-least:])
        self._levels = [(head, {start: sorted(sizes.items(), reverse=True) for start, sizes in by_head[head].items()}) for head in sorted(by_head, reverse=True)]

    def sizes(self, text: str, at: int) -> Iterable[int]:
        """The lengths of those that may stand ``at`` a place of ``text``, the
        longest first. How each ends is looked at too: in a run of one letter,
        a long one that is such a run starts everywhere."""
        if text[at : at + self._least] not in self._starts:
            return ()
        return (size for head, sizes in self._levels for size, ends in sizes.get(text[at : at + head], ()) if text[at + size - self._least : at + size] in ends)


# A text that JSON and `repr()` write as it is.
_PLAIN = re.compile(r"[ !#-&(-\[\]-~]*")


def writings(text: str, *, quoted: bool = False) -> set[str]:
    """How a sentence may write ``text``: as it is, or as JSON, `repr()` or
    SQL does; and with ``quoted``, how what quotes the sentence writes that."""
    if _PLAIN.fullmatch(text):
        return {text}
    ways = {text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1], repr(text)[1:-1], text.replace("'", r"\'"), text.replace("'", "''")}
    if quoted:
        ways |= {again for way in ways for again in (json.dumps(way)[1:-1], json.dumps(way, ensure_ascii=False)[1:-1], *represented(way))}
    return ways


def represented(part: str) -> tuple[str, str]:
    """``part`` of a longer text as ``repr()`` of that writes it, and of its
    bytes. The quote is what a JSON body always holds: with it, ``repr()``
    writes the text between single ones."""
    return repr('"' + part)[2:-1], repr(b'"' + part.encode("utf-8", "replace"))[3:-1]


class Repeated:
    """Hidden ``values``, as text, with what each shows as, looked for where a
    sentence quotes one, or with ``quoted``, what quotes such a sentence. Not
    where it stands without quotes: it is as likely a word of its own, or
    another field's equal value. The quotes and the value may be written by
    `_SPELLINGS`."""

    def __init__(self, values: Mapping[str, str], *, quoted: bool = False) -> None:
        self._written = {value: shown for value, shown in values.items() if shown != REDACTED and len(value) >= _MIN_REPEATED}
        for text in {unquoted(value) for value, shown in values.items() if shown == REDACTED}:
            if len(text) >= _MIN_REPEATED and not is_boolean_text(text):
                self._written |= dict.fromkeys(writings(text, quoted=quoted), REDACTED)
        self._by_start = ByStart(self._written, _MIN_REPEATED)

    def __bool__(self) -> bool:
        return bool(self._written)

    def hidden_in(self, text: str) -> str:
        """``text`` with each value it quotes hidden, the rest as it is
        written."""
        return self._read(text, _SPELLINGS)

    def _read(self, text: str, spellings: tuple[tuple[str, re.Pattern[str]], ...]) -> str:
        """`hidden_in`, for a text that may use ``spellings``: it is searched
        as it is and as each has it, with the others inside that. All at once
        would misread a value that has an escape of its own."""
        shown = self._searched(text)
        for start, spelling in spellings:
            if start in shown and (read := spelling.sub(_character, shown)) != shown:
                hidden = self._read(read, tuple(other for other in spellings if other[0] != start))
                if hidden != read:
                    shown = _spelled(shown, spelling, read, hidden)
        return shown

    def _searched(self, text: str) -> str:
        """In one pass: a body can have refused thousands."""
        pieces: list[str] = []
        last = at = 0
        while (opening := _OPENING.search(text, at)) is not None:
            at = opening.end()
            closing = None
            for size in self._by_start.sizes(text, at):
                closing = closing or _closing(text, opening.start())
                # The quote first: a long value is not compared at each place
                # that starts like it.
                if text.startswith(closing, end := at + size) and (shown := self._written.get(text[at:end])) is not None:
                    pieces += (text[last:at], shown)
                    last = at = end
                    break
        return "".join(pieces) + text[last:]


def _character(spelled: re.Match[str]) -> str:
    """What a match of `_SPELLINGS` stands for, one character always."""
    written = spelled[0]
    if written[0] == "\\":
        return json.loads(f'"{written}"')
    character = html.unescape(written)
    return character if len(character) == 1 else "\ufffd"


def _closing(text: str, at: int) -> tuple[str, ...]:
    """What closes the quote or bracket ``at`` a place of a text: escaped as
    it is, where the text is part of a JSON text or a `repr()`, or not."""
    start = at
    while start and text[start - 1] == "\\":
        start -= 1
    closing = _QUOTES[text[at]]
    return closing if start == at else (*closing, *(text[start:at] + quote for quote in closing))


def in_quotes(before: str, after: str) -> bool:
    """Whether what stands between two texts is in quotes or brackets."""
    return before[-1:] in _QUOTES and after.startswith(_closing(before, len(before) - 1))


def unquoted(value: str) -> str:
    """A value without the quotes it is in, as Symfony and mongoose write the
    one they refused: a sentence may have it in others."""
    return value[1:-1] if len(value) > 2 and value[0] == value[-1] and value[0] in "\"'" else value


def text_of(value: Any) -> str:
    """A string or a number as a sentence quotes it, any other value as none."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value) if isinstance(value, int | float) else ""
    except ValueError:  # past Python's digit limit
        return ""


def _walked(holder: list[Any], redaction: Redaction, shared: bool, borrowed: set[str], repeated: Repeated) -> list[_Change]:
    """One walk of `_changes`, from the top down, since a label can stand
    after the value it names. It adds what it hid that took its name to
    ``borrowed``, as text, and hides what is ``repeated`` in quotes too."""
    changes: list[_Change] = []
    names: dict[str, _Name] = {}
    # What the objects walked say of their unnamed values.
    labels: dict[int, _Name | None] = {}
    seen: set[tuple[int, _Name, bool, bool]] = set()
    # What is still to walk, the innermost last: a container, the rest of its
    # members, and what they are judged by. The name is an array's items' and
    # an object's unnamed members'. The first flag shows the strings and
    # numbers directly in it whatever their name, the second those directly in
    # the objects of an array. A stack of its own, for a value of any depth.
    pending: list[tuple[Any, Iterator[Any], _Name, bool, bool]] = [(holder, enumerate(holder), _NO_NAME, False, False)]
    while pending:
        container, members, inherited, all_excused, errors = pending.pop()
        is_dict = isinstance(container, dict)
        is_object = is_dict or isinstance(container, _Object)
        for item in members:
            if is_object:
                slot, (key, member) = (item[0], item) if is_dict else item
                name, excused = _NO_NAME, all_excused
                if isinstance(key, str) and (name := names.get(key, _NO_NAME)) is _NO_NAME:
                    name = names[key] = _named(key, redaction)
                inside_errors = name.errors
                if name.unnamed or (name.details and isinstance(member, dict | _Object)):
                    if id(container) not in labels:
                        label = redaction.label(container.items() if is_dict else container)
                        labels[id(container)] = None if label is None else _named(label, redaction)
                    name, excused = (labels[id(container)] or inherited)._replace(borrowed=True), False
            else:
                slot, member = item
                name, excused, inside_errors = inherited, all_excused, errors
            if not isinstance(member, dict | list):
                shown = _shown_scalar(member, name, excused, in_list=not is_object, redaction=redaction)
                if shown is REDACTED:
                    if name.borrowed:
                        borrowed.add(text_of(member))
                elif repeated and not name.shown and isinstance(shown, str) and (hidden := repeated.hidden_in(shown)) != shown:
                    shown = hidden
                if shown is not member:
                    changes.append(_Change(container, slot, member, shown))
                continue
            if isinstance(member, dict | _Object):
                # What a `!` entry shows is a string, a number or a list of
                # them: an object's members have names of their own.
                judged = (_NO_NAME if name.shown else name, inside_errors, False)
            else:
                judged = (name, excused, is_object and inside_errors)
            if shared:
                if (id(member), *judged) in seen:
                    continue
                seen.add((id(member), *judged))
            # A container whose last member this is has nothing left to walk.
            if is_dict or slot + 1 < len(container):
                pending.append((container, members, inherited, all_excused, errors))
            pending.append((member, iter(member.items()) if isinstance(member, dict) else enumerate(member), *judged))
            break
    return changes


def _shown_scalar(value: Any, name: _Name, excused: bool, *, in_list: bool, redaction: Redaction) -> Any:
    """What a value that is no container shows as, by its name: itself (the
    same object) when it is shown."""
    if value is None or value is True or value is False or name.shown:
        return value
    if isinstance(value, str):
        if not value or value == REDACTED or (name.borrowed and value in _BLANK_TEXTS):
            return value
        if name.hidden and not excused and not (in_list and name.sentences and _is_sentence(value)):
            return REDACTED
        return value if (shown := redaction.string(value)) == value else shown
    return REDACTED if name.hidden and not excused and value != b"" else value


def _is_sentence(text: str) -> bool:
    """Whether a string in a list is taken for a sentence about the field the
    list is named after: one line, with a space in it, and no credentials as a
    header writes them (``Bearer <token>``)."""
    return " " in text.strip() and "\n" not in text and "\r" not in text and text.lstrip()[:7].lower() != "bearer " and text.lstrip()[:6].lower() != "basic "


def _fresh(value: Any) -> list[Any]:
    """``value`` in a holder (`_changes`), its dicts, lists and tuples copied
    to dicts and lists, each once, so that one holding itself does so in the
    copy."""
    holder = [value]
    copies: dict[int, Any] = {}
    pending: list[Any] = [holder]
    while pending:
        container = pending.pop()
        for slot, member in list(container.items() if isinstance(container, dict) else enumerate(container)):
            # Not every tuple: MessagePack's ExtType is one, and a single value.
            if isinstance(member, dict | list) or type(member) is tuple:
                copy = copies.get(id(member))
                if copy is None:
                    copy = copies[id(member)] = dict(member) if isinstance(member, dict) else list(member)
                    pending.append(copy)
                container[slot] = copy
    return holder


def _apply(changes: list[_Change]) -> None:
    for change in changes:
        change.holder[change.slot] = change.shown


# --- JSON ---

# A byte-order mark names the encoding of what follows. UTF-32's little-endian
# one starts as UTF-16's does.
_BYTE_ORDER_MARKS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
    (codecs.BOM_UTF8, "utf-8"),
)

# What a JSON text starts with, for a large body that is none (a multipart
# upload, HTML) not to be decoded first.
_JSON_START = re.compile(rb"[ \t\n\r]*(?:[\[{\"0-9]|-[0-9I]|true|false|null|NaN|Infinity)")

# The grammar `json.loads` reads, one token at a time.
_SPACE = r"[ \t\n\r]*+"
_STRING = r'"((?:[^"\\\x00-\x1f]++|\\(?:["\\/bfnrt]|u[0-9A-Fa-f]{4}))*+)"'
_VALUE = re.compile(rf"{_SPACE}(?:{_STRING}|(-?(?:0|[1-9][0-9]*+)(?:\.[0-9]++)?+(?:[eE][-+]?[0-9]++)?+)|(true|false|null|NaN|-?Infinity)|([\[{{]))")
_KEY = re.compile(rf"{_SPACE}{_STRING}{_SPACE}:")
_NEXT = re.compile(rf"{_SPACE}([,\]}}])")
_CLOSED = {"[": re.compile(rf"{_SPACE}\]"), "{": re.compile(rf"{_SPACE}\}}")}
_END = re.compile(rf"{_SPACE}\Z")
_CONSTANTS = {"true": True, "false": False, "null": None, "NaN": float("nan"), "Infinity": float("inf"), "-Infinity": float("-inf")}


class _JsonText(NamedTuple):
    """A body's text, and how to write one like it."""

    text: str
    mark: bytes
    encoding: str
    errors: str

    def encoded(self, text: str) -> bytes:
        return self.mark + text.encode(self.encoding, self.errors)


def _json_text(content: bytes, content_type: str) -> _JsonText | None:
    """A body that may be JSON, decoded: as `json.loads` decodes bytes, by a
    byte-order mark or by where the zeros are, lone surrogates let through, for
    a body a stage's checks can read to be one; else by the charset its
    Content-Type names, as the report shows its text; else as UTF-8 with the
    bytes that are none kept as they are, for the report shows the rest."""
    mark, encoding = next((known for known in _BYTE_ORDER_MARKS if content.startswith(known[0])), (b"", ""))
    encoding = encoding or json.detect_encoding(content)
    if encoding == "utf-8" and _JSON_START.match(content, len(mark)) is None:
        return None
    try:
        return _JsonText(content[len(mark) :].decode(encoding, "surrogatepass"), mark, encoding, "surrogatepass")
    except UnicodeDecodeError:
        pass
    if charset := _content_type(content_type).get_content_charset():
        try:
            return _JsonText(content.decode(charset), b"", charset, "strict")
        except (LookupError, ValueError):
            pass
    if encoding != "utf-8":
        return None
    return _JsonText(content[len(mark) :].decode(encoding, "surrogateescape"), mark, encoding, "surrogateescape")


def _json_copy(content: bytes, content_type: str, redaction: Redaction, sent: Mapping[str, str]) -> BodyCopy | None:
    """The copy of a JSON body, or None for a body that is none."""
    decoded = _json_text(content, content_type)
    if decoded is None or (tree := _scan(decoded.text)) is None:
        return None
    changes = _changes(tree, redaction, sent=sent)
    if not changes:
        return BodyCopy(content)
    pieces: list[str] = []
    written: list[tuple[str, str]] = []
    end = 0
    for change in changes:
        place = change.holder.places[change.slot]
        original = decoded.text[slice(*place)]
        if original.startswith('"') and change.shown != REDACTED:
            replacement = f'"{_spelled(original[1:-1], _JSON_ESCAPE, change.real, change.shown)}"'
        else:
            replacement = json.dumps(change.shown)
        pieces += [decoded.text[end : place[0]], replacement]
        end = place[1]
        if original.startswith('"'):
            written.append((original, replacement))
    pieces.append(decoded.text[end:])
    return BodyCopy(decoded.encoded("".join(pieces)), tuple((change.real, change.shown) for change in changes), tuple(written))


# What writes one character of a JSON string with more than one, and one byte of
# a form's value.
_JSON_ESCAPE = re.compile(r"\\(?:u[dD][89abAB][0-9A-Fa-f]{2}\\u[dD][c-fC-F][0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|.)")
_FORM_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")


def shown_parts(real: str, shown: str) -> list[int]:
    """Where each part of ``real`` that ``shown`` has starts and ends in it,
    the last one at its end. ``shown`` is ``real`` with parts hidden."""
    first, *others = shown.split(REDACTED)
    cuts = [0, len(first)]
    for piece in others[:-1]:
        start = real.index(piece, cuts[-1])
        cuts += [start, start + len(piece)]
    return [*cuts, len(real) - len(others[-1]), len(real)]


def _spelled(written: str, escape: re.Pattern[str], real: str, shown: str) -> str:
    """``shown``, which is ``real`` with parts of it hidden, as a body that has
    ``real`` ``written`` with each ``escape`` for one of its characters would
    have it: what is not hidden keeps its spelling."""
    cuts = shown_parts(real, shown)
    # And in `written`, where all after an escape is that much further on.
    places: list[int] = []
    further = 0
    for found in escape.finditer(written):
        while len(places) < len(cuts) and cuts[len(places)] <= found.start() - further:
            places.append(cuts[len(places)] + further)
        further += found.end() - found.start() - 1
    places += [cut + further for cut in cuts[len(places) :]]
    return REDACTED.join(written[start:end] for start, end in zip(places[::2], places[1::2], strict=True))


class JsonScalar(NamedTuple):
    """One value of a JSON text that is no container: what it is, as `_scan`
    reads it, and where it stands in the text."""

    # The name it is judged by (`member_names`), that of the member it stands
    # under, through any lists between them, or None outside any.
    name: str | None
    value: Any
    start: int
    end: int


def member_names(members: Collection[tuple[str, Any]], inherited: str | None, redaction: Redaction) -> list[str]:
    """The name each of an object's members is judged by: its own, but for a
    ``value`` and the like, which name nothing, and an object of ``params``:
    the secret name beside them (`Redaction.label`), or else ``inherited``,
    what the object itself is judged by, when that is one."""
    borrow = [redaction.names_nothing(name) or (redaction.names_details(name) and isinstance(value, dict | _Object)) for name, value in members]
    secret = (redaction.label(members) or (inherited if redaction.redacts_message_key(inherited) else None)) if any(borrow) else None
    return [secret if secret and borrows else name for (name, _), borrows in zip(members, borrow, strict=True)]


def json_scalars(text: str, redaction: Redaction) -> list[JsonScalar] | None:
    """The values of a JSON text that are no containers, in the text's order,
    or None for a text that is no JSON. For a caller that hides by rules of its
    own, in place too (the importers)."""
    if (tree := _scan(text)) is None:
        return None
    found: list[JsonScalar] = []
    pending: list[tuple[_Array | _Object, str | None]] = [(tree, None)]
    while pending:
        container, inherited = pending.pop()
        if isinstance(container, _Object):
            members = zip(member_names(container, inherited, redaction), (value for _, value in container), container.places, strict=True)
        else:
            members = zip(repeat(inherited), container, container.places)
        for name, value, place in members:
            if place is None:
                pending.append((value, name))
            else:
                found.append(JsonScalar(name, value, *place))
    return sorted(found, key=lambda scalar: scalar.start)


def _scan(text: str) -> _Array | None:
    """A JSON text as a tree of `_Array` and `_Object`, held in an `_Array` of
    its own (`_changes`), or None at the first token that makes it none.

    It takes what `json.loads` takes, and an integer past Python's digit limit
    too, as its text: the checks cannot read that body, and the report shows
    it. Its own stack holds what is open, so no depth is too much."""
    tree = _Array()
    tree.places = []
    container: _Array | _Object = tree
    outer: list[_Array | _Object] = []
    is_object = False
    key = ""
    position = 0
    while True:
        found = _VALUE.match(text, position)
        if found is None:
            return None
        position = found.end()
        place: tuple[int, int] | None = None
        opened: _Array | _Object | None = None
        match found.lastindex:
            case 1:
                value: Any = _unescaped(found[1])
                place = (found.start(1) - 1, position)
            case 2:
                value = _number(found[2])
                place = found.span(2)
            case 3:
                value = _CONSTANTS[found[3]]
                place = found.span(3)
            case _:
                value = opened = _Object() if found[4] == "{" else _Array()
                opened.places = []
        container.append((key, value) if is_object else value)
        container.places.append(place)
        if opened is not None:
            closed = _CLOSED[found[4]].match(text, position)
            if closed is None:
                outer.append(container)
                container, is_object = opened, isinstance(opened, _Object)
                if is_object:
                    if (found := _KEY.match(text, position)) is None:
                        return None
                    key, position = _unescaped(found[1]), found.end()
                continue
            position = closed.end()
        while outer:
            found = _NEXT.match(text, position)
            if found is None:
                return None
            position = found.end()
            if found[1] == ",":
                if is_object:
                    if (found := _KEY.match(text, position)) is None:
                        return None
                    key, position = _unescaped(found[1]), found.end()
                break
            if found[1] != ("}" if is_object else "]"):
                return None
            container = outer.pop()
            is_object = isinstance(container, _Object)
        else:
            return tree if _END.match(text, position) else None


def _unescaped(string: str) -> str:
    """What a JSON string says, given without its quotes."""
    return json.loads(f'"{string}"') if "\\" in string else string


def _number(text: str) -> int | float | str:
    if "." in text or "e" in text or "E" in text:
        return float(text)
    try:
        return int(text)
    except ValueError:
        return text


# --- the other kinds ---


def _msgpack_copy(content: bytes, value: Any, redaction: Redaction, sent: Mapping[str, str]) -> BodyCopy:
    holder = [value]
    changes = _changes(holder, redaction, sent=sent)
    if not changes:
        return BodyCopy(content)
    _apply(changes)
    return BodyCopy(pack_msgpack(holder[0]), tuple((change.real, change.shown) for change in changes))


def _form_copy(content: bytes, redaction: Redaction, sent: Mapping[str, str]) -> BodyCopy:
    """The copy of a form: its fields judged as the members of one object, a
    text ``true`` or ``false`` shown as JSON's own are. Bytes that are not
    UTF-8 are carried through as they are."""
    pieces = content.decode("utf-8", "surrogateescape").split("&")
    fields = _Object()
    for piece in pieces:
        name, _, value = piece.partition("=")
        fields.append((unquote_plus(name, errors="surrogateescape"), unquote_plus(value, errors="surrogateescape")))
    changes = [change for change in _changes([fields], redaction, sent=sent) if not is_boolean_text(change.real)]
    if not changes:
        return BodyCopy(content)
    written: list[tuple[str, str]] = []
    for change in changes:
        name, equals, value = pieces[change.slot].partition("=")
        replacement = REDACTED if change.shown == REDACTED else _form_spelled(value, change.real, change.shown)
        pieces[change.slot] = f"{name}{equals}{replacement}"
        written.append((value, replacement))
    return BodyCopy("&".join(pieces).encode("utf-8", "surrogateescape"), tuple((change.real, change.shown) for change in changes), tuple(written))


def _form_spelled(written: str, real: str, shown: str) -> str:
    """What `_spelled` makes of a form's value, each byte of them a character:
    an escape is one byte, and a character may take several."""
    by_byte = [text.encode("utf-8", "surrogateescape").decode("latin-1") for text in (written, real, shown)]
    return _spelled(by_byte[0], _FORM_ESCAPE, *by_byte[1:]).encode("latin-1").decode("utf-8", "surrogateescape")


def _text_copy(content: bytes, content_type: str, repeated: Repeated) -> BodyCopy:
    """The copy of a body that is none of the kinds, as HTML or plain text:
    what its request hides (``repeated``) is hidden where it quotes that. It is
    searched as it reads in UTF-8, in which many a page is that says otherwise,
    and by the charset its Content-Type names, as the report shows it; one that
    is not UTF-8 as browsers read it, too. The bytes that are no text are
    carried through as they are. One with a NUL is no text, but at its end,
    where C has one."""
    if not repeated:
        return BodyCopy(content)
    changes: list[tuple[Any, Any]] = []
    charset, read = _content_type(content_type).get_content_charset() or "utf-8", set[str]()
    if b"\0" in content.rstrip(b"\0"):
        # A binary body, not worth a decoding, unless its charset is UTF-16.
        encodings = () if charset == "utf-8" else (charset,)
    else:
        try:
            content.decode()
            encodings = ("utf-8", charset)
        except UnicodeDecodeError:
            encodings = (charset, "utf-8", "cp1252")
    for encoding in encodings:
        # A charset Python does not know, or whose text it cannot write again.
        with contextlib.suppress(LookupError, ValueError):
            text = content.decode(encoding, "surrogateescape")
            if text in read or "\0" in text.rstrip("\0"):
                continue
            if (shown := repeated.hidden_in(text)) != text:
                content = shown.encode(encoding, "surrogateescape")
                changes.append((text, shown))
            read |= {text, shown}
    return BodyCopy(content, tuple(changes))


class MultipartPart(NamedTuple):
    """Where one part of a multipart body stands in it: its headers, and its
    content after the empty line that ends them."""

    headers: int
    headers_end: int
    start: int
    end: int


class Multipart:
    """A multipart body taken apart (`split_multipart`), to be shown part by
    part."""

    def __init__(self, content: bytes, boundary: str, parts: list[MultipartPart], redaction: Redaction) -> None:
        self.content = content
        self.boundary = boundary
        self.parts = parts
        self._redaction = redaction

    def shown(self, part: MultipartPart) -> str | None:
        """What a part shows as, or None when it shows as sent. A part whose
        name hides nothing is read, to look for a JWT or a URL, only up to
        `_MAX_UNNAMED_TEXT`."""
        size, redaction = part.end - part.start, self._redaction
        if not size or not redaction.message_keys:
            return None
        name = self.name(part)
        if redaction.names_nothing(name):
            name = self._label
        if redaction.shows_message_key(name):
            return None
        if redaction.redacts_message_key(name):
            text = self._text(part) if size <= len(REDACTED) else ""
            return None if text == REDACTED or is_boolean_text(text) else REDACTED
        if size > _MAX_UNNAMED_TEXT:
            return None
        try:
            text = self._text(part, errors="strict")
        except UnicodeDecodeError:
            return None
        shown = redaction.string(text)
        return None if shown == text else shown

    def opened(self, part: MultipartPart) -> bool:
        """Whether a ``!`` entry shows the part, whatever is in it."""
        return self._redaction.shows_message_key(self.name(part))

    def name(self, part: MultipartPart) -> str | None:
        """The field a part's ``Content-Disposition`` names."""
        headers = self.content[part.headers : part.headers_end].decode(errors="replace")
        name = email.message_from_string(headers).get_param("name", header="content-disposition")
        return None if name is None else email.utils.collapse_rfc2231_value(name)

    def _text(self, part: MultipartPart, errors: str = "replace") -> str:
        return self.content[part.start : part.end].decode(errors=errors)

    @cached_property
    def _label(self) -> str | None:
        """The secret name a ``value`` and the like take from the parts
        beside them, wherever these stand, as an object's members do
        (`Redaction.label`). Read once, and only for a body that has one."""
        return self._redaction.label((self.name(part), self._text(part)) for part in self.parts if part.end - part.start <= _MAX_LABEL)


def split_multipart(content: bytes, content_type: str, redaction: Redaction) -> Multipart | None:
    """A multipart body taken apart, or None for a body that is not
    multipart, or not delimited by the boundary its Content-Type names (a
    stage's own header can name another, or none).

    By offsets rather than split, so that a large upload is not copied: who
    shows a part reads as much of it as it shows."""
    header = _content_type(content_type)
    boundary = header.get_boundary()
    delimiter = f"--{boundary}".encode()
    if header.get_content_maintype() != "multipart" or not boundary or not content.startswith(delimiter):
        return None
    # A part is its delimiter's CRLF, its headers, an empty line and its
    # content, up to the CRLF before the next delimiter; after the last part
    # the delimiter is followed by "--".
    separator = b"\r\n" + delimiter
    parts: list[MultipartPart] = []
    start = len(delimiter)
    while (end := content.find(separator, start)) != -1:
        headers = start + 2 if content.startswith(b"\r\n", start) else start
        headers_end = content.find(b"\r\n\r\n", headers, end)
        if headers_end == -1:
            return None
        parts.append(MultipartPart(headers, headers_end, headers_end + 4, end))
        start = end + len(separator)
    return Multipart(content, boundary, parts, redaction) if content.startswith(b"--", start) else None


def _multipart_copy(multipart: Multipart, sent: Mapping[str, str]) -> BodyCopy:
    content, repeated = multipart.content, Repeated(sent)
    pieces: list[bytes] = []
    changes: list[tuple[Any, Any]] = []
    end = 0
    for part in multipart.parts:
        shown = multipart.shown(part)
        if shown is None:
            # A part of a response, which a batch's answer has one of for each request.
            if repeated and not multipart.opened(part) and (copy := _text_copy(content[part.start : part.end], "", repeated)).changes:
                pieces += [content[end : part.start], copy.content]
                changes += copy.changes
                end = part.end
            continue
        real = content[part.start : part.end]
        pieces += [content[end : part.start], shown.encode()]
        end = part.end
        try:
            changes.append((real.decode(), shown))
        except UnicodeDecodeError:
            changes.append((real, shown))
    if not changes:
        return BodyCopy(content)
    pieces.append(content[end:])
    return BodyCopy(b"".join(pieces), tuple(changes))


def _content_type(value: str) -> email.message.Message:
    """A Content-Type for its parameters to be read from."""
    header = email.message.Message()
    header["content-type"] = value
    return header
