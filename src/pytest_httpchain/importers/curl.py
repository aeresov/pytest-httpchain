"""curl commands as `RecordedRequest`s, for ``import curl``.

A command is text as pasted from a shell or docs, read with POSIX shell
quoting (`shlex`), or words a shell already split. The text may hold several
commands, one per line or after a ``;``, ``&&`` or ``||``, as a browser's
"copy all as cURL" writes them. Before `shlex` splits a command into words,
`split_commands` does what shlex does not do as a shell would:

- a ``\\`` before a line break continues the line (outside single quotes);
- a ``#`` starting a word begins a comment (shlex also takes one inside a
  word, as in a URL's ``#fragment``);
- ``$'...'`` (bash's ANSI-C quoting, which browsers write for a value holding
  a quote or a line break) is decoded, and requoted for shlex;
- a pipe (``|``) separates the commands of a pipeline, and a redirection is
  taken off the command's words: one of its output (``> out.json``,
  ``2>&1``) is left out, and one of its input (``< body.json``, a
  here-document ``<<EOF``, a here-string ``<<<``) is what ``@-`` reads.

The curl command of a pipeline is the one named ``curl``; what comes before
that name (a shell prompt's ``$``, ``sudo -E``, ``NAME=value``, ``watch -n
1``) and the other commands of the pipeline are left out with a warning,
but for a plain ``cat FILE`` or ``echo TEXT`` piped into it, which is what
``@-`` reads. A command may leave out the name only when it is the text's one
command and starts with an option or a URL with its scheme; a command
without it otherwise is no curl command, and refused, so that its words are
not taken for URLs.

Then the command's options are read as curl reads them (`parse_curl_words`):
short options clustered (``-sSL``) or joined to their value (``-XPOST``),
long ones never with ``=``, and a ``--next`` (``-:``, in a cluster too)
starting the next request. The options that shape the request are mapped
(`_MAPPED`), those that only shape curl's own output or connection are ignored
(`_IGNORED`; ``-o``, which may be meant as the import's own, with a warning),
and any other is ignored with a warning naming it: a curl option the importer
does not map (its value skipped, as curl would read it), or one curl does not
have. A URL is globbed as curl globs it (`_globbed`), unless ``-g``, its
scheme is found as curl finds it, and one curl refuses as malformed is
refused (`_requests`).
"""

import itertools
import math
import re
import shlex
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote_plus, urlsplit

from pytest_httpchain.importers.builder import FileData, ImportSourceError, Part, PartsData, RecordedBody, RecordedRequest, TextData, parse_cookie_header

# The options mapped into the request, by long name, with their short letter
# where curl has one; `True` for those taking a value.
_MAPPED: dict[str, tuple[str | None, bool]] = {
    "url": (None, True),
    "request": ("X", True),
    "header": ("H", True),
    "data": ("d", True),
    "data-ascii": (None, True),
    "data-binary": (None, True),
    "data-raw": (None, True),
    "data-urlencode": (None, True),
    "json": (None, True),
    "form": ("F", True),
    "form-string": (None, True),
    "get": ("G", False),
    "head": ("I", False),
    "user": ("u", True),
    "basic": (None, False),
    "digest": (None, False),
    "oauth2-bearer": (None, True),
    "user-agent": ("A", True),
    "referer": ("e", True),
    "cookie": ("b", True),
    "location": ("L", False),
    "location-trusted": (None, False),
    "insecure": ("k", False),
    "max-time": ("m", True),
    "url-query": (None, True),
    "next": (":", False),
    "globoff": ("g", False),
}

# Options that change nothing a scenario says: curl's output, progress and
# diagnostics, compression (httpx asks for and decodes it on its
# own), and the HTTP version (the scenario's client negotiates it, see
# client.http2). Ignored without a word.
_IGNORED: dict[str, tuple[str | None, bool]] = {
    "silent": ("s", False),
    "show-error": ("S", False),
    "verbose": ("v", False),
    "include": ("i", False),
    "show-headers": (None, False),
    "output": ("o", True),
    "output-dir": (None, True),
    "remote-name": ("O", False),
    "remote-name-all": (None, False),
    "remote-header-name": ("J", False),
    "create-dirs": (None, False),
    "write-out": ("w", True),
    "fail": ("f", False),
    "fail-with-body": (None, False),
    "fail-early": (None, False),
    "progress-bar": ("#", False),
    "no-progress-meter": (None, False),
    "no-buffer": ("N", False),
    "dump-header": ("D", True),
    "trace": (None, True),
    "trace-ascii": (None, True),
    "trace-time": (None, False),
    "trace-ids": (None, False),
    "trace-config": (None, True),
    "stderr": (None, True),
    "styled-output": (None, False),
    "compressed": (None, False),
    "http1.0": ("0", False),
    "http1.1": (None, False),
    "http2": (None, False),
    "http2-prior-knowledge": (None, False),
    "http3": (None, False),
    "http3-only": (None, False),
    "disable": ("q", False),
}

# Every other curl option taking a value (from `curl --help all`), so that an
# option the importer does not map skips its value as curl reads it, rather
# than taking it for a URL.
_OTHER_WITH_VALUE = frozenset(
    {
        "abstract-unix-socket", "alt-svc", "aws-sigv4", "cacert", "capath", "cert", "cert-type", "ciphers", "config", "connect-timeout", "connect-to",
        "continue-at", "cookie-jar", "create-file-mode", "crlfile", "curves", "delegation", "dns-interface", "dns-ipv4-addr", "dns-ipv6-addr", "dns-servers",
        "doh-url", "ech", "egd-file", "engine", "etag-compare", "etag-save", "expect100-timeout", "ftp-account", "ftp-alternative-to-user", "ftp-method",
        "ftp-port", "ftp-ssl-ccc-mode", "happy-eyeballs-timeout-ms", "haproxy-clientip", "help", "hostpubmd5", "hostpubsha256", "hsts", "interface",
        "ip-tos", "ipfs-gateway", "keepalive-time", "key", "key-type", "knownhosts", "krb", "libcurl", "limit-rate", "local-port", "login-options",
        "mail-auth", "mail-from", "mail-rcpt", "max-filesize", "max-redirs", "netrc-file", "noproxy", "parallel-max", "parallel-max-host", "pass",
        "pinnedpubkey", "preproxy", "proto", "proto-default", "proto-redir", "proxy", "proxy-cacert", "proxy-capath", "proxy-cert", "proxy-cert-type",
        "proxy-ciphers", "proxy-crlfile", "proxy-header", "proxy-key", "proxy-key-type", "proxy-pass", "proxy-pinnedpubkey", "proxy-service-name",
        "proxy-tls13-ciphers", "proxy-tlsauthtype", "proxy-tlspassword", "proxy-tlsuser", "proxy-user", "proxy1.0", "pubkey", "quote", "random-file",
        "range", "rate", "request-target", "resolve", "retry", "retry-delay", "retry-max-time", "sasl-authzid", "service-name", "sigalgs", "socks4",
        "socks4a", "socks5", "socks5-gssapi-service", "socks5-hostname", "speed-limit", "speed-time", "ssl-sessions", "telnet-option", "tftp-blksize",
        "time-cond", "tls-max", "tls13-ciphers", "tlsauthtype", "tlspassword", "tlsuser", "unix-socket", "upload-file", "upload-flags", "variable",
        "vlan-priority",
    }
)  # fmt: skip

