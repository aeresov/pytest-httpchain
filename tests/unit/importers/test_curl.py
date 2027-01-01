"""Unit tests for importers/curl.py: curl commands read as a shell and curl
would, and the round trip of the curl command a report shows."""

import base64
import dataclasses
import json
import re
import shlex
from typing import Any

import httpx
import pytest

from pytest_httpchain.importers import (
    FileData,
    ImportSourceError,
    Part,
    PartsData,
    RecordedRequest,
    ShellCommand,
    Stdin,
    TextData,
    build_scenario,
    parse_curl,
    parse_curl_words,
    split_commands,
)
from pytest_httpchain.models import Request
from pytest_httpchain.redaction import NO_REDACTION
from pytest_httpchain.report_formatter import format_curl
from pytest_httpchain.request_builder import build_request_kwargs
from tests.unit.importers.helpers import comparable, sent_requests

# What a command without options sends: curl follows no redirect unless told.
_DEFAULTS = RecordedRequest(method="", url="", follow_redirects=False)


def _fields(request: RecordedRequest) -> dict[str, Any]:
    """The fields ``request`` sets beyond what a command without options sends."""
    values = {field.name: getattr(request, field.name) for field in dataclasses.fields(request)}
    return {name: value for name, value in values.items() if name in ("method", "url") or value != getattr(_DEFAULTS, name)}


def _one(text: str) -> tuple[dict[str, Any], list[str]]:
    requests, warnings = parse_curl(text)
    assert len(requests) == 1
    return _fields(requests[0]), warnings


# --- the shell's part: quoting, continuations, comments, several commands ---


def _shape(pipelines: list[list[ShellCommand]]) -> list[list[Any]]:
    """Each pipeline's commands: a command's text, with its redirections and
    standard input beside it where it has them."""
    return [
        [command.text if not command.redirections and command.stdin is None else (command.text, command.redirections, command.stdin) for command in pipeline]
        for pipeline in pipelines
    ]


@pytest.mark.parametrize(
    ("text", "pipelines", "warnings"),
    [
        pytest.param("curl https://x.test/a", [["curl https://x.test/a"]], [], id="one-command"),
        # A backslash before a line break continues the line, as docs paste it.
        pytest.param("curl \\\n  -X POST \\\r\n  https://x.test/a", [["curl   -X POST   https://x.test/a"]], [], id="continuations"),
        # ... but not inside single quotes, where it is text.
        pytest.param("curl -d 'a\\\nb' https://x.test/a", [["curl -d 'a\\\nb' https://x.test/a"]], [], id="continuation-in-single-quotes"),
        pytest.param('curl -d "a\\\nb" https://x.test/a', [['curl -d "ab" https://x.test/a']], [], id="continuation-in-double-quotes"),
        # A comment starts a word; a `#` inside one is text (a URL's fragment).
        pytest.param("# note\ncurl https://x.test/a#top # trailing", [["curl https://x.test/a#top"]], [], id="comments"),
        pytest.param("curl https://x.test/a\ncurl https://x.test/b", [["curl https://x.test/a"], ["curl https://x.test/b"]], [], id="one-per-line"),
        pytest.param(
            "curl https://x.test/a; curl https://x.test/b && curl https://x.test/c || curl https://x.test/d",
            [["curl https://x.test/a"], ["curl https://x.test/b"], ["curl https://x.test/c"], ["curl https://x.test/d"]],
            [],
            id="separators",
        ),
        pytest.param("curl 'https://x.test/a;b&c|d>e'", [["curl 'https://x.test/a;b&c|d>e'"]], [], id="separators-quoted"),
        # bash's $'...' decoded, for shlex, which has no such quoting.
        pytest.param("curl -d $'it\\'s\\n\\x41\\u00e9' https://x.test/a", [["curl -d 'it'\"'\"'s\n" + "Aé' https://x.test/a"]], [], id="ansi-c-quoting"),
        pytest.param(r"curl -d $'\101\cA\e\q' https://x.test/a", [["curl -d 'A\x01\x1b\\q' https://x.test/a"]], [], id="ansi-c-octal-control-unknown"),
        pytest.param('curl -d $"x" https://x.test/a', [['curl -d "x" https://x.test/a']], [], id="locale-quoting"),
        # A CRLF after the backslash too (a command pasted from Windows),
        # inside double quotes as outside them.
        pytest.param('curl \\\r\n  -d "a\\\r\nb" https://x.test/a', [['curl   -d "ab" https://x.test/a']], [], id="continuations-crlf"),
        # A pipeline's commands, each with its own redirections; a line
        # break after a `|` continues it.
        pytest.param(
            "cat body.json | curl -d @- https://x.test/a | jq '.a; .b' > out.json",
            [["cat body.json", "curl -d @- https://x.test/a", ("jq '.a; .b'", ["> out.json"], None)]],
            [],
            id="pipeline",
        ),
        pytest.param("curl https://x.test/a |\n  jq . |& tee log", [["curl https://x.test/a", "jq .", "tee log"]], [], id="pipeline-continued"),
        # A redirection takes one word, wherever it is; its descriptor is
        # the digits before it; `&` in one is no background operator.
        pytest.param(
            "curl >out https://x.test/a 2>&1 -s; curl https://x.test/b &> log",
            [[("curl  https://x.test/a  -s", [">out", "2>&1"], None)], [("curl https://x.test/b", ["&> log"], None)]],
            [],
            id="redirections",
        ),
        pytest.param("curl https://x.test/a>out", [[("curl https://x.test/a", [">out"], None)]], [], id="redirection-attached"),
        # Standard input: a file, a here-string, a here-document (its body
        # the lines up to its delimiter; with <<- less their leading tabs).
        pytest.param(
            "curl -d @- https://x.test/a < 'my body.json'",
            [[("curl -d @- https://x.test/a", [], Stdin("the redirection < 'my body.json'", path="my body.json"))]],
            [],
            id="stdin-file",
        ),
        pytest.param("curl -d @- https://x.test/a <<< $'a=1\\nb'", [[("curl -d @- https://x.test/a", [], Stdin("the here-string", text="a=1\nb\n"))]], [], id="here-string"),
        pytest.param(
            'curl -d @- https://x.test/a <<EOF; curl https://x.test/b\n{"a": "$HOME \\$x"}\n\tEOF\nEOF\ncurl https://x.test/c',
            [
                [("curl -d @- https://x.test/a", [], Stdin("the here-document", text='{"a": "$HOME $x"}\n\tEOF\n'))],
                ["curl https://x.test/b"],
                ["curl https://x.test/c"],
            ],
            ["The curl command uses shell expansions, which are not expanded: $HOME is imported as written"],
            id="here-document",
        ),
        pytest.param(
            "curl -d @- https://x.test/a <<-'EOF'\r\n\t$HOME\r\n\tEOF\r\n",
            [[("curl -d @- https://x.test/a", [], Stdin("the here-document", text="$HOME\n"))]],
            [],
            id="here-document-quoted-tabs-stripped",
        ),
        pytest.param("curl https://x.test/a 3<<EOF\nx\nEOF", [[("curl https://x.test/a", ["3<<EOF"], None)]], [], id="here-document-other-descriptor"),
        pytest.param(
            'curl -H "Authorization: Bearer $TOKEN" "$BASE/a"',
            [['curl -H "Authorization: Bearer $TOKEN" "$BASE/a"']],
            ["The curl command uses shell expansions, which are not expanded: $TOKEN, $BASE are imported as written"],
            id="expansions",
        ),
        pytest.param('curl "https://x.test/\\$a"', [['curl "https://x.test/$a"']], [], id="escaped-dollar"),
        pytest.param(
            "curl https://x.test/`date`",
            [["curl https://x.test/`date`"]],
            ["The curl command uses shell expansions, which are not expanded: `...` is imported as written"],
            id="backticks",
        ),
        pytest.param("", [], [], id="empty"),
    ],
)
def test_split_commands(text, pipelines, warnings):
    found, found_warnings = split_commands(text)
    assert (_shape(found), found_warnings) == (pipelines, warnings)


def test_split_commands_keeps_each_command_as_written():
    """What a warning names: each command as written, a redirection and its
    word as written too."""
    [[cat, curl, jq]], _ = split_commands("cat  body.json |  curl -d @- \\\n  https://x.test/a 2> /dev/null | jq .")
    assert (cat.written, curl.written, jq.written, curl.redirections) == ("cat  body.json", "curl -d @- \\\n  https://x.test/a 2> /dev/null", "jq .", ["2> /dev/null"])


