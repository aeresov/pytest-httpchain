# Debugging a Scenario

When a stage fails, its report shows the request it sent and the response it
got. This page gathers the ways to see more: what a passing stage sent, every
request of a run, the values a stage worked with, and what a scenario says
before it runs. The examples use this scenario, `test_profile.http.json`:

```json
{
    "client": {"base_url": "https://api.example.com"},
    "stages": [
        {
            "name": "login",
            "request": {
                "url": "/login",
                "method": "POST",
                "body": {"json": {"username": "demo", "password": "{{ env('API_PASSWORD') }}"}}
            },
            "response": [
                {"verify": {"status": 200}},
                {"save": {"jmespath": {"token": "token"}}}
            ]
        },
        {
            "name": "profile",
            "request": {"url": "/me", "headers": {"Authorization": "Bearer {{ token }}"}},
            "response": [{"verify": {"status": 200, "jmespath": {"name": "demo"}}}]
        }
    ]
}
```

## What a Passing Stage Sent and Received

pytest reports nothing about a stage that passes: `-v` adds its name, and `-s`
nothing, as the plugin prints nothing. `-rP` adds, once the run has ended, the
sections a failed stage's report has, for every stage that passed. `-rA` does
the same and lists every stage's outcome below them.

```bash
pytest test_profile.http.json -rP
```

The output has a block for each stage that passed, `login`'s first. This is
`profile`'s:

```text
==================================== PASSES ====================================
___________________________ profile.test 1 - profile ___________________________
--------------------------------- HTTP Request ---------------------------------
GET https://api.example.com/me
host: api.example.com
accept: */*
accept-encoding: gzip, deflate
connection: keep-alive
user-agent: python-httpx/0.28.1
authorization: [REDACTED]
----------------------------- HTTP Request (curl) ------------------------------
# [REDACTED] stands for a value this report hides: fill it in before running.
curl -X GET 'https://api.example.com/me' \
  -H 'accept: */*' \
  -H 'user-agent: python-httpx/0.28.1' \
  -H 'authorization: [REDACTED]' \
  --compressed
-------------------------------- HTTP Response ---------------------------------
HTTP/1.1 200 OK
content-type: application/json
content-length: 25

{
  "id": 7,
  "name": "demo"
}
```

