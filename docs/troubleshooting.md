# Troubleshooting

This page goes by what went wrong. For the ways to see more of a run, what a
passing stage sent and received among them, see [Debugging a Scenario](debugging.md).

## Test Files Not Discovered

Ensure your test files follow the naming pattern `test_<name>.<suffix>.json` (or `.jsonc`) where the suffix (`httpchain_suffix` ini option) defaults to `http`.

**Checklist:**

-   File name starts with `test_`
-   File name contains the suffix (default: `.http.`)
-   File extension is `.json` or `.jsonc`
-   Check `pytest.ini` if you've customized the suffix

`pytest-httpchain validate tests/` searches a directory as pytest collects it,
so the files it reports are the ones pytest finds, and a directory where it
finds none fails with `HTTPCHAIN039`, naming the suffix it searched by. Given a
file by name, it checks the file whatever it is called, and adds a `note:` line
when pytest would not collect it.

**Example valid names:**

-   `test_api.http.json` (default suffix)
-   `test_users.http.json`
-   `test_auth.api.json` (if suffix configured as `api`)

## Reference Resolution Fails (`$include` / `$merge` / `$ref`)

All three directives (`$include`, `$merge`, `$ref`) work identically. Use `$include` or `$merge` to avoid VS Code/IDE validation conflicts.

### VS Code Shows Validation Errors for `$ref`

VS Code treats `$ref` as a JSON Schema keyword and may show spurious errors. Use `$include` or `$merge` instead:

```json
// Use these - no IDE conflicts
{ "$include": "common/auth.json#/login_stage" }
{ "$merge": "base.json", "extra_key": "value" }

// Instead of this - may show VS Code errors
{ "$ref": "common/auth.json#/login_stage" }
```

Sibling keys next to `$merge` are merged **additively** — they can add new keys,
but they do not override existing ones. Supplying a key that already exists in the
merged document with a different scalar value raises a `Merge conflict`, not a
silent override.

### Path Issues

-   Verify the referenced file path is correct (relative to the referencing file)
-   Check that parent directory traversal doesn't exceed `httpchain_ref_parent_traversal_depth` (default: 3)
-   Use forward slashes `/` even on Windows

### JSON Pointer Issues

-   Ensure the JSON pointer (e.g., `#/path/to/key`) points to an existing key
-   Keys are case-sensitive
-   Array indices are zero-based: `#/stages/0` for first stage

**Example:**

```json
{
    "$include": "common/auth.json#/login_stage"
}
```

This references the `login_stage` key in `common/auth.json` relative to the current file.

## Template Expression Errors

### Variable Not Found

-   Ensure variables are defined in `substitutions` before use
-   Check that fixtures are listed in the `fixtures` array
-   Variables from `save` steps are only available in subsequent stages

You do not have to check these by hand: `pytest-httpchain validate` reports an
undefined name as [`HTTPCHAIN003`](diagnostics.md) and a name used before it is
saved as `HTTPCHAIN004`, naming the stage *and* the phase it appears in.
`pytest-httpchain show` prints where each consumed variable comes from — see the
[CLI reference](cli.md).

### Syntax Errors

-   Template expressions use Python syntax inside `{{ }}`
-   Check for typos in variable names
-   Ensure quotes are balanced
-   Compare with `==`: `{{ user.active = True }}` is an assignment, which
    fails the stage
-   Put a space between a dict literal's `}` and the template's `}}`:
    `{{ {'a': 1}}}` ends the template one brace early; write `{{ {'a': 1} }}`

