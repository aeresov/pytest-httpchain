"""What a failure message may show of a response's body, or of a connection
stage's message (`BodyView`), how it writes a value (`_shown`), where it finds
two objects or arrays to differ (`first_difference`), how long jsonschema's
own words for a schema violation may run (`jsonschema_words`), and how the
place of one is written (`_place`).

A message is built from the body's redacted copy, not searched for secrets
once it is written: such a search misses a token an expression joined to
another text or reversed, and hides a role ``admin`` because a password is
``admin`` too. An expression is evaluated on the copy as well, and what the two
results have in common is shown (`compared`): a value is right or hidden,
never wrong.

The text of an exception a user function raises is none of the plugin's, and can
only be searched (`BodyView.exception_text`), for the values the copies hide.

The copy is made when the first message asks for it: a step whose checks pass
makes none.
"""

import functools
import itertools
import json
import re
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple, Self

import httpx
import jmespath
import jsonschema
import msgpack

from pytest_httpchain.body_redaction import (
    BodyCopy,
    ByStart,
    Repeated,
    copy_body,
    header_secrets,
    in_quotes,
    redacted_value,
    represented,
    sent_secrets,
    shown_parts,
    split_multipart,
    text_of,
    unquoted,
    url_forms,
    writings,
)
from pytest_httpchain.jsonref import json_equal
from pytest_httpchain.redaction import REDACTED, SHOWN_BYTES, URL_HEADERS, Redaction, cut, shown_bytes
from pytest_httpchain.utils import request_content, response_text
from pytest_httpchain.wire_codec import ResponseCodec, selected_codec, timestamp_text, unpack_msgpack

# What evaluating a JMESPath expression, compiled at validation, raises on
# what it reads. jmespath's own errors (JMESPathError is a ValueError): a
# function given the wrong type, `length(id)` on a number, or an unknown
# function or wrong argument count, found only when it is called. And
# Python's, from what jmespath hands its functions unchecked: ceil() on
# 1e400, which json reads as inf (OverflowError), or on NaN (ValueError);
# contains() on a string, looking for a number (TypeError). Another response
# or message may hold what the expression needs.
_JMESPATH_EVALUATION_ERRORS = (ValueError, ArithmeticError, TypeError)


class Shown(NamedTuple):
    """What a message shows of a value."""

    # A JSON value, ``"[REDACTED]"`` where it is hidden whole.
    value: Any
    # Whether any of it is hidden.
    hidden: bool


def compared(real: Any, copy: Any) -> Shown:
    """``real`` as a message may show it, ``copy`` being what stands in its
    place in the redacted copy, or what an expression made of that. Shown are
    the members the two have in common, those that hide nothing whatever their
    name (`_hides_nothing`), and a string the copy hides in part, as the copy
    has it. Anything else is hidden, a whole object or list too, where the
    copy's has other keys or another length. ``real`` itself where nothing is.

    A list or a plain tuple has members; a MessagePack extension value, a
    tuple too, is one value, kept or hidden whole (`_is_array`).

    Iterative, and each pair of containers compared once: a value may be of
    any depth, or hold itself."""
    holder: list[Any] = [None]
    hidden = False
    made: dict[tuple[int, int], Any] = {}
    # Where each value goes, and the two to compare.
    pending: list[tuple[Any, Any, Any, Any]] = [(holder, 0, real, copy)]
    while pending:
        into, slot, value, other = pending.pop()
        keys: Any = None
        if _hides_nothing(value):
            into[slot] = value
            continue
        if isinstance(value, Mapping):
            if isinstance(other, Mapping) and value.keys() == other.keys():
                keys = value.keys()
        elif _is_array(value):
            if _is_array(other) and len(value) == len(other):
                keys = range(len(value))
        elif type(value) is type(other) and (value == other or (value != value and other != other)):  # NaN is what NaN is
            into[slot] = value
            continue
        if keys is None:
            hidden = True
            into[slot] = other if isinstance(value, str) and isinstance(other, str) and _fits(other, value) else REDACTED
            continue
        pair = (id(value), id(other))
        if pair not in made:
            made[pair] = dict.fromkeys(keys) if isinstance(value, Mapping) else [None] * len(value)
            pending.extend((made[pair], key, value[key], other[key]) for key in keys)
        into[slot] = made[pair]
    return Shown(holder[0], True) if hidden else Shown(real, False)


def _is_array(value: Any) -> bool:
    """Whether a value is read member by member as an array is: a list, or a
    tuple that is no more than one. Not every tuple: MessagePack's ExtType is
    one, and a single value (`body_redaction._fresh` tells them the same
    way)."""
    return isinstance(value, list) or type(value) is tuple


# The types whose empty value is shown whatever its name, each asked for its
# length by its own method: a connection's message may hold a subclass of
# one, whose ``__len__`` or ``__bool__`` is the adapter's code.
_SIZED = (str, bytes, list, tuple, dict)


def _hides_nothing(value: Any) -> bool:
    """Whether a value is shown whatever its name: null, a boolean, or an
    empty string, bytes, list or object."""
    if value is None or isinstance(value, bool):
        return True
    for kind in _SIZED:
        if isinstance(value, kind):
            return kind.__len__(value) == 0
    return isinstance(value, Mapping) and not value


def _fits(shown: str, real: str) -> bool:
    """Whether ``shown`` is ``real`` with parts of it hidden: the pieces around
    each ``[REDACTED]`` stand in ``real`` in order, the first at its start, the
    last at its end. No regular expression, which would try every way to split
    a text with many hidden parts."""
    if REDACTED not in shown:
        # A function rewrote the marker itself: `reverse(token)`.
        return False
    first, *middle, last = shown.split(REDACTED)
    if not (real.startswith(first) and real.endswith(last)):
        return False
    at = len(first)
    for piece in middle:
        if (at := real.find(piece, at)) == -1:
            return False
        at += len(piece)
    return at <= len(real) - len(last)


