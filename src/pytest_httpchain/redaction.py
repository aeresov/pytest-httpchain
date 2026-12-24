"""Credential redaction for everything that shows an HTTP exchange or a
connection's messages.

One set of rules, shared by the report sections, the HAR export, the failure
messages and the importer: the value of a name that holds a secret prints as
``[REDACTED]``. Names stay visible, so a report still says which credential was
sent. A name holds a secret when the list for its kind (headers, URL
parameters, message keys) has it, or when it ends in a word for one
(`names_secret`), unless a ``!name`` entry of that list shows it. An empty list
switches its kind off altogether.

A value that says nothing shows whatever its name: an empty one, and in a
header or a URL parameter the text ``true`` or ``false``. A value that is wholly
a JWT (`is_jwt`) is hidden whatever its name.

An HTTP body is redacted by the same names in `body_redaction`, which walks it.
A connection stage's messages follow them too, at any depth, in the
Connection Exchange section and in the failure messages that quote a message
(`Redaction.message`, `Redaction.message_text`). What the stage's checks and
saves see is never redacted. A failure line `Redaction.message_text` redacts
shows bytes and long text as `shown_bytes` and `cut` write them: the forms it
looks for a secret in, each value taken by its real type, as the line writes it.
"""

import json
import re
from collections.abc import Iterable, Mapping
from functools import lru_cache
from typing import Any, cast
from urllib.parse import unquote_plus

import httpx

REDACTED = "[REDACTED]"

# The ini defaults (`httpchain_redact_headers`, `httpchain_redact_query_params`):
# the credential carriers common enough that a report showing them is a leak,
# those that say so themselves (`names_secret`) included, for a reader of the
# setting. A list of a user's own replaces these names, and only these.
DEFAULT_REDACT_HEADERS = ("Authorization", "Proxy-Authorization", "Cookie", "Set-Cookie", "X-API-Key", "API-Key", "X-Auth-Token")
DEFAULT_REDACT_QUERY_PARAMS = ("access_token", "refresh_token", "id_token", "api_key", "apikey", "client_secret", "password", "token")
# And `httpchain_redact_message_keys`: both lists, lowercased, as a message's
# keys are matched (case-insensitively).
DEFAULT_REDACT_MESSAGE_KEYS = tuple(dict.fromkeys(name.lower() for name in (*DEFAULT_REDACT_HEADERS, *DEFAULT_REDACT_QUERY_PARAMS)))

# Headers whose value is a URL, which can carry the same query credentials a
# request URL does: a redirect's Location is how OAuth hands a code or token over.
URL_HEADERS = frozenset({"location", "content-location", "referer"})

# A folded Set-Cookie value ("a=1; Path=/, b=2", as `Headers.get` joins repeated
# lines) splits before each "name=": the comma in an Expires date is followed by
# a day number and a space, never by "=".
_SET_COOKIE_SEPARATOR = re.compile(r"(,\s*)(?=[^;,=\s]+=)")