# The refusals of a URL that quote nothing of it.
_A_SPACE = "The curl command's URL holds a space, which curl refuses: write it as %20"
_A_CONTROL_CHARACTER = "The curl command's URL holds a control character ({!r}), which curl refuses"
_FOUR_SLASHES = "The curl command's URL has more than three slashes after its scheme, which curl refuses"
_ANOTHER_SCHEME = "The curl command's URL is not http or https: what comes before its :/ is neither"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        pytest.param("curl -d 'x https://x.test", "The curl command has a single quote (') that is never closed", id="single"),
        pytest.param('curl -d "x https://x.test', 'The curl command has a double quote (") that is never closed', id="double"),
        pytest.param("curl -d $'x https://x.test", "The curl command has a $'...' string that is never closed", id="ansi-c"),
        pytest.param("", "There is no curl command to import", id="nothing"),
        pytest.param("curl https://x.test/a\necho done", "Command 2 is not a curl command: 'echo done'", id="not-curl"),
        pytest.param("curl -X", "The curl option -X needs a value", id="missing-value"),
        pytest.param("curl https://x.test/a \\", "Cannot read the curl command: No escaped character", id="trailing-backslash"),
        pytest.param("curl -sS", "The curl command has no URL", id="no-url"),
        # A -: in a cluster ends a request with none, as curl refuses it.
        pytest.param("curl -L: https://x.test/", "The curl command has no URL", id="no-url-before-a-clustered-next"),
        # ... and so does a --next with no request after it.
        pytest.param("curl https://x.test/a --next", "The curl command has no URL", id="no-url-after-next"),
        pytest.param("curl ftp://x.test/a", "The curl command's URL 'ftp://x.test/a' is not http or https", id="not-http"),
        # A command without the name curl starts with an option or a URL
        # with its scheme: anything else is some other command, whose words
        # would be taken for URLs.
        pytest.param("wget https://x.test/a", "The command is not a curl command: 'wget https://x.test/a'", id="wget"),
        pytest.param("http POST https://x.test/a", "The command is not a curl command: 'http POST https://x.test/a'", id="httpie"),
        pytest.param("x.test/a -X POST", "The command is not a curl command: 'x.test/a -X POST'", id="bare-host-first"),
        pytest.param("cat o.json | wget https://x.test/a", "The command is not a curl command: 'cat o.json | wget https://x.test/a'", id="pipeline-without-curl"),
        pytest.param("# only a note", "There is no curl command to import", id="only-a-comment"),
        # A URL no URL parser reads, a file name no file has, a redirection
        # without its file: a clean error, never a traceback.
        pytest.param("curl -g 'http://[::1/x'", "The curl command's URL 'http://[::1/x' is no URL: Invalid IPv6 URL", id="malformed-url"),
        pytest.param(
            "curl -d $'@a\\x00b' https://x.test/", "The curl command reads the file 'a\\x00b', which cannot be: no file name holds a NUL character", id="nul-in-data-file"
        ),
        pytest.param(
            "curl --data-binary $'@a\\x00b' https://x.test/",
            "The curl command reads the file 'a\\x00b', which cannot be: no file name holds a NUL character",
            id="nul-in-binary-file",
        ),
        pytest.param(
            "curl -F $'f=@a\\x00b' https://x.test/", "The curl command reads the file 'a\\x00b', which cannot be: no file name holds a NUL character", id="nul-in-form-file"
        ),
        pytest.param(
            "curl -d @- https://x.test/ < $'a\\x00b'",
            "The curl command reads the file 'a\\x00b', which cannot be: no file name holds a NUL character",
            id="nul-in-stdin-file",
        ),
        pytest.param("curl https://x.test/a >", "The curl command's redirection '>' has nothing after it", id="redirection-without-file"),
        # A ^ before a quote inside a value makes no cmd.exe command of one.
        pytest.param("""curl -d '{"starts": "^"}'""", "The curl command has no URL", id="caret-in-a-value"),
        # A ^ alone where curl takes a URL is none, as curl refuses it: it
        # was imported as the URL http://^, which validation then refused.
        pytest.param("curl ^ https://x.test/a", "The curl command's URL '^' is no URL", id="caret-for-a-url"),
        # ... and so is a ` alone, PowerShell's continuation: it was imported
        # as the URL http://`, a stage of its own that validation let through.
        pytest.param("curl ` https://x.test/a", "The curl command's URL '`' is no URL", id="backtick-for-a-url"),
        # A URL curl refuses as malformed, with no request made: one holding
        # a control character (a tab, a line break a paste put into a quoted
        # URL) or a space.
        pytest.param("curl $'https://x.test/a\\tb'", _A_CONTROL_CHARACTER.format("\t"), id="tab-in-a-url"),
        pytest.param('curl "https://x.test/a?b=1\n&c=2"', _A_CONTROL_CHARACTER.format("\n"), id="line-break-in-a-url"),
        pytest.param("curl 'https://x.test/a b'", _A_SPACE, id="space-in-a-url"),
        # ... and one with more than three slashes after its scheme.
        pytest.param("curl https:////x.test/a", _FOUR_SLASHES, id="four-slashes"),
        # A scheme is a name, a colon and a slash, as curl finds one: a word
        # that starts with none and a :// all the same is some text around a
        # URL, or none.
        pytest.param("curl '<https://x.test/a>'", "The curl command's URL '<https://x.test/a>' is not http or https", id="text-around-a-url"),
        pytest.param("curl file:///x", "The curl command's URL 'file:///x' is not http or https", id="another-scheme-and-three-slashes"),
        pytest.param("curl x.test:/a", _ANOTHER_SCHEME, id="a-host-before-a-colon-and-a-slash"),
        # ... a name of one letter, a drive's, and one with digits, a + and
        # a - in it.
        pytest.param("curl C:/x", _ANOTHER_SCHEME, id="a-drive-before-a-slash"),
        pytest.param("curl h2+x-1:/a", _ANOTHER_SCHEME, id="a-scheme-name-with-digits-and-signs"),
        # Nothing of PowerShell's alias iwr: a command whose name only starts
        # as it does, an iwr that does not start its line.
        pytest.param("curl https://x.test/a\niwrap -x", "Command 2 is not a curl command: 'iwrap -x'", id="a-name-starting-as-iwr"),
        pytest.param("curl https://x.test/a\necho iwr -Uri x", "Command 2 is not a curl command: 'echo iwr -Uri x'", id="iwr-as-a-word"),
        # ... nor of PowerShell's ` continuing a line, in a POSIX shell's
        # command substitutions: one ending a line, one opened on a line for
        # the command on the next, one ending a line before an option's.
        pytest.param(
            'TOKEN=`get-token`\ncurl -H "Authorization: Bearer $TOKEN" wss://x.test/a', "Command 1 is not a curl command: 'TOKEN=`get-token`'", id="substitution-ending-a-line"
        ),
        pytest.param(
            "curl wss://x.test/a -d `\n  cat body.json\n`",
            "Command 1 ('curl wss://x.test/a -d `'): The curl command's URL 'wss://x.test/a' is not http or https",
            id="substitution-over-lines",
        ),
        pytest.param(
            "curl wss://x.test/a -d `date`\n-H 'a: b'",
            "Command 1 ('curl wss://x.test/a -d `date`'): The curl command's URL 'wss://x.test/a' is not http or https",
            id="substitution-before-an-option-line",
        ),
        # ... one opened before a blank line, one whose command starts with
        # an option on the line of the `: PowerShell's ` ends a line, and the
        # next one starts with an option.
        pytest.param(
            "curl wss://x.test/a -d `\n\n-H 'a: b'",
            "Command 1 ('curl wss://x.test/a -d `'): The curl command's URL 'wss://x.test/a' is not http or https",
            id="substitution-before-a-blank-line",
        ),
        pytest.param("curl wss://x.test/a -d ` -n x`", "The curl command's URL 'wss://x.test/a' is not http or https", id="substitution-starting-with-an-option"),
        # ... nor of the ` a first line of PowerShell ends with, a word after
        # a blank that ends the text: a substitution closed there, on its
        # own line too, and a ` alone ending a line that is not the last,
        # which opens one in a POSIX shell.
        pytest.param("curl wss://x.test/a -d `date`", "The curl command's URL 'wss://x.test/a' is not http or https", id="substitution-ending-the-text"),
        pytest.param(
            "curl wss://x.test/a -d `\n  cat body.json\n  `",
            "Command 1 ('curl wss://x.test/a -d `'): The curl command's URL 'wss://x.test/a' is not http or https",
            id="substitution-closed-on-a-line-of-its-own",
        ),
        pytest.param('curl -X POST `\n  "https://x.test/a"', "Command 1: The curl command's URL '`' is no URL", id="backtick-ending-a-line-that-is-not-the-last"),
        # ... and the ` that ends the text is PowerShell's only where the
        # reading refused a ` for a URL: in text refused for anything else it
        # closes a command substitution written with blanks inside, in the
        # command that is refused or in another, or ends a comment, or a
        # quoted value that is never closed.
        pytest.param("wget https://x.test/a -O ` mktemp `", "The command is not a curl command: 'wget https://x.test/a -O ` mktemp `'", id="substitution-ending-another-command"),
        pytest.param("curl https://x.test/a\necho ` date `", "Command 2 is not a curl command: 'echo ` date `'", id="substitution-ending-a-later-command"),
        pytest.param("curl wss://x.test/a # see the `", "The curl command's URL 'wss://x.test/a' is not http or https", id="backtick-ending-a-comment"),
        pytest.param("curl 'https://x.test/a `", "The curl command has a single quote (') that is never closed", id="backtick-ending-an-unclosed-quote"),
        # ... nor where the reading refused a ^ for a URL, or the text ends
        # with two of them.
        pytest.param("curl ^ https://x.test/a `", "The curl command's URL '^' is no URL", id="caret-for-a-url-before-a-backtick-ending-the-text"),
        pytest.param("curl ` https://x.test/a ``", "The curl command's URL '`' is no URL", id="backtick-for-a-url-before-two-ending-the-text"),
        # ... nor of a fetch() call that is assigned: one after no declaration,
        # one that does not start the text.
        pytest.param("constant = fetch(1)", "The command is not a curl command: 'constant = fetch(1)'", id="fetch-after-no-declaration"),
        pytest.param("curl https://x.test/a\nconst r = fetch(1)", "Command 2 is not a curl command: 'const r = fetch(1)'", id="fetch-on-a-later-line"),
    ],
)
def test_unreadable_commands_fail_cleanly(text, message):
    with pytest.raises(ImportSourceError, match=f"^{re.escape(message)}$"):
        parse_curl(text)


_CMD = """a curl command for Windows' cmd.exe (a browser's "Copy as cURL (cmd)")"""
_POWERSHELL = """a PowerShell command (a browser's "Copy as PowerShell")"""
_FETCH = """a JavaScript fetch() call (a browser's "Copy as fetch")"""
_OTHER_COPY = (
    '{} looks like {}, not a curl command for a POSIX shell such as bash, which is what the import reads: copy the request as "cURL (bash)" (read as one for a POSIX shell: {})'
)
_CMD_URL = "The curl command's URL '^https://x.test/a^' is not http or https"
# An older copy's quotes are a POSIX shell's too: what is left of cmd.exe is
# the ^ that continues a line, a word where curl takes a URL.
_CMD_CARET = "The curl command's URL '^' is no URL"
_CMD_LINE_1 = f"Command 1: {_CMD_CARET}"
# PowerShell's is a `.
_POWERSHELL_BACKTICK = "The curl command's URL '`' is no URL"


@pytest.mark.parametrize(
    ("text", "what", "read"),
    [
        # cmd.exe continues a line with a ^, and a newer browser escapes each
        # quote with one too.
        pytest.param('curl "https://x.test/a" ^\n  -H "accept: application/json" ^\r\n  --compressed', _CMD, _CMD_LINE_1, id="cmd-continuations"),
        # Every line ending as the Windows clipboard holds it.
        pytest.param('curl "https://x.test/a" ^\r\n  -H "accept: application/json" ^\r\n  --compressed', _CMD, _CMD_LINE_1, id="cmd-crlf-continuations"),
        # The first line alone, which is what a shell passes on of a paste.
        pytest.param('curl "https://x.test/a" ^', _CMD, _CMD_CARET, id="cmd-first-line"),
        pytest.param(
            'curl ^"https://x.test/a^" ^\n  -H ^"accept: application/json^" ^\n  --data-raw ^"^{^\\^"sku^\\^":1^}^"',
            _CMD,
            f"""Command 1 ('curl ^"https://x.test/a^" ^'): {_CMD_URL}""",
            id="cmd-escaped-quotes",
        ),
        pytest.param('curl ^"https://x.test/a^"', _CMD, _CMD_URL, id="cmd-one-line"),
        pytest.param(
            'Invoke-WebRequest -UseBasicParsing -Uri "https://x.test/a" `\n-Headers @{\n"accept"="application/json"\n} `\n-Body "{`"sku`":1}"',
            _POWERSHELL,
            """Command 1 is not a curl command: 'Invoke-WebRequest -UseBasicParsing -Uri "https://x.test/a" `'""",
            id="powershell",
        ),
        # A browser's newer copy sets up a session before the request.
        pytest.param(
            '$session = New-Object Microsoft.PowerShell.Commands.WebRequestSession\n$session.UserAgent = "Mozilla/5.0"\n'
            'Invoke-WebRequest -UseBasicParsing -Uri "https://x.test/a" `\n-WebSession $session',
            _POWERSHELL,
            "Command 1 is not a curl command: '$session = New-Object Microsoft.PowerShell.Commands.WebReque'",
            id="powershell-session",
        ),
        pytest.param(
            "invoke-restmethod -Uri https://x.test/a -Method Get",
            _POWERSHELL,
            "The command is not a curl command: 'invoke-restmethod -Uri https://x.test/a -Method Get'",
            id="powershell-rest-method",
        ),
        # Its alias, as a command written by hand has it.
        pytest.param(
            'iwr -Uri "https://x.test/a" `\n  -Headers @{ "accept"="application/json" }',
            _POWERSHELL,
            """Command 1 is not a curl command: 'iwr -Uri "https://x.test/a" `'""",
            id="powershell-alias",
        ),
        pytest.param("  IWR https://x.test/a", _POWERSHELL, "The command is not a curl command: 'IWR https://x.test/a'", id="powershell-alias-alone"),
        # curl itself, as PowerShell runs it: a ` continues a line, here
        # before a line that starts with an option.
        pytest.param(
            'curl.exe "https://x.test/a" `\n  -H "accept: application/json" `\n  --compressed',
            _POWERSHELL,
            f"Command 1: {_POWERSHELL_BACKTICK}",
            id="powershell-curl",
        ),
        pytest.param('curl.exe -X POST "https://x.test/a"\t` \r\n-H "a: b"', _POWERSHELL, f"Command 1: {_POWERSHELL_BACKTICK}", id="powershell-curl-crlf"),
        # Its first line alone, which is what a shell that has no use for a
        # ` passes on of a paste: the ` ends the text, a word after a blank.
        pytest.param('curl.exe "https://x.test/a" `', _POWERSHELL, _POWERSHELL_BACKTICK, id="powershell-curl-first-line"),
        pytest.param('curl.exe "https://x.test/a"\t`\r\n', _POWERSHELL, _POWERSHELL_BACKTICK, id="powershell-curl-first-line-crlf"),
        # ... after more than one blank, and with one after it.
        pytest.param('curl.exe "https://x.test/a"  ` ', _POWERSHELL, _POWERSHELL_BACKTICK, id="powershell-curl-first-line-among-blanks"),
        # ... and after another command: the refusal keeps what it is for
        # under its command's number.
        pytest.param('curl https://x.test/a\ncurl.exe "https://x.test/b" `', _POWERSHELL, f"Command 2: {_POWERSHELL_BACKTICK}", id="powershell-curl-first-line-after-a-command"),
        pytest.param(
            'fetch("https://x.test/a", {\n  "headers": {\n    "accept": "application/json"\n  },\n  "body": null,\n  "method": "GET"\n});',
            _FETCH,
            """Command 1 is not a curl command: 'fetch("https://x.test/a", {'""",
            id="fetch",
        ),
        # The call with its answer given a name, as it is pasted into code.
        pytest.param(
            'const r = await fetch("https://x.test/a", {\n  "method": "GET"\n});',
            _FETCH,
            """Command 1 is not a curl command: 'const r = await fetch("https://x.test/a", {'""",
            id="fetch-assigned",
        ),
        pytest.param('let x = fetch("https://x.test/a")', _FETCH, """The command is not a curl command: 'let x = fetch("https://x.test/a")'""", id="fetch-assigned-let"),
        pytest.param(
            'var $res=await fetch("https://x.test/a")', _FETCH, """The command is not a curl command: 'var $res=await fetch("https://x.test/a")'""", id="fetch-assigned-var"
        ),
        pytest.param(
            'await fetch("https://x.test/a", {\n    "credentials": "include",\n    "method": "GET"\n});',
            _FETCH,
            """Command 1 is not a curl command: 'await fetch("https://x.test/a", {'""",
            id="fetch-awaited",
        ),
        # Text for a POSIX shell that fails for its own reason, and holds
        # what shows another copy in a value or in another of its commands:
        # the reason, with its command's number, is there to read.
        pytest.param(
            'curl -s https://x.test/a -o out.json\ngrep ^"id" out.json', _CMD, """Command 2 is not a curl command: 'grep ^"id" out.json'""", id="posix-caret-in-another-command"
        ),
        pytest.param(
            """curl 'wss://x.test/socket' -H 'x-filter: name ^"a"'""", _CMD, "The curl command's URL 'wss://x.test/socket' is not http or https", id="posix-caret-in-a-header"
        ),
        pytest.param(
            "curl https://x.test/a\nInvoke-WebRequest https://x.test/a",
            _POWERSHELL,
            "Command 2 is not a curl command: 'Invoke-WebRequest https://x.test/a'",
            id="posix-then-powershell",
        ),
        # A command substitution written with blanks inside its backticks,
        # where curl takes a URL: its ` are words, and the last ends the text.
        pytest.param("curl ` cat url.txt `", _POWERSHELL, _POWERSHELL_BACKTICK, id="posix-substitution-for-a-url"),
    ],
)
def test_another_copy_of_the_request_is_named(text, what, read):
    """Beside a curl command for a POSIX shell, a browser's developer tools
    copy a request as one for Windows' cmd.exe, as PowerShell and as a
    ``fetch()`` call. None is read: each was refused as some fault of a curl
    command (``Command 2 is not a curl command``, a URL that ``is not http
    or https``), which sent its user looking for one.

    The error says what the text looks like and keeps what the reading
    refused it for. It named the copy alone, as what the text is: untrue of
    a POSIX shell's text that only holds a ``^"`` or an ``Invoke-WebRequest``
    line, whose own reason was lost."""
    with pytest.raises(ImportSourceError) as excinfo:
        parse_curl(text)
    assert str(excinfo.value) == _OTHER_COPY.format("The text", what, read)