# A secret of fewer characters is searched for in quotes alone: bare, it is as
# likely a word of the text's own. A number is one of four digits or more.
_MIN_BARE = 12
_MIN_NUMBER = 4

# A number standing alone: no part of a longer one, of a name or a version.
_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?(?!\w|\.\d)")

# No form `replacer` looks for is shorter: a character in quotes.
_MIN_FORM = 3


def replacer(forms: Mapping[str, str], shown_as: Callable[[str], str] = str) -> Callable[[str], str]:
    """What replaces, in a text, each key of ``forms``, of three characters or
    more, by its value, as ``shown_as`` shows that, the longest at each place,
    in one pass: a body can hold thousands of secrets, each written several
    ways."""
    by_start = ByStart(forms, _MIN_FORM)

    def replaced(text: str) -> str:
        pieces: list[str] = []
        last = at = 0
        while at <= len(text) - _MIN_FORM:
            for size in by_start.sizes(text, at):
                if (shown := forms.get(text[at : at + size])) is not None:
                    pieces += (text[last:at], shown_as(shown))
                    last = at = at + size
                    break
            else:
                at += 1
        return "".join(pieces) + text[last:]

    return replaced


def _hidden_whole(shown: str) -> bool:
    """Whether what a form shows as is the marker alone, in quotes or not."""
    return shown.strip("\"'\\") == REDACTED


class _Values:
    """Hidden values to look for in a text, and what else is not to be shown
    as it is, each in the ways a text may write it, with what it shows as."""

    def __init__(self) -> None:
        self._forms: dict[str, str] = {}
        self._numbers: set[str] = set()
        self._secrets: set[str] = set()

    @classmethod
    def of(cls, many: Iterable[Self]) -> Self:
        """All that ``many`` look for."""
        merged = cls()
        for values in many:
            merged._numbers |= values._numbers
            merged._secrets |= values._secrets
            for form, shown in values._forms.items():
                merged.form(form, shown)
        return merged

    def body(self, copy: BodyCopy) -> None:
        """What the copy of a body hides."""
        for value, shown in copy.changes:
            self.value(value, shown)
        for written, shown in copy.written:
            self._written(written, shown)

    def value(self, value: Any, shown: str = REDACTED) -> None:
        """A hidden value, as JSON and ``repr()`` write it: a string in
        quotes, whichever they are where it is hidden whole, and a long one
        without them too."""
        if isinstance(value, str):
            for text in {value, unquoted(value)} if shown == REDACTED else (value,):
                self._string(text, shown)
        elif isinstance(value, bytes):
            self.form(shown_bytes(value), REDACTED)
            self.form(repr(value), repr(REDACTED))
        elif isinstance(value, int | float) and len(number := json.dumps(value)) >= _MIN_NUMBER:
            self._numbers.add(number)

    def _string(self, text: str, shown: str) -> None:
        for quoted, quoted_shown in (
            (json.dumps(text), json.dumps(shown)),
            (json.dumps(text, ensure_ascii=False), json.dumps(shown, ensure_ascii=False)),
            (repr(text), repr(shown)),
        ):
            self.form(quoted, quoted_shown)
            if len(text) >= _MIN_BARE:
                self.form(quoted[1:-1], quoted_shown[1:-1])
        if shown == REDACTED:
            self._secrets.add(text)
            if len(text) >= _MIN_BARE:
                for way in writings(text, quoted=True):
                    self.form(way, REDACTED)
        elif len(text) >= _MIN_BARE:
            self.form(text, shown)

    def _written(self, written: str, shown: str) -> None:
        """A hidden string as the body itself writes it, which a part cut from
        the body holds: a JSON string's own escapes, a form's encoding."""
        ways = [(written, shown)] if written.startswith('"') else []
        if len(written) >= _MIN_BARE:
            ways.append((written.strip('"'), shown.strip('"')))
        for way, way_shown in ways:
            self.form(way, way_shown)
            for form, form_shown in zip(represented(way), represented(way_shown), strict=True):
                self.form(form, form_shown)

    def form(self, form: str, shown: str) -> None:
        """Look for ``form``, to show as ``shown``. Of two ways to show it,
        the one that shows less."""
        if len(form) >= _MIN_FORM and len(shown) <= len(self._forms.get(form, shown)):
            self._forms[form] = shown

    def hidden_in(self, text: str) -> str:
        """``text`` as it may be shown. What is put in for a string hidden in
        part is looked through too: it may hold what another body, a header or
        a URL hides."""
        return self._numbers_hidden(self._quoted.hidden_in(self._replaced(text)))

    @functools.cached_property
    def _replaced(self) -> Callable[[str], str]:
        again = replacer(self._forms)
        return replacer(self._forms, lambda shown: shown if _hidden_whole(shown) else again(shown))

    @functools.cached_property
    def _quoted(self) -> Repeated:
        return Repeated(dict.fromkeys(self._secrets, REDACTED), quoted=True)

    def _numbers_hidden(self, text: str) -> str:
        return _NUMBER.sub(lambda found: REDACTED if found[0] in self._numbers else found[0], text) if self._numbers else text