# curl's options without a value that the importer does not map (the rest of
# `curl --help all`'s), told apart from a word curl does not know.
_OTHER_BOOLEAN = frozenset(
    {
        "anyauth", "append", "ca-native", "cert-status", "compressed-ssh", "crlf", "disable-eprt", "disable-epsv", "disallow-username-in-url",
        "doh-cert-status", "doh-insecure", "false-start", "form-escape", "ftp-create-dirs", "ftp-pasv", "ftp-pret", "ftp-skip-pasv-ip", "ftp-ssl-ccc",
        "ftp-ssl-control", "haproxy-protocol", "http0.9", "ignore-content-length", "ipv4", "ipv6", "junk-session-cookies", "list-only",
        "mail-rcpt-allowfails", "manual", "metalink", "mptcp", "negotiate", "netrc", "netrc-optional", "no-alpn", "no-clobber", "no-keepalive", "no-npn",
        "no-sessionid", "ntlm", "ntlm-wb", "parallel", "parallel-immediate", "path-as-is", "post301", "post302", "post303", "proxy-anyauth", "proxy-basic",
        "proxy-ca-native", "proxy-digest", "proxy-http2", "proxy-insecure", "proxy-negotiate", "proxy-ntlm", "proxy-ssl-allow-beast",
        "proxy-ssl-auto-client-cert", "proxy-tlsv1", "proxytunnel", "raw", "remote-time", "remove-on-error", "retry-all-errors", "retry-connrefused",
        "sasl-ir", "skip-existing", "socks5-basic", "socks5-gssapi", "socks5-gssapi-nec", "ssl", "ssl-allow-beast", "ssl-auto-client-cert",
        "ssl-no-revoke", "ssl-reqd", "ssl-revoke-best-effort", "sslv2", "sslv3", "suppress-connect-headers", "tcp-fastopen", "tcp-nodelay",
        "tftp-no-options", "tlsv1", "tlsv1.0", "tlsv1.1", "tlsv1.2", "tlsv1.3", "tr-encoding", "use-ascii", "version", "xattr",
    }
)  # fmt: skip

# The options among those that say how curl authenticates: with one, it sends
# `-u`'s credentials by that scheme, by the one the server asks for
# (`--anyauth`), or signs the request with them (`--aws-sigv4`), and never as
# Basic up front, `--basic` given or not.
_OTHER_AUTH = frozenset({"anyauth", "aws-sigv4", "negotiate", "ntlm", "ntlm-wb"})

# The short letters of the options the importer does not map, and the long
# name each stands for.
_OTHER_SHORT: dict[str, str] = {
    "E": "cert", "K": "config", "C": "continue-at", "c": "cookie-jar", "P": "ftp-port", "x": "proxy", "U": "proxy-user", "Q": "quote", "r": "range",
    "Y": "speed-limit", "y": "speed-time", "t": "telnet-option", "z": "time-cond", "T": "upload-file", "h": "help", "a": "append", "B": "use-ascii",
    "j": "junk-session-cookies", "l": "list-only", "M": "manual", "n": "netrc", "p": "proxytunnel", "R": "remote-time", "V": "version", "Z": "parallel",
    "1": "tlsv1", "2": "sslv2", "3": "sslv3", "4": "ipv4", "6": "ipv6",
}  # fmt: skip

# Whether each curl option takes a value, by long name: what the tables above say.
# Built lowest precedence first, so that a name in two tables takes the arity of
# the one `_read_options` dispatches it by (_MAPPED, then _IGNORED, then the rest).
_TAKES_VALUE: dict[str, bool] = (
    dict.fromkeys(_OTHER_BOOLEAN, False) | dict.fromkeys(_OTHER_WITH_VALUE, True) | {name: takes_value for table in (_IGNORED, _MAPPED) for name, (_, takes_value) in table.items()}
)

# The long name of each short letter curl has, the mapped and ignored options'
# letters winning over the others', as `_TAKES_VALUE` is built.
_SHORT: dict[str, str] = _OTHER_SHORT | {short: name for table in (_IGNORED, _MAPPED) for name, (short, _) in table.items() if short is not None}

# A shell expansion the text would have gone through: `$NAME`, `${...}`, `$(...)`.
_EXPANSION = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^}]*\}|\()")

_ANSI_C_ESCAPE = re.compile(r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|c(.)|(.))", re.DOTALL)
_ANSI_C_SIMPLE = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}


def _decode_ansi_c(text: str) -> str:
    """The text bash's ``$'...'`` stands for."""

    def one(match: re.Match[str]) -> str:
        hex2, hex4, hex8, octal, control, other = match.groups()
        if (code := hex2 or hex4 or hex8) is not None:
            return chr(min(int(code, 16), 0x10FFFF))
        if octal is not None:
            return chr(int(octal, 8) & 0xFF)
        if control is not None:
            return chr(ord(control) & 0x1F)
        return _ANSI_C_SIMPLE.get(other, "\\" + other)

    return _ANSI_C_ESCAPE.sub(one, text)


def _single_quoted(text: str) -> str:
    return "'" + text.replace("'", "'\"'\"'") + "'"


# A redirection's operator, after its file descriptor's digits.
_REDIRECTION = re.compile(r"<<<|<<-|<<|<&|<>|<|>>|>&|>\||>|&>>|&>")


@dataclass(frozen=True)
class Stdin:
    """What a command reads on its standard input where the text says: a
    file (``< body.json``, or piped from ``cat body.json``) or text (a
    here-document, a here-string, or piped from ``echo``), which ``@-``
    reads. ``what`` names it in messages."""

    what: str
    text: str | None = None
    path: str | None = None


@dataclass
class ShellCommand:
    """One command of the text, as a shell would run it: ``text``, its words
    for `shlex` to split; ``written``, the command as written, for messages;
    ``redirections``, those of its output (left out), as written; and
    ``stdin``, where the text gives it one."""

    text: str = ""
    written: str = ""
    redirections: list[str] = field(default_factory=list)
    stdin: Stdin | None = None


class _HereDocument(NamedTuple):
    """A here-document whose body follows its line: the command reading it
    (None for another descriptor's), the delimiter, whether leading tabs
    are stripped (``<<-``), and whether it is expanded (an unquoted
    delimiter)."""

    command: ShellCommand | None
    delimiter: str
    strip_tabs: bool
    expanded: bool