@pytest.mark.parametrize(
    ("words", "what", "read"),
    [
        # bash takes a cmd copy's quotes and leaves the ^ before each, and
        # the one ending the line is a word.
        pytest.param(["curl", "^https://x.test/a^", "^"], _CMD, _CMD_URL, id="cmd"),
        pytest.param(["curl", "^https://x.test/a^", "-H", "^accept: application/json^"], _CMD, _CMD_URL, id="cmd-one-line"),
        # An older copy, and Postman's snippet for cmd: the quotes were the
        # shell's, and the ^ that ended the line is where curl takes a URL.
        pytest.param(["curl", "https://x.test/a", "^"], _CMD, _CMD_CARET, id="cmd-plain-quotes"),
        pytest.param(["curl", "--location", "https://x.test/a", "^"], _CMD, _CMD_CARET, id="cmd-postman"),
        # A newer copy's empty value, ^"^" in cmd.exe.
        pytest.param(["curl", "-d", "^^"], _CMD, "The curl command has no URL", id="cmd-empty-value"),
        # A first line of PowerShell, its ` a word where curl takes a URL.
        pytest.param(["curl.exe", "https://x.test/a", "`"], _POWERSHELL, _POWERSHELL_BACKTICK, id="powershell-curl"),
        pytest.param(
            ["Invoke-WebRequest", "-UseBasicParsing", "-Uri", "https://x.test/a"],
            _POWERSHELL,
            "The command is not a curl command: 'Invoke-WebRequest -UseBasicParsing -Uri https://x.test/a'",
            id="powershell",
        ),
        pytest.param(
            ["invoke-restmethod", "https://x.test/a"], _POWERSHELL, "The command is not a curl command: 'invoke-restmethod https://x.test/a'", id="powershell-rest-method"
        ),
        pytest.param(["iwr", "-Uri", "https://x.test/a"], _POWERSHELL, "The command is not a curl command: 'iwr -Uri https://x.test/a'", id="powershell-alias"),
        pytest.param(["fetch(https://x.test/a,", "{"], _FETCH, """The command is not a curl command: "'fetch(https://x.test/a,' '{'\"""", id="fetch"),
    ],
)
def test_words_of_another_copy_are_named(words, what, read):
    """Another copy pasted after ``import curl`` in a shell that is not its
    own arrives as words, and is named as the text is. It got the errors
    the naming replaced: a URL ``'^https://x.test/a^'`` that ``is not http
    or https``, ``The command is not a curl command``.

    A cmd copy with plain quotes arrives as its first line and the ``^``
    that ended it. That read, the ``^`` as the URL ``http://^``, and
    validation refused the scenario with nothing said of cmd.exe: a ``^``
    alone is no URL, as curl has it, so the reading refuses it."""
    with pytest.raises(ImportSourceError) as excinfo:
        parse_curl_words(words)
    assert str(excinfo.value) == _OTHER_COPY.format("The command", what, read)


def test_words_that_read_are_no_other_copy():
    """Words that read are a curl command's, a ``^`` starting one too."""
    [request], warnings = parse_curl_words(["curl", "-d", "^a", "https://x.test/a"])
    assert (request.body, warnings) == (TextData("^a"), [])


_NO_URL = "The curl command has no URL"


@pytest.mark.parametrize(
    ("words", "message"),
    [
        pytest.param(["curl", "-sS"], _NO_URL, id="no-caret"),
        # What a cmd copy leaves is a ^ at both ends of a word, or a last
        # word that is one: a ^ elsewhere is a value's, a regular expression
        # say, in a command written for bash.
        pytest.param(["curl", "-d", "^foo$", "ws://x.test/a"], "The curl command's URL 'ws://x.test/a' is not http or https", id="caret-starting-a-value"),
        pytest.param(["curl", "-d", "^x", "-H"], "The curl option -H needs a value", id="caret-starting-a-value-before-an-option"),
        pytest.param(["curl", "-d", "a^b"], _NO_URL, id="caret-inside-a-value"),
        pytest.param(["curl", "-d", "a^"], _NO_URL, id="caret-ending-a-value"),
        pytest.param(["curl", "-d", "^", "-s"], _NO_URL, id="caret-as-a-value"),
        pytest.param(["curl", "-H", "X-Pattern: ^", "-d", "a"], _NO_URL, id="caret-ending-a-word-that-is-not-the-last"),
        # The words are one line: a later one starts no line of PowerShell.
        pytest.param(["curl", "-d", "Invoke-WebRequest"], _NO_URL, id="powershell-command-as-a-value"),
        pytest.param(["curl", "-d", "iwr"], _NO_URL, id="powershell-alias-as-a-value"),
        # A ` that is a value, or ends one, is no line's continuation.
        pytest.param(["curl", "-d", "`", "-s"], _NO_URL, id="backtick-as-a-value"),
        pytest.param(["curl", "-d", "a`"], _NO_URL, id="backtick-ending-a-value"),
        # ... and so is one that is the last word, a value, or ends it: the
        # words are refused for something else than a ` where curl takes a URL.
        pytest.param(["curl", "-d", "`"], _NO_URL, id="backtick-as-the-last-value"),
        pytest.param(["curl", "ws://x.test/a", "-H", "X-Note: see `"], "The curl command's URL 'ws://x.test/a' is not http or https", id="backtick-ending-the-last-value"),
        # A ^ or a ` where curl takes a URL, with other URLs after it.
        pytest.param(["curl", "^", "https://x.test/a"], "The curl command's URL '^' is no URL", id="caret-for-a-url"),
        pytest.param(["curl", "`", "https://x.test/a"], "The curl command's URL '`' is no URL", id="backtick-for-a-url"),
        # ... and one beside a blank, a word some quoting made: a URL curl
        # refuses for its space, as any.
        pytest.param(["curl", " ^", "https://x.test/a"], _A_SPACE, id="caret-after-a-blank"),
    ],
)
def test_words_refused_that_are_no_other_copy(words, message):
    """Words refused with nothing another shell leaves of another copy keep
    their error as it is. Any word starting with a ``^`` made a cmd copy of
    the command: one with a regular expression for its data, refused for its
    URL, was told to copy the request as "cURL (bash)", its own reason some
    260 characters into the line."""
    with pytest.raises(ImportSourceError, match=f"^{re.escape(message)}$"):
        parse_curl_words(words)


@pytest.mark.parametrize(
    ("command", "body"),
    [
        pytest.param("curl -d 'a ^\nb' https://x.test/a", TextData("a ^\nb"), id="caret-ending-a-line"),
        pytest.param("curl -d @- https://x.test/a <<'EOF'\nfetch(^\"x^\")\nInvoke-WebRequest y\nEOF", TextData('fetch(^"x^")Invoke-WebRequest y'), id="here-document"),
    ],
)
def test_a_command_that_reads_is_no_other_copy(command, body):
    """What only looks like another copy is text of a command that reads:
    the formats are told of a text the POSIX reading refuses, no other."""
    [request], warnings = parse_curl(command)
    assert (request.body, warnings) == (body, [])


@pytest.mark.parametrize(
    ("command", "body"),
    [
        pytest.param('curl -d "`cat body.json`" https://x.test/a', "`cat body.json`", id="substitution-as-a-value"),
        pytest.param("curl https://x.test/a -d `date`", "`date`", id="substitution-ending-the-text"),
        # A ` alone is refused where curl takes a URL, not as a value.
        pytest.param("curl -d ` https://x.test/a", "`", id="backtick-as-a-value"),
        pytest.param("curl https://x.test/a -d `", "`", id="backtick-as-the-last-value"),
    ],
)
def test_a_backtick_in_a_command_that_reads_is_text(command, body):
    """A POSIX shell's command substitution in backticks is not run: it is
    imported as written, and so is a backtick alone that is a value. Only
    where curl takes a URL is a backtick alone refused."""
    [request], _ = parse_curl(command)
    assert (request.url, request.body) == ("https://x.test/a", TextData(body))