class _Search:
    """A text that may quote whole bodies and what they, or anything else,
    hide."""

    def __init__(self, text: str) -> None:
        self._text = text
        # What headers and URLs hide, and what each body does.
        self.others = _Values()
        self._bodies: list[_Values] = [self.others]
        # Each body the text may hold as that writes it, as it shows, and
        # what it hides.
        self._whole: dict[str, tuple[str, _Values]] = {}

    def may_hold(self, size: int) -> bool:
        """Whether the text is long enough to quote ``size`` bytes: a
        character is four at most."""
        return size <= 4 * len(self._text)

    def body(self, copy: BodyCopy, content: bytes, encoding: str) -> None:
        """A body and its copy: whole, as text and as ``repr()`` writes that
        or the bytes, and each value the copy hides."""
        if not copy.changes:
            return
        values = _Values()
        if self.may_hold(len(content)):
            real, shown = content.decode(encoding, "replace"), copy.content.decode(encoding, "replace")
            if self._whole.get(real, ("",))[0] == shown:
                return  # An echo, or what a redirect had sent again.
            self._whole |= {real: (shown, values), repr(real): (repr(shown), values), repr(content): (repr(copy.content), values)}
        values.body(copy)
        self._bodies.append(values)

    def shown(self) -> str:
        """The text, with what was looked for replaced. A body it quotes whole
        shows as its copy does, where each value was judged by its own name: it
        is looked through for what the others hide alone."""
        pieces: list[tuple[str, _Values | None]] = [(self._text, None)]
        # Not with `replacer`, which would slice a whole body off the text
        # at every place that starts like one.
        for real, (shown, values) in sorted(self._whole.items(), key=lambda item: len(item[0]), reverse=True):
            pieces = [split for piece in pieces for split in ([piece] if piece[1] else _split(piece[0], real, shown, values))]
        looked_for: dict[int, _Values] = {}
        for _, own in pieces:
            if id(own) not in looked_for:
                looked_for[id(own)] = _Values.of(values for values in self._bodies if values is not own)
        return "".join(looked_for[id(own)].hidden_in(piece) for piece, own in pieces)


def _split(text: str, real: str, shown: str, values: _Values) -> Iterator[tuple[str, _Values | None]]:
    """``text`` around each ``real``, and ``shown`` in its place with what is
    hidden there. No empty text."""
    first, *rest = text.split(real)
    if first:
        yield first, None
    for piece in rest:
        yield shown, values
        if piece:
            yield piece, None


# The schema rules whose sentence, as jsonschema words it, quotes nothing but
# the names of properties.
_NAMING_RULES = frozenset({"required", "dependentRequired", "additionalProperties", "unevaluatedProperties"})