class _ShellReader:
    """`split_commands`' one pass over the text (see the module docstring)."""

    def __init__(self, text: str, hash_prompts: bool) -> None:
        self.text = text
        self.hash_prompts = hash_prompts
        self.pipelines: list[list[ShellCommand]] = []
        self.pipeline: list[ShellCommand] = []
        self.expansions: list[str] = []
        # The here-documents whose body follows the line.
        self.heredocs: list[_HereDocument] = []
        # After a `|`, a line break continues the pipeline.
        self.piped = False
        self._command(0)

    def _command(self, start: int) -> None:
        self.command = ShellCommand()
        self.pieces: list[str] = []
        # Where the word being read goes: the command's words, or the word
        # of the redirection being read (its descriptor's digits, its
        # operator and where it starts).
        self.target = self.pieces
        self.redirection: tuple[str, str, int] | None = None
        self.start = start
        self.word_start = 0  # index in `pieces` where the word being read began
        self.word_text_start = start  # and in the text
        self.at_word_start = True

    def _append(self, piece: str, i: int) -> None:
        if self.at_word_start:
            self.word_text_start = i
            self.at_word_start = False
        if piece.strip():
            self.piped = False
        self.target.append(piece)

    def _finish_redirection(self, end: int) -> None:
        if self.redirection is None:
            return
        descriptor, operator, begin = self.redirection
        word = "".join(self.target)
        self.redirection = None
        self.target = self.pieces
        self.at_word_start = True
        self.word_start = len(self.pieces)
        written = self.text[begin:end].strip()
        if not word.strip():
            raise ImportSourceError(f"The curl command's redirection {written!r} has nothing after it")
        try:
            value = "".join(shlex.split(word, posix=True))
        except ValueError as e:
            raise ImportSourceError(f"Cannot read the redirection {written!r}: {e}") from None
        reads_stdin = descriptor in ("", "0")
        if reads_stdin and operator == "<":
            self.command.stdin = Stdin(f"the redirection {written}", path=value)
        elif reads_stdin and operator == "<<<":
            self.command.stdin = Stdin("the here-string", text=value + "\n")
        elif operator in ("<<", "<<-"):
            self.heredocs.append(_HereDocument(self.command if reads_stdin else None, value, operator == "<<-", not any(quote in word for quote in "'\"\\")))
            if not reads_stdin:
                self.command.redirections.append(written)
        else:
            self.command.redirections.append(written)

    def _end_command(self, end: int) -> None:
        self._finish_redirection(end)
        self.command.text = "".join(self.pieces).strip()
        self.command.written = self.text[self.start : end].strip()
        if self.command.text:
            self.pipeline.append(self.command)
        self._command(end)

    def _end_pipeline(self, end: int) -> None:
        self._end_command(end)
        if self.pipeline:
            self.pipelines.append(self.pipeline)
        self.pipeline = []
        self.piped = False

    def _read_heredocs(self, i: int) -> int:
        """The bodies of the line's here-documents, from ``i``, the line
        after it: each up to its delimiter's line (or the text's end)."""
        text, n = self.text, len(self.text)
        for command, delimiter, strip_tabs, expanded in self.heredocs:
            lines = []
            while i < n:
                end = text.find("\n", i)
                line = text[i : n if end == -1 else end].removesuffix("\r")
                i = n if end == -1 else end + 1
                if strip_tabs:
                    line = line.lstrip("\t")
                if line == delimiter:
                    break
                lines.append(line)
            body = "".join(line + "\n" for line in lines)
            if expanded:
                # As in double quotes: `\$`, `\``, `\\` and a line
                # continuation are the shell's; `$NAME` is not expanded here.
                self.expansions += [match.group(0) for match in _EXPANSION.finditer(body) if body[match.start() - 1 : match.start()] != "\\"]
                if "`" in body:
                    self.expansions.append("`...`")
                body = re.sub(r"\\(?:\n|([$`\\]))", lambda match: match.group(1) or "", body)
            if command is not None:
                command.stdin = Stdin("the here-document", text=body)
        self.heredocs = []
        return i

    def read(self) -> list[list[ShellCommand]]:
        text, n = self.text, len(self.text)
        i = 0
        while i < n:
            c = text[i]
            if c in "'\"" or (c == "$" and text[i + 1 : i + 2] in ("'", '"')):
                # A quoted string, copied whole (a $'...' decoded and requoted).
                start = i
                if c == "$":
                    i += 1
                    if text[i] == '"':
                        # bash's locale-translated string is the string itself.
                        continue
                    end = i + 1
                    while end < n and text[end] != "'":
                        end += 2 if text[end] == "\\" else 1
                    if end >= n:
                        raise ImportSourceError("The curl command has a $'...' string that is never closed")
                    self._append(_single_quoted(_decode_ansi_c(text[i + 1 : end])), start)
                    i = end + 1
                    continue
                end = i + 1
                if c == "'":
                    end = text.find("'", end)
                    if end == -1:
                        raise ImportSourceError("The curl command has a single quote (') that is never closed")
                    self._append(text[i : end + 1], start)
                    i = end + 1
                    continue
                piece = ['"']
                while end < n and text[end] != '"':
                    if text[end] == "\\" and end + 1 < n:
                        following = text[end + 1]
                        if following == "\n":
                            end += 2
                            continue
                        if text.startswith("\r\n", end + 1):
                            end += 3
                            continue
                        # shlex keeps these escapes' backslash, which bash drops.
                        piece.append(following if following in "$`" else text[end : end + 2])
                        end += 2
                        continue
                    if (match := _EXPANSION.match(text, end)) is not None:
                        self.expansions.append(match.group(0))
                    piece.append(text[end])
                    end += 1
                if end >= n:
                    raise ImportSourceError('The curl command has a double quote (") that is never closed')
                piece.append('"')
                self._append("".join(piece), start)
                i = end + 1
                continue
            if c == "\\":
                if text.startswith("\n", i + 1):
                    i += 2
                    continue
                if text.startswith("\r\n", i + 1):
                    i += 3
                    continue
                self._append(text[i : i + 2], i)
                i += 2
                continue
            if c == "#" and self.at_word_start:
                end = text.find("\n", i)
                end = n if end == -1 else end
                rest = text[i + 1 : end].split()
                if self.hash_prompts and self.target is self.pieces and not "".join(self.pieces).strip() and rest and _is_curl(rest[0]):
                    # A root shell's prompt, not a comment (see `parse_curl`).
                    i += 1
                    continue
                i = end
                continue
            if c == "\r" and text.startswith("\n", i + 1):
                i += 1
                continue
            if c in "\r\n":
                self._finish_redirection(i)
                empty = not "".join(self.pieces).strip()
                if not (self.piped and empty):
                    self._end_pipeline(i)
                i = self.start = self.word_text_start = self._read_heredocs(i + 1)
                continue
            if c in "<>" or text.startswith("&>", i):
                # A redirection, its descriptor the word before it (`2>`).
                self._finish_redirection(i)
                descriptor, begin = "", i
                if not self.at_word_start and re.fullmatch("[0-9]+", word := "".join(self.pieces[self.word_start :])):
                    descriptor, begin = word, self.word_text_start
                    del self.pieces[self.word_start :]
                operator = _REDIRECTION.match(text, i)
                assert operator is not None
                # A word after it is a word of its own.
                self.pieces.append(" ")
                self.redirection = (descriptor, operator.group(), begin)
                self.target = []
                self.at_word_start = True
                i = operator.end()
                continue
            if c == "|" and not text.startswith("||", i):
                self._end_command(i)
                i += 2 if text.startswith("|&", i) else 1
                self.start = self.word_text_start = i
                self.piped = True
                continue
            if c in ";&|":
                self._end_pipeline(i)
                i += 2 if text.startswith(("&&", "||"), i) else 1
                self.start = self.word_text_start = i
                continue
            if c in " \t":
                if self.redirection is not None:
                    if "".join(self.target).strip():
                        self._finish_redirection(i)
                else:
                    self.pieces.append(c)
                    self.at_word_start = True
                    self.word_start = len(self.pieces)
                i += 1
                continue
            if c == "$" and (match := _EXPANSION.match(text, i)) is not None:
                self.expansions.append(match.group(0))
            if c == "`":
                self.expansions.append("`...`")
            self._append(c, i)
            i += 1
        self._end_pipeline(n)
        self._read_heredocs(n)
        return self.pipelines


def split_commands(text: str, *, hash_prompts: bool = False) -> tuple[list[list[ShellCommand]], list[str]]:
    """The commands ``text`` holds, as pipelines of `ShellCommand`s (see the
    module docstring), and a warning naming the shell expansions left as
    written. With ``hash_prompts``, a ``#`` before a curl command at a
    command's start is a root shell's prompt, not a comment.

    Raises `ImportSourceError` for a quote that is never closed and a
    redirection without its word.
    """
    reader = _ShellReader(text, hash_prompts)
    pipelines = reader.read()
    warnings = []
    if reader.expansions:
        names = dict.fromkeys(reader.expansions)
        warnings.append(f"The curl command uses shell expansions, which are not expanded: {', '.join(names)} {'is' if len(names) == 1 else 'are'} imported as written")
    return pipelines, warnings


@dataclass
class _Options:
    """What one curl command's options say, in the order given."""

    urls: list[str] = field(default_factory=list)
    method: str | None = None
    head: bool = False
    get: bool = False
    headers: list[tuple[str, str]] = field(default_factory=list)
    # Headers curl writes itself that `-H 'Name:'` removed, lowercase.
    removed: set[str] = field(default_factory=set)
    data: list[tuple[str, str]] = field(default_factory=list)
    parts: list[Part] = field(default_factory=list)
    query: list[str] = field(default_factory=list)
    user: str | None = None
    digest: bool = False
    # The authentication options the importer does not map (`_OTHER_AUTH`), as written.
    schemes: list[str] = field(default_factory=list)
    bearer: str | None = None
    agent: str | None = None
    referer: str | None = None
    cookies: list[tuple[str, str]] = field(default_factory=list)
    location: bool = False
    insecure: bool = False
    timeout: float | None = None
    globoff: bool = False
    # A -F part read standard input, and was left out.
    form_stdin: bool = False