@pytest.mark.parametrize(
    ("command", "url"),
    [
        pytest.param('curl "https://x.test/a?ts=$(date +%s)"', "https://x.test/a?ts=$(date +%s)", id="query"),
        pytest.param('curl "https://x.test/$(cat id.txt)/a"', "https://x.test/$(cat id.txt)/a", id="path"),
        pytest.param('curl "https://x.test/a?x=$((1 + 2))"', "https://x.test/a?x=$((1 + 2))", id="arithmetic"),
        pytest.param('curl "https://x.test/$(( $(date +%s) - 3600 ))/$(date +%s)"', "https://x.test/$(( $(date +%s) - 3600 ))/$(date +%s)", id="nested-and-another"),
        # Where one ends is the shell's to tell: a parenthesis can be quoted.
        pytest.param("curl \"https://x.test/$(sed 's/.*(//' v.txt)/a\"", "https://x.test/$(sed 's/.*(//' v.txt)/a", id="unpaired-parenthesis"),
        pytest.param('curl "https://x.test/`date +%s`"', "https://x.test/`date +%s`", id="backticks"),
        pytest.param('curl "https://x.test/`echo \\`date +%s\\``"', "https://x.test/`echo `date +%s``", id="nested-backticks"),
        pytest.param('curl -g "https://x.test/a?q=${Q// /%20}"', "https://x.test/a?q=${Q// /%20}", id="parameter-expansion"),
        # Without -g the braces are read as curl's own, as in any such URL.
        pytest.param('curl "https://x.test/${ID:?set ID first}"', "https://x.test/$ID:?set ID first", id="parameter-expansion-globbed"),
        # A line break or a tab, which a URL's reader would drop, is a space.
        pytest.param('curl "https://x.test/$(\n\tdate +%s\n)"', "https://x.test/$(  date +%s )", id="on-lines-of-its-own"),
    ],
)
def test_a_blank_from_a_shell_expansion_on_is_no_reason_to_refuse_a_url(command, url):
    """It can be the shell's, which puts the expansion's value there: curl
    sees none of it. The URL is imported unexpanded, as any other is."""
    [request], _ = parse_curl(command)
    assert request.url == url


@pytest.mark.parametrize(
    ("url", "message"),
    [
        pytest.param("https://x.test/a b?ts=$(date +%s)", _A_SPACE, id="space-before-one"),
        pytest.param("https:/ /alice:pw@x.test/$(date +%s)", _A_SPACE, id="space-in-the-scheme"),
        pytest.param("https:/\t/alice:pw@x.test/$(date +%s)", _A_CONTROL_CHARACTER.format("\t"), id="tab-before-one"),
        pytest.param("https://x.test/$ID/a b", _A_SPACE, id="variable"),
        pytest.param("https://x.test/a(b c)", _A_SPACE, id="parentheses"),
        pytest.param("https://x.test/$(date +%s)\x00", _A_CONTROL_CHARACTER.format("\x00"), id="control-character-no-shell-gives"),
    ],
)
def test_a_url_is_refused_for_a_blank_that_is_its_own(url, message):
    """One before any expansion that could hold it, and a control character
    that is no blank wherever it is."""
    with pytest.raises(ImportSourceError) as excinfo:
        parse_curl_words(["curl", url])
    assert str(excinfo.value) == message


def test_credentials_of_a_url_that_hold_a_line_break_are_left_out_beside_ntlm():
    """The warning said so while the scenario had them as Basic: the URL
    was searched for them as its reader gave them, less the line breaks."""
    [request], warnings = parse_curl('curl --ntlm "https://alice:$(\n  pass show api\n)@x.test/a"')
    assert request.url == "https://x.test/a"
    assert warnings[-1].startswith("Left out the URL's credentials")


# --- the options ---

_FORM = [("Content-Type", "application/x-www-form-urlencoded")]
_JSON = [("Content-Type", "application/json"), ("Accept", "application/json")]