class BodyView:
    """What the failure messages of one step may show of a response's body, or
    of a connection stage's message. With message keys switched off,
    everything."""

    def __init__(self, redaction: Redaction, *, response: httpx.Response | None = None, codec: ResponseCodec = "auto", message: Any = None, others: tuple[Any, ...] = ()) -> None:
        self._redaction = redaction
        self._response = response
        self._codec = codec
        self._message = message
        self._others = others

    @classmethod
    def of_response(cls, response: httpx.Response, redaction: Redaction, codec: ResponseCodec = "auto") -> Self:
        """The body of ``response``, which the step reads by ``codec``."""
        return cls(redaction, response=response, codec=codec)

    @classmethod
    def of_message(cls, message: Any, redaction: Redaction, others: tuple[Any, ...] = ()) -> Self:
        """A connection stage's ``message``, by the rules of one
        (`Redaction.message`), but that a boolean is shown. ``others`` are the
        attempt's other messages, which an exception may quote."""
        return cls(redaction, message=message, others=others)

    @functools.cached_property
    def _body_copy(self) -> BodyCopy:
        assert self._response is not None
        return copy_body(self._response.content, self._content_type, self._redaction, self._codec, sent=self._sent)

    @functools.cached_property
    def _sent(self) -> Mapping[str, str]:
        """What the response's request hides, which a sentence of the body may
        quote."""
        assert self._response is not None
        return sent_secrets(self._response, self._redaction)

    @property
    def _content_type(self) -> str:
        return "" if self._response is None else self._response.headers.get("content-type", "")

    @functools.cached_property
    def _copy(self) -> Any:
        """The copy, as an expression reads it. Asked for only where the body
        could be parsed, and the copy is one of the same kind."""
        return self._redaction.message(self._message) if self._response is None else self._parsed(self._body_copy.content)

    def _parsed(self, content: bytes) -> Any:
        return unpack_msgpack(content) if selected_codec(self._codec, self._content_type) == "msgpack" else json.loads(content)

    def text(self) -> str:
        """The copy of a response's body, as text."""
        assert self._response is not None
        return response_text(self._response, self._body_copy.content)

    @functools.cached_property
    def hides(self) -> bool:
        """Whether anything in the body is hidden."""
        if not self._redaction.message_keys:
            return False
        return compared(self._message, self._copy).hidden if self._response is None else bool(self._body_copy.changes)

    def found(self, expression: str, actual: Any) -> Shown:
        """What may be shown of ``actual``, the value a JMESPath
        ``expression`` found in the body."""
        if not self.hides:
            return Shown(actual, False)
        try:
            copy = jmespath.search(expression, self._copy)
        except _JMESPATH_EVALUATION_ERRORS:
            copy = REDACTED  # `abs()` of a number that is hidden
        return compared(actual, copy)

    def expected(self, expression: str, expected: Any, actual: Any, found: Shown) -> Any:
        """What may be shown of ``expected``, a value the scenario wants the
        ``expression`` to find, where it found ``actual`` (``found``, as it may
        be shown).

        The scenario holds it, so hiding too much costs little: it is hidden
        whole where the value found is, in any part, but for sentences that
        quote a secret (`_sentences`), and where the expression names a secret
        and found none, neither a text nor a number that would show it to be
        harmless (``errors.password``). Else its own names judge it, and each
        text in it is searched for what the body hides."""
        if not self._redaction.message_keys or _hides_nothing(expected):
            return expected
        harmless = (isinstance(actual, str) and actual != "") or (isinstance(actual, int | float) and not isinstance(actual, bool))
        found_sentences = _sentences(actual, found.value)
        if found_sentences is None or (not found.hidden and not harmless and self._names_secret(expression)):
            return REDACTED
        if self.hides:
            expected = _each(expected, lambda value: found_sentences.expected(value, self._hidden.hidden_in))
        copy = self._redaction.message(expected) if self._response is None else redacted_value(expected, self._redaction)
        return compared(expected, copy).value

    @functools.cached_property
    def _hidden(self) -> _Values:
        """What the body, or the message, hides."""
        values = _Values()
        if self._response is None:
            for secret in self._redaction.message_secrets((self._message,)):
                values.value(secret)
        else:
            values.body(self._body_copy)
            for secret, shown in self._sent.items():
                values.value(secret, shown)
        return values

    def schema_violation(self, error: jsonschema.ValidationError, fits: bool) -> str | None:
        """How the body fails its schema, in the plugin's words: the rule, the
        place (`_place`), and what may be shown of the value there, the two
        cut as a failure's line cuts a value (`_SHOWN_MAX`). None where
        jsonschema's own may be printed, which quote the value and the
        schema: where they are short enough for it (``fits``,
        `jsonschema_words`) and neither of them, nor the place, says anything
        of a secret.

        jsonschema's sentence is kept where it is no longer than a failure's
        line (`_SHOWN_MAX`): any sentence where nothing says a secret, else
        one that quotes the names of properties alone (`_NAMING_RULES`, and
        any rule about a name, in ``propertyNames``)."""
        hiding = bool(self._redaction.message_keys)
        if fits and not hiding:
            return None
        real = self._message if self._response is None else self._parsed(self._response.content)
        # Nothing is hidden with the message keys off, and no copy is made.
        copy = self._copy if hiding else real
        path = list(error.absolute_path)
        # As far as the path leads: Draft 3's `"required": true` is about the
        # member that is missing, and the value is the object without it. And
        # no further than an object or a list the copy hides whole, as a
        # message's is under a secret's name.
        reached = 0
        for step in path:
            if _hidden_container(real, copy) or not (step in real if isinstance(real, Mapping) else isinstance(real, list) and isinstance(step, int) and step < len(real)):
                break
            real, copy = real[step], copy[step]
            reached += 1
        shown = compared(real, copy) if hiding else Shown(real, False)
        secret = shown.hidden or (hiding and self._says_secret([path, error.instance, error.schema]))
        if fits and not secret:
            return None
        # What is hidden whole has its keys and its length hidden with it
        # (`first_difference`): the place stops at it, ``inside`` it where the
        # path led on, and no sentence of jsonschema's says which keys it
        # has, or has not.
        whole = _hidden_container(real, copy)
        at = "at"
        if whole:
            at, path = "inside" if reached < len(path) else "at", path[:reached]
        # A `false` schema: jsonschema names no rule, quotes the value it is
        # about, and gives the place of the object that holds it.
        forbidden = error.validator is None
        about_a_name = not whole and not forbidden and isinstance(error.instance, str) and isinstance(real, Mapping)
        quotable = not whole and (not secret or about_a_name or error.validator in _NAMING_RULES)
        sentence = error.message if quotable and len(error.message) <= _SHOWN_MAX else f"the value does not satisfy {'false' if forbidden else error.validator!r}"
        if about_a_name:
            real, shown = error.instance, Shown(error.instance, False)
        value = REDACTED if shown.hidden and shown.value == REDACTED else _shown(shown.value)
        # The place is as long as the keys that lead to it: cut as a value is.
        return f"{sentence}, {at} {cut(_place(path), _SHOWN_MAX)}\nValue ({json_type(real)}): {value}"

    def exception_text(self, text: str) -> str:
        """The text of an exception a user function raised over the body, or
        the message, as it may be shown: with each value hidden in it, in a
        request that led to the response, in the headers of either, or in the
        attempt's other messages, replaced where the text quotes it, and the
        URLs of the requests and redirects without their credentials."""
        search = _Search(text)
        if self._response is None:
            for secret in self._redaction.message_secrets((self._message, *self._others)):
                search.others.value(secret)
            return search.shown()
        for response in (*self._response.history, self._response):
            self._search_headers(response.headers, search.others)
            try:
                request = response.request
            except RuntimeError:
                continue  # built by hand: it answers none
            self._search_headers(request.headers, search.others)
            self._search_request(request, search)
            # Its `repr()` has no password: httpx writes ``[secure]``.
            printed = repr(request.url)[len("URL('") : -len("')")]
            for url, shown in (*url_forms(request.url, self._redaction), (printed, self._redaction.url(printed))):
                if shown != url:
                    search.others.form(url, shown)
        search.body(self._body_copy, self._response.content, self._response.encoding or "utf-8")
        return search.shown()

    def _search_headers(self, headers: httpx.Headers, values: _Values) -> None:
        for name, value in headers.multi_items():
            if (shown := self._redaction.header(name, value)) == value:
                continue
            if name in URL_HEADERS:
                values.form(value, shown)
                continue
            values.value(value, shown)
            for secret in header_secrets(name, value, self._redaction):
                values.value(secret)

    def _search_request(self, request: httpx.Request, search: _Search) -> None:
        content, content_type = request_content(request), request.headers.get("content-type", "")
        if not content or not self._redaction.message_keys:
            return
        if not search.may_hold(len(content)) and (multipart := split_multipart(content, content_type, self._redaction)) is not None:
            # An upload, which the text cannot quote whole, is not copied for
            # the short fields beside its files.
            for part in multipart.parts:
                if search.may_hold(part.end - part.start) and (shown := multipart.shown(part)) is not None:
                    real = content[part.start : part.end]
                    try:
                        search.others.value(real.decode(), shown)
                    except UnicodeDecodeError:
                        search.others.value(real, shown)
            return
        search.body(copy_body(content, content_type, self._redaction), content, "utf-8")

    def _says_secret(self, value: Any) -> bool:
        """Whether anything in a value names a secret, as a key or as a string
        (``{"name": "DB_PASSWORD"}``), or is one by its look
        (`Redaction.string`)."""
        seen: set[int] = set()
        pending: list[Any] = [value]
        while pending:
            value = pending.pop()
            if isinstance(value, str):
                if self._redaction.redacts_message_key(value) or self._redaction.string(value) != value:
                    return True
            elif isinstance(value, Mapping | list | tuple) and id(value) not in seen:
                seen.add(id(value))
                pending.extend(value)
                if isinstance(value, Mapping):
                    pending.extend(value.values())
        return False

    def _names_secret(self, expression: str) -> bool:
        """Whether an expression says a secret's name anywhere: as a field, as
        a key it gives, or as text it compares with
        (``Parameters[?Name=='DB_PASSWORD'].Value``)."""
        # Its syntax tree's nodes, and what the literals among them hold.
        nodes: list[dict[str, Any]] = [jmespath.compile(expression).parsed]
        values: list[Any] = []
        while nodes:
            node = nodes.pop()
            # A slice's children are its bounds: numbers, and None for one left out.
            nodes.extend(child for child in node.get("children", ()) if isinstance(child, dict))
            values.append(node.get("value"))
        while values:
            value = values.pop()
            if isinstance(value, dict):
                values.extend((*value.keys(), *value.values()))
            elif isinstance(value, list):
                values.extend(value)
            elif self._redaction.redacts_message_key(value):
                return True
        return False