@dataclass
class _Input:
    """The command's standard input, where the text gives it, and whether
    an option read it (``@-``)."""

    stdin: Stdin | None
    used: bool = False

    def text(self) -> str | None:
        """The text standard input holds, where the text gives it as text."""
        if self.stdin is None or self.stdin.text is None:
            return None
        self.used = True
        return self.stdin.text


def _file_name(path: str) -> str:
    """``path``, a file the command reads, as written; raises
    `ImportSourceError` for one holding a NUL, which no file name can."""
    if "\x00" in path:
        raise ImportSourceError(f"The curl command reads the file {path!r}, which cannot be: no file name holds a NUL character")
    return path


def _urlencoded(value: str, what: str, warnings: list[str], source: _Input | None = None) -> str | None:
    """A ``--data-urlencode`` or ``--url-query`` value as curl sends it:
    ``content``, ``=content`` and ``name=content`` with the content encoded
    (``+`` for a space), the name as given. One reading a file
    (``@file``, ``name@file``) is left out, with a warning, but for
    standard input (``@-``) the text gives (``source``)."""
    at = value.find("@")
    equals = value.find("=")
    if at != -1 and (equals == -1 or at < equals):
        name = value[:at]
        if value[at + 1 :] == "-" and source is not None and (content := source.text()) is not None:
            return f"{name}={quote_plus(content)}" if name else quote_plus(content)
        warnings.append(f"Left out {what} {value!r}, which reads a file: add its content to the scenario")
        return None
    if equals == -1:
        return quote_plus(value)
    name, content = value[:equals], value[equals + 1 :]
    return f"{name}={quote_plus(content)}" if name else quote_plus(content)


def _form_value(text: str) -> tuple[str, str]:
    """A ``-F`` value, which may be double-quoted to hold a ``;``, and what
    follows it (its ``;type=...`` parameters)."""
    if text.startswith('"'):
        value, i = [], 1
        while i < len(text) and text[i] != '"':
            if text[i] == "\\" and i + 1 < len(text) and text[i + 1] in '"\\':
                i += 1
            value.append(text[i])
            i += 1
        return "".join(value), text[i + 1 :]
    value, _, rest = text.partition(";")
    return value, f";{rest}" if rest else ""


def _form_part(argument: str, literal: bool, options: _Options, warnings: list[str]) -> Part | None:
    """A ``-F name=content`` (``--form-string`` when ``literal``) as a part:
    ``@path`` a file, ``<path`` a field holding a file's content (a file
    part without a filename, here), anything else a text field; each may
    add ``;type=`` and ``;filename=``."""
    name, equals, content = argument.partition("=")
    if not equals:
        warnings.append(f"Left out the form part {argument!r}, which is no name=content")
        return None
    if literal:
        return Part(name, value=content)
    kind = content[:1] if content[:1] in ("@", "<") else ""
    value, rest = _form_value(content[len(kind) :])
    params: dict[str, str] = {}
    while rest.startswith(";"):
        key, _, rest = rest[1:].partition("=")
        param, rest = _form_value(rest)
        if key.strip().lower() in ("type", "filename"):
            params[key.strip().lower()] = param
        else:
            warnings.append(f"Ignored the ;{key.strip()}= of form part {name!r}")
    content_type, filename = params.get("type"), params.get("filename")
    if kind and value == "-":
        options.form_stdin = True
        warnings.append(f"Left out the form part {name!r}, which reads standard input: add it to the scenario")
        return None
    if kind:
        _file_name(value)
    if kind == "@":
        return Part(name, path=value, filename=filename, content_type=content_type)
    if kind == "<":
        return Part(name, path=value, filename=filename if filename is not None else "", content_type=content_type)
    return Part(name, value=value, filename=filename, content_type=content_type)


def _read_options(words: list[str], warnings: list[str]) -> tuple[_Options, list[str] | None]:
    """One request's options (see the module docstring), and the words after
    its ``--next`` or ``-:``, in a cluster too (``-L:``), or None where none
    came.

    That ends the request: the words after it are the next request's, for
    the caller to read as such. It does so where an option may stand: the
    word after an option taking a value is that value, as curl reads it
    (``--data-raw -:``). ``-:`` is ``--next`` as a letter, and curl reads no
    more of a cluster after it (``-:k`` sets ``-k`` for neither request);
    neither does this, with a warning naming what is left out.
    """
    options = _Options()
    unmapped: list[str] = []
    unknown: list[str] = []
    following: list[str] | None = None
    left_out: str | None = None
    i = 0

    def value_for(option: str, attached: str) -> str:
        nonlocal i
        if attached:
            return attached
        if i >= len(words):
            raise ImportSourceError(f"The curl option {option} needs a value")
        i += 1
        return words[i - 1]

    def take(name: str, written: str, attached: str) -> None:
        """The option of long name ``name``, as ``written``, with its value
        where it takes one: mapped, ignored, or named as one the importer
        does not map."""
        value = value_for(written, attached) if _TAKES_VALUE[name] else None
        if name in _MAPPED:
            _apply(options, name, value, warnings)
        elif name not in _IGNORED:
            unmapped.append(written)
            if name in _OTHER_AUTH:
                options.schemes.append(written)
        elif value is not None:
            _ignore(written, value, warnings)

    while following is None and i < len(words):
        word = words[i]
        i += 1
        if word.startswith("--") and len(word) > 2:
            name = word[2:]
            if name == "next":
                following = words[i:]
            elif name in _TAKES_VALUE:
                take(name, word, "")
            elif name.startswith("no-"):
                unmapped.append(word)
            else:
                unknown.append(word)
        elif word.startswith("-") and len(word) > 1:
            for j, letter in enumerate(word[1:], start=2):
                option = f"-{letter}"
                if (name := _SHORT.get(letter)) is None:
                    unknown.append(word if j == 2 else option)
                    break
                if name == "next":
                    following = words[i:]
                    if word[j:]:
                        left_out = f"Ignored {word[j:]!r} after the -: in {word}: curl starts the next request at the -: and reads no more of that word"
                    break
                take(name, option, word[j:])
                if _TAKES_VALUE[name]:
                    break
        else:
            options.urls.append(word)
    if unmapped:
        warnings.append(f"Ignored the curl options the import does not map: {', '.join(dict.fromkeys(unmapped))}")
    if unknown:
        warnings.append(f"Ignored what is not a curl option: {', '.join(dict.fromkeys(unknown))}")
    if left_out is not None:
        warnings.append(left_out)
    return options, following


def _ignore(option: str, value: str, warnings: list[str]) -> None:
    """An ignored option's value, read; ``-o`` is named in a warning, since
    it reads as the import's own ``-o`` given after the command, which then
    is the command's."""
    if option in ("-o", "--output"):
        warnings.append(f"Ignored {option} {value!r}, the file curl writes its answer to: to write the scenario to a file, give import's -o before the command")