@pytest.mark.parametrize(
    ("command", "fields"),
    [
        pytest.param("curl https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, id="url"),
        pytest.param("curl --url https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, id="--url"),
        # curl's default scheme, and the fragment curl never sends.
        pytest.param("curl x.test/a#frag", {"method": "GET", "url": "http://x.test/a"}, id="bare-host"),
        # ... before a URL in its path, its query or its fragment, which
        # is no scheme of the word's: curl requests each.
        pytest.param("curl x.test/a/https://b", {"method": "GET", "url": "http://x.test/a/https://b"}, id="bare-host-before-a-url-in-the-path"),
        pytest.param("curl 'x.test/a?next=https://b'", {"method": "GET", "url": "http://x.test/a?next=https://b"}, id="bare-host-before-a-url-in-the-query"),
        pytest.param("curl 'x.test?next=https://b'", {"method": "GET", "url": "http://x.test?next=https://b"}, id="bare-host-before-a-url-for-the-query"),
        pytest.param("curl 'x.test#https://b'", {"method": "GET", "url": "http://x.test"}, id="bare-host-before-a-url-for-the-fragment"),
        # A name that starts with a digit is no scheme: an address with an
        # empty port, read as any host with one.
        pytest.param("curl 127.0.0.1:/a", {"method": "GET", "url": "http://127.0.0.1:/a"}, id="bare-address-before-a-colon-and-a-slash"),
        # A single command may leave out its name.
        pytest.param("-X DELETE https://x.test/a", {"method": "DELETE", "url": "https://x.test/a"}, id="without-curl"),
        pytest.param("curl -X patch https://x.test/a", {"method": "PATCH", "url": "https://x.test/a"}, id="-X"),
        pytest.param("curl -XPUT https://x.test/a", {"method": "PUT", "url": "https://x.test/a"}, id="-X-attached"),
        pytest.param("curl --request OPTIONS https://x.test/a", {"method": "OPTIONS", "url": "https://x.test/a"}, id="--request"),
        pytest.param("curl -I https://x.test/a", {"method": "HEAD", "url": "https://x.test/a"}, id="-I"),
        pytest.param("curl --head https://x.test/a", {"method": "HEAD", "url": "https://x.test/a"}, id="--head"),
        pytest.param(
            "curl -H 'Accept: text/html' -H 'X-Empty;' --header 'X-Two:  b ' https://x.test/a",
            {"method": "GET", "url": "https://x.test/a", "headers": [("Accept", "text/html"), ("X-Empty", ""), ("X-Two", "b")]},
            id="-H",
        ),
        pytest.param("curl -d 'a=1' -d 'b=2' https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("a=1&b=2")}, id="-d"),
        pytest.param("curl --data a=1 https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("a=1")}, id="--data"),
        pytest.param("curl --data-ascii a=1 https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("a=1")}, id="--data-ascii"),
        pytest.param("curl --data-raw @literal https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("@literal")}, id="--data-raw"),
        # The word after an option taking a value is its value, as curl reads
        # it, spelled as curl's request separator too.
        pytest.param("curl --data-raw -: https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("-:")}, id="value-spelled--:"),
        pytest.param(
            "curl --data-raw --next https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("--next")}, id="value-spelled---next"
        ),
        pytest.param(
            "curl -A --next https://x.test/a", {"method": "GET", "url": "https://x.test/a", "headers": [("User-Agent", "--next")]}, id="short-option-value-spelled---next"
        ),
        pytest.param(
            "curl --data-binary @body.bin https://x.test/a", {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": FileData("body.bin")}, id="--data-binary-file"
        ),
        # curl's encoding: the content encoded, `+` for a space, the name as given.
        pytest.param(
            "curl --data-urlencode 'q=a b&c' --data-urlencode '=x y' --data-urlencode 'plain text' https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("q=a+b%26c&x+y&plain+text")},
            id="--data-urlencode",
        ),
        pytest.param(
            "curl --json '{\"a\":1}' --json '{\"b\":2}' https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _JSON, "body": TextData('{"a":1}{"b":2}')},
            id="--json",
        ),
        # Mixed, as curl sends them: no & before a --json piece, one before
        # any other, and JSON's headers as soon as one --json gives data.
        pytest.param(
            "curl -d a=1 --json '{\"b\":2}' https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _JSON, "body": TextData('a=1{"b":2}')},
            id="-d-then---json",
        ),
        pytest.param(
            "curl --json '{\"b\":2}' -d a=1 https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _JSON, "body": TextData('{"b":2}&a=1')},
            id="--json-then--d",
        ),
        # -G moves the data to the query, and curl sends --json's headers all
        # the same; a header the command gives or removes still wins.
        pytest.param("curl -G --json '{\"b\":2}' https://x.test/a", {"method": "GET", "url": 'https://x.test/a?{"b":2}', "headers": _JSON}, id="-G---json"),
        pytest.param(
            "curl -G -d a=1 --json '{\"b\":2}' https://x.test/a",
            {"method": "GET", "url": 'https://x.test/a?a=1{"b":2}', "headers": _JSON},
            id="-G--d-then---json",
        ),
        pytest.param(
            "curl -G --json '{\"b\":2}' -H 'Accept:' https://x.test/a",
            {"method": "GET", "url": 'https://x.test/a?{"b":2}', "headers": [("Content-Type", "application/json")]},
            id="-G---json-accept-removed",
        ),
        # A header the command gives wins over curl's own.
        pytest.param(
            "curl -H 'Content-Type: text/plain' -d hi https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": [("Content-Type", "text/plain")], "body": TextData("hi")},
            id="-d-typed",
        ),
        # `Name:` removes a header curl writes itself.
        pytest.param("curl -H 'Content-Type:' -d hi https://x.test/a", {"method": "POST", "url": "https://x.test/a", "body": TextData("hi")}, id="-d-untyped"),
        pytest.param(
            "curl -F 'title=Hi' -F 'doc=@a.txt;type=text/plain;filename=b.txt' -F 'note=<n.txt' -F 'kind=x;type=text/x' -F 'q=\"a;\\\"b\"' --form-string 'raw=@x' https://x.test/a",
            {
                "method": "POST",
                "url": "https://x.test/a",
                "body": PartsData(
                    (
                        Part("title", value="Hi"),
                        Part("doc", path="a.txt", filename="b.txt", content_type="text/plain"),
                        Part("note", path="n.txt", filename=""),
                        Part("kind", value="x", content_type="text/x"),
                        Part("q", value='a;"b'),
                        Part("raw", value="@x"),
                    )
                ),
            },
            id="-F",
        ),
        pytest.param("curl -G -d a=1 --data-urlencode 'b=c d' 'https://x.test/a?z=0'", {"method": "GET", "url": "https://x.test/a?z=0&a=1&b=c+d"}, id="-G"),
        pytest.param("curl --get -d a=1 https://x.test/a", {"method": "GET", "url": "https://x.test/a?a=1"}, id="--get"),
        pytest.param(
            "curl --url-query 'q=1 2' --url-query '+raw=%41' --url-query plain https://x.test/a", {"method": "GET", "url": "https://x.test/a?q=1+2&raw=%41&plain"}, id="--url-query"
        ),
        pytest.param("curl -u 'ann:pw:1' https://x.test/a", {"method": "GET", "url": "https://x.test/a", "user": ("ann", "pw:1")}, id="-u"),
        # Without a password curl asks for one.
        pytest.param("curl --user ann https://x.test/a", {"method": "GET", "url": "https://x.test/a", "user": ("ann", None)}, id="--user-no-password"),
        pytest.param("curl --digest -u ann:pw https://x.test/a", {"method": "GET", "url": "https://x.test/a", "user": ("ann", "pw"), "digest": True}, id="--digest"),
        pytest.param("curl --digest --basic -u ann:pw https://x.test/a", {"method": "GET", "url": "https://x.test/a", "user": ("ann", "pw")}, id="--basic"),
        pytest.param("curl --oauth2-bearer tok https://x.test/a", {"method": "GET", "url": "https://x.test/a", "bearer": "tok"}, id="--oauth2-bearer"),
        pytest.param("curl -A 'Agent/1' https://x.test/a", {"method": "GET", "url": "https://x.test/a", "headers": [("User-Agent", "Agent/1")]}, id="-A"),
        pytest.param("curl --user-agent A -H 'User-Agent: B' https://x.test/a", {"method": "GET", "url": "https://x.test/a", "headers": [("User-Agent", "B")]}, id="-A-overridden"),
        # An empty one removes curl's own, which is not written anyway.
        pytest.param("curl -A A -A '' https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, id="-A-empty"),
        pytest.param("curl -e 'https://ref.test/;auto' https://x.test/a", {"method": "GET", "url": "https://x.test/a", "headers": [("Referer", "https://ref.test/")]}, id="-e"),
        pytest.param("curl --referer r https://x.test/a", {"method": "GET", "url": "https://x.test/a", "headers": [("Referer", "r")]}, id="--referer"),
        pytest.param("curl -b 'a=1; b=2' --cookie c=3 https://x.test/a", {"method": "GET", "url": "https://x.test/a", "cookies": [("a", "1"), ("b", "2"), ("c", "3")]}, id="-b"),
        pytest.param("curl -L https://x.test/a", {"method": "GET", "url": "https://x.test/a", "follow_redirects": True}, id="-L"),
        pytest.param("curl --location https://x.test/a", {"method": "GET", "url": "https://x.test/a", "follow_redirects": True}, id="--location"),
        pytest.param("curl -k https://x.test/a", {"method": "GET", "url": "https://x.test/a", "verify_tls": False}, id="-k"),
        pytest.param("curl --insecure https://x.test/a", {"method": "GET", "url": "https://x.test/a", "verify_tls": False}, id="--insecure"),
        pytest.param("curl -m 2.5 https://x.test/a", {"method": "GET", "url": "https://x.test/a", "timeout": 2.5}, id="-m"),
        pytest.param("curl --max-time 3 https://x.test/a", {"method": "GET", "url": "https://x.test/a", "timeout": 3.0}, id="--max-time"),
        # Clustered short options, the last one taking a value.
        pytest.param("curl -sSLkXPOST https://x.test/a", {"method": "POST", "url": "https://x.test/a", "follow_redirects": True, "verify_tls": False}, id="cluster"),
        # Output, progress and protocol options change nothing a scenario says.
        pytest.param(
            "curl -s -S -v -i -f -# -N -g -0 --compressed --http2 --http1.1 --globoff --fail-with-body --no-progress-meter -O -w '%{http_code}' -D h.txt --trace t.txt https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            id="ignored",
        ),
    ],
)
def test_options(command, fields):
    assert _one(command) == (fields, [])


def test_one_request_per_url_and_per_next():
    """curl sends each URL with the same options, and after ``--next`` starts
    over with options of its own."""
    requests, warnings = parse_curl("curl -H 'X: 1' https://x.test/a https://x.test/b --next -d a=1 https://x.test/c")
    assert [(request.method, request.url, request.headers) for request in requests] == [
        ("GET", "https://x.test/a", [("X", "1")]),
        ("GET", "https://x.test/b", [("X", "1")]),
        ("POST", "https://x.test/c", _FORM),
    ]
    assert warnings == []


_LEFT_OUT_AFTER_NEXT = "after the -: in {}: curl starts the next request at the -: and reads no more of that word"


@pytest.mark.parametrize(
    ("command", "fields", "warnings"),
    [
        # The options before it are the first request's, those after it the next's.
        pytest.param(
            "curl https://x.test/a -L: -X POST https://x.test/b",
            [{"method": "GET", "url": "https://x.test/a", "follow_redirects": True}, {"method": "POST", "url": "https://x.test/b"}],
            [],
            id="ends-the-request",
        ),
        pytest.param(
            "curl https://x.test/a -k: https://x.test/b",
            [{"method": "GET", "url": "https://x.test/a", "verify_tls": False}, {"method": "GET", "url": "https://x.test/b"}],
            [],
            id="letters-before-it",
        ),
        # curl reads no more of the word: these set nothing for either request.
        pytest.param(
            "curl https://x.test/a -:k https://x.test/b",
            [{"method": "GET", "url": "https://x.test/a"}, {"method": "GET", "url": "https://x.test/b"}],
            [f"Ignored 'k' {_LEFT_OUT_AFTER_NEXT.format('-:k')}"],
            id="letters-after-it",
        ),
        pytest.param(
            "curl https://x.test/a -:XPOST https://x.test/b",
            [{"method": "GET", "url": "https://x.test/a"}, {"method": "GET", "url": "https://x.test/b"}],
            [f"Ignored 'XPOST' {_LEFT_OUT_AFTER_NEXT.format('-:XPOST')}"],
            id="value-after-it",
        ),
    ],
)
def test_next_in_a_cluster(command, fields, warnings):
    """``-:`` is ``--next`` as a letter, which curl reads in a cluster too:
    it ends the request there. It was dropped without a word, merging the
    two requests into one group: both sent with every option of both."""
    requests, given = parse_curl(command)
    assert ([_fields(request) for request in requests], given) == (fields, warnings)


@pytest.mark.parametrize(
    ("command", "fields", "warnings"),
    [
        # Named, never silently dropped: a curl option the import does not
        # map (its value skipped as curl reads it, not taken for a URL) and
        # what curl does not have.
        pytest.param(
            "curl --retry 3 -x http://proxy:3128 --cacert ca.pem --ntlm -4 -z yesterday --frobnicate -Wq https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            ["Ignored the curl options the import does not map: --retry, -x, --cacert, --ntlm, -4, -z", "Ignored what is not a curl option: --frobnicate, -Wq"],
            id="unmapped-and-unknown",
        ),
        # httpx collapses a path's dot segments, which --path-as-is keeps.
        pytest.param(
            "curl --path-as-is https://x.test/a/../b",
            {"method": "GET", "url": "https://x.test/a/../b"},
            ["Ignored the curl options the import does not map: --path-as-is"],
            id="path-as-is",
        ),
        # curl sends a Cookie header given with -H in place of -b's cookies
        # (and none when -H removes it).
        pytest.param(
            "curl -b a=1 -H 'Cookie: c=3' https://x.test/a",
            {"method": "GET", "url": "https://x.test/a", "headers": [("Cookie", "c=3")]},
            ["Left out the -b cookies: curl sends the Cookie header given with -H in their place"],
            id="cookie-header-over-b",
        ),
        pytest.param(
            "curl -b a=1 -H 'Cookie:' https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            ["Left out the -b cookies: curl sends the Cookie header given with -H in their place"],
            id="cookie-header-removed",
        ),
        # curl never takes `--name=value`.
        pytest.param("curl --request=POST https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored what is not a curl option: --request=POST"], id="equals-form"),
        pytest.param(
            "curl -b cookies.txt https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            ["Left out -b 'cookies.txt', a cookie file: add its cookies to the scenario"],
            id="cookie-file",
        ),
        pytest.param(
            "curl -H @headers.txt https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            ["Left out -H '@headers.txt', which reads headers from a file: add them to the scenario"],
            id="header-file",
        ),
        pytest.param(
            "curl -H 'not a header' https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Left out -H 'not a header', which is no header"], id="not-a-header"
        ),
        pytest.param(
            "curl --data-urlencode 'a@file.txt' -d b=1 https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("b=1")},
            ["Left out --data-urlencode 'a@file.txt', which reads a file: add its content to the scenario"],
            id="urlencode-file",
        ),
        pytest.param(
            "curl -d @a.txt -d b=1 https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": TextData("b=1")},
            ["Left out the data read from a.txt: add it to the scenario"],
            id="file-beside-data",
        ),
        pytest.param(
            "curl -d @- https://x.test/a",
            {"method": "POST", "url": "https://x.test/a"},
            ["Left out the data read from standard input (@-): add it to the scenario"],
            id="stdin-data",
        ),
        # curl sends --json's headers whatever the data: on a request whose
        # data the import leaves out, as on one with -G.
        pytest.param(
            "curl --json @- https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _JSON},
            ["Left out the data read from standard input (@-): add it to the scenario"],
            id="stdin-json",
        ),
        pytest.param(
            "curl --json @a.json --json @b.json https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _JSON, "body": TextData("")},
            ["Left out the data read from a.json, b.json: add it to the scenario"],
            id="json-files",
        ),
        pytest.param(
            "curl -F noequals https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Left out the form part 'noequals', which is no name=content"], id="form-no-name"
        ),
        pytest.param(
            "curl -F 'f=@a.txt;encoder=base64' https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "body": PartsData((Part("f", path="a.txt"),))},
            ["Ignored the ;encoder= of form part 'f'"],
            id="form-param",
        ),
        pytest.param(
            "curl -F a=1 -d b=2 https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "body": PartsData((Part("a", value="1"),))},
            ["Left out the -d data beside the -F form parts, which curl refuses to send together"],
            id="form-and-data",
        ),
        # --json's data is left out the same way, and its headers with it:
        # they would call the form parts JSON.
        pytest.param(
            "curl -F a=1 --json '{\"b\":2}' https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "body": PartsData((Part("a", value="1"),))},
            ["Left out the -d data beside the -F form parts, which curl refuses to send together"],
            id="form-and-json",
        ),
        pytest.param(
            "curl -m soon https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored --max-time 'soon', which is no number of seconds"], id="bad-max-time"
        ),
        # No timeout a client can have: infinity (which JSON cannot hold), a
        # negative number, and curl's 0, no limit, for which it has no setting.
        pytest.param("curl -m inf https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored --max-time 'inf', which is no number of seconds"], id="-m-inf"),
        pytest.param("curl -m -1 https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored --max-time '-1', which is no number of seconds"], id="-m-negative"),
        pytest.param(
            "curl -m 0 https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            ["Ignored --max-time 0, curl's no limit, which a scenario has no setting for: the client's timeout applies (30 seconds by default)"],
            id="-m-0",
        ),
        # curl's -o, which reads as import's own given after the command.
        pytest.param(
            "curl -o out.json --output o2.json -so o3.json https://x.test/a",
            {"method": "GET", "url": "https://x.test/a"},
            [
                "Ignored -o 'out.json', the file curl writes its answer to: to write the scenario to a file, give import's -o before the command",
                "Ignored --output 'o2.json', the file curl writes its answer to: to write the scenario to a file, give import's -o before the command",
                "Ignored -o 'o3.json', the file curl writes its answer to: to write the scenario to a file, give import's -o before the command",
            ],
            id="-o",
        ),
        # What comes before curl: a prompt, sudo, a variable for curl's
        # environment, what runs curl with options of its own. Not taken for
        # URLs (curl's default scheme would make them http://$/ and
        # http://sudo/), nor its options for curl's (sudo's -E would take
        # the word curl for curl's -E value).
        pytest.param("$ curl https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored what comes before curl: $"], id="prompt"),
        pytest.param(
            "TOKEN=abc sudo /usr/bin/curl https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored what comes before curl: TOKEN=abc sudo"], id="prefix-words"
        ),
        pytest.param("sudo -E curl https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored what comes before curl: sudo -E"], id="runner-option"),
        pytest.param("watch -n 1 curl https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored what comes before curl: watch -n 1"], id="runner-option-value"),
        pytest.param("time -p ./curl https://x.test/a", {"method": "GET", "url": "https://x.test/a"}, ["Ignored what comes before curl: time -p"], id="runner-curl-path"),
        # Without its name, a command starting with an option or a URL is
        # curl's: a curl among its words is a value, and a URL ending in
        # /curl a URL.
        pytest.param("-A curl https://x.test/a", {"method": "GET", "url": "https://x.test/a", "headers": [("User-Agent", "curl")]}, [], id="nameless-curl-value"),
        pytest.param("https://x.test/bin/curl -I", {"method": "HEAD", "url": "https://x.test/bin/curl"}, [], id="nameless-url-first"),
        # Read here without a directory to read it from, -d @file is the
        # file's, sent as it is, where curl strips its line breaks.
        pytest.param(
            "curl -d @data.txt https://x.test/a",
            {"method": "POST", "url": "https://x.test/a", "headers": _FORM, "body": FileData("data.txt")},
            ["curl sends data.txt with its line breaks removed, but it is not read here: the scenario sends the file as it is"],
            id="-d-file",
        ),
    ],
)
def test_what_is_not_imported_is_named(command, fields, warnings):
    assert _one(command) == (fields, warnings)


_NOT_BASIC = (
    "Left out {}, which curl does not send as Basic authentication up front with {}: "
    "add the auth the server takes to the scenario, a user function for a scheme other than basic and digest"
)
_ALICE = {"basic": {"username": "alice", "password": "{{ api_password }}"}}
_BOB = {"basic": {"username": "bob", "password": "{{ api_password }}"}}