def _hidden_container(real: Any, copy: Any) -> bool:
    """Whether ``real`` is an object or a list that the copy hides whole: the
    marker stands in its place. A message's is, under a secret's name
    (`Redaction.message`); a body's members are each judged by their own."""
    return isinstance(real, Mapping | list) and isinstance(copy, str) and copy == REDACTED


# A key that JSONPath reads after a dot: a plain name, all of it (matched
# whole, so one that ends in a newline is none).
_DOTTED_KEY = re.compile(r"[a-zA-Z][a-zA-Z0-9_]*")


def _place(path: Iterable[Any]) -> str:
    """Where in a body a schema violation is, by the keys and indexes of
    ``path`` that lead there, in JSONPath's form: ``$.items[0]['a key']``, a
    key that is no plain name in brackets and quotes. Written here, the same
    whatever jsonschema is installed: its own ``json_path`` writes this form
    since 4.24.1 and every key after a dot before, and raises a TypeError on
    a key that is no text, which a MessagePack map's binary key is, and a
    connection's message may have others: each of those stands in brackets
    as a failure's line writes a value (``$[0x726177].id``)."""
    steps = ["$"]
    for step in path:
        if not issubclass(type(step), str):
            steps.append(f"[{_shown(step)}]")
        elif _DOTTED_KEY.fullmatch(name := str.__str__(step)):
            steps.append(f".{name}")
        else:
            steps.append("['" + name.replace("\\", "\\\\").replace("'", "\\'") + "']")
    return "".join(steps)


# More sentences, or secrets in them, than a message has room for: what was
# expected is hidden whole then, for each of them is held against each text.
_MAX_SENTENCES = 100
# The fewest characters of a secret that are taken for a part of it: fewer may
# be anything.
_MIN_PART = 4
# What stands before the value of a JSON object's member, also in JSON that is
# a string of another; looked for in as much of the text as it takes.
_MEMBER_LENGTH = 32
_MEMBER = re.compile(r'(?<!\\)\\*"\s*:\s*\\*"\Z')


@dataclass(frozen=True)
class _Sentences:
    """Sentences an expression found that quote a secret, as one about a
    refused password does: as they show, with the secrets each has, by their
    place in it, and all the secrets. And the texts found that show as they
    are."""

    shown: Mapping[str, Sequence[Collection[str]]]
    secrets: frozenset[str]
    plain: frozenset[str]

    def expected(self, value: Any, hidden_in: Callable[[str], str]) -> Any:
        """What may be shown of a value wanted where these were found. It says
        more than the marker would: a text that starts with one of the
        sentences shows as that does, whatever it has in the secret's place.
        The rest, or any other text, is hidden as far as ``hidden_in`` hides
        it, and where a secret is a word of it: not in ``shorter``, where a
        server refused the password ``short``. A text found that shows is
        shown."""
        if not isinstance(value, str):
            return REDACTED if text_of(value) in self.secrets else value
        if value in self.plain:
            return value
        if value in self.secrets or (len(value) >= _MIN_PART and any(value in secret for secret in self.secrets)):
            return REDACTED
        for start, quotes in self._around:
            if value.startswith(start) and (quoted := _quoted_between(value, len(start), quotes)) is not None:
                values, end = quoted
                same = start + "".join((text and REDACTED) + piece for text, (_, piece) in zip(values, quotes, strict=True))
                return same + Repeated(dict.fromkeys(values, REDACTED)).hidden_in(self._without_words(hidden_in(value[end:])))
        return self._without_words(hidden_in(value))

    def _without_words(self, text: str) -> str:
        return self._words.sub(REDACTED, text) if self.secrets else text

    @functools.cached_property
    def _around(self) -> list[tuple[str, list[tuple[Collection[str], str]]]]:
        """What each sentence starts with, and what secrets stand in each of
        its quotes, with what follows them. The longest first, for one may
        start with another."""
        sentences = sorted(self.shown.items(), key=lambda sentence: len(sentence[0]), reverse=True)
        return [(start, list(zip(secrets, pieces, strict=True))) for (start, *pieces), secrets in ((shown.split(REDACTED), secrets) for shown, secrets in sentences)]

    @functools.cached_property
    def _words(self) -> re.Pattern[str]:
        """The secrets, each no part of a longer word where it starts or ends
        like one."""
        words = []
        for secret in sorted(self.secrets, key=len, reverse=True):
            starts, ends = (r"\b" if re.match(r"\w", character) else "" for character in (secret[0], secret[-1]))
            words.append(starts + re.escape(secret) + ends)
        return re.compile("|".join(words))