def _apply(options: _Options, name: str, value: str | None, warnings: list[str]) -> None:
    """One mapped option, ``value`` its value where it takes one."""
    assert value is not None or not _MAPPED[name][1]
    match name:
        case "url":
            options.urls.append(value or "")
        case "request":
            options.method = (value or "").upper()
        case "header":
            _header(options, value or "", warnings)
        case "data" | "data-ascii" | "data-binary" | "data-raw" | "data-urlencode" | "json":
            options.data.append((name, value or ""))
        case "form" | "form-string":
            if (part := _form_part(value or "", name == "form-string", options, warnings)) is not None:
                options.parts.append(part)
        case "get":
            options.get = True
        case "head":
            options.head = True
        case "user":
            options.user = value
        case "basic" | "digest":
            options.digest = name == "digest"
        case "oauth2-bearer":
            options.bearer = value
        case "user-agent":
            # An empty one removes curl's User-Agent: none is written.
            options.agent = value or None
        case "referer":
            options.referer = (value or "").removesuffix(";auto")
        case "cookie":
            if "=" in (value or ""):
                options.cookies += parse_cookie_header(value or "")
            else:
                warnings.append(f"Left out -b {value!r}, a cookie file: add its cookies to the scenario")
        case "location" | "location-trusted":
            options.location = True
        case "insecure":
            options.insecure = True
        case "globoff":
            options.globoff = True
        case "max-time":
            try:
                timeout = float(value or "")
            except ValueError:
                timeout = math.nan
            if timeout > 0 and math.isfinite(timeout):
                options.timeout = timeout
            elif timeout == 0:
                warnings.append("Ignored --max-time 0, curl's no limit, which a scenario has no setting for: the client's timeout applies (30 seconds by default)")
            else:
                warnings.append(f"Ignored --max-time {value!r}, which is no number of seconds")
        case "url-query":
            if value is not None and value.startswith("+"):
                options.query.append(value[1:])
            elif (encoded := _urlencoded(value or "", "--url-query", warnings)) is not None:
                options.query.append(encoded)


def _header(options: _Options, value: str, warnings: list[str]) -> None:
    """``-H 'Name: value'``; ``Name;`` sends it empty and ``Name:`` removes a
    header curl would write itself."""
    if value.startswith("@"):
        warnings.append(f"Left out -H {value!r}, which reads headers from a file: add them to the scenario")
        return
    name, colon, header = value.partition(":")
    if colon:
        if header.strip():
            options.headers.append((name.strip(), header.strip()))
        else:
            options.removed.add(name.strip().lower())
    elif value.rstrip().endswith(";"):
        options.headers.append((value.rstrip()[:-1].strip(), ""))
    else:
        warnings.append(f"Left out -H {value!r}, which is no header")


def _data_file(path: str, data_dir: Path | None) -> tuple[str | None, str]:
    """The text ``-d @path`` sends, read from ``data_dir``: the file's, less
    its carriage returns, line feeds and NUL bytes, which curl strips from
    it. ``(None, why)`` where it cannot be: no directory to read it from,
    no such file, or bytes that are not UTF-8 text."""
    _file_name(path)
    if data_dir is None:
        return None, "it is not read here"
    try:
        content = (data_dir / path).read_bytes()
    except OSError as e:
        return None, e.strerror or str(e)
    try:
        return content.translate(None, b"\r\n\x00").decode(), ""
    except UnicodeDecodeError:
        return None, "it is not UTF-8 text"


def _body(options: _Options, warnings: list[str], data_dir: Path | None, source: _Input) -> tuple[RecordedBody | None, str | None]:
    """The body the data options send, and the query text instead with ``-G``.

    The data options are joined as curl joins them, in the order given: a
    ``&`` before each but the first, and none before a ``--json`` one. The
    content ``-d @file`` (``--data-ascii @file``) sends is read now, from
    ``data_dir``, since curl strips its line breaks, which a body read from
    the file when the stage runs would keep. A body curl sends as the file
    holds it (``--data-binary @file``, ``--json @file``), and one of the
    others that cannot be read, is the file's (``binary``), when it is the
    only one; beside others, or with ``-G``, it is left out with a warning.
    ``@-`` reads standard input, where the text gives it (``source``): a
    file as ``@file`` does, text as the data itself (without its line
    breaks for ``-d``, as curl sends it).
    """
    # Each piece with the option that gives it, which decides its separator.
    pieces: list[tuple[str, str]] = []
    files: list[str] = []
    unstripped: dict[str, str] = {}
    for name, value in options.data:
        if value == "@-" and name in ("data", "data-ascii", "data-binary", "json") and source.stdin is not None:
            if (text := source.text()) is not None:
                pieces.append((name, text.translate(_STRIPPED) if name in ("data", "data-ascii") else text))
                continue
            source.used = True
            value = f"@{source.stdin.path}"
        if name in ("data", "data-ascii") and value.startswith("@") and value != "@-":
            text, why = _data_file(value[1:], data_dir)
            if text is not None:
                pieces.append((name, text))
            else:
                files.append(value[1:])
                unstripped[value[1:]] = why
        elif name in ("data", "data-ascii", "data-binary", "json") and value.startswith("@"):
            files.append(value[1:] if value == "@-" else _file_name(value[1:]))
        elif name == "data-urlencode":
            if (encoded := _urlencoded(value, "--data-urlencode", warnings, source)) is not None:
                pieces.append((name, encoded))
        else:
            pieces.append((name, value))
    if files and (pieces or len(files) > 1 or options.get):
        warnings.append(f"Left out the data read from {', '.join(files)}: add it to the scenario")
        files = []
    if files:
        if files[0] == "-":
            warnings.append("Left out the data read from standard input (@-): add it to the scenario")
            return None, None
        if (why := unstripped.get(files[0])) is not None:
            warnings.append(f"curl sends {files[0]} with its line breaks removed, but {why}: the scenario sends the file as it is")
        return FileData(files[0]), None
    if not options.data:
        return None, None
    text = "".join(("&" if k and name != "json" else "") + piece for k, (name, piece) in enumerate(pieces))
    if options.get:
        return None, text
    return TextData(text), None


# What curl strips from the data -d reads from a file or standard input.
_STRIPPED = str.maketrans("", "", "\r\n\x00")

_MAX_GLOB_REQUESTS = 100
_GLOBBING = "curl reads {a,b} and [1-3] in a URL as sets and ranges, and -g sends the URL as written"
# The brackets curl's globbing leaves as they are: an IPv6 address's, and `[]`.
_UNGLOBBED_BRACKETS = re.compile(r"\[\]|\[[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*(?:%[0-9A-Za-z._~%-]+)?\]")
_NUMBER_RANGE = re.compile(r"([0-9]+)-[ \t]*([0-9]+)(?::([0-9]+))?")
_LETTER_RANGE = re.compile(r"([A-Za-z])-(.)(?::([0-9]+))?", re.DOTALL)

# One place of a globbed URL: its values' indices, and each index's text.
type _GlobPart = tuple[range, Callable[[int], str]]


def _glob_range(spec: str) -> _GlobPart | None:
    """A ``[...]`` range as curl reads it (``1-10``, ``01-10`` zero-padded,
    ``a-z``, each with a ``:step``), or None for one curl refuses."""
    if (match := _NUMBER_RANGE.fullmatch(spec)) is not None:
        first, last = int(match[1]), int(match[2])
        width = len(match[1]) if match[1].startswith("0") else 0

        def text(value: int) -> str:
            return str(value).zfill(width)

    elif (match := _LETTER_RANGE.fullmatch(spec)) is not None:
        first, last = ord(match[1]), ord(match[2])
        text = chr
        if last - first > ord("z") - ord("a"):
            return None
    else:
        return None
    step = int(match[3] or 1)
    if not step or (first == last and step != 1) or (first != last and (first > last or step > last - first)):
        return None
    return range(first, last + 1, step), text