`pytest-httpchain validate` reports a template that does not parse, or that
holds something the engine does not evaluate (a lambda, `doc._id` for
`doc['_id']`), before anything is sent: as [`HTTPCHAIN037`](diagnostics.md)
in a stage, with the reason the stage would fail with, and as the error
`HTTPCHAIN038` in a scenario-level template or a parametrize value, which
fail every stage. See
[Template Expressions](usage/substitutions.md#template-expressions) for what
a template may hold.

**Valid expressions:**

```json
"{{ user_id }}"
"{{ user_id + 1 }}"
"{{ str(timestamp()) }}"
"{{ 'prefix_' + name }}"
```

### "was declared as ... but rendered to None"

A setting or check — a header matcher field, `verify.status`, a
`verify.jmespath` matcher operand, `parallel.calls_per_sec`, `request.auth`,
`ssl.cert`, `url`, a request header, ... — was written as a template that rendered to `null`,
typically `get()` without a default or a JMESPath save of a key the response
did not have. Fix where the value comes from, or give `get()` a default; where
a `verify.jmespath` operand was meant to be `null`, write `null`. See
[Templates that render to `null`](usage/substitutions.md#templates-that-render-to-null).

### "was declared as ... but rendered to a value that is not valid there"

A value of a save or a verify step — a `save.jmespath` expression, a `save.regex`
pattern, a matcher's pattern or number, `verify.status` — or of a stage's
`parallel` or `retry`, or of the scenario's `ssl`, was written with a template, and
what the template rendered is not a value that place takes. The lines under it are
the validation report:

```text
'save.jmespath.id' was declared as 'items[?name=={{ name }}].id' but rendered to a value that is not valid there (str):
1 validation error for JMESPathSave
jmespath.id.function-after[validate_jmespath_expression(), str]
  Value error, Invalid JMESPath expression [type=value_error]
    For further information visit https://errors.pydantic.dev/...
```

The message names the template as the scenario writes it and the type of what
it rendered (`str`, `None`, `dict`), not the value: a template often renders what
an earlier stage saved, a token as readily as an id. Here a name that holds a
space is put into the expression bare, where JMESPath takes a quoted string:
`items[?name=='{{ name }}'].id`.

The report does not show the value either. Where a check's own message can quote
it, the report says so in the message's place:

```text
'retry.attempts' was declared as '{{ max_polls }}' but rendered to a value that is not valid there (str):
2 validation errors for RetryConfig
attempts.constrained-int
  Input should be a valid integer, unable to parse string as an integer [type=int_parsing]
    For further information visit https://errors.pydantic.dev/...
attempts.function-after[validate_template_expression(), str]
  Not valid (the check's own message is not shown, as it can quote the value) [type=value_error]
```

To read that message, write a made-up value of the same form in place of the
template and run `pytest-httpchain validate`, which shows it. Where a template
rendered an object or a list, the report says what is wrong with it but not where
in it, since the keys are the value's too.

A check of an object as a whole, such as that a `save.regex` pattern has the `group`
beside it, fails with the report alone, which says where the object is. So does a
value of a request, of the scenario's `client` or `auth`, or of a connection's
`send` or `expect.match`, and its report hides the value in the same way.

A connection's `connect_timeout` or `expect.timeout` fails with one line, such as
`connection.expect.timeout must be a positive number, got str`. It says the type
too, and the value only if that is a number or a bool.

### "Null value in expression ... rendered to None inside text"

A template inside text, such as a URL or a `Bearer {{ token }}` header, rendered
to `null`: most often a JMESPath save whose path matched nothing (check its
spelling against the response), or `env()` of a variable that is not set. If the
value may well be missing, give the text to write in its place:
`{{ user_id or 'me' }}`.

Where the template is the saved name alone (`{{ user_id }}`), a second line
says which stage saved the null, and from which `save.jmespath` expression:
`user_id is null: stage 'create' saved it from save.jmespath 'data.usr.id', which matched nothing, or a null`.
That stage passed, and is the one to fix. The line is there for a template in a
stage's request, `parallel.foreach` values, connection step or response steps,
in its connection's `params` and in the scenario's `auth`; not for one inside
`substitutions`, nor among several failures of one verify step.

To have the saving stage fail instead, check the value in a verify step before
the save: see [JMESPath Extraction](usage/responses.md#jmespath-extraction).

### Comprehension Limits

If you hit `MAX_COMPREHENSION_LENGTH` errors, either:

-   Simplify your expression
-   Increase `httpchain_max_comprehension_length` in pytest config

## Stage Execution Stops Unexpectedly

### Chain Behavior

One stage failure stops the entire chain by default. This is intentional to prevent cascading failures.

**Solutions:**

-   Use `always_run: true` for cleanup stages that must execute regardless of prior failures
-   Check test output for specific error messages from failed verifications

### A Stage I Did Not Pick Ran

You picked a later stage, with `--lf`, `--sw`, `-k`, `-m` or its node id, and it needs the ones before it. The line `httpchain: added ...` under `collected ...` says which stages were added. See [Running part of a scenario](usage/scenarios.md#running-part-of-a-scenario).

**Solutions:**

-   To keep one stage out, rule it out: `--deselect` with its node id, or `-k "read and not delete"`. A stage that reads what it saves stays out too
-   To run only what you pick, pass `-o httpchain_complete_chains=false`

### "Not run: the earlier stage ... failed"

The stage you picked sent nothing: the stage named failed before it, and stopped the chain. Fix that one first. Yours is reported as failed, not skipped, so that `pytest --lf` runs it again until it passes.

"Not run: the scenario's initialization failed" means the same of the scenario's `substitutions`, `client`, `ssl` or `auth`: the first stage of the run has the full error.

### "... was never saved"

A stage skipped with this reason, `Not run: ...` or `Cleanup skipped: ...`, reads a value that no stage of this run saved: an earlier stage that may save it failed, was skipped, or was left out. Only a stage you did not pick yourself is skipped for this. If the earlier stages all passed, it fails: look for a misspelt name.

### "the scenario's auth reads ..., which no stage has saved yet"

The stage named sends the scenario's `auth`, and the token is not there yet, so it sent nothing.

-   If the stage needs no login, such as the one that logs in, set `"auth": false` in its request
-   Otherwise move it after the stage that saves the token
-   If it is a cleanup stage after a failed login, fix the login first: its own failure comes before this one

See [Shared Login and Base URL](usage/shared-login.md).

### Verification Failures

A failing verify step lists every check that failed, numbered in the order the
checks ran, so one run shows all that is wrong with the response; a single
failure is its message alone:

```text
3 verification checks failed:
  1. Status code doesn't match: expected 201, got 200
  2. Header 'Content-Type' (value: 'text/html') doesn't contain 'json'
  3. JMESPath 'data.id' doesn't match: expected 42, got null
```

A template in the step that cannot be rendered is listed in its check's place,
in the template engine's words (`Key error in expression '{{ response.headers['x-missing'] == 'a' }}': Key 'x-missing' does not exist in expression ...`),
and only that check does not run. A user function's `pytest.skip()` or
`pytest.xfail()` does not skip a stage whose step already has such a failure,
or a check that failed before the function ran, or a template that calls
`pytest.fail()`: the stage fails with them. User functions run after a check
in their step failed, so one that assumes the response is good (calling
`response.json()` on an HTML error page) adds its own error to the list; see
[User Function Verification](usage/responses.md#user-function-verification).

Only that step's checks are listed. The stage ends at the first step that
fails, so the checks of a later verify step have not run: they may show
failures of their own once these are fixed. See
[Verify Steps](usage/responses.md#verify-steps).

Common causes:

-   Status code mismatch
-   Missing or incorrect response headers
-   JMESPath expression returns `null` instead of expected value
-   A `verify.jmespath` value equal in Python but not in JSON: `expected 1, got true`, `expected "42", got 42` (see [JMESPath Assertions](usage/responses.md#jmespath-assertions))
-   JSON Schema validation failure
-   A body that is not JSON (`Cannot check verify.jmespath, response is not valid JSON`), listed once however many checks wanted it: often an HTML error page, which the `HTTP Response` section shows
-   A header or `jmespath` matcher's `matches`/`not_matches` that a template rendered to text that is not a regular expression (`matches must resolve to a regular expression, got '{{ ( }}' (missing ), ...)`), or to one too big for Python's `re` to compile (`the repetition number is too large`): the template's value, often saved from a response, is used as a pattern as it is

### Sending the Failing Request Again

Below the failure message, the report shows the stage's request and response.
Its `HTTP Request (curl)` section holds the same request as a curl command, to
send it again from a POSIX shell such as bash. The `#` note lines above the
command are comments to bash, but not to an interactive zsh, which takes them
as commands unless `setopt interactivecomments` is set: there, copy the command
without them.

```text
# [REDACTED] stands for a value this report hides: fill it in before running.
curl -X POST 'https://api.example.com/users?access_token=[REDACTED]' \
  --globoff \
  -H 'accept: */*' \
  -H 'user-agent: python-httpx/0.28.1' \
  -H 'authorization: [REDACTED]' \
  -H 'content-type: application/json' \
  --compressed \
  --data-raw '{"name":"Alice","password":"[REDACTED]"}'
```

-   Values the report [redacts](#redacted-in-a-report), in the body too, stay `[REDACTED]`, and the comment says so: put the real ones in, or switch redaction off for a local run.
-   Every header the request carried is sent, bar those curl writes itself: `Host` (unless the request set its own), `Content-Length` (unless there is no body: a bodyless `POST`'s `Content-Length: 0` is kept, as curl would send none), `Transfer-Encoding` and `Connection`. The `Accept-Encoding` httpx sends on its own (`gzip, deflate`, with `br` and `zstd` where their decoders are installed) becomes `--compressed`, which asks for the encodings curl decodes; one the request set itself (`identity`, `br` alone) is kept, and curl sends it in place of its own. `--compressed` is there either way, so that curl decodes a compressed response, as httpx does whatever it asked for. A URL holding `[`, `]`, `{` or `}` (a `[REDACTED]` value, a `filter[id]` parameter) gets `--globoff`, or curl would read them as ranges of URLs to request.
-   A textual body is given as sent, bar the values it hides, quoted for the shell (a JSON body is not pretty-printed as the `HTTP Request` section shows it). A binary body, or one over 10,000 characters, is read from a file instead (`--data-binary @body.bin`, `@body.txt`), which the comment asks you to create: the [HAR export](getting-started.md#har-export) holds the body (base64 for a binary one), its credentials included unless `httpchain_har_redact` is on. A multipart (`multipart` or `files`) body is given the same way, as sent: its `Content-Type` names the boundary between the parts, and the parts are separated by CRLF line breaks, which a command copied from a terminal can lose; when a part is binary, the body is read from `body.bin`.
-   The scenario's `ssl` settings are not part of the request, so the command has none: add `-k` for `"verify": false`, `--cacert` for a CA bundle, `--cert`/`--key` for a client certificate. Nor does it pin the HTTP version; curl negotiates its own.
-   Nor is the scenario's `client.proxy`: the command connects directly, or through the proxy curl's own environment variables (`https_proxy`, `http_proxy`) name. For an API reachable only through the proxy, add `-x <proxy url>`.
-   A [digest-authenticated](usage/requests.md#authentication) request's `Authorization` answered one challenge, with its one-time nonce, so it cannot be sent again: the command leaves it out, and the comment says to add `--digest -u 'user:password'`, which answers a new challenge. A basic or bearer `Authorization` is sent (as `[REDACTED]` to fill in, while redacted).
-   For a parallel stage, a [retried](advanced/retry.md) stage or a followed redirect, the command is for the request the section's title names (`(failing of 3 parallel iterations)`, `(attempt 3 of 10)`, `(after 1 redirect)`), like the `HTTP Request` section's.
-   [`pytest-httpchain import curl`](cli.md#import) reads the command back into a scenario sending the same request, to reproduce the failure on its own: paste it, `#` notes included, as one argument or on stdin (`import curl - < command.txt`). Its `[REDACTED]` values become placeholders the scenario reads from environment variables.

### A Failure Shows No Request or Response

A stage that failed before it sent anything, on a template in its request, say,
has no exchange to show. If the stage did send its request, the run has pytest's
`--show-capture` set to something other than `all`, often in `addopts`: pass
`--show-capture=all`. See
[A Failure Without Its HTTP Sections](debugging.md#a-failure-without-its-http-sections).

### `[REDACTED]` in a Report

The report hides the values of credentials: headers, URL parameters, and fields of a body or of a connection stage's message whose name is on a list or ends in a word for a secret (`password`, `clientSecret`, `X-Vault-Token`). See [Secrets in reports](getting-started.md#secrets-in-reports) for the rules. A failure message hides them too, so it can read:

-   `JMESPath 'access_token' doesn't match: expected "[REDACTED]", got "[REDACTED]"`, or `expected session=[REDACTED]; Path=/, got session=[REDACTED]; Path=/` for a header: the values differ, both are hidden;
-   `Body contains '[REDACTED]' (not_contains[1]) while it shouldn't`: an operand found in a hidden part of the body, named by its place in the scenario, counted from 0. For a header, which has few operands, the place is left out;
-   `Body schema validation failed: the value does not satisfy 'type', at $.token`, with `Value (number): [REDACTED]` under it: jsonschema's own message would quote the value. The same short form is no sign of a hidden value where the line under it shows one: it is also how a violation reads when jsonschema's message would take more than 1000 characters, as it does for a long value (`the value does not satisfy 'maxItems', at $.items`, then `Value (array):` and the first 200 characters of the array). See [JSON Schema validation](usage/responses.md#json-schema-validation);
-   `Illegal header value b'[REDACTED]'`: a header value the HTTP library refused, usually for a trailing newline in a token read from a file.

If a hidden value is no secret, show that one name with a `!` entry in the list for its place (`httpchain_redact_headers`, `httpchain_redact_query_params`, `httpchain_redact_message_keys` for bodies and messages). The rest stays hidden:

```bash
pytest -o 'httpchain_redact_message_keys=!signature'
```

(In single quotes: an interactive bash takes a `!` in double quotes for its history.)

To see every value while debugging locally, switch redaction off for the run:

```bash
pytest -o httpchain_redact_headers= -o httpchain_redact_query_params= -o httpchain_redact_message_keys=
```

## HTTP Request Errors

### Connection Errors

-   Verify the target server is running
-   Check URL for typos
-   Ensure network connectivity

### "Request URL ... is relative"

A URL without a scheme (`/users/1`) is relative to the scenario's `client.base_url`, and there is
none. Set `base_url` in the scenario's [`client` block](usage/scenarios.md#client-configuration), or
make the URL absolute. A literal relative URL fails collection with `HTTPCHAIN034`; one a template
rendered fails its stage. With a `base_url`, remember that httpx appends the URL to the base
URL's path: with `https://api.example.com/v1`, `/users/1` requests `/v1/users/1`, not `/users/1`.

### SSL/TLS Errors

Use SSL configuration to handle certificate issues:

```json
{
    "ssl": {
        "verify": false
    },
    "stages": [...]
}
```

Or specify a custom CA bundle:

```json
{
    "ssl": {
        "verify": "/path/to/ca-bundle.crt"
    },
    "stages": [...]
}
```

### Timeout Errors

The server let more than `timeout` seconds pass without sending anything or taking more of the
request, or could not be connected to in that time. The message says which of these waits ran out,
and the `timeout` it had: `HTTP request timed out waiting for the response (timeout 30 s)`,
`... sending the request` or `... connecting`. In a parallel stage with more requests at once
than [`client.max_connections`](usage/scenarios.md#client-configuration), it can also be that no
connection came free: the message then reads `... waiting for a free connection`, and the limit
is the scenario's own, not a slow server. Increase the timeout for slow endpoints (or for every stage of a
scenario, with [`client.timeout`](usage/scenarios.md#client-configuration)):

```json
{
    "request": {
        "url": "https://slow-api.example.com/endpoint",
        "timeout": 60.0
    }
}
```

A stage that hangs without timing out receives a response that keeps arriving: the timeout limits
[each wait, not the whole request](usage/requests.md#timeout-and-redirects).

## Connection Stages

### An `expect` Times Out

The failure names the match as the scenario declares it, and how many messages
arrived while the stage waited:

```text
Stage 'ping': no message on connection 'device' matched {"op": "pong", "id": 1} within 5 s (2 messages arrived after the send)
```

The report's **Connection Exchange** section lists those messages, each with
its arrival time and the first expectation it did not meet
(`#1 at +0.004 s after the send: JMESPath 'id' doesn't match: expected 1, got "1"`),
the messages that arrived within 0.2 s after the deadline as late, how many
were queued before the send, and how many `inbox_limit` dropped (see
[Reports](usage/connections.md#reports)). The usual causes:

-   **The message came before the send.** A stage that sends looks only at what
    arrives after its send. A message pushed in reply to an earlier HTTP stage
    is taken by a stage that sends nothing, which looks at the whole queue.
-   **A type differs**: `"1"` against `1`. The miss reason shows both values.
-   **Nothing arrived**: the section's `debug_info()` shows what the adapter
    holds undecoded, if it has a `debug_info()`, and its `Reader:` line says
    whether the connection ended.

### `receive() returned tuple at body.items`

A message, and what `connect()` and `send()` return, must be a dict with
string keys holding JSON values (objects, lists, strings, numbers, booleans,
null) or bytes, at any depth. The adapter returned something else at that
path: convert tuples and sets to lists, and dates, decimals or protocol
objects to strings or numbers. A message `receive()` returns that is not one
ends the connection, and the stage waiting on it fails saying so.

### "failed and no stage saw it" in the Log

```text
WARNING  pytest_httpchain.connections: Connection 'device' (open 1) failed and no stage saw it: ConnectionResetError: [Errno 104] Connection reset by peer
```

When a connection is closed (at the end of a scenario, by a stage's
`close: true`, or by an `open: true` that reconnects), the plugin logs, as a
warning, that its reader failed after the last stage that used it. At the end
of a scenario it is most often the other
side going first: a fixture that serves the peer and is torn down before the
scenario's connections are closed, which happens after its class-scoped
fixtures are torn down. Give such a fixture module scope or wider, or expect
the line. An adapter that raises `EOFError` for a clean end of the connection
is not reported.

### Frames That Interleave or a Socket That Misbehaves

`send()` runs on the test's thread while `receive()` runs on the connection's
reader thread. An adapter that also writes from `receive()` or from threads of
its own (heartbeats, automatic acknowledgements) must guard every write with
one lock, and `receive()` must not change socket state `send()` relies on,
such as its timeout (see [Writing an adapter](usage/connections.md#writing-an-adapter)).

## User Function Errors

### Import Failures

-   Verify the module path uses dot notation: `mypackage.module:function`
-   `No module named ...` for a module that is there: name its directory in pytest's `pythonpath` setting. pytest does not add a scenario file's own directory, and `validate --deep` may find a module that `pytest` does not (see [Where the Module Is Found](usage/substitutions.md#where-the-module-is-found))
-   Check for syntax errors in the module

### Function Signature Errors

Save functions must accept `httpx.Response` and return `dict[str, Any]`:

```python
def my_save(response: httpx.Response) -> dict[str, Any]:
    return {"key": response.json()["value"]}
```

Verify functions must accept `httpx.Response` and return `bool`:

```python
def my_verify(response: httpx.Response) -> bool:
    return response.json()["status"] == "ok"
```

On a [connection stage](usage/connections.md#checking-the-message), both take the
message as `message=` (a dict) instead of `response=`.