@pytest.mark.parametrize(
    ("command", "requests", "warnings"),
    [
        pytest.param("curl --ntlm -u alice:pw https://x.test/a", [{"url": "/a"}], ["--ntlm", _NOT_BASIC.format("the -u credentials", "--ntlm")], id="--ntlm"),
        pytest.param("curl --ntlm-wb -u alice:pw https://x.test/a", [{"url": "/a"}], ["--ntlm-wb", _NOT_BASIC.format("the -u credentials", "--ntlm-wb")], id="--ntlm-wb"),
        pytest.param("curl -u : --negotiate https://x.test/a", [{"url": "/a"}], ["--negotiate", _NOT_BASIC.format("the -u credentials", "--negotiate")], id="--negotiate"),
        pytest.param("curl --anyauth --user alice https://x.test/a", [{"url": "/a"}], ["--anyauth", _NOT_BASIC.format("the -u credentials", "--anyauth")], id="--anyauth"),
        # The option's value is skipped, and the key pair signs the request.
        pytest.param(
            "curl --aws-sigv4 aws:amz:us-east-1:s3 -u AKIAEXAMPLE:secretkey https://x.test/a",
            [{"url": "/a"}],
            ["--aws-sigv4", _NOT_BASIC.format("the -u credentials", "--aws-sigv4")],
            id="--aws-sigv4",
        ),
        # Beside --basic or --digest too: curl then sends none until the
        # server has said which of them it takes.
        pytest.param("curl --ntlm --basic -u alice:pw https://x.test/a", [{"url": "/a"}], ["--ntlm", _NOT_BASIC.format("the -u credentials", "--ntlm")], id="--basic-beside-it"),
        pytest.param(
            "curl --digest -u alice:pw --negotiate --ntlm https://x.test/a",
            [{"url": "/a"}],
            ["--negotiate, --ntlm", _NOT_BASIC.format("the -u credentials", "--negotiate, --ntlm")],
            id="--digest-beside-two",
        ),
        # A URL's credentials are sent as -u's are.
        pytest.param(
            "curl --ntlm https://alice:pw@x.test/a https://x.test/b",
            [{"url": "/a"}, {"url": "/b"}],
            ["--ntlm", _NOT_BASIC.format("the URL's credentials", "--ntlm")],
            id="url-credentials",
        ),
        # ... and left out beside a -u, which curl sends in their place:
        # they would be the scenario's Basic auth.
        pytest.param(
            "curl --ntlm -u alice:pw https://bob:pw2@x.test/a", [{"url": "/a"}], ["--ntlm", _NOT_BASIC.format("the -u credentials", "--ntlm")], id="url-credentials-beside--u"
        ),
        # The option is its own request's: the next one's -u is Basic.
        pytest.param(
            "curl --ntlm -u alice:pw https://x.test/a --next -u bob:pw https://x.test/b",
            [{"url": "/a"}, {"url": "/b", "auth": _BOB}],
            ["--ntlm", _NOT_BASIC.format("the -u credentials", "--ntlm")],
            id="its-own-request",
        ),
        # The proxy's options say how curl authenticates to the proxy: -u's
        # credentials are the server's, sent as Basic.
        pytest.param(
            "curl --proxy-ntlm --proxy-anyauth --proxy-negotiate --proxy-digest --proxy-basic -U p:q -x http://proxy:3128 -u alice:pw https://x.test/a",
            [{"url": "/a", "auth": _ALICE}],
            ["--proxy-ntlm, --proxy-anyauth, --proxy-negotiate, --proxy-digest, --proxy-basic, -U, -x"],
            id="proxy-options",
        ),
    ],
)
def test_credentials_curl_does_not_send_as_basic_are_left_out(command, requests, warnings):
    """With ``--ntlm``, ``--negotiate``, ``--anyauth`` or ``--aws-sigv4``,
    none of which the import maps, curl sends ``-u``'s credentials by that
    scheme, by the one the server asks for, or signs the request with them:
    never as Basic up front. They were written as the ``basic`` auth all the
    same, a request curl does not send, and one that puts the password on
    the wire where NTLM does not.

    The warning says "up front": to a server that asks for Basic, curl with
    ``--anyauth`` (or ``--ntlm --basic``) does send them as Basic, in answer
    to its challenge."""
    recorded, found = parse_curl(command)
    stages = build_scenario(recorded, description="credentials").scenario["stages"]
    ignored, *left_out = warnings
    assert ([stage["request"] for stage in stages], found) == (requests, [f"Ignored the curl options the import does not map: {ignored}", *left_out])


_URL_CREDENTIALS = [_NOT_BASIC.format("the URL's credentials", "--ntlm")]


@pytest.mark.parametrize(
    ("url", "imported", "warnings"),
    [
        pytest.param("https://alice:pw@x.test/a", "https://x.test/a", _URL_CREDENTIALS, id="credentials"),
        pytest.param("alice:pw@x.test/a", "http://x.test/a", _URL_CREDENTIALS, id="without-a-scheme"),
        pytest.param("alice:pw@x.test/a?next=http://b@c", "http://x.test/a?next=http://b@c", _URL_CREDENTIALS, id="without-a-scheme-before-a-url-in-the-query"),
        # A scheme's name with no slash after it is the user's, as curl has it.
        pytest.param("https:alice:pw@x.test/a?next=https://b", "http://x.test/a?next=https://b", _URL_CREDENTIALS, id="a-scheme-name-and-no-slash"),
        # One to three slashes after the scheme, as curl takes them.
        pytest.param("https:/alice:pw@x.test/a", "https://x.test/a", _URL_CREDENTIALS, id="one-slash"),
        pytest.param("HTTPS:///alice:pw@x.test/a?next=http://b@c", "HTTPS://x.test/a?next=http://b@c", _URL_CREDENTIALS, id="three-slashes"),
        # The credentials end at the host's last @: one in them is theirs,
        # and one in the path or the query stays.
        pytest.param("https://al@ice:p@w@x.test/a", "https://x.test/a", _URL_CREDENTIALS, id="at-in-the-credentials"),
        pytest.param("https://alice:pw@x.test/a@b//c@d?e=f@g#h@i", "https://x.test/a@b//c@d?e=f@g", _URL_CREDENTIALS, id="at-in-the-path-and-query"),
        pytest.param("https://alice:pw@[::1]:8443/a@b", "https://[::1]:8443/a@b", _URL_CREDENTIALS, id="ipv6-host"),
        pytest.param("https://a@x.test/b//a@c?d=//a@e", "https://x.test/b//a@c?d=//a@e", _URL_CREDENTIALS, id="the-same-text-after-the-host"),
        pytest.param("https://alice:pw@x.test", "https://x.test", _URL_CREDENTIALS, id="no-path"),
        # No credentials: nothing is left out, whatever the URL holds.
        pytest.param("https://x.test/a//b@c?d=e@f", "https://x.test/a//b@c?d=e@f", [], id="none-but-an-at-in-the-path"),
        pytest.param("https://[::1]/a@b", "https://[::1]/a@b", [], id="none-on-an-ipv6-host"),
    ],
)
def test_url_credentials_left_out_are_out_of_the_url(url, imported, warnings):
    """The credentials of a URL beside ``--ntlm`` and its like are left out
    of the URL the scenario is built of, and nothing else of it is.

    The URL's scheme is found as curl finds it, by its name, colon and one
    to three slashes. It was looked for as a ``://``: ``https:/alice:pw@host``,
    which curl requests with the credentials, was taken for a host named
    ``https:`` and the rest for its path, the password written into the
    scenario's ``url`` and its stage's name."""
    requests, found = parse_curl_words(["curl", "--ntlm", "-g", url])
    assert ([request.url for request in requests], found) == ([imported], ["Ignored the curl options the import does not map: --ntlm", *warnings])
    [stage] = build_scenario(requests, description="credentials").scenario["stages"]
    assert "auth" not in stage["request"]


@pytest.mark.parametrize(
    ("url", "message"),
    [
        # Between the scheme's slashes: the URL was read as a host named
        # https: and its path, credentials and all.
        pytest.param("https:/\t/alice:pw@x.test/a", _A_CONTROL_CHARACTER.format("\t"), id="tab-in-the-scheme"),
        pytest.param("ht\ttps:/\n/alice:pw@x.test/a", _A_CONTROL_CHARACTER.format("\t"), id="tab-and-line-break-in-the-scheme"),
        pytest.param("https:/ /alice:pw@x.test/a", _A_SPACE, id="space-in-the-scheme"),
        pytest.param("https://al\tice:pw@x.test/a", _A_CONTROL_CHARACTER.format("\t"), id="tab-in-the-user"),
        pytest.param("https://alice:p\r\nw@x.test/a", _A_CONTROL_CHARACTER.format("\r"), id="line-break-in-the-password"),
        pytest.param("alice:pw\t@x.test/a", _A_CONTROL_CHARACTER.format("\t"), id="tab-without-a-scheme"),
        pytest.param(" https:/alice:pw@x.test/a", _A_SPACE, id="space-before-the-scheme"),
        pytest.param("\x0bhttps:/alice:pw@x.test/a", _A_CONTROL_CHARACTER.format("\x0b"), id="control-character-before-the-scheme"),
        pytest.param("https://alice:pw@x.test/a\x7f", _A_CONTROL_CHARACTER.format("\x7f"), id="delete-ending-the-url"),
        pytest.param("https://alice:pw@x.test/a\x00", _A_CONTROL_CHARACTER.format("\x00"), id="nul"),
        # Every control character, not those that are white space alone.
        pytest.param("https://alice:pw@x.test/a\x01b", _A_CONTROL_CHARACTER.format("\x01"), id="the-first-control-character"),
        pytest.param("https://alice:pw@x.test/a\x0cb", _A_CONTROL_CHARACTER.format("\x0c"), id="form-feed"),
        pytest.param("https://alice:pw@x.test/a\x1fb", _A_CONTROL_CHARACTER.format("\x1f"), id="the-last-control-character"),
    ],
)
def test_a_url_curl_refuses_as_malformed_is_refused(url, message):
    """curl requests no URL that holds a control character or a space. The
    import read them: a URL parser drops a tab and a line break wherever
    they are, and what is before the URL, so a ``://`` with one inside it
    was not seen, ``http://`` was put before the word, and the password of
    ``https:/<tab>/alice:pw@host`` was written into the scenario's ``url``
    and its stage's name, beside ``--ntlm`` with no warning of credentials
    left out."""
    with pytest.raises(ImportSourceError) as excinfo:
        parse_curl_words(["curl", "--ntlm", "-g", url])
    assert str(excinfo.value) == message


@pytest.mark.parametrize("url", ["https://x.test/a\xa0b", "https://x.test/a\x85b", "https://x.test/a\u2028b"], ids=["no-break-space", "next-line", "line-separator"])
def test_a_url_holding_white_space_outside_ascii_is_read(url):
    """curl refuses a URL for a space and the control characters of ASCII,
    no other white space: one holding a no-break space is requested, the
    character percent-encoded. The import reads it as written."""
    [request], warnings = parse_curl_words(["curl", url])
    assert (request.url, warnings) == (url, [])


@pytest.mark.parametrize("url", ["https:/alice:S3CRET@x.test/a", "https://alice:S3CRET@x.test/a", "https:///alice:S3CRET@x.test/a", "alice:S3CRET@x.test/a"])
def test_url_credentials_are_the_auth_however_the_scheme_is_written(url):
    """A URL's credentials are its request's ``basic`` auth, the password a
    placeholder, with one, two or three slashes after the scheme and with
    none: curl requests the same of each."""
    requests, warnings = parse_curl_words(["curl", url])
    scenario = build_scenario(requests, description="credentials").scenario
    scheme = "https" if url.startswith("https") else "http"
    assert (scenario["client"]["base_url"], scenario["stages"][0]["request"], warnings) == (f"{scheme}://x.test", {"url": "/a", "auth": _ALICE}, [])
    assert "S3CRET" not in json.dumps(scenario)