def _globbed(url: str, warnings: list[str]) -> list[str]:
    """The URLs curl makes of ``url`` without ``-g``: a ``{a,b}`` set and a
    ``[1-3]`` range (`_glob_range`) each stand for their values in turn,
    the last place varying fastest, and a ``\\`` before a brace or bracket
    for it. An IPv6 address's brackets and ``[]`` are text.

    Raises `ImportSourceError` for a URL curl refuses (an unclosed or empty
    set, a range it cannot read), and one making more than
    `_MAX_GLOB_REQUESTS` requests.
    """

    def refused(why: str) -> ImportSourceError:
        return ImportSourceError(f"curl refuses the URL {url!r} ({why}): {_GLOBBING}")

    parts: list[_GlobPart] = []
    literal: list[str] = []

    def flush() -> None:
        if literal:
            text = "".join(literal)
            parts.append((range(1), lambda _: text))
            literal.clear()

    i, n = 0, len(url)
    while i < n:
        c = url[i]
        if c == "\\" and url[i + 1 : i + 2] in ("{", "[", "}", "]"):
            literal.append(url[i + 1])
            i += 2
        elif c == "[" and (match := _UNGLOBBED_BRACKETS.match(url, i)) is not None:
            literal.append(match.group())
            i = match.end()
        elif c == "{":
            items, item = [], []
            i += 1
            while True:
                if i >= n:
                    raise refused("a { is never closed")
                c = url[i]
                if c in "{[":
                    raise refused("a set cannot hold another set or a range")
                if c == "]":
                    raise refused("a ] closes no [")
                if c == "}" and not items and not item and url[i - 1] == "{":
                    raise refused("{} is an empty set")
                if c in ",}":
                    items.append("".join(item))
                    item = []
                    i += 1
                    if c == "}":
                        break
                    continue
                if c == "\\" and i + 1 < n:
                    i += 1
                item.append(url[i])
                i += 1
            flush()
            parts.append((range(len(items)), items.__getitem__))
        elif c == "[":
            end = url.find("]", i)
            if end == -1 or (part := _glob_range(url[i + 1 : end])) is None:
                raise refused(f"{url[i : end + 1] if end != -1 else '['} is no range")
            flush()
            parts.append(part)
            i = end + 1
        elif c in "]}":
            raise refused(f"a {c} closes nothing")
        else:
            literal.append(c)
            i += 1
    flush()
    count = math.prod(len(values) for values, _ in parts)
    if count > _MAX_GLOB_REQUESTS:
        raise ImportSourceError(f"curl makes {count} requests of the URL {url!r}, more than {_MAX_GLOB_REQUESTS} stages: {_GLOBBING}")
    urls = ["".join(text(index) for (_, text), index in zip(parts, indices, strict=True)) for indices in itertools.product(*(values for values, _ in parts))]
    if urls != [url]:
        made = ", ".join(repr(each) for each in urls[:3]) + (", ..." if count > 3 else "")
        warnings.append(f"Imported {url!r} as the {'URL' if count == 1 else f'{count} URLs'} curl makes of it, {made}: {_GLOBBING}")
    return urls


def _is_curl(word: str) -> bool:
    """Whether a word names curl (a path to it included, not a URL ending in /curl)."""
    return "://" not in word and (word in ("curl", "curl.exe") or word.endswith(("/curl", "\\curl", "\\curl.exe", "/curl.exe")))


_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def _curl_words(words: list[str], *, nameless: bool) -> tuple[list[str], list[str]] | None:
    """A command's words after its name ``curl``, and those before it (a
    shell prompt's ``$``, ``sudo -E``, ``NAME=value``, ``watch -n 1``), or
    None for a command that is no curl command. With ``nameless``, a
    command starting with an option or a URL with its scheme is curl's
    without its name (``-X POST https://...``), a ``curl`` among its words
    then a value (``-A curl``). A ``curl`` after other words with none after
    it is a word of another command (``which curl``, ``apt-get install
    curl``), not curl's name: a command of curl's sends a request, which
    takes a URL."""
    if not words:
        return None
    if _is_curl(words[0]):
        return words[1:], []
    if (words[0].startswith("-") and len(words[0]) > 1) or _SCHEME.match(words[0]):
        return (words, []) if nameless else None
    for index, word in enumerate(words[:-1]):
        if _is_curl(word):
            return words[index + 1 :], words[:index]
    return None


def _piped_stdin(command: ShellCommand, words: list[str], written: str) -> Stdin | None:
    """What a command piped into curl writes, where it is plain (after a
    prompt's ``$``): ``cat FILE`` the file, ``cat`` alone its own standard
    input (``cat <<EOF``), ``echo [-n] TEXT`` the text (none of it a
    backslash, which some shells' echo reads as an escape); None for
    anything else."""
    what = f"the command piped into curl ({written})"
    if words[:1] in (["$"], ["%"]):
        words = words[1:]
    if words == ["cat"] and command.stdin is not None:
        return Stdin(what, text=command.stdin.text, path=command.stdin.path)
    if len(words) == 2 and words[0] == "cat" and not words[1].startswith("-"):
        return Stdin(what, path=words[1])
    if words[:1] == ["echo"]:
        text, end = words[1:], "\n"
        if text[:1] == ["-n"]:
            text, end = text[1:], ""
        if not any("\\" in word for word in text) and not (text and text[0].startswith("-")):
            return Stdin(what, text=" ".join(text) + end)
    return None


def parse_curl_words(words: list[str], *, data_dir: Path | None = None) -> tuple[list[RecordedRequest], list[str]]:
    """One curl command, as the words a shell split it into, as the requests
    it sends (one per URL, and per ``--next``), and warnings about what was
    not imported. The word ``curl`` is the command's name, and what comes
    before it is not the command's, and left out with a warning; a command
    without it starts with an option or a URL (see `_curl_words`).
    ``data_dir`` is where ``-d @file`` reads its file (see `_body`).

    Raises `ImportSourceError` for a command that is no curl command or
    sends no request: no URL, a URL that is not http(s) or that curl
    refuses, an option missing its value; where the words look like another
    copy of the request (`_OTHER_COPIES`), the error says which.
    """
    try:
        found = _curl_words(words, nameless=True)
        if found is None:
            raise ImportSourceError(f"The command is not a curl command: {shlex.join(words)[:60]!r}")
        arguments, before = found
        warnings = [f"Ignored what comes before curl: {' '.join(before)}"] if before else []
        requests, more = _arguments_requests(arguments, data_dir, None)
    except ImportSourceError as e:
        raise _refusal(e, "The command", " ".join(words), words) from None
    return requests, warnings + more


def _arguments_requests(arguments: list[str], data_dir: Path | None, stdin: Stdin | None) -> tuple[list[RecordedRequest], list[str]]:
    """The requests of curl's arguments, and warnings."""
    warnings: list[str] = []
    source = _Input(stdin)
    requests: list[RecordedRequest] = []
    # A --next or -: ends a request, the words after it the next one's (`_read_options`).
    words: list[str] | None = arguments
    while words is not None:
        options, words = _read_options(words, warnings)
        requests += _requests(options, warnings, data_dir, source)
    if stdin is not None and not source.used:
        warnings.append(f"Ignored {stdin.what}: the curl command reads no data from standard input (@-)")
    return requests, warnings


class _UnquotedError(ImportSourceError):
    """A URL refused without quoting it, for the password and the keys it
    can hold: its command is not quoted either (`_pipeline_requests`).
    ``continuation`` is the URL where it is another shell's line
    continuation alone, which the message does name."""

    def __init__(self, message: str, continuation: str = "") -> None:
        super().__init__(message)
        self.continuation = continuation


# What curl refuses a URL for holding, anywhere in it: a control character,
# a space. `urlsplit` drops a tab and a line break wherever they are, and
# any of these before the URL: read on, a word holding one has its scheme
# and its credentials elsewhere than it shows them.
_URL_JUNK = re.compile(r"[\x00-\x20\x7f]")
# What starts a shell expansion that can hold blanks: a command substitution
# or arithmetic, a parameter's `${NAME:-a b}`, a substitution in backticks.
_MAY_HOLD_BLANKS = re.compile(r"\$[({]|`")
# A URL's scheme as curl finds one: a name, a colon and slashes, of which
# it takes one to three alike.
_URL_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):(/+)")
# A word that starts with no such scheme and a :// all the same, before any
# path, query or fragment: some text around a URL (a cmd copy's
# ^https://...^), not a host, which curl refuses too.
_TEXT_AROUND_A_URL = re.compile(r"[^/?#]*://")
# A URL whose scheme is not written name://: http: or https: with another
# number of slashes after it, or another name with one, which can be a
# user's before a password (alice:/pw@host). Its refusal does not quote it,
# as any other URL's does.
_UNQUOTED_URL = re.compile(r"https?:(?!//[^/])|[a-z][a-z0-9+.-]*:/(?!/)", re.IGNORECASE)