def _quoted_between(text: str, at: int, quotes: list[tuple[Collection[str], str]]) -> tuple[list[str], int] | None:
    """What ``text`` has in the quotes of a sentence, and where that ends in
    it: ``at`` the first quoted, and with the sentence's own piece after each.
    None where it is another sentence. More may follow, and be what a check
    failed for. So a value is the sentence's own secret where that stands
    there. Any other ends where the piece after it first stands, and holds no
    closing quote that a text goes on after (``ab' is odd, 'cd``)."""
    values: list[str] = []
    for number, (secrets, piece) in enumerate(quotes, 1):
        own = max((secret for secret in secrets if text.startswith(secret, at) and text.startswith(piece[0], at + len(secret))), key=len, default="")
        if own:
            if not text.startswith(piece, at + len(own)):
                return None
            values.append(own)
            at += len(own) + len(piece)
            continue
        quote = re.escape(piece[0])
        # What may stand between a quote that closes and the space after it,
        # which tell it from one in a value. A few, for a text may be all signs.
        signs = rf"[^\w\s{quote}]{{0,3}}"
        if number < len(quotes) or re.search(r"\w", piece):
            end = text.find(piece, at)
        else:
            # Quotes alone, which a value may hold: these close it.
            closing = re.compile(rf"{re.escape(piece)}{signs}(?:\s|\Z)").search(text, at)
            end = -1 if closing is None else closing.start()
        if end == -1 or re.compile(rf"{quote}{signs}\s").search(text, at, end):
            return None
        values.append(text[at:end])
        at = end + len(piece)
    return values, at


def _sentences(actual: Any, shown: Any) -> _Sentences | None:
    """The sentences in a value found, which shows as ``shown``, where all it
    hides is what they quote. Else None, as where an expression made a text of
    an object (`to_string(user)`), whose members JSON has in quotes."""
    sentences: dict[str, list[set[str]]] = {}
    secrets: set[str] = set()
    plain: set[str] = set()
    seen: set[tuple[int, int]] = set()
    pending: list[tuple[Any, Any]] = [(actual, shown)]
    while pending:
        real, copy = pending.pop()
        if isinstance(copy, Mapping | list):
            if (pair := (id(real), id(copy))) not in seen:
                seen.add(pair)
                pending.extend((real[key], copy[key]) for key in (copy if isinstance(copy, Mapping) else range(len(copy))))
        elif isinstance(copy, str) and copy == real:
            plain.add(copy)
        elif isinstance(copy, str):
            if not isinstance(real, str) or not _is_quoting(copy) or _is_json_container(real):
                return None
            cuts = shown_parts(real, copy)
            held = [real[start:end] for start, end in zip(cuts[1:-1:2], cuts[2:-1:2], strict=True)]
            secrets.update(filter(None, held))
            for there, secret in zip(sentences.setdefault(copy, [set() for _ in held]), held, strict=True):
                there.add(secret)
            if len(sentences) > _MAX_SENTENCES or len(secrets) > _MAX_SENTENCES:
                return None
    return _Sentences(sentences, frozenset(secrets), frozenset(plain))


def _is_quoting(shown: str) -> bool:
    """Whether all that is hidden in a text stands in quotes, and as no
    member's value."""
    return all(in_quotes(before, after) and not _MEMBER.search(before[-_MEMBER_LENGTH:]) for before, after in itertools.pairwise(shown.split(REDACTED)))


def _is_json_container(text: str) -> bool:
    if text.lstrip()[:1] not in ("{", "["):
        return False
    try:
        return isinstance(json.loads(text), dict | list)
    except (ValueError, RecursionError):
        return False


def _each(value: Any, change: Callable[[Any], Any]) -> Any:
    """``value`` with each value in it that is no container changed, at any
    depth: a copy."""
    holder: list[Any] = [None]
    made: dict[int, Any] = {}
    pending: list[tuple[Any, Any, Any]] = [(holder, 0, value)]
    while pending:
        into, slot, value = pending.pop()
        if not isinstance(value, Mapping | list | tuple):
            into[slot] = change(value)
            continue
        if id(value) not in made:
            made[id(value)] = dict.fromkeys(value) if isinstance(value, Mapping) else [None] * len(value)
            pending.extend((made[id(value)], key, value[key]) for key in (value if isinstance(value, Mapping) else range(len(value))))
        into[slot] = made[id(value)]
    return holder[0]


def json_type(value: Any) -> str:
    """The JSON type of a value as a message names it: an int and a float are
    both a number here, whichever the ``type`` matcher's ``integer`` takes.

    Only JSON gets here, the body as parsed and operands validated as JSON,
    with what a MessagePack body holds besides (bytes, a ``timestamp``, an
    application's ``extension`` value), and one thing jmespath hands back
    that is neither: an expression reference (``&name``), from
    ``not_null(&a)`` or ``to_array(&a)``. That is an ``expref``, as JMESPath
    names its type (`_evaluation_error`)."""
    match value:
        case None:
            return "null"
        case bool():
            return "boolean"
        case int() | float():
            return "number"
        case str():
            return "string"
        case bytes():
            return "binary"
        case list():
            return "array"
        case dict():
            return "object"
        case msgpack.Timestamp():
            return "timestamp"
        case msgpack.ExtType():
            return "extension"
        case _:
            return "expref"