@pytest.mark.parametrize(
    ("url", "user", "stage"),
    [
        # With a URL in its query: read by that ://, the word was an https
        # URL whose path started with the user, the password written into
        # the stage's url beside another request's.
        pytest.param("https:alice:S3CRET@x.test/a?next=https://b", "https", {"url": "/a", "params": {"next": "https://b"}}, id="no-slash"),
        pytest.param("http:\\\\alice:S3CRET@x.test/a", "http", {"url": "/a"}, id="backslashes"),
    ],
)
def test_a_scheme_name_without_a_slash_is_the_user(url, user, stage):
    """A scheme is a name, a colon and a slash. A word that starts with a
    name and a colon alone, or with backslashes after them, has none: curl
    requests ``http://host`` with that name for the user, and what is
    between the colon and the ``@`` for the password."""
    requests, warnings = parse_curl_words(["curl", url])
    scenario = build_scenario(requests, description="credentials").scenario
    auth = {"basic": {"username": user, "password": "{{ api_password }}"}}
    assert (scenario["client"]["base_url"], scenario["stages"][0]["request"], warnings) == ("http://x.test", {**stage, "auth": auth}, [])
    assert "S3CRET" not in json.dumps(scenario)


def test_a_word_that_looks_like_no_url_is_named():
    """curl takes a word that is no option for a URL, http:// its default
    scheme: one without a dot or a port in its host, but localhost, is most
    likely no URL (an option's value the import does not know of, a word
    of another command), and a warning names it."""
    requests, warnings = parse_curl("curl -n 1 https://x.test/a x.test/b localhost/c localhost:8080/d '[::1]/e' api/f")
    assert [request.url for request in requests] == [
        "http://1",
        "https://x.test/a",
        "http://x.test/b",
        "http://localhost/c",
        "http://localhost:8080/d",
        "http://[::1]/e",
        "http://api/f",
    ]
    assert warnings == [
        "Ignored the curl options the import does not map: -n",
        "Imported '1' as the URL 'http://1', as curl reads a word that is no option: if it is no URL, remove it",
        "Imported 'api/f' as the URL 'http://api/f', as curl reads a word that is no option: if it is no URL, remove it",
    ]


# curl's short options (`curl --help all`), by whether they take a value, but
# -:, its --next (see `test_one_request_per_url_and_per_next` and
# `test_next_in_a_cluster`).
_SHORT_WITH_VALUE = "XHdFuAebmowDEKCcPxUQrYytzTh"
_SHORT_WITHOUT_VALUE = "GILkgsSviOJf#N0qaBjlMnpRVZ12346"


@pytest.mark.parametrize(
    ("letter", "takes_value"),
    [pytest.param(letter, letter in _SHORT_WITH_VALUE, id="hash" if letter == "#" else letter) for letter in _SHORT_WITH_VALUE + _SHORT_WITHOUT_VALUE],
)
def test_short_options_read_their_value_as_curl_does(letter, takes_value):
    """Every short option of curl's is known, mapped or not, and takes the
    word after it for its value where it has one; a flag leaves that word
    to be read as a URL."""
    requests, warnings = parse_curl_words(["curl", f"-{letter}", "word", "https://x.test/a"])
    assert [request.url for request in requests] == (["https://x.test/a"] if takes_value else ["http://word", "https://x.test/a"])
    assert not [warning for warning in warnings if warning.startswith("Ignored what is not a curl option")]


def test_prompts_before_several_commands():
    """Each of several commands may follow a prompt; a line that is no curl
    command, after one or not, is still refused."""
    requests, warnings = parse_curl("$ curl https://x.test/a\n$ curl https://x.test/b")
    assert [request.url for request in requests] == ["https://x.test/a", "https://x.test/b"]
    assert warnings == ["Ignored what comes before curl: $", "Ignored what comes before curl: $"]
    with pytest.raises(ImportSourceError, match=re.escape("Command 2 is not a curl command: '$ echo done'")):
        parse_curl("$ curl https://x.test/a\n$ echo done")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        # A curl with nothing after it is a word of another command, which
        # is then refused by its number, not read as curl without a URL.
        pytest.param("sudo apt-get install -y curl\ncurl https://x.test/a", "Command 1 is not a curl command: 'sudo apt-get install -y curl'", id="install-line"),
        pytest.param("which curl\ncurl https://x.test/a", "Command 1 is not a curl command: 'which curl'", id="which-line"),
        # A curl command among several that is refused is named by its number.
        pytest.param("curl https://x.test/a\ncurl -sS", "Command 2 ('curl -sS'): The curl command has no URL", id="numbered-error"),
        # Another shell's line continuation where curl takes a URL is named by
        # the error itself: its command, whose line holds the request's URL
        # (a key in its query, a password), is not quoted.
        pytest.param("curl 'https://x.test/a?api_key=s3cr3t' ^ -s\ncurl https://x.test/b", "Command 1: The curl command's URL '^' is no URL", id="caret-for-a-url"),
        pytest.param("curl https://x.test/a\ncurl https://alice:s3cr3t@x.test/b ` -s", "Command 2: The curl command's URL '`' is no URL", id="backtick-for-a-url"),
    ],
)
def test_several_commands_name_the_one_refused(text, message):
    with pytest.raises(ImportSourceError) as excinfo:
        parse_curl(text)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    ("text", "what", "shown"),
    [
        pytest.param(
            'curl "https://x.test/v1/orders?api_key=s3cr3t-k3y" ^\n  -H "accept: application/json" ^\n  -H "authorization: Bearer hdr-t0ken" ^\n  --compressed',
            _CMD,
            "^",
            id="cmd",
        ),
        pytest.param(
            'curl.exe "https://alice:s3cr3t-k3y@x.test/v1/orders" `\n  -H "authorization: Bearer hdr-t0ken" `\n  --compressed',
            _POWERSHELL,
            "`",
            id="powershell",
        ),
    ],
)
def test_a_continuation_refused_shows_nothing_of_its_command(text, what, shown):
    """An older "Copy as cURL (cmd)" and a ``curl.exe`` command for
    PowerShell are refused at their first line, for the ``^`` or the
    backtick that ends it, a word where curl takes a URL. A command refused
    among several is quoted, its first 60 characters: of these, the
    request's URL, with a key in its query or its password, which the
    import replaces by a placeholder in a command it reads. The cmd copy's
    was quoted so. This refusal names the word it is for, and quotes no
    command."""
    with pytest.raises(ImportSourceError) as excinfo:
        parse_curl(text)
    assert str(excinfo.value) == _OTHER_COPY.format("The text", what, f"Command 1: The curl command's URL {shown!r} is no URL")


def test_data_file_is_read_as_curl_sends_it(tmp_path):
    """curl strips the carriage returns, line feeds and NUL bytes of a file
    ``-d @file`` (``--data-ascii @file``) sends, which a body read from the
    file as the stage runs would keep: the file is read now, from where the
    command runs, and its content is the body, joined with other data as
    curl joins it. ``--data-binary`` and ``--json`` send a file as it is:
    that stays the file's."""
    (tmp_path / "form.txt").write_bytes(b"a=1&\r\nb=2\x00\n")
    (tmp_path / "raw.bin").write_bytes(b"x\ny")
    (tmp_path / "latin.txt").write_bytes(b"caf\xe9")

    def body(command: str) -> tuple[Any, list[str]]:
        [request], warnings = parse_curl(command, data_dir=tmp_path)
        return request.body, warnings

    assert body("curl -d @form.txt https://x.test/a") == (TextData("a=1&b=2"), [])
    assert body("curl --data-ascii @form.txt -d c=3 https://x.test/a") == (TextData("a=1&b=2&c=3"), [])
    assert body("curl --data-binary @raw.bin https://x.test/a") == (FileData("raw.bin"), [])
    assert body("curl --json @raw.bin https://x.test/a") == (FileData("raw.bin"), [])
    assert body("curl -d @missing.txt https://x.test/a") == (
        FileData("missing.txt"),
        ["curl sends missing.txt with its line breaks removed, but No such file or directory: the scenario sends the file as it is"],
    )
    assert body("curl -d @latin.txt https://x.test/a") == (
        FileData("latin.txt"),
        ["curl sends latin.txt with its line breaks removed, but it is not UTF-8 text: the scenario sends the file as it is"],
    )
    [request], _ = parse_curl("curl -G -d @form.txt https://x.test/a", data_dir=tmp_path)
    assert request.url == "https://x.test/a?a=1&b=2"


@pytest.mark.parametrize(
    ("command", "body", "warnings"),
    [
        # What a plain cat or echo writes into the pipe is what @- reads: a
        # file, read as -d @file reads it, or text.
        pytest.param("cat order.json | curl -X POST https://x.test/o -d @-", TextData('{"a": 1}'), [], id="cat-file"),
        pytest.param("cat order.json | curl --data-binary @- https://x.test/o", FileData("order.json"), [], id="cat-file-binary"),
        pytest.param("echo '{\"a\": 1}' | curl --json @- https://x.test/o", TextData('{"a": 1}\n'), [], id="echo"),
        pytest.param("echo -n a b | curl -d @- https://x.test/o", TextData("a b"), [], id="echo-n"),
        # cat alone writes its own standard input; a prompt may come first.
        pytest.param("cat <<'EOF' | curl -d @- https://x.test/o\na=1\nEOF", TextData("a=1"), [], id="cat-here-document"),
        pytest.param("$ cat order.json | curl -d @- https://x.test/o", TextData('{"a": 1}'), [], id="prompt-before-cat"),
        # Any other command's output is not known: named, and @- left out.
        pytest.param(
            "jq -c . order.json | curl -d @- https://x.test/o",
            None,
            ["Ignored the command piped into curl: jq -c . order.json", "Left out the data read from standard input (@-): add it to the scenario"],
            id="other-command",
        ),
        pytest.param(
            "cat a b | curl -d @- https://x.test/o",
            None,
            ["Ignored the command piped into curl: cat a b", "Left out the data read from standard input (@-): add it to the scenario"],
            id="cat-two-files",
        ),
        # Nor is it read when curl reads no standard input, or when its own
        # redirection gives it one.
        pytest.param(
            "cat order.json | curl https://x.test/o",
            None,
            ["Ignored the command piped into curl (cat order.json): the curl command reads no data from standard input (@-)"],
            id="cat-unread",
        ),
        pytest.param(
            "cat other.json | curl -d @- https://x.test/o < order.json", TextData('{"a": 1}'), ["Ignored the command piped into curl: cat other.json"], id="redirection-wins"
        ),
        # A here-document, a here-string: -d without their line breaks, as
        # curl sends it; --data-urlencode encodes the text whole.
        pytest.param("curl -d @- https://x.test/o <<'EOF'\n{\n  \"a\": 1\n}\nEOF", TextData('{  "a": 1}'), [], id="here-document"),
        pytest.param("curl --data-urlencode q@- https://x.test/o <<< 'a b'", TextData("q=a+b%0A"), [], id="here-string-urlencoded"),
        pytest.param(
            "curl https://x.test/o <<EOF\nx\nEOF",
            None,
            ["Ignored the here-document: the curl command reads no data from standard input (@-)"],
            id="here-document-unread",
        ),
        pytest.param(
            "curl -F f=@- https://x.test/o <<< x",
            None,
            ["Left out the form part 'f', which reads standard input: add it to the scenario"],
            id="form-part-from-stdin",
        ),
        # What curl's output goes to is not the request's.
        pytest.param(
            "curl https://x.test/o 2>/dev/null | jq . > out.json",
            None,
            ["Ignored the redirections of the curl command: 2>/dev/null", "Ignored what curl's output is piped to: jq . > out.json"],
            id="output",
        ),
    ],
)
def test_standard_input_and_pipelines(command, body, warnings, tmp_path):
    """The curl command of a pipeline is the one named curl; what ``@-``
    reads is its standard input, where the text says what that is."""
    (tmp_path / "order.json").write_text('{"a": 1}\n')
    [request], found = parse_curl(command, data_dir=tmp_path)
    assert (request.body, found) == (body, warnings)