# "scheme://authority": the authority runs up to the first "/", "?" or "#".
_URL_AUTHORITY = re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)(?P<authority>[^/?#]*)")

# What the last words of a name that says it holds a secret are, the name
# lowercased and its separators dropped, so that ``X-Vault-Token``,
# ``refreshToken`` and ``user[password_confirmation]`` read alike. A token
# that marks a place in a list of results (``nextPageToken``) or counts them
# (``max_token``) is none (`_PLACE_TOKEN`), nor is what a name says about a
# secret (``token_type``, ``accessKeyId``). ``key`` alone says nothing.
_SECRET_NAME = re.compile(
    r"(?:token|passwd|pwd|passphrase|passcode|authorization|signature|assertion|jwt|otp"
    r"|(?:secret|password|credential|(?:api|access|private|secret|subscription|auth|application|signing|encryption|master|functions)key)s?"
    r"|^(?:user|login)?pass|^sig"
    r")(?:confirm(?:ation)?|repeat|again|value|new|old)?\d*$"
)
# The names of a place or a count, read as written: the word before ``token``
# starts one of its own, as it does not in ``adminToken`` or ``garmin_token``.
_PLACE_TOKEN = re.compile(
    r"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z]))"
    r"(?i:(?:next)?page|next|prev|previous|continuation|pagination|cursor|skip|delta|sync|max|min"
    r"|forward|backward|sequence|resume|resumption|rewrite|per|first|offset|start|starting|before|after|lock|consistency|idempotency)"
    r"[^A-Za-z0-9]*(?i:token)[^A-Za-z]*$"
)

# A JWT, signed (three parts) or encrypted (five), any but the first perhaps
# empty, alone or as a header carries it. Its header is a JSON object, whose
# ``{"`` base64 writes ``eyJ``.
_JWT = re.compile(r"\s*(?:(?i:bearer)\s+)?eyJ[A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]*){2,4}\s*")
_URL = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:/)?/\S*")
# The bracketed parts of a form's nested name: ``user[pin][]``.
_NAME_PART = re.compile(r"\[([^\[\]]*)\]")

# How many names' verdicts are remembered, and the longest name one is
# remembered for: what an object calls its ``name`` can be a text of any size.
_MAX_KNOWN_NAMES = 4096
_MAX_KNOWN_NAME = 256

# What a message key says of its value (`Redaction._says`).
_NOTHING = 0  # judged by what it is
_HIDDEN = 1  # a secret
_SHOWN = 2  # a ``!`` entry shows it
_UNNAMED = 3  # a ``value`` or an ``input``: named by the members beside it
_DETAILS = 4  # a rule's ``params``: an object there is about what the one around it is about

# A name that says its value is one, and no more: ``input``, ``value``, and
# what validation errors call the one they refuse (``rejectedValue``,
# ``BadValue``, Symfony's ``{{ value }}``) and change logs the one that was
# there (``old_value``). Not any name ending so: ``minValue`` and
# ``validator_value`` are a rule's, ``usd_value`` a count.
_VALUE_NAME = re.compile(
    r"input|value|\{\{ *value *\}\}"
    r"|(?:attempted|attribute|bad|current|dupe|field|invalid|new|old|original|param|parameter|previous|property|raw|rejected|string|submitted)[ _-]?value",
    re.IGNORECASE,
)
_DETAILS_NAMES = frozenset({"params", "parameters"})

# The members that name what an object's ``value`` is, their separators
# dropped, in the order they are asked (`Redaction.label`): those that hold a
# name, those that hold a field's, which may be a path to it, and those that
# hold a path. ``type`` is asked last.
_NAMES = ("name", "key")
_FIELDS = ("field", "fieldname", "failedfield", "property", "propertyname", "param", "paramname", "parameter", "parametername", "attribute", "attributename")
_PATHS = ("loc", "path", "location", "propertypath")
_LABELS = {label: order for order, label in enumerate((*_NAMES, *_PATHS, *_FIELDS, "type"))}

# A step of a path written with dots and brackets (`_path_names`): what a
# bracket holds, a quoted ``]`` included, or a name between them.
_PATH_STEP = re.compile(r"""\[((?:"[^"]*"|'[^']*'|[^]["'])*+)\]|([^].[]+)""")
_QUOTED = re.compile(r"""\s*(?:"([^"]*)"|'([^']*)')\s*""")
# What SCIM puts before an attribute's name: its schema.
_SCHEMA_URN = re.compile(r"^(?i:urn):(?:[^:[]*:)+")


def names_secret(name: str) -> bool:
    """Whether ``name`` ends in a word for a secret: ``X-Vault-Token``,
    ``clientSecret``, ``user[password_confirmation]``."""
    return _ends_in_secret(name) if len(name) <= _MAX_KNOWN_NAME else _ends_in_secret.__wrapped__(name)


@lru_cache(maxsize=_MAX_KNOWN_NAMES)
def _ends_in_secret(name: str) -> bool:
    return _PLACE_TOKEN.search(name) is None and _SECRET_NAME.search(re.sub(r"[^a-z0-9]", "", name.lower())) is not None


def is_jwt(text: str) -> bool:
    """Whether the whole of ``text`` is a JWT, after ``Bearer`` or not."""
    return _JWT.fullmatch(text) is not None


def is_url(text: str) -> bool:
    """Whether the whole of ``text`` is a URL that may carry credentials: with
    a scheme, or from a ``/`` on (a link the server gave relative)."""
    return _URL.fullmatch(text) is not None


def _path_names(path: str) -> list[str]:
    """The names, and the indexes, in a path written as text: with slashes,
    as a JSON Pointer has them (``/users/3/password``), each whole whatever is
    in it, or with dots and brackets (``users[3].password``,
    ``$['a.password']``), where a filter (``emails[type eq "work"].value``)
    is none. Of a long path, those at its end."""
    end = _SCHEMA_URN.sub("", path[-_MAX_KNOWN_NAME:], count=1)
    if path.startswith(("/", "#/")) or ("/" in end and "[" not in end):
        return [name.replace("~1", "/").replace("~0", "~") for name in end.split("/")]
    names = []
    for bracket, name in _PATH_STEP.findall(end):
        if quoted := _QUOTED.fullmatch(bracket):
            names.append(quoted[1] or quoted[2] or "")
        elif " " not in bracket and "?" not in bracket:
            names.append(name or bracket)
    return names


def _step_name(step: Any) -> Any:
    """What a step of a path calls itself: the ``key`` of an object, as
    Valibot writes a step (a mapping, or its members as a list of pairs), or
    the step."""
    if isinstance(step, Mapping | list):
        members = step.items() if isinstance(step, Mapping) else (pair for pair in step if type(pair) is tuple and len(pair) == 2)
        return next((member for key, member in members if issubclass(type(key), str) and key == "key"), None)
    return step


class Redaction:
    """Which header, query-parameter and message-key values to hide.

    Each kind is given the entries of its list: names, which replace the
    default ones, and ``!name`` exceptions, each matched case-insensitively
    against a whole name or the last part of a nested one (``pin`` against
    ``user[pin]``). Exceptions alone leave the default names in force. A name
    in none of the two is judged by its words (`names_secret`). ``headers``,
    ``query_params`` and ``message_keys`` are the names in force, the
    ``shown_*`` sets the exceptions.

    No entries redact nothing of that kind. An empty value is shown as it is:
    an empty ``Authorization`` hides nothing, and is worth seeing when a
    template rendered to "".
    """

    __slots__ = ("_known_keys", "headers", "message_keys", "query_params", "shown_headers", "shown_message_keys", "shown_query_params")

    def __init__(self, headers: Iterable[str] = (), query_params: Iterable[str] = (), message_keys: Iterable[str] = ()) -> None:
        self.headers, self.shown_headers = _listed_names(headers, DEFAULT_REDACT_HEADERS)
        self.query_params, self.shown_query_params = _listed_names(query_params, DEFAULT_REDACT_QUERY_PARAMS)
        self.message_keys, self.shown_message_keys = _listed_names(message_keys, DEFAULT_REDACT_MESSAGE_KEYS)
        # What each message key met so far says of its value (`_says`): a wait
        # searches every message it skips, most of them of the same few keys.
        self._known_keys: dict[str, int] = {}

    def redacts_header(self, name: str) -> bool:
        return _holds_secret(name, self.headers, self.shown_headers)

    def shows_header(self, name: str) -> bool:
        """Whether a ``!`` entry names the header, whose value then shows
        whatever it looks like."""
        return _in_names(name, self.shown_headers)

    def redacts_query_param(self, name: str) -> bool:
        """``name`` as decoded: ``api_key`` for a query's ``api%5Fkey``."""
        return _holds_secret(name, self.query_params, self.shown_query_params)

    def header(self, name: str, value: str, *, by_name: bool = False) -> str:
        """One header's value as it may be shown.

        ``Cookie`` keeps each cookie's name and ``Set-Cookie`` its cookie's
        name and attributes; any other header holding a secret is hidden
        whole, one whose value is ``true`` or ``false`` aside. A header
        carrying a URL has that URL's query redacted.

        ``by_name`` judges by names alone, whatever the values look like: the
        importer's way, which leaves a secret out of a file to commit.
        """
        lowered = name.lower()
        if self.shows_header(name):
            return value
        if self.redacts_header(name):
            if lowered == "cookie":
                return ";".join(_redact_cookie_pair(pair) for pair in value.split(";"))
            if lowered == "set-cookie":
                return _redact_set_cookie(value)
            return REDACTED if value and (by_name or not is_boolean_text(value)) else value
        if self.headers and not by_name and is_jwt(value):
            return REDACTED
        if lowered in URL_HEADERS:
            return self.url(value, by_name=by_name)
        return value

    def header_items(self, headers: httpx.Headers) -> list[tuple[str, str]]:
        """Every header line as it may be shown. ``multi_items()``, so a repeated
        header (notably Set-Cookie, which must never be comma-folded) stays the
        separate wire lines it was sent as."""
        return [(name, self.header(name, value)) for name, value in headers.multi_items()]

    def cookie_value(self, header: str, value: str) -> str:
        """One cookie's value as it may be shown where it is listed apart
        from the ``Cookie`` or ``Set-Cookie`` header it came in (``header``),
        as a HAR entry's cookies are: hidden when that header is listed."""
        return REDACTED if value and self.redacts_header(header) else value

    def query_param(self, name: str, value: str) -> str:
        """One decoded query parameter's value as it may be shown, as `url`
        shows it."""
        return REDACTED if self._hides_param(name, value, by_name=False) else value

    def _hides_param(self, name: str, value: str, *, by_name: bool) -> bool:
        """Whether a parameter's ``value`` is hidden, both as decoded."""
        if not value or not self.query_params or _in_names(name, self.shown_query_params):
            return False
        if self.redacts_query_param(name):
            return by_name or not is_boolean_text(value)
        return not by_name and is_jwt(value)

    def url(self, url: str | httpx.URL, *, by_name: bool = False) -> str:
        """A URL as it may be shown, otherwise exactly as written.

        The hidden parameters' values are replaced in the query and in a
        ``key=value`` fragment (OAuth's implicit flow returns its token there).
        The userinfo is redacted along with ``Authorization``: httpx sends it
        as that header's Basic credentials. ``by_name`` as in `header`.
        """
        text = str(url)
        before_fragment, hash_mark, fragment = text.partition("#")
        before_query, question_mark, query = before_fragment.partition("?")
        if self.redacts_header("authorization"):
            before_query = _URL_AUTHORITY.sub(_redact_userinfo, before_query, count=1)
        return f"{before_query}{question_mark}{self._query(query, by_name=by_name)}{hash_mark}{self._query(fragment, by_name=by_name)}"

    def error_text(self, text: str, headers: httpx.Headers) -> str:
        """An error message about a request with ``headers``, as it may be shown.

        A header value the message quotes is replaced by that value as the
        report shows it: h11 refuses a value with a newline or a CR (a token
        read from a file keeps its trailing newline) as ``Illegal header value
        b'Bearer <token>\\n'``. Only the quoted forms ``repr()`` writes, of the
        bytes sent and of the text: an unquoted value could match any part of
        the message, as a test key ``1`` does in ``127.0.0.1``.
        """
        for name, value in headers.multi_items():
            shown = self.header(name, value)
            if shown != value:
                text = text.replace(repr(value.encode(headers.encoding)), repr(shown.encode(headers.encoding)))
                text = text.replace(repr(value), repr(shown))
        return text

    def redacts_message_key(self, key: object) -> bool:
        """Whether ``key`` names a message's secret: a str by its real type,
        read as an exact copy str's own method makes, whatever a subclass's
        says, so a key posing as a str (its ``__class__`` naming str) is
        none."""
        return self._says(key) == _HIDDEN

    def shows_message_key(self, key: object) -> bool:
        """Whether a ``!`` entry names ``key``, read as `redacts_message_key`
        reads it: what is under it then shows whatever it looks like."""
        return self._says(key) == _SHOWN

    def names_nothing(self, key: object) -> bool:
        """Whether ``key`` is a ``value``, an ``input`` or another name for a
        value (`_VALUE_NAME`), and no entry lists it: it takes the name beside
        or around it (`label`)."""
        return self._says(key) == _UNNAMED

    def names_details(self, key: object) -> bool:
        """Whether an object under ``key`` is about what the object around it
        is about, so that a ``value`` in it takes the name beside or around
        that one: a rule's ``params`` or ``parameters``, where Symfony puts
        the value it refused."""
        return self._says(key) == _DETAILS

    def _says(self, key: object) -> int:
        """What a message key says of its value, looked up once per name."""
        if not issubclass(type(key), str):
            return _NOTHING
        name = str.__str__(cast(str, key))
        says = self._known_keys.get(name)
        if says is None:
            if _in_names(name, self.shown_message_keys):
                says = _SHOWN
            elif _holds_secret(name, self.message_keys, self.shown_message_keys):
                says = _HIDDEN
            elif _VALUE_NAME.fullmatch(name):
                says = _UNNAMED
            else:
                says = _DETAILS if name.lower() in _DETAILS_NAMES else _NOTHING
            if len(name) <= _MAX_KNOWN_NAME:
                if len(self._known_keys) >= _MAX_KNOWN_NAMES:
                    self._known_keys.clear()
                self._known_keys[name] = says
        return says

    def label(self, members: Iterable[tuple[Any, Any]]) -> str | None:
        """The secret name an object's ``value`` and ``input`` take from the
        ``members`` beside them, which have none of their own (`names_nothing`):
        what ``name`` or ``key`` says (``{"name": "DB_PASSWORD", "value":
        "p1"}``), what ``loc``, ``path`` or a validation error's ``field`` or
        ``property`` leads to (`_path_end`), or ``password`` where ``type`` is
        exactly that (a form's field). The first that names a secret, or None:
        a harmless ``name`` does not show what ``key`` calls a secret. The
        members' own names in any case, as AWS writes them."""
        named: list[tuple[int, Any]] = []
        for key, member in members:
            if (order := _LABELS.get(label := _label_name(key))) is None:
                continue
            text = str.__str__(member) if issubclass(type(member), str) else None
            if label in _NAMES or (label == "type" and text == "password"):
                named.append((order, member))
            elif label != "type":
                named.append((order, end := self._path_end(member)))
                # A field's name can have dots of its own (``stripe.api.key``).
                if label in _FIELDS and text is not None and "/" not in text and "[" not in text and not self.shows_message_key(end):
                    named.append((order, text))
        for _, name in sorted(named, key=lambda found: found[0]):
            if self.redacts_message_key(name):
                return str.__str__(name)
        return None

    @staticmethod
    def has_label(members: Iterable[tuple[Any, Any]]) -> bool:
        """Whether one of the ``members`` says what their object's ``value``
        is, a secret or not (`label`)."""
        return any((label := _label_name(key)) in _LABELS and label != "type" for key, _ in members)

    def _path_end(self, path: Any) -> str | None:
        """The name that what is at the end of ``path`` goes by in a body: the
        last one that is no index (nor JSON Pointer's ``-``, a list's end),
        unless an entry lists that number, and no ``value`` or the like
        (`names_nothing`). A path is a list of names (`_step_name`), or text
        (`_path_names`)."""
        steps: list[Any] = []
        if issubclass(type(path), str):
            steps = _path_names(str.__str__(path))
        elif issubclass(type(path), list | tuple):
            steps = list(path)
        for step in map(_step_name, reversed(steps)):
            if not issubclass(type(step), str):
                continue
            name = str.__str__(step)
            if self.redacts_message_key(name) or not (name in ("", "-") or name.isdecimal() or self.names_nothing(name)):
                return name
        return None

    def string(self, text: str) -> str:
        """A string no name hides, as it may be shown: a JWT hidden, a URL as
        `url` shows it, any other as it is."""
        if "eyJ" in text and is_jwt(text):
            return REDACTED
        if "/" in text and ("?" in text or "#" in text or "@" in text) and is_url(text):
            return self.url(text)
        return text

    def message(self, value: Any) -> Any:
        """A connection message (or what ``send()`` returned) as it may be
        shown: a copy, in which the value of each key naming a secret, at any
        depth, is ``[REDACTED]``, unless it is empty (null, ``""``, ``b""``,
        ``[]`` or ``{}``), which hides nothing. So is a ``value`` or the like
        (`names_nothing`) whose object names a secret (`label`), or the one
        around it, for a rule's ``params`` (`names_details`), and a JWT
        anywhere; a URL shows without its credentials (`url`). Under a ``!``
        entry's name a string, and each of a list, shows as it is, and an
        object is judged by its own keys. With message keys switched off,
        ``value`` itself.

        Iterative, so a deep message is no RecursionError; a container met
        again is the same copy, so a shared one, or one holding itself, is
        copied once (a list once more where a ``!`` entry shows it, an object
        where it is a secret's ``params``). Dicts and
        lists (a tuple too) are walked, as JSON has them; any other value is
        kept as it is.
        """
        if not self.message_keys:
            return value
        copies: dict[tuple[int, int], Any] = {}
        # Each container to copy, its copy, and what is said of it: _SHOWN for
        # a list a `!` entry shows, _DETAILS for the object of a secret's
        # `params`, _NOTHING of any other.
        pending: list[tuple[Any, Any, int]] = []

        def copied(member: Any, says: int) -> Any:
            if isinstance(member, Mapping | list | tuple):
                if says != (_DETAILS if isinstance(member, Mapping) else _SHOWN):
                    says = _NOTHING
                copy = copies.get((id(member), says))
                if copy is None:
                    copy = copies[(id(member), says)] = {} if isinstance(member, Mapping) else []
                    pending.append((member, copy, says))
                return copy
            if says != _SHOWN and issubclass(type(member), str):
                text = str.__str__(member)
                return member if (as_shown := self.string(text)) == text else as_shown
            return member

        root = copied(value, _NOTHING)
        while pending:
            original, copy, around = pending.pop()
            if not isinstance(original, Mapping):
                copy.extend(copied(member, around) for member in original)
                continue
            for key, member in original.items():
                says = self._borrowed(self._says(key), original, around)
                copy[key] = REDACTED if says == _HIDDEN and not _empty(member) else copied(member, says)
        return root

    def _borrowed(self, says: int, members: Mapping[Any, Any], around: int) -> int:
        """What one of an object's keys, which ``says`` that much itself, says
        with the ``members`` beside it, and by what is said of the object
        (``around``): a ``value`` is a secret, and ``params`` are a secret's
        (_DETAILS), or nothing is said."""
        if says not in (_UNNAMED, _DETAILS):
            return says
        if around != _DETAILS and self.label(members.items()) is None:
            return _NOTHING
        return _HIDDEN if says == _UNNAMED else _DETAILS

    def message_text(self, text: str, *messages: Any) -> str:
        """A failure line quoting values of ``messages``, as it may be shown:
        each string or bytes `message` hides in them (`message_secrets`) is
        replaced where the line quotes it, as JSON or ``repr()`` write a
        string (``"s3cret"``, ``'s3cret'``) and as a report or ``repr()``
        writes bytes (``0x`` and their hex, `shown_bytes`; ``b's3cret'``).
        Only those quoted forms, as `error_text`: an unquoted value could
        match any part of the line. A number a listed key holds is replaced
        where it stands alone, if it is written in four characters or more
        (a PIN, an id): a shorter one is as likely an index or a count the
        line gives.

        Where a line shows a value cut (`cut`), the start of it that is
        shown is replaced, whether the line cut the value or the JSON around
        it: a long string (``"eyJhbGci... (322 characters)``), bytes cut in
        their hex (``"0x00112233... (203 characters)``) or in their
        ``repr()`` (``b's3cr... (``, which becomes ``'[REDACTED]... (``), a
        number cut in its digits or right after them (``4111... (253
        characters)``), where the marker's dot keeps it from standing alone.
        A start of fewer than four characters, as the line writes them, is
        as likely another value's: it stays."""
        secrets = self.message_secrets(messages)
        longest_first = sorted((secret for secret in secrets if isinstance(secret, str | bytes)), key=len, reverse=True)
        for secret in longest_first:
            if isinstance(secret, str):
                for quoted, hidden in ((json.dumps(secret, ensure_ascii=False), json.dumps(REDACTED)), (repr(secret), repr(REDACTED))):
                    text = _hide_cut(text.replace(quoted, hidden), quoted[:-1], f"{quoted[0]}{REDACTED}")
            else:
                text = text.replace(shown_bytes(secret), REDACTED).replace(repr(secret), repr(REDACTED))
        # Bytes that a cut shows the start of, once every string and bytes
        # are hidden where the line quotes them whole: one of those may hold
        # a cut marker itself, which is no place to look for a start before.
        # A line with no cut has none to look for.
        bytes_secrets = {secret for secret in secrets if isinstance(secret, bytes)}
        sizes = sorted({len(secret) for secret in bytes_secrets})
        for secret in longest_first if _CUT_MARKER in text else ():
            if isinstance(secret, bytes):
                text = _hide_cut(_hide_cut(text, shown_bytes(secret)), repr(secret), repr(REDACTED)[:-1])
                # Shorter bytes that are the start of these are hidden by
                # now, there too: what the line shows after them goes as well.
                # Only another secret's size can be one, and each is looked up
                # among the bytes alone: ASCII bytes and a string hash alike,
                # and comparing the two is a BytesWarning.
                for size in sizes:
                    if size >= min(len(secret), SHOWN_BYTES):
                        break
                    if secret[:size] in bytes_secrets:
                        text = _hide_cut(text, f"{REDACTED}{secret[size:SHOWN_BYTES].hex()}", shortest=len(REDACTED) + 1)
        numbers = [written for secret in secrets if isinstance(secret, int | float) and len(written := json.dumps(secret)) >= _MIN_NUMBER_LENGTH]
        # Hiding one number can leave the next standing alone ("1234-1234",
        # the first hidden): repeated until the line holds still, so that the
        # order the numbers are found in decides nothing. Each round that
        # changes the line replaces four or more of the characters a number is
        # written in (digits, a sign, a point, an exponent, Infinity's letters)
        # with [REDACTED], which holds none of them, so the rounds end.
        while numbers:
            before = text
            for written in numbers:
                text = re.sub(rf"{_NUMBER_START.pattern}{re.escape(written)}(?![\w.])", REDACTED, text)
                text = _hide_cut(text, written, shortest=_MIN_NUMBER_LENGTH, alone=True)
            if text == before:
                break
        return text

    def message_secrets(self, messages: Iterable[Any]) -> list[str | bytes | int | float]:
        """What `message` hides in ``messages``, as a line may quote it: the
        non-empty strings and bytes, and the numbers, that keys naming a
        secret hold, at any depth, under them too, each JWT, and each URL
        hidden in part, whole. Iteratively, each container once (and once
        more where a key naming a secret holds it, or a ``!`` entry shows it).

        Each once, in the order found, which decides between two of one
        length: a string or bytes by its type and value, a number by the form
        a line writes it in. A string and bytes of the same ASCII text hash
        alike, so a set would compare them (a BytesWarning); and two equal
        numbers written each their own way (1234 and 1234.0, 0.0 and -0.0)
        would be one, and only the first found hidden. A number too long to
        write (past Python's digit limit) no line can show: it is left out.

        Each value, and each key, by its real type, which is how a line
        writes it (`failure_text._shown`), never by what it claims to be,
        and a string, bytes or number kept as an exact copy made by its base
        type's own method: one posing as another type passes isinstance, and
        read as what it claims it is misread (json.dumps refuses a real int
        claiming str, a real str claiming bytes has no ``.hex()``), or, left
        out, a real bytes subclass ``expect.match`` keeps is shown. A value
        whose real type is none of these (a proxy, a ``Mock(spec=...)``)
        holds no secret to look for: no message holds one
        (`connections.checked_message`), and pydantic takes one a template
        rendered as an exact value, or refuses it with its input hidden."""
        found: dict[tuple[object, object], str | bytes | int | float] = {}
        if not self.message_keys:
            return []
        known_keys = self._known_keys
        seen: set[tuple[int, int]] = set()
        # Each value, and what the keys it is under say of it.
        pending: list[tuple[Any, int]] = [(message, _NOTHING) for message in messages]
        while pending:
            value, says = pending.pop()
            kind = type(value)
            if kind is dict or issubclass(kind, Mapping):
                if says not in (_HIDDEN, _DETAILS):
                    says = _NOTHING
                if (id(value), says) in seen:
                    continue
                seen.add((id(value), says))
                if says == _HIDDEN:
                    pending.extend((member, says) for member in value.values())
                    continue
                for key, member in value.items():
                    # The lookup `_says` starts with, here for the keys of
                    # every message a wait skips.
                    said = known_keys.get(key) if type(key) is str else None
                    if said is None:
                        said = self._says(key)
                    if said in (_UNNAMED, _DETAILS):
                        said = self._borrowed(said, value, says)
                    if said == _HIDDEN or not _plainly_shown(member):
                        pending.append((member, said))
            elif issubclass(kind, list | tuple):
                if says == _DETAILS:
                    says = _NOTHING
                if (id(value), says) in seen:
                    continue
                seen.add((id(value), says))
                pending.extend((member, says) for member in value)
            elif says != _HIDDEN:
                if says != _SHOWN and issubclass(kind, str) and self.string(exact := str.__str__(value)) != exact:
                    found.setdefault((str, exact), exact)
            elif issubclass(kind, str | bytes):
                exact = str.__str__(value) if issubclass(kind, str) else bytes.__bytes__(value)
                if exact:
                    found.setdefault((type(exact), exact), exact)
            elif issubclass(kind, int | float) and kind is not bool:
                number = int.__int__(value) if issubclass(kind, int) else float.__float__(value)
                try:
                    found.setdefault(("number", json.dumps(number)), number)
                except ValueError:  # an int past the digit limit
                    pass
        return list(found.values())

    def _query(self, query: str, *, by_name: bool) -> str:
        """``query`` with the hidden parameters' values replaced, the rest (and
        its encoding) left as written."""
        if "=" not in query:
            return query
        pairs = []
        for pair in query.split("&"):
            key, equals, value = pair.partition("=")
            if self._hides_param(unquote_plus(key), unquote_plus(value), by_name=by_name):
                pair = f"{key}{equals}{REDACTED}"
            pairs.append(pair)
        return "&".join(pairs)


# How many bytes of a bytes value a failure line shows (`shown_bytes`).
SHOWN_BYTES = 64
# What a value shown cut ends with (`cut`), where `_hide_cut` looks for the
# start of a secret.
_CUT_MARKER = "... ("
# The shortest start of a secret taken for it before a cut, counted as the
# line writes it (a string's quote, the ``0x`` of bytes), and the shortest
# number hidden where it stands alone, or as a start before a cut.
_MIN_CUT_START = 4
_MIN_NUMBER_LENGTH = 4
# Where a number that stands alone starts: after no word character, point or
# sign, which would make it the end of a longer number or of a word.
_NUMBER_START = re.compile(r"(?<![\w.+-])")


def shown_bytes(value: bytes) -> str:
    """Bytes as a failure line shows them: ``0x`` and the hex of their first
    `SHOWN_BYTES`, written with bytes' own methods whatever a subclass's
    slicing or ``hex()`` would write, which is the form
    `Redaction.message_text` hides a listed key's bytes in (it keeps an
    exact copy). Whether there are more is the line's to say."""
    return f"0x{bytes.hex(bytes.__getitem__(value, slice(SHOWN_BYTES)))}"


def cut(text: str, limit: int) -> str:
    """``text`` as a failure line shows it: whole, or its first ``limit``
    characters and how many it has (``"eyJhbGci... (322 characters)``), a cut
    `_hide_cut` hides the start of a secret before."""
    return text if len(text) <= limit else f"{text[:limit]}{_CUT_MARKER}{len(text)} characters)"


def _hide_cut(text: str, written: str, hidden: str = REDACTED, *, shortest: int = _MIN_CUT_START, alone: bool = False) -> str:
    """``text`` with ``written`` hidden where the line shows only its start,
    cut: before each cut marker, the longest start of it that the text ends
    with there, of ``shortest`` characters or more, is replaced by
    ``hidden``. ``written`` is a secret as a line writes it: a quoted string
    without its closing quote (``hidden`` is then its opening quote and
    ``[REDACTED]``), bytes, a number, or bytes as `Redaction.message_text`
    has left them where their own start is a shorter secret, hidden already.

    ``alone`` is for a number: its start must stand alone on its left
    (`_NUMBER_START`), as the whole number must. That start may be the
    whole number, which the marker's dot keeps from standing alone on its
    right.

    A start is looked for where the text holds the first ``shortest``
    characters of ``written``, leftmost (the longest start) first, within
    ``written``'s length of the marker: one comparison each, where trying
    every length from the longest down cost one per character of
    ``written``, at every marker."""
    if len(written) < shortest:
        return text
    head = written[:shortest]
    start = 0
    while (at := text.find(_CUT_MARKER, start)) != -1:
        shown = 0
        place = text.find(head, max(0, at - len(written)), at)
        while place != -1:
            if written.startswith(text[place:at]) and (not alone or _NUMBER_START.match(text, place)):
                shown = at - place
                break
            place = text.find(head, place + 1, at)
        if shown:
            text = f"{text[: at - shown]}{hidden}{text[at:]}"
            at += len(hidden) - shown
        start = at + len(_CUT_MARKER)
    return text


def _listed_names(entries: Iterable[str], default: Iterable[str]) -> tuple[frozenset[str], frozenset[str]]:
    """A list's entries as (the names in force, the ``!`` exceptions), both
    lowercased. Exceptions alone are to the ``default`` names."""
    lowered = [entry.lower() for entry in entries]
    shown = frozenset(entry[1:] for entry in lowered if entry.startswith("!"))
    names = frozenset(entry for entry in lowered if not entry.startswith("!"))
    if shown and not names:
        names = frozenset(name.lower() for name in default)
    return names, shown


def _in_names(name: str, names: frozenset[str]) -> bool:
    """Whether ``names`` holds ``name``, whole or its last part."""
    if not names:
        return False
    lowered = name.lower()
    return lowered in names or ("[" in lowered and _last_part(lowered) in names)


def _last_part(name: str) -> str:
    """What a nested name (``user[pin]``, ``user[pin][]``, ``pin[0]``) calls
    its value: the last bracketed part that is neither empty nor an index,
    else what comes before the brackets."""
    parts = [part for part in _NAME_PART.findall(name) if part and not part.isdecimal()]
    return parts[-1] if parts else name.partition("[")[0]


def _holds_secret(name: str, names: frozenset[str], shown: frozenset[str]) -> bool:
    """Whether what ``name`` names is hidden, by a list's names in force and
    its exceptions. No names is a list switched off."""
    if not names or _in_names(name, shown):
        return False
    return _in_names(name, names) or names_secret(name)


def is_boolean_text(value: str) -> bool:
    """``true`` or ``false`` as text, which is no secret: every CORS response
    has an ``Access-Control-Allow-Credentials: true``."""
    return value.lower() in ("true", "false")


def _plainly_shown(value: Any) -> bool:
    """Whether a message's value is one that only its key's name hides, seen
    at a glance: a number, or a string that is no JWT and no URL."""
    kind = type(value)
    if kind is str:
        return "/" not in value and "eyJ" not in value
    return kind is int or value is None or kind is bool or kind is float


def _label_name(key: Any) -> str | None:
    """A member's name as `_LABELS` has them: in lowercase, its separators
    dropped. None for a key that is no str."""
    return str.lower(key).replace("_", "") if issubclass(type(key), str) else None


def _empty(value: Any) -> bool:
    """A message value that hides nothing: null, or an empty string, bytes, list or dict."""
    return value is None or (isinstance(value, str | bytes | Mapping | list | tuple) and not value)


def _redact_cookie_pair(pair: str) -> str:
    """``name=value`` keeps its name; a pair without ``=`` is a nameless
    cookie, all value."""
    name, equals, value = pair.partition("=")
    if equals:
        return f"{name}={REDACTED}" if value.strip() else pair
    stripped = pair.strip()
    return pair.replace(stripped, REDACTED, 1) if stripped else pair


def _redact_set_cookie(value: str) -> str:
    """Each cookie keeps its name and attributes (Path, Expires, ...) and
    loses its value, folded lines included."""
    pieces = _SET_COOKIE_SEPARATOR.split(value)
    # re.split with one capturing group alternates cookie, separator, cookie.
    for i in range(0, len(pieces), 2):
        pair, semicolon, attributes = pieces[i].partition(";")
        pieces[i] = f"{_redact_cookie_pair(pair)}{semicolon}{attributes}"
    return "".join(pieces)


def _redact_userinfo(match: re.Match[str]) -> str:
    """``user:[REDACTED]@``: the user name stays, as a header's name does. With
    no password the user name is the whole credential (a token passed as the
    user name, which httpx sends as Basic ``<token>:``), so it goes instead."""
    # rpartition: a raw "@" in the password belongs to the userinfo, as the
    # last "@" is where the host starts.
    userinfo, at, host = match["authority"].rpartition("@")
    user, colon, password = userinfo.partition(":")
    if password:
        return f"{match['scheme']}{user}:{REDACTED}@{host}"
    if user:
        return f"{match['scheme']}{REDACTED}{colon}@{host}"
    return match[0]


# The rules a caller gets without configuration: the ini defaults, so a report
# built outside the plugin (a test, a later exporter) is no less careful.
DEFAULT_REDACTION = Redaction(DEFAULT_REDACT_HEADERS, DEFAULT_REDACT_QUERY_PARAMS, DEFAULT_REDACT_MESSAGE_KEYS)
NO_REDACTION = Redaction()