-   **Credentials are hidden**, as in a failed stage's report (see [Secrets in reports](getting-started.md#secrets-in-reports)). To see them on your own machine, [switch redaction off for the run](troubleshooting.md#redacted-in-a-report).
-   **One exchange per stage.** A stage that sent several requests shows one, and the section's title says which: `HTTP Request (attempt 2 of 3)` for a stage that [retried](advanced/retry.md#reports-har-and-logs), `HTTP Request (last of 5 parallel iterations)` for a [parallel](advanced/parallel.md#the-parallel-summary) one, which has its `Parallel Summary` there too. A [connection stage](usage/connections.md#reports) has a `Connection Exchange` section in their place.
-   **After the run, not during it.** The sections are part of the summary pytest prints at the end, under pytest-xdist too. To follow the requests as they go out, use the [logs](#logs), which print as they come in a run without pytest-xdist.

## Sending a Request Again

The `HTTP Request (curl)` section holds the stage's request as a curl command,
in a failed stage's report and, with `-rP`, in a passed one's. Run it from a
shell to send the same request outside pytest, once the `[REDACTED]` values are
filled in. [Sending the Failing Request Again](troubleshooting.md#sending-the-failing-request-again)
says what the command holds and what it leaves out, and
[`pytest-httpchain import curl`](cli.md#from-a-curl-command) reads it back into a
scenario of its own.

## Every Request, in a File

`--httpchain-output-dir` writes what each stage sent and received to HAR files:

```bash
pytest test_profile.http.json --httpchain-output-dir har
```

```text
har/test_profile.http.json_profile_test_0_-_login-62e0eefe.har
har/test_profile.http.json_profile_test_1_-_profile-e04df6e1.har
```

-   **One file per stage** that sent a request, named after its test. The stage's report gets a `HAR File` section with the file's path, after its HTTP sections.
-   **Every request, not one.** The file has an entry for each request the stage sent: every iteration of a parallel stage, every attempt of a retry.
-   **Nothing is hidden.** The password `login` sent and the token it got are in its file as they were, unless `httpchain_har_redact` is on.

See [HAR export](getting-started.md#har-export) for what is recorded, and
[`pytest-httpchain import har`](cli.md#from-a-har-file) to turn a file into a
scenario.

## Logs

The report comes at the end of the run. The log is there while it runs:
`--log-cli-level` prints each line as it is logged.

```bash
pytest test_profile.http.json --log-cli-level=INFO
```

```text
test_profile.http.json::profile::test 0 - login
-------------------------------- live log call ---------------------------------
INFO     httpx:_client.py:1025 HTTP Request: POST https://api.example.com/login "HTTP/1.1 200 OK"
PASSED                                                                   [ 50%]
```

-   **`INFO`** has one line from httpx for each request, and one from the plugin for each attempt a [`retry`](advanced/retry.md#reports-har-and-logs) makes again: `Stage 'wait_for_job': attempt 1 of 3 failed, next in 0.1s: Status code doesn't match: expected 200, got 500`. A parallel stage with a [`min_success_ratio`](advanced/parallel.md#thresholds) below 1 logs one for each failed iteration it runs on after: `Stage 'load': iteration 1 failed, tolerated (min_success_ratio): Status code doesn't match: expected 200, got 500`.
-   **`DEBUG`** adds the values each stage works with: the context it starts with, and what it saved.
-   **Under pytest-xdist** no line is printed as it is logged. Use `--log-level`, described below, to have the lines in the report.

At `DEBUG`, the `pytest_httpchain.carrier` logger writes three messages for the
`profile` stage, two before its request and one after:

```text
global context on start: {
  "token": "tok-4f9a1c2e7b"
}
local context on start: {
  "token": "tok-4f9a1c2e7b"
}
updates for global context: {}
```

The global context is the scenario's `substitutions` and what the stages before
saved. The local context adds the stage's fixtures, its `parametrize` values
and its own `substitutions`. The updates are what the stage saved. The
`pytest_httpchain.utils` logger adds a `Seeded <name>` line for each
`substitutions` name as it is set, without its value.

!!! warning
    The `DEBUG` lines hide nothing. The contexts print saved values as they are, the token above included, and a password that a `substitutions` variable read with `env()`. httpcore, the HTTP library under httpx, also logs every response header as received, `Set-Cookie` included. Only httpx's own `INFO` line still has its URL's secrets as `[REDACTED]`. Do not capture `DEBUG` logs in a CI run against real credentials: see [Secrets and sensitive output](advanced/context-layering.md#secrets-and-sensitive-output).

Two of pytest's own options help here. `--log-disable=httpcore.http11 --log-disable=httpcore.connection`
leaves httpcore's lines out, which are most of a `DEBUG` log. The option
disables the logger it names and no other, so `--log-disable=httpcore` leaves
them all in, and over HTTP/2 the lines of a request and its response come from
`httpcore.http2` in place of `httpcore.http11`. `--log-level` in place of
`--log-cli-level` keeps the lines for the report instead of printing them as
they come: a failed stage's report, or a passed one's with `-rP`, then has a
`Captured log call` section beside its HTTP sections.

## Before a Run: `show`, `graph`, `resolve`

The [command line](cli.md) reads a scenario without sending anything. `show`
says what each stage saves and where each value it reads comes from:

```console
$ pytest-httpchain show test_profile.http.json
test_profile.http.json
2 stage(s)

1 · login    POST /login
    saves:    token
2 · profile    GET /me
    consumes: token (from #1 login)
```

-   [`graph`](cli.md#graph) draws the same as a Mermaid flowchart, with an arrow from a stage to each stage that reads what it saved, labelled with the names (`S0 -->|token| S1`).
-   [`resolve`](cli.md#resolve) prints the scenario with every `$include`, `$merge` and `$ref` put in: what collection sees, when a merge does not give what you expected.
-   [`validate`](cli.md#validate) reports a name that is read before it is saved, or never defined, among its other [diagnostics](diagnostics.md).

## A Failure Without Its HTTP Sections

pytest's `--show-capture` option decides whether the HTTP sections are shown.
With `--show-capture=no`, a failed stage's report is its message alone, here
that of a `profile` stage expecting the name `admin`:

```text
___________________________ profile.test 1 - profile ___________________________
JMESPath 'name' doesn't match: expected "admin", got "demo"
```

`stdout`, `stderr` and `log` leave them out as well; only the default, `all`,
shows them. The same goes for a passed stage's sections under `-rP`. When a CI
log lacks the sections, look for the option in `addopts`, and pass
`--show-capture=all` to have them back. `--tb=no` leaves out the failures'
reports whole: of a message, only the start is left, on the stage's line of
the short summary.