def test_root_prompt():
    """A root shell's prompt, ``#``, reads as a comment: text with no curl
    command but such a comment is read as a command after that prompt. A
    comment beside a command stays one."""
    requests, warnings = parse_curl("# curl -X POST https://x.test/a \\\n  -H 'X: 1'")
    assert [(request.method, request.url, request.headers) for request in requests] == [("POST", "https://x.test/a", [("X", "1")])]
    assert warnings == ["Read the # before curl as a root shell's prompt, not as the start of a comment"]
    requests, warnings = parse_curl("# curl https://x.test/old\ncurl https://x.test/new")
    assert ([request.url for request in requests], warnings) == (["https://x.test/new"], [])


@pytest.mark.parametrize(
    ("command", "urls"),
    [
        pytest.param("curl 'https://x.test/[1-3]'", ["https://x.test/1", "https://x.test/2", "https://x.test/3"], id="range"),
        pytest.param("curl 'https://x.test/[08-10:2]'", ["https://x.test/08", "https://x.test/10"], id="range-padded-stepped"),
        pytest.param("curl 'https://x.test/[a-c]'", ["https://x.test/a", "https://x.test/b", "https://x.test/c"], id="letters"),
        # The last place varies fastest; a set's item may be empty.
        pytest.param("curl 'https://{a,b}.test/{x,}y'", ["https://a.test/xy", "https://a.test/y", "https://b.test/xy", "https://b.test/y"], id="sets"),
        # A backslash makes a brace or bracket text, in a set too.
        pytest.param("curl 'https://x.test/\\{a\\}/{b\\,c,d}'", ["https://x.test/{a}/b,c", "https://x.test/{a}/d"], id="escapes"),
    ],
)
def test_url_globbing(command, urls):
    """curl makes several requests of a URL with sets and ranges (unless
    -g): so does the import, a stage each, saying so."""
    requests, warnings = parse_curl(command)
    assert [request.url for request in requests] == urls
    assert len(warnings) == 1
    assert warnings[0].endswith(": curl reads {a,b} and [1-3] in a URL as sets and ranges, and -g sends the URL as written")


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("curl -g 'https://x.test/[1-3]/{a,b}'", id="-g"),
        pytest.param("curl --globoff 'https://x.test/[1-3]/{a,b}'", id="--globoff"),
        # An IPv6 address's brackets, and [] (a PHP-style array's).
        pytest.param("curl 'http://[::1]:8080/a?x[]=1'", id="ipv6-and-empty-brackets"),
    ],
)
def test_url_without_globbing(command):
    [request], warnings = parse_curl(command)
    assert request.url == shlex.split(command)[-1]
    assert warnings == []


@pytest.mark.parametrize(
    ("url", "why"),
    [
        pytest.param("https://x.test/{}", "{} is an empty set", id="empty-set"),
        pytest.param("https://x.test/{a,b", "a { is never closed", id="unclosed-set"),
        pytest.param("https://x.test/{a,[1-2]}", "a set cannot hold another set or a range", id="nested"),
        pytest.param("https://x.test/{a]}", "a ] closes no [", id="bracket-in-set"),
        pytest.param("https://x.test/a}", "a } closes nothing", id="unopened"),
        pytest.param("https://x.test/[1-", "[ is no range", id="unclosed-range"),
        pytest.param("https://x.test/[x]", "[x] is no range", id="no-range"),
        pytest.param("https://x.test/[3-1]", "[3-1] is no range", id="backwards"),
        pytest.param("https://x.test/[1-3:0]", "[1-3:0] is no range", id="zero-step"),
        pytest.param("https://x.test/[1-3:5]", "[1-3:5] is no range", id="step-past-the-end"),
        pytest.param("https://x.test/[a-Z]", "[a-Z] is no range", id="letters-backwards"),
        pytest.param("https://x.test/[A-z]", "[A-z] is no range", id="letters-across-cases"),
    ],
)
def test_url_glob_curl_refuses(url, why):
    with pytest.raises(ImportSourceError, match=f"^{re.escape(f'curl refuses the URL {url!r} ({why}): ')}"):
        parse_curl(f"curl '{url}'")


def test_url_globbing_makes_at_most_a_hundred_requests():
    with pytest.raises(ImportSourceError, match=re.escape("curl makes 200 requests of the URL 'https://x.test/[1-100]/{a,b}', more than 100 stages: ")):
        parse_curl("curl 'https://x.test/[1-100]/{a,b}'")


def test_words_split_by_the_shell():
    """Several arguments are the command's words already: not split again,
    so a value with spaces stays one."""
    requests, warnings = parse_curl_words(["curl", "-d", '{"a": 1}', "-H", "Content-Type: application/json", "https://x.test/a"])
    assert _fields(requests[0]) == {"method": "POST", "url": "https://x.test/a", "headers": [("Content-Type", "application/json")], "body": TextData('{"a": 1}')}
    assert warnings == []


# --- the curl command a report shows, imported again ---

_CLIENT = httpx.Client()


def _built(**kwargs: Any) -> httpx.Request:
    """A request as the plugin's client builds one, with httpx's own headers."""
    return _CLIENT.build_request(**kwargs)


def _multipart() -> httpx.Request:
    """A multipart request as the plugin sends one: bytes with a boundary."""
    body = {"multipart": {"fields": {"title": "Hi", "tags": ["a", "b"]}, "files": {"doc": {"content": "hello\n", "filename": "a.txt", "content_type": "text/plain"}}}}
    return _built(**build_request_kwargs(Request.model_validate({"url": "https://api.test/upload", "method": "POST", "body": body})))


# The secrets the requests below send, as the environment variables their
# placeholders read.
_SECRETS = {"API_TOKEN": "tok-123", "API_PASSWORD": "pw:1", "COOKIE": "session=abc; theme=dark", "API_KEY": "K1", "X_API_KEY": "k-2"}

ROUND_TRIPS = [
    pytest.param(lambda: _built(method="GET", url="https://api.test/items", params=[("a", "1"), ("b", "x y"), ("a", "2")], headers={"X-Trace": "t1"}), id="query"),
    pytest.param(lambda: _built(method="POST", url="https://api.test/users", json={"name": "Ann", "tags": ["x"], "n": 1.5}), id="json"),
    pytest.param(lambda: _built(method="POST", url="https://api.test/v", content='{"a": 1}', headers={"Content-Type": "application/vnd.api+json"}), id="json-vendor-type"),
    pytest.param(lambda: _built(method="POST", url="https://api.test/login", data={"user": "ann", "roles": ["a", "b"]}), id="form"),
    pytest.param(lambda: _built(method="PUT", url="https://api.test/doc", content="hello", headers={"Content-Type": "text/plain"}), id="text"),
    # format_curl removes the Content-Type curl would add to a body without one.
    pytest.param(lambda: _built(method="POST", url="https://api.test/raw", content=b"raw data"), id="text-untyped"),
    # A body spelled as curl's request separator is the --data-raw's value.
    pytest.param(lambda: _built(method="POST", url="https://api.test/raw", content="-:", headers={"Content-Type": "text/plain"}), id="text-spelled--:"),
    pytest.param(lambda: _built(method="POST", url="https://api.test/raw", content="--next", headers={"Content-Type": "text/plain"}), id="text-spelled---next"),
    pytest.param(lambda: _built(method="POST", url="https://api.test/bin", content=bytes(range(256))), id="binary-from-file"),
    pytest.param(_multipart, id="multipart"),
    pytest.param(
        lambda: _built(
            **build_request_kwargs(
                Request.model_validate(
                    {
                        "url": "https://api.test/graphql",
                        "method": "POST",
                        "body": {"graphql": {"query": "query Me { me { id } } query Users { users { id } }", "variables": {"n": 1}, "operation_name": "Users"}},
                    }
                )
            )
        ),
        id="graphql",
    ),
    pytest.param(lambda: _built(method="GET", url="https://api.test/me", headers={"Authorization": "Bearer tok-123"}), id="bearer"),
    pytest.param(lambda: _built(method="GET", url="https://api.test/me", headers={"Authorization": "Basic " + base64.b64encode(b"ann:pw:1").decode()}), id="basic"),
    pytest.param(lambda: _built(method="GET", url="https://api.test/me", headers={"Cookie": "session=abc; theme=dark"}), id="cookies"),
    pytest.param(lambda: _built(method="GET", url="https://api.test/items?api_key=K1&x=1", headers={"X-API-Key": "k-2"}), id="redacted-names"),
    # Brackets, which the command's --globoff keeps curl from globbing.
    pytest.param(lambda: _built(method="GET", url="https://api.test/a[1]/items?filter[id]=1"), id="brackets"),
    pytest.param(lambda: _built(method="HEAD", url="https://api.test/ok"), id="head"),
    pytest.param(lambda: _built(method="POST", url="https://api.test/ping"), id="bodyless-post"),
    pytest.param(lambda: _built(method="GET", url="http://127.0.0.1:8080/x", headers={"Host": "vhost.test"}), id="virtual-host"),
    # Template syntax in what was sent is sent as it was.
    pytest.param(lambda: _built(method="POST", url="https://api.test/tpl", headers={"X-Tpl": "{{ name }}"}, json={"t": "\\{{ x }}"}), id="template-syntax"),
]


def test_format_curl_of_a_graphql_body_imports_as_one():
    body = {"query": "query Me { me { id } } query Users { users { id } }", "variables": {"n": 1}, "operation_name": "Users"}
    original = _built(**build_request_kwargs(Request.model_validate({"url": "https://api.test/graphql", "method": "POST", "body": {"graphql": body}})))
    requests, _ = parse_curl(format_curl(original, NO_REDACTION))
    [stage] = build_scenario(requests, description="round trip").scenario["stages"]
    assert stage["request"]["body"] == {"graphql": body}


@pytest.mark.parametrize("make", ROUND_TRIPS)
def test_format_curl_round_trips(make, tmp_path, monkeypatch):
    """The curl command a failing stage's report shows (F06's
    ``format_curl``) imports as a scenario that sends the same request again:
    the same method, URL and query, headers (httpx writes its transport
    headers for both) and body. Its secrets are placeholders, which the
    environment fills in; a binary body is the file the command reads it
    from, saved where the report's note says."""
    original = make()
    command = format_curl(original, NO_REDACTION)
    for name, value in _SECRETS.items():
        monkeypatch.setenv(name, value)
    (tmp_path / "body.bin").write_bytes(original.read())

    requests, warnings = parse_curl(command)
    result = build_scenario(requests, description="round trip")
    [sent] = sent_requests(result.scenario, tmp_path)

    assert warnings == []
    assert comparable(sent) == comparable(original)
    for value in _SECRETS.values():
        assert value not in json.dumps(result.scenario)


def test_redacted_curl_command_imports_placeholders():
    """With the report's redaction, what it hides is ``[REDACTED]``, which
    becomes a placeholder like any secret: never written as a value."""
    original = _built(method="GET", url="https://api.test/items?token=t1", headers={"Authorization": "Bearer tok", "Cookie": "sid=1", "X-Auth-Token": "a"})
    requests, _ = parse_curl(format_curl(original))
    result = build_scenario(requests, description="redacted")
    assert "[REDACTED]" not in json.dumps(result.scenario)
    assert [(entry.var, entry.what) for entry in result.placeholders] == [
        ("token", "query parameter 'token'"),
        ("x_auth_token", "the x-auth-token header"),
        ("authorization", "the Authorization header"),
        ("cookie", "the cookies sid"),
    ]


def test_binary_body_is_the_file_the_command_names():
    """A report's command reads a binary body from a file, ``body.bin``; the
    scenario reads that file, relative to its own directory, which the
    import lists for the user to put there."""
    requests, _ = parse_curl(format_curl(_built(method="POST", url="https://api.test/bin", content=bytes(range(256)))))
    result = build_scenario(requests, description="binary")
    assert result.files == ["body.bin"]
    assert result.scenario["stages"][0]["request"]["body"] == {"binary": "body.bin"}