# A value's JSON type (`json_type`), said in place of the value itself.
_A_TYPE = {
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


# As much as the report shows of a body (`report_formatter`).
_VIOLATION_MAX = 1000


def jsonschema_words(error: jsonschema.ValidationError) -> str | None:
    """A schema violation as jsonschema words it: its message, then the
    schema and the value that failed, pretty-printed. None where that is
    longer than `_VIOLATION_MAX`, as a body of any size makes it: the value
    is in it whole, and twice where the message quotes it.

    A part that is too long alone is not pretty-printed to find that out:
    pretty-printed, the schema and the value are no shorter than their
    ``repr``. Pretty-printing recurses besides, and stops short of a value
    nested some hundreds of levels deep, which json parses: there is no text
    for one either, nor for an int past Python's digit limit, which a
    connection's message may hold.
    """
    try:
        if len(error.message) > _VIOLATION_MAX or any(len(repr(part)) > _VIOLATION_MAX for part in (error.schema, error.instance)):
            return None
        text = str(error)
    except (ValueError, RecursionError):
        return None
    return text if len(text) <= _VIOLATION_MAX else None


# Long enough for a small object, short enough to keep a failure one line.
_SHOWN_MAX = 200


def _shown(value: Any) -> str:
    """A value as a failure message shows it: as JSON, which the scenario is
    written in (``"5"`` is a string, ``null`` a null), cut at `_SHOWN_MAX`
    (`redaction.cut`), and bytes as `redaction.shown_bytes` shows them: the
    forms `Redaction.message_text` finds a listed key's value in.

    JSON gets here, the body as parsed and operands validated as JSON, with
    three exceptions. A template can render an int past Python's digit limit
    (``10 ** 5000``), which no conversion to text takes: it, or what holds
    it, is named by its type (``(an array too long to show)``). jmespath
    hands back an expression reference (``&name``) as it is, from
    ``not_null(&a)`` or ``to_array(&a)``, or names one in a type error
    (``length(&a)``). And a MessagePack body holds what JSON has no form
    for: a timestamp, written as the report writes it (`timestamp_text`); an
    application's extension value, a tuple of its code and its bytes, which
    JSON writes as an array; and a map keyed by binary, which no JSON
    writes, and the report shows no such body either.
    """
    if issubclass(type(value), bytes):
        size = bytes.__len__(value)
        suffix = f"... ({size} bytes)" if size > SHOWN_BYTES else ""
        return f"{shown_bytes(value)}{suffix}"
    try:
        text = json.dumps(value, ensure_ascii=False, default=_shown_non_json)
    except ValueError:
        return f"({_A_TYPE[json_type(value)]} too long to show)"
    except _NoForm:
        return "(not JSON: holds a JMESPath expression reference)"
    except TypeError:
        # json's own, for a key that is no text: a MessagePack map's bytes.
        return "(not JSON: holds a map key that is not text)"
    return cut(text, _SHOWN_MAX)


# The types of a MessagePack body that `_shown` writes as JSON writes a value
# of another type: a timestamp as a string, an extension value as an array.
_WRITTEN_AS_ANOTHER = frozenset({"timestamp", "extension"})


def _shown_found(value: Any) -> str:
    """A value found, as the line of an equality that failed writes it beside
    the one expected: as `_shown` does, then the name of its type where that
    is one a MessagePack body has and a scenario cannot expect, written as
    JSON writes another (``"2023-11-14T22:13:20Z" (timestamp)``, ``[5,
    "0x616263"] (extension)``). Without the name, a scenario that expects
    what the line showed reads ``expected X, got X``."""
    kind = json_type(value)
    return f"{_shown(value)} ({kind})" if kind in _WRITTEN_AS_ANOTHER else _shown(value)


# The same inside an array, where binary is written as the string of its hex:
# alone it has no quotes, which tell it from one.
_WRITTEN_AS_ANOTHER_IN_ARRAY = _WRITTEN_AS_ANOTHER | {"binary"}


def element_written_as(array: Any, operand: Any) -> str:
    """What the line of a ``contains`` that failed goes on with where the
    array found holds an element that the line writes as it writes the
    operand, and that is not equal to it: the first such element, with the
    value that makes it so, a MessagePack timestamp, extension value or
    binary, which is equal to no JSON (``got ["a", "2023-11-14T22:13:20Z"]
    (a timestamp at [1])``), at its place in an element that is an object or
    an array (``(a timestamp at [1].at)``). Without it the line reads
    ``expected contains X, got [X]``. Nothing for any other array, or value.

    ``array`` and ``operand`` are the two as the line shows them
    (`BodyView.found`, `BodyView.expected`): what is hidden is the marker
    there, in both alike, and named for nothing."""
    if not isinstance(array, list):
        return ""
    written = _shown([operand])
    for index, element in enumerate(array):
        if _shown([element]) != written or json_equal(element, operand):
            continue
        path, value = [f"[{index}]"], element
        for key, in_operand, in_element in _way_to_difference(operand, element):
            step = _path_step(value, key, first=False)
            if step is None or not (in_operand and in_element):
                return ""
            path.append(step)
            value = value[key]
        if (kind := json_type(value)) in _WRITTEN_AS_ANOTHER_IN_ARRAY:
            return f" ({_A_TYPE[kind]} at {cut(''.join(path), _SHOWN_MAX)})"
        return ""
    return ""


class _NoForm(TypeError):
    """A value `_shown` has no form for: an expression reference."""


def _shown_non_json(value: Any) -> str:
    if issubclass(type(value), bytes):
        return _shown(value)
    if issubclass(type(value), msgpack.Timestamp):
        return timestamp_text(value)
    raise _NoForm(f"Cannot show {type(value).__name__} as JSON")


# A key JMESPath reads without quotes.
_BARE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def first_difference(expected: Any, actual: Any, shown_expected: Any, shown_actual: Any) -> str:
    """What a mismatch's line goes on with where the two values are objects,
    or arrays: the first place they differ at, as a JMESPath expression reads
    it from either, and what each has there (``; first difference at
    items[2].name: expected "a", got "b"``, the value found as `_shown_found`
    writes it), ``no such key`` or ``no such element`` for the one that has
    none. The line cuts each of the two at `_SHOWN_MAX`, which two long ones
    are the same up to. Nothing for any other two values: they are the
    difference.

    ``expected`` and ``actual`` are not equal (`json_equal`), and a place is
    where that finds them unequal: the first in the order the expected value
    has its keys, then the first key the other has alone; in an array, the
    first element that differs, then the first that one of the two has not.

    ``shown_expected`` and ``shown_actual`` are the two as the line shows
    them (`BodyView.expected`, `BodyView.found`), and what is written here is
    read from those alone: their members, hidden where they hide them, and
    the keys they have. So the place leads into nothing of the value found
    that is hidden whole, whose keys and length are hidden with it
    (`compared`). An expected value hidden whole is hidden at the place too,
    which then leads on only where both have the key, or the element: what
    keys a hidden value has, or how many elements, is not told.
    """
    path: list[str] = []
    wanted, got = shown_expected, shown_actual
    for key, in_expected, in_actual in _way_to_difference(expected, actual):
        shows_expected = _shows_members(wanted, expected)
        if not _shows_members(got, actual) or not (shows_expected or (in_expected and in_actual)):
            break
        if (step := _path_step(expected, key, first=not path)) is None:
            break
        path.append(step)
        nothing = "no such element" if isinstance(expected, list) else "no such key"
        if in_expected:
            expected, wanted = expected[key], wanted[key] if shows_expected else REDACTED
        if in_actual:
            actual, got = actual[key], got[key]
        if not (in_expected and in_actual):
            return _difference_at(path, _shown(wanted) if in_expected else nothing, _shown_found(got) if in_actual else nothing)
    return _difference_at(path, _shown(wanted), _shown_found(got)) if path else ""


def _path_step(container: Any, key: Any, *, first: bool) -> str | None:
    """How a JMESPath expression reads ``key`` of ``container``, an index of
    an array or a key of an object, where it is the ``first`` step of a path
    or a later one. None for a key that no path names: bytes, as a
    MessagePack body may have, or a number, as a connection's message may."""
    if isinstance(container, list):
        return f"[{key}]"
    if not issubclass(type(key), str):
        return None
    name = str.__str__(key)
    return ("" if first else ".") + (name if _BARE_KEY.fullmatch(name) else json.dumps(name, ensure_ascii=False))


def _difference_at(path: list[str], wanted: str, got: str) -> str:
    """The sentence of `first_difference`: the place, cut as a value is, and
    what each of the two has there, as written."""
    return f"; first difference at {cut(''.join(path), _SHOWN_MAX)}: expected {wanted}, got {got}"


# A key, or an index, of two objects or arrays, and whether each has it.
type _Step = tuple[Any, bool, bool]


def _way_to_difference(expected: Any, actual: Any) -> list[_Step]:
    """The keys and indexes that lead to the first place two values that are
    not equal (`json_equal`) differ at, through the objects and arrays both
    have. Only the last may be one that one of the two has not. No way for
    two values that are not both objects, or both arrays.

    One walk, over what stands before the place: two large values that differ
    near their end are compared once, as the check compared them, not once
    more for each object the place is in. Iterative, at any depth.
    """
    way: list[_Step] = []
    # The objects and arrays the way leads through so far, as the members of
    # each that are still to compare.
    entered: list[tuple[Any, Any, Iterator[_Step]]] = []
    if (members := _members(expected, actual)) is not None:
        entered.append((expected, actual, members))
    while entered:
        expected, actual, members = entered[-1]
        for key, in_expected, in_actual in members:
            if not (in_expected and in_actual):
                return [*way, (key, in_expected, in_actual)]
            if (inner := _members(expected[key], actual[key])) is not None:
                way.append((key, True, True))
                entered.append((expected[key], actual[key], inner))
                break
            if not json_equal(actual[key], expected[key]):
                return [*way, (key, True, True)]
        else:
            # Equal: the place is further on in what holds these two.
            entered.pop()
            del way[-1:]
    return []


def _members(expected: Any, actual: Any) -> Iterator[_Step] | None:
    """Each key of two objects, or each index of two arrays, in the order a
    first difference is looked for: the expected value's keys, then those the
    other has alone. None for any other two values, which `json_equal`
    compares whole."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        return itertools.chain(((key, True, key in actual) for key in expected), ((key, False, True) for key in actual if key not in expected))
    if isinstance(expected, list) and isinstance(actual, list):
        return ((index, index < len(expected), index < len(actual)) for index in range(max(len(expected), len(actual))))
    return None


def _shows_members(shown: Any, real: Any) -> bool:
    """Whether what a line shows of an object, or of an array, has its
    members, each as the line shows it: the marker stands for one hidden
    whole."""
    if isinstance(real, dict):
        return isinstance(shown, dict) and shown.keys() == real.keys()
    return isinstance(shown, list) and len(shown) == len(real)