def _url_word(word: str) -> str:
    """``word``, which curl takes for a URL, unless curl refuses it for what
    it holds. Blanks are the URL's own up to a shell expansion that can hold
    some (`_MAY_HOLD_BLANKS`). From there on they can be the shell's, which
    puts the expansion's value there, so that curl sees none of them: where
    it ends is not looked for, as its quotes and what is nested in it would
    have to be read as the shell does. A line break or a tab there is given
    as a space, which `urlsplit` keeps. Nor is it known here whether the
    shell expanded it at all: one in single quotes is taken for one too."""
    expansion = _MAY_HOLD_BLANKS.search(word)
    start = len(word) if expansion is None else expansion.start()
    word = word[:start] + re.sub(r"[\t\r\n]", " ", word[start:])
    junk = _URL_JUNK.search(word[:start]) or _URL_JUNK.search(word[start:].replace(" ", ""))
    if junk is None:
        return word
    if junk[0] == " ":
        raise _UnquotedError("The curl command's URL holds a space, which curl refuses: write it as %20")
    raise _UnquotedError(f"The curl command's URL holds a control character ({junk[0]!r}), which curl refuses")


def _requests(options: _Options, warnings: list[str], data_dir: Path | None, source: _Input) -> list[RecordedRequest]:
    if not options.urls:
        raise ImportSourceError("The curl command has no URL")
    body, query = _body(options, warnings, data_dir, source)
    source.used = source.used or options.form_stdin
    parts = PartsData(tuple(options.parts)) if options.parts else None
    if parts is not None and body is not None:
        warnings.append("Left out the -d data beside the -F form parts, which curl refuses to send together")
    if parts is not None:
        body = parts

    if options.method:
        method = options.method
    elif options.head:
        method = "HEAD"
    elif (options.data or options.parts) and not options.get:
        method = "POST"
    else:
        method = "GET"

    # curl's own headers, unless -H gave or removed one of that name.
    given = {name.lower() for name, _ in options.headers} | options.removed
    headers = list(options.headers)
    defaults: list[tuple[str, str]] = []
    # curl's JSON headers, as soon as any --json gives data, whatever becomes
    # of the data: a body, the query -G moves it to, or data the import
    # leaves out (`--json @-` with no standard input to read). A form's
    # Content-Type goes with a body alone. -F parts, which curl refuses
    # beside --json, get neither.
    if any(name == "json" for name, _ in options.data) and parts is None:
        defaults += [("Content-Type", "application/json"), ("Accept", "application/json")]
    elif isinstance(body, (TextData, FileData)):
        defaults.append(("Content-Type", "application/x-www-form-urlencoded"))
    if options.agent is not None:
        defaults.append(("User-Agent", options.agent))
    if options.referer is not None:
        defaults.append(("Referer", options.referer))
    headers += [(name, value) for name, value in defaults if name.lower() not in given]

    cookies = list(options.cookies)
    if cookies and "cookie" in given:
        # curl sends a Cookie header given (or removed) with -H in place of -b's.
        warnings.append("Left out the -b cookies: curl sends the Cookie header given with -H in their place")
        cookies = []

    user = None
    # The credentials curl does not send as Basic up front (see `_OTHER_AUTH`),
    # which is what a scenario would make of them: left out, with a warning.
    left_out = None
    if options.user is not None and options.schemes:
        left_out = "the -u credentials"
    elif options.user is not None:
        name, colon, password = options.user.partition(":")
        user = (name, password if colon else None)

    # The -G data and the --url-query, which curl adds to every URL's query.
    extra = "&".join(piece for piece in [query, *options.query] if piece)
    words = map(_url_word, options.urls)
    urls = [url for word in words for url in ([word] if options.globoff else _globbed(word, warnings))]
    requests = []
    for written in urls:
        if written in ("^", "`"):
            # The line continuation of cmd.exe, and of PowerShell, a word in
            # any other shell: curl refuses it, and no URL a scenario takes
            # is made of it.
            raise _UnquotedError(f"The curl command's URL {written!r} is no URL", written)
        scheme = _URL_SCHEME.match(written)
        # No scheme is put before some text around a URL. A :// further on
        # is a host's path's, its query's (?next=https://...) or its
        # fragment's, as curl has it.
        schemeless = scheme is None and _TEXT_AROUND_A_URL.match(written) is None
        if schemeless:
            # curl's default scheme.
            url = f"http://{written}"
        elif scheme is None or scheme[1].lower() not in ("http", "https"):
            if _UNQUOTED_URL.match(written):
                raise _UnquotedError("The curl command's URL is not http or https: what comes before its :/ is neither")
            raise ImportSourceError(f"The curl command's URL {written!r} is not http or https")
        elif len(scheme[2]) > 3:
            raise _UnquotedError("The curl command's URL has more than three slashes after its scheme, which curl refuses")
        else:
            url = f"{scheme[1]}://{written[scheme.end() :]}"
        try:
            split = urlsplit(url)
        except ValueError as e:
            if _UNQUOTED_URL.match(written):
                # Without the parser's words, which can quote what it refuses.
                raise _UnquotedError("The curl command's URL is no URL: its host, or the credentials before it, are malformed") from None
            raise ImportSourceError(f"The curl command's URL {written!r} is no URL: {e}") from None
        userinfo, at, host = split.netloc.rpartition("@")
        if schemeless and "." not in host and ":" not in host and host.lower() != "localhost":
            # A word taken for a URL that most likely is none: a value of an
            # option curl does not have, a command's word.
            warnings.append(f"Imported {written!r} as the URL {url!r}, as curl reads a word that is no option: if it is no URL, remove it")
        if at and options.schemes:
            # The URL's credentials, which curl sends as it does -u's: they
            # follow the scheme's slashes as `urlsplit` read them, since it
            # dropped nothing (see `_url_word`).
            url = url.replace(f"//{userinfo}@", "//", 1)
            left_out = left_out or "the URL's credentials"
        # curl sends no fragment, and adds -G data and --url-query to the query.
        url = url.partition("#")[0]
        if extra:
            url += ("&" if split.query else "?" if not url.endswith("?") else "") + extra
        requests.append(
            RecordedRequest(
                method=method,
                url=url,
                headers=list(headers),
                cookies=list(cookies),
                body=body,
                user=user,
                digest=options.digest,
                bearer=options.bearer,
                follow_redirects=options.location,
                verify_tls=not options.insecure,
                timeout=options.timeout,
            )
        )
    if left_out is not None:
        schemes = ", ".join(dict.fromkeys(options.schemes))
        warnings.append(
            f"Left out {left_out}, which curl does not send as Basic authentication up front with {schemes}: "
            "add the auth the server takes to the scenario, a user function for a scheme other than basic and digest"
        )
    return requests


