# Getting Started

## Installation

Install via pip from PyPI:

```bash
pip install pytest-httpchain
```

Or directly from GitHub:

```bash
pip install 'git+https://github.com/aeresov/pytest-httpchain@main'
```

## Configuration

Configuration options can be set in `pytest.ini` or `pyproject.toml` under `[tool.pytest.ini_options]`.

| Option | Default | Description |
|--------|---------|-------------|
| `httpchain_suffix` | `http` | File suffix for test discovery. Files must match `test_<name>.<suffix>.json` or `test_<name>.<suffix>.jsonc`. [`pytest-httpchain validate`](cli.md#directories) searches directories by it too |
| `httpchain_ref_parent_traversal_depth` | `3` | Maximum parent directory traversals allowed in `$include`/`$merge`/`$ref` paths, and in a `verify.body.schema`'s JSON Schema `$ref`s to files. The [command line](cli.md#common-options)'s commands read it too |
| `httpchain_max_comprehension_length` | `50000` | Maximum length for list/dict comprehensions in template expressions |
| `httpchain_max_parallel_iterations` | `10000` | Maximum number of parallel iterations (`repeat`/`foreach`) allowed per stage |
| `httpchain_redact_headers` | `Authorization Proxy-Authorization Cookie Set-Cookie X-API-Key API-Key X-Auth-Token` | Headers whose values reports and failure messages show as `[REDACTED]`, besides those whose name ends in a word for a secret. `!name` shows one; empty disables. See [Secrets in reports](#secrets-in-reports) |
| `httpchain_redact_query_params` | `access_token refresh_token id_token api_key apikey client_secret password token` | The same for the query parameters of a URL, one in a `Location`, `Content-Location` or `Referer` header or in a body included |
| `httpchain_redact_message_keys` | both lists above, lowercased | The same for the fields of HTTP bodies and the keys of a [connection stage](usage/connections.md#reports)'s messages, at any depth. Empty shows bodies and messages whole |
| `httpchain_har_redact` | `false` | Apply the same redaction to [HAR files](#har-export) |
| `httpchain_complete_chains` | `true` | When you pick only some of a scenario's stages (`--lf`, `-k`, a node id, ...), run the stages before them and the cleanup after them as well. See [Running part of a scenario](usage/scenarios.md#running-part-of-a-scenario) |

The pre-0.10 un-prefixed names (`suffix`, `ref_parent_traversal_depth`, ...)
were deprecated through the 0.10 series and removed in 0.11.

Example `pyproject.toml`:

```toml
[tool.pytest.ini_options]
httpchain_suffix = "http"
httpchain_ref_parent_traversal_depth = 3
httpchain_max_comprehension_length = 50000
httpchain_max_parallel_iterations = 10000
httpchain_complete_chains = true
```

### HAR export

Pass `--httpchain-output-dir DIR` on the pytest command line to write an [HAR](http://www.softwareishard.com/blog/har-12-spec/) file capturing the HTTP exchanges of each test stage:

```bash
pytest --httpchain-output-dir ./har-output
```

Each test that performs a request writes a `.har` file under `DIR` (named from the test node id) and a "HAR File" section is added to that test's report.

The file has every request the stage sent, which is real traffic whatever came of it: each iteration's of a [`parallel`](advanced/parallel.md) stage, one that failed or was cancelled after another failed the stage included, each attempt's of a stage that [retries](advanced/retry.md), and the request a user function answered with `pytest.skip()`, `pytest.xfail()` or `pytest.fail()`. The exchange the report shows comes last.

A followed redirect adds an entry per hop, each with the body that request carried: a `302` or `303`, and a `301` answering a `POST`, follows up with a bodiless `GET` (a `HEAD` stays a `HEAD`); any other redirect repeats the method and re-sends the original body. When a later hop fails — its target refuses the connection or times out, or the chain exceeds the scenario's redirect limit (`client.max_redirects`, 20 by default) — httpx reports none of the hops before it, so the chain is recorded as a single entry: the failed request.

A multipart (`multipart` or `files`) body is recorded as sent, the boundaries between its parts included: `postData.text` is base64-encoded (`"encoding": "base64"`) when a part is binary.

!!! warning
    HAR files contain full requests and responses, **including credential headers and saved tokens**: a HAR is usually replayed, which needs the real values, so nothing in it is redacted unless `httpchain_har_redact` is on. Scrub or avoid uploading them as CI artifacts. See [Secrets and sensitive output](advanced/context-layering.md#secrets-and-sensitive-output).

With `httpchain_har_redact = true`, the [report's redaction](#secrets-in-reports) applies to each entry too: its URLs, headers, cookies and query, and the bodies of its request and response. Names stay, so the HAR still shows which credentials were sent, and every size stays that of the real text, not of the redacted one. Such a file cannot be replayed as it is: it holds `[REDACTED]` where the credentials were.

### Secrets in reports

When a stage fails, its report shows the HTTP request and response it sent and got (for a stage that passed, see [Debugging a Scenario](debugging.md#what-a-passing-stage-sent-and-received)). The values of credentials in their headers, URLs and bodies print as `[REDACTED]`, so a password or a token does not end up in CI logs; names stay visible:

```text
POST https://api.example.com/login?access_token=[REDACTED]&page=2
authorization: [REDACTED]
cookie: session=[REDACTED]
content-type: application/json

{
  "username": "ann",
  "password": "[REDACTED]"
}
```

Only what is printed or written to a file changes. Checks, saves, templates and user functions see the real values.

This lowers what a report gives away. It does not make a report safe to publish: secrets are found by the names of the fields that hold them, and [some still show](#what-still-shows).

#### Which names are secret

A name is secret when the list for its place holds it, or when it ends in a word for a secret, however it is cased or joined: a token, secret, password, passphrase, credential, signature, assertion, authorization, JWT, one-time password (`otp`), or an API, access, private, subscription or similar key. So `X-Vault-Token`, `clientSecret` and `user[password_confirmation]` are hidden without being listed. A name that marks a place or a count (`nextPageToken`, `max_tokens`), or says something about a secret (`token_type`, `accessKeyId`), is not one.

| Where the name is | List |
|-------------------|------|
| Header | `httpchain_redact_headers` |
| URL parameter, also of a URL in a `Location`, `Content-Location` or `Referer` header, or in a body | `httpchain_redact_query_params` |
| Field of an HTTP body, key of a connection stage's message | `httpchain_redact_message_keys` |

Each list reads the same way:

| Value | Hidden |
|-------|--------|
| not set | the default names, and names ending in a word for a secret |
| `["pin", "session_key"]` | these names in place of the defaults, and names ending in a word for a secret |
| `["!signature"]` | the default names, and names ending in a word for a secret, but not `signature` |
| `["pin", "!signature"]` | `pin`, and names ending in a word for a secret, but not `signature` |
| empty | nothing in that place |

A name matches whole and in any case; `pin` also matches a form's nested `user[pin]`. Names are separated by whitespace, commas or line breaks, or given as a TOML list:

```toml
[tool.pytest.ini_options]
# A list replaces its default: keep the names that end in no word for a secret.
httpchain_redact_message_keys = ["cookie", "set-cookie", "pin", "cvv"]
# Show the signature a webhook test is about, and keep the default names.
httpchain_redact_headers = ["!X-Hub-Signature"]
```

`!name` wins over every other rule. A string, a number or a list of them under that name shows as it is; an object under it is judged by the names inside it, so with `!credentials`, `{"credentials": {"id": 7, "password": "p1"}}` shows `id` and hides `password`.

An empty value disables a list, for instance to see the real values while debugging locally:

```bash
pytest -o httpchain_redact_headers= -o httpchain_redact_query_params= -o httpchain_redact_message_keys=
```

`null`, an empty value, `true` and `false` show, whatever the name: they are no secrets, and often the reason a stage failed. Only a cookie's value, and `true` and `false` in a [connection stage](usage/connections.md#reports)'s messages, are hidden all the same.

#### Headers and URLs

A `Cookie` keeps each cookie's name and a `Set-Cookie` its cookie's name and attributes (`session=[REDACTED]; Path=/; HttpOnly`); any other secret header is hidden whole. So is a header or URL parameter whose whole value is a JWT, whatever its name. The same rules cover:

-   every URL in the report: the request's, a redirect's `Location` (and `Content-Location`, `Referer`), and one a body holds, whose query and `#fragment` parameters are redacted. While an `Authorization` header is hidden, so is a URL's userinfo, which httpx sends in that header: the password of `https://user:password@host`, or the user name of `https://<token>@host`, where it is the whole credential;
-   the `HTTP Request (curl)` section, which gives the request as a curl command to [send it again](troubleshooting.md#sending-the-failing-request-again): a hidden value stays `[REDACTED]` there, in the body too, and a comment above the command says to fill it in;
-   header checks' failure messages: `Header 'Set-Cookie' doesn't match: expected session=[REDACTED]; Path=/, got session=[REDACTED]; Path=/admin`. The expected value of an exact match is a value of that header, so it is hidden too. A failed `not_contains` or `not_matches` found its operand in the value, so the operand is shown only when the redacted value already shows its text (`contains 'Path=/admin'`) and as `[REDACTED]` otherwise (`contains '[REDACTED]' while it shouldn't` for the old session of a logout check); a failed `contains`/`matches` operand is not in the value and is shown as written, unless it is a JWT;
-   a request error that quotes a header value: `HTTP request failed: Illegal header value b'[REDACTED]'` when a token read from a file kept its trailing newline;
-   the `HTTP Request: GET <url>` line httpx logs at INFO, which a run capturing INFO logs prints with the report.

#### Bodies

Each field of a body is judged by its own name, at any depth:

| Body | Shown as |
|------|----------|
| `{"password": "p1"}`, `{"password": 1234}` | value hidden |
| `{"token": {"id": 7, "secret": "s"}}` | `id` shown, `secret` hidden |
| `{"token": {"value": "t1"}}` | `value` hidden |
| `{"name": "DB_PASSWORD", "value": "p1"}` | `value` hidden: `name`, `key` or `"type": "password"` says what it is, in a form's and a multipart body's fields too |
| `{"loc": ["body", "password"], "input": "p1"}` | `input` hidden, as in FastAPI's validation errors |
| `{"op": "replace", "path": "/users/3/password", "value": "p1"}` | `value` hidden, as in JSON Patch, SCIM and express-validator's errors: the last name in `path` or `loc` that is no index says what it is |
| `{"field": "user.password", "rejectedValue": "p1"}` | `rejectedValue` hidden, as in Spring's validation errors: `field`, `property`, `param`, `parameter`, `attribute` and `location`, and `fieldName` and the like, say what a value is as `path` does. A value may be called `attemptedValue`, `invalidValue`, `badValue`, `originalValue`, `rawValue`, `stringValue`, `oldValue`, `newValue` and a few more, listed below; a `minValue` or a `usd_value` is judged by its own name |
| `{"field": "password", "params": {"value": "p1", "min": 8}}` | `value` hidden, `min` shown: an object of `params` or `parameters`, where Symfony puts the value, is about what the object around it is about |
| `{"field": "password", "value": "p1-x", "message": "'p1-x' is too short"}` | `value` hidden, and `p1-x` in the message: a value hidden by the name beside or around it is hidden too where another string of the body quotes it, in quotes or brackets, from 4 characters on |
| `{"apiKeys": ["k-1", 22]}` | each string and number hidden |
| `{"password": ["This field is required."]}` | shown: one line with a space in it is a sentence |
| `{"X-Auth-Token": ["Bearer t"]}` | hidden: it starts with `Bearer` or `Basic` |
| `{"private_keys": ["-----BEGIN KEY-----\n..."]}` | hidden: more than one line |
| `{"errors": {"password": "too_short"}}` | shown, as is what stands directly in `field_errors` or `fieldErrors` |
| `{"access": "eyJ....eyJ....sig"}` | hidden: the whole string is a JWT |
| `{"reset_url": "https://a.test/r?token=t&page=2"}` | `https://a.test/r?token=[REDACTED]&page=2` |

That holds for JSON, whatever its `Content-Type`, a GraphQL request's `variables`, MessagePack, forms and multipart parts (but one part is not searched for the value of another). Any other body is shown as sent, but for what a response quotes of the values its request hides. Hiding a value changes nothing around it, and a body with nothing to hide prints as it would without these rules (an `application/json` one indented).

Many servers name the value they refuse nowhere but in a sentence: Django REST framework answers `{"password": ["\"p1-x\" is not a valid choice."]}`, and a GraphQL server `{"errors": [{"message": "..."}]}`. So what the report hides of a request is hidden in its response too, where a string of a body, or the text of a page, has it in quotes or brackets, which a page may write as `&quot;` and JSON as `\u0027`: a value of the request's body or URL and a header, from 4 characters on, a token without the `Bearer` before it, the password of a Basic login, or its user name where it has no password, as an API key is often sent, and a cookie's value from 12 characters on. A URL of the request that has a hidden token is shown without the token there, where the response writes it as the request does. For a followed redirect, that is each request that led to the response. A value the same request shows elsewhere is shown: to `{"username": "admin", "password": "admin"}`, the answer `User 'admin' is locked` keeps the name.

A name says that its value is one, and no more, when it is `value`, `input`, `{{ value }}`, `{{ compared_value }}`, or `value` after one of these words: `attempted`, `attribute`, `bad`, `compared`, `comparison`, `current`, `dupe`, `field`, `invalid`, `new`, `old`, `original`, `param`, `parameter`, `previous`, `property`, `raw`, `rejected`, `string`, `submitted` (`old_value`, `old-value` and `oldValue` alike). Another name that holds a secret in your API goes into `httpchain_redact_message_keys`.

A failed check on a body hides the same values in its message, which also goes into a JUnit XML report: see [JMESPath assertions](usage/responses.md#jmespath-assertions), [body text](usage/responses.md#body-content-checks) and [JSON Schema](usage/responses.md#json-schema-validation). An exception a user function raises is searched for them, and for what the report hides in headers and in the request's body: in quotes or brackets or, from 12 characters on, without them, and a number from four digits on. A body or a URL it quotes whole shows as the report has it, but for the secrets of the others. Here a value that the request shows elsewhere too is hidden. A reason you write in `pytest.fail()` or `pytest.skip()` is printed as written, and pytest prints the function that called `pytest.fail()` with the arguments it was given. Read a password inside the function, or call `pytest.fail(..., pytrace=False)`, which prints the reason alone.

A [connection stage](usage/connections.md#reports)'s messages follow the same names, in its Connection Exchange section and in its failure messages, with two differences: under a secret name the whole value is hidden, an object, a list, a sentence, unless a `!name` entry opens it, and where a message is printed whole, in the section and in the failure of an `expect` with `absent`, `true` or `false` as well, which a failed `verify` step and the reason a message did not match its `expect` show; and a sentence that quotes a hidden value is shown.

#### What still shows

A name that is too vague to guess is not hidden: `key`, `code`, `pin`, `tokens`, `session_id`, `cvv`, `SecretString`. Add those that are secret in your API to `httpchain_redact_message_keys`. These also show:

-   an XML or HTML body, JSON that is malformed or cut off, an event stream, and JSON sent line by line, but for what a response quotes of the values its request hides;
-   a password typed into a GraphQL query, there and where the response quotes it: pass it in `variables`;
-   JSON held in a JSON string or in a multipart field, but for what a response quotes of the values its request hides;
-   a secret one level below its name, under a name of its own: DynamoDB's `{"password": {"S": "p1"}}`;
-   the `value` of a form's nested name, whatever the names beside it say: `variables[][key]=DB_PASSWORD&variables[][value]=p1`;
-   the rejected value of a pydantic field that takes several types, whose `loc` ends in the type tried: `{"loc": ["body", "password", "int"], "input": "p1"}`;
-   a secret that a response repeats in a sentence without quotes or brackets, or beside other values in them (`(7, key-1)`), that has fewer than 4 characters, that the server cut short, as pydantic does a long one (`'sk_live_A1...C3d4'`), or that only an earlier stage sent; one that a response header quotes, such as `WWW-Authenticate`: add that header to `httpchain_redact_headers`, beside the default names; one of the request's that the response has whole under a harmless name: `{"received": "p1-x"}`, or quotes in a field's name: `{"'p1-x' is not valid": 1}`; and a token in a sentence's URL that is not quite the request's, as with another host or `http` for `https`;
-   one under a name that says nothing of a value: `data` in ajv's errors (with its `verbose` option), `received` in zod 3's, `instance` in Python jsonschema's;
-   a `value` that no name says what it is, as in ASP.NET Core's `ModelState.Values` and the issues inside a Valibot union's, or that a member of another name describes (`columnName`, `label`);
-   a token in a URL's path, in free text, or in a URL that any other header holds, such as `Link` or `X-Callback-Url`: add that header to `httpchain_redact_headers`, beside the default names;
-   in a failure message: a failed `contains` or `matches` operand that is not a JWT; an expected value whose expression names no secret (`Parameter.Value`) or found a harmless string (`access_token || error`), unless it quotes what the body hides; a secret written in the expression itself; a save pattern or a template error that quotes a saved token;
-   in an exception from a user function: a secret of fewer than 12 characters that is not in quotes or brackets, or of fewer than 4 that a sentence quotes, a cookie's value of fewer than 12 in quotes or not, a URL's token without the rest of the URL, the ends of a long one pytest shortened with `...`, and one cut off at the end of `response.text[:200]`;
-   in the reason a connection's message did not match its `expect`: a secret number of fewer than four digits, `true` or `false` under a secret name, the keys of an object and the length of a list under one, and what the expression makes of a secret (`join('-', [token, op])`, `to_string(@)`); and in what its `verify` steps say of the message, `true` or `false` under a secret name;
-   an exception from a connection adapter or from a function called in a template, and an adapter's `debug_info()`;
-   a value under a binary key of a MessagePack map, whatever name the key spells, in a failure message and in a HAR file; and in a HAR file, a MessagePack body that the plugin cannot read: one with a map key that is neither text nor binary, nested more than 1024 levels deep, with an extension of a type MessagePack reserves, cut off, or followed by more bytes. The report shows each of these bodies by its size;
-   a parametrized value, which becomes part of the test's name;
-   what pytest's `--showlocals` prints, and anything logged at DEBUG: the context dumps the plugin logs there hold saved values such as tokens, and httpcore's connection trace lists every response header as received, `Set-Cookie` included. Do not capture DEBUG logs in a CI run against real credentials.

Some harmless things are hidden:

-   a reason that is plain text under a secret name outside `errors`, such as Spring's `{"password": "size must be between 8 and 64"}`;
-   a count or a setting beside such a name, or the path of a page or an endpoint that ends in one: `{"field": "password", "rule": "min", "value": 8}`, `{"path": "/oauth/token", "value": 523}`;
-   a word in quotes or brackets that equals a value hidden this way, or one the request hides. Where the body gives the password it refuses, and that is `password`, its `"password" is too short` reads `"[REDACTED]" is too short`.

An entry with the whole name shows it (`!password`, `!token`, `!reset-password` for `/account/reset-password`), and every other value of that name with it. For a word in quotes, that is the name of the value it equals.

## IDE Support

pytest-httpchain provides a JSON Schema for test files, enabling autocomplete and validation in your IDE.

### VS Code

Add to your `.vscode/settings.json`:

```json
{
    "json.schemas": [
        {
            "fileMatch": ["**/test_*.http.json", "**/test_*.http.jsonc"],
            "url": "https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json"
        }
    ]
}
```

The `**/test_*.http.jsonc` pattern covers scenarios written as [JSON with comments](usage/scenarios.md#comments-and-trailing-commas): VS Code opens `.jsonc` files in its *JSON with Comments* mode, and a `json.schemas` mapping applies there too. To use comments in `.http.json` files as well, have VS Code open those in that mode:

```json
{
    "files.associations": {
        "**/test_*.http.json": "jsonc"
    }
}
```

To work offline or pin the schema to your installed version, point `url` at a local copy instead, written by `pytest-httpchain schema > scenario.schema.json` (a path relative to the workspace, such as `"./scenario.schema.json"`).

Or reference the schema directly in your test files:

```json
{
    "$schema": "https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json",
    "stages": [...]
}
```

The `$schema` key is editor metadata — the plugin discards it during validation, even though unknown keys are otherwise rejected.

### JetBrains IDEs

Go to **Settings → Languages & Frameworks → Schemas and DTDs → JSON Schema Mappings** and add a mapping for `**/test_*.http.json` files (and `**/test_*.http.jsonc`, if you use it), pointing to `https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json`.

## Your First Test

Create a test file named `test_example.http.json`:

```json
{
    "stages": [
        {
            "name": "health check",
            "request": {
                "url": "https://httpbin.org/get"
            },
            "response": [
                {
                    "verify": {
                        "status": 200
                    }
                }
            ]
        }
    ]
}
```

Run with pytest:

```bash
pytest test_example.http.json -v
```

## Basic Concepts

### Scenarios and Stages

A **scenario** is a JSON file containing one or more **stages**. Each stage represents a single HTTP request and its expected response handling.

### Common Data Context

pytest-httpchain maintains a key-value store throughout scenario execution. This context is populated by:

-   Variables defined in `substitutions`
-   pytest fixtures
-   Values saved from responses

Use Jinja-style `{{ expression }}` syntax to reference context values in any request value. Only values are substituted — a template in a dict *key* is sent literally, and is reported as `HTTPCHAIN029`.

### Execution Flow

1. Scenario-level substitutions are processed
2. Stages execute in order
3. Each stage:
    - Processes stage-level substitutions
    - Skips the stage if its `skip_if` holds, leaving the chain running
    - Renders template expressions
    - Executes the HTTP request
    - Processes response steps (verify/save)
    - With a `retry`, attempts the request and its response steps again after a wait while they fail
4. If a stage fails, remaining stages are skipped (unless `always_run: true`)