# What a browser's developer tools copy a request as beside a curl command
# for a POSIX shell, each with what shows it in the text. PowerShell: a line
# starting with its command, or with the alias iwr a command written by hand
# has, and its ` continuing a line before a line of options, as around a
# curl.exe (a POSIX shell's ` ending a line closes a command's text, or
# opens one for the command on the next). fetch(): the call the text starts
# with, awaited or its answer given a name. cmd.exe: its ^ ending a line
# (its continuation) or before a word's quote (its escape). None is read
# (see `_refusal`).
_CMD_COPY = """a curl command for Windows' cmd.exe (a browser's "Copy as cURL (cmd)")"""
_POWERSHELL_COPY = """a PowerShell command (a browser's "Copy as PowerShell")"""
_OTHER_COPIES: list[tuple[str, re.Pattern[str]]] = [
    (_POWERSHELL_COPY, re.compile(r"^[ \t]*(?:Invoke-(?:WebRequest|RestMethod)|iwr)\b|[ \t]`[ \t]*\r?\n[ \t]*-", re.MULTILINE | re.IGNORECASE)),
    ("""a JavaScript fetch() call (a browser's "Copy as fetch")""", re.compile(r"\A\s*(?:(?:const|let|var)\s+[\w$]+\s*=\s*)?(?:await\s+)?fetch\(")),
    (_CMD_COPY, re.compile(r'(?:^|[ \t])\^(?:"|[ \t]*\r?$)', re.MULTILINE)),
]
# PowerShell's ` ending the text as a word after others on its line, which
# is the first line alone of a curl.exe command written for it. It shows
# one only in a command refused for a ` where curl takes a URL: the ` that
# ends any other text closes a POSIX shell's command substitution, or ends
# a comment or a value.
_ENDING_BACKTICK = re.compile(r"\S[ \t]+`\s*\Z")


def _refusal(error: ImportSourceError, subject: str, text: str, words: Sequence[str] = ()) -> ImportSourceError:
    """The error for a command the reading refused with ``error``: one
    saying which of `_OTHER_COPIES` its ``text`` looks like, or ``error``
    itself where it looks like none. ``words`` are the command's where a
    shell split it: one that is not cmd.exe takes a cmd copy's quotes and
    leaves the ``^`` before each, so a word has one at both ends, and the
    one that ended its line, the last word, which the text ends with, as
    it does with the backtick that ended a line of PowerShell, which is
    that only where ``error`` refused a backtick (`_ENDING_BACKTICK`). A
    word that only starts with a ``^`` is a value of a command for a POSIX
    shell, a regular expression say.

    The error keeps the reading's own: text for a POSIX shell that is
    refused for its own reason can hold what shows another copy (a ``^"``
    in a value, a line of another command), and its reason is then the
    one to read.
    """
    what = next((what for what, shown in _OTHER_COPIES if shown.search(text)), None)
    if what is None and isinstance(error, _UnquotedError) and error.continuation == "`" and _ENDING_BACKTICK.search(text):
        what = _POWERSHELL_COPY
    if what is None and any(len(word) > 1 and word[0] == word[-1] == "^" for word in words):
        what = _CMD_COPY
    if what is None:
        return error
    return ImportSourceError(
        f"{subject} looks like {what}, not a curl command for a POSIX shell such as bash, which is what the import reads: "
        f'copy the request as "cURL (bash)" (read as one for a POSIX shell: {error})'
    )


def parse_curl(text: str, *, data_dir: Path | None = None) -> tuple[list[RecordedRequest], list[str]]:
    """The requests the curl commands in ``text`` send (see the module
    docstring), and warnings about what was not imported. ``data_dir`` is
    where ``-d @file`` reads its file (see `_body`).

    A command is a pipeline's curl command (see `_pipeline_requests`). With
    one command in the text, it may leave out its name, starting with an
    option or a URL: ``-X POST https://...``. With several, each must name
    ``curl`` (after a prompt, say), so that a line of something else is not
    read as a URL. Text with no command naming curl but a comment that is
    one (``# curl ...``) is a root shell's prompt before a command, read so,
    with a warning.

    Raises `ImportSourceError` for text that does not read as that; where it
    looks like what a browser copies a request as for another shell or
    language (`_OTHER_COPIES`), none of which is read, the error says which.
    """
    try:
        return _text_requests(text, data_dir)
    except ImportSourceError as e:
        # Looked for once the text did not read, no sooner: in a command
        # that reads, what looks like one of them is a value's text.
        raise _refusal(e, "The text", text) from None


def _text_requests(text: str, data_dir: Path | None) -> tuple[list[RecordedRequest], list[str]]:
    """`parse_curl` for text read as a POSIX shell reads it."""
    pipelines, warnings = split_commands(text)
    commands = _words(pipelines)
    if not _names_curl(commands):
        prompted, prompted_warnings = split_commands(text, hash_prompts=True)
        if _names_curl(prompted_commands := _words(prompted)):
            commands = prompted_commands
            warnings = ["Read the # before curl as a root shell's prompt, not as the start of a comment", *prompted_warnings]
    if not commands:
        raise ImportSourceError("There is no curl command to import")
    requests: list[RecordedRequest] = []
    for number, pipeline in enumerate(commands, start=1):
        found, more = _pipeline_requests(pipeline, None if len(commands) == 1 else number, data_dir)
        requests += found
        warnings += more
    return requests, warnings


def _names_curl(commands: list[list[tuple[ShellCommand, list[str]]]]) -> bool:
    return any(_curl_words(words, nameless=False) is not None for pipeline in commands for _, words in pipeline)


def _words(pipelines: list[list[ShellCommand]]) -> list[list[tuple[ShellCommand, list[str]]]]:
    """Each command of the pipelines with its words, as `shlex` (POSIX) splits them."""
    try:
        return [[(command, shlex.split(command.text, posix=True)) for command in pipeline] for pipeline in pipelines]
    except ValueError as e:
        raise ImportSourceError(f"Cannot read the curl command: {e}") from None


def _pipeline_requests(pipeline: list[tuple[ShellCommand, list[str]]], number: int | None, data_dir: Path | None) -> tuple[list[RecordedRequest], list[str]]:
    """The requests of a pipeline's curl command, the first command naming
    curl (or, the text's ``number`` None, being curl's without its name, see
    `_curl_words`), and warnings. The other commands are left out with a
    warning, but for one piped into curl that `_piped_stdin` reads, whose
    output is curl's standard input, unless its own redirection gives one;
    so are the redirections of curl's output.

    Raises `ImportSourceError` for a pipeline without a curl command.
    """
    written = " | ".join(command.written for command, _ in pipeline)
    for index, (_, words) in enumerate(pipeline):
        if (found := _curl_words(words, nameless=number is None)) is not None:
            try:
                return _curl_in_pipeline(pipeline, index, *found, data_dir)
            except ImportSourceError as e:
                # Among several commands, name the one that is refused: by
                # its number alone where the refusal does not quote its URL,
                # which is in the command.
                if number is None:
                    raise
                if isinstance(e, _UnquotedError):
                    raise _UnquotedError(f"Command {number}: {e}", e.continuation) from None
                raise ImportSourceError(f"Command {number} ({written[:60]!r}): {e}") from None
    raise ImportSourceError(f"{'The command' if number is None else f'Command {number}'} is not a curl command: {written[:60]!r}")


def _curl_in_pipeline(
    pipeline: list[tuple[ShellCommand, list[str]]], index: int, arguments: list[str], before: list[str], data_dir: Path | None
) -> tuple[list[RecordedRequest], list[str]]:
    """`_pipeline_requests` for its curl command, the ``index``-th, its
    ``arguments`` after its name and the words ``before`` it."""
    command = pipeline[index][0]
    warnings = [f"Ignored what comes before curl: {' '.join(before)}"] if before else []
    stdin = command.stdin
    if index:
        # curl's own redirection of its input wins over the pipe.
        piped = " | ".join(earlier.written for earlier, _ in pipeline[:index])
        from_pipe = _piped_stdin(*pipeline[0], piped) if stdin is None and index == 1 else None
        if from_pipe is None:
            warnings.append(f"Ignored the command piped into curl: {piped}")
        stdin = stdin or from_pipe
    if command.redirections:
        warnings.append(f"Ignored the redirections of the curl command: {', '.join(command.redirections)}")
    if index + 1 < len(pipeline):
        warnings.append(f"Ignored what curl's output is piped to: {' | '.join(later.written for later, _ in pipeline[index + 1 :])}")
    requests, more = _arguments_requests(arguments, data_dir, stdin)
    return requests, warnings + more
