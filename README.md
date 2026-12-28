[![image](https://img.shields.io/pypi/v/pytest-httpchain)](https://pypi.python.org/pypi/pytest-httpchain)
[![image](https://img.shields.io/pypi/l/pytest-httpchain)](https://github.com/aeresov/pytest-httpchain/blob/main/LICENSE)
[![image](https://img.shields.io/pypi/pyversions/pytest-httpchain)](https://pypi.python.org/pypi/pytest-httpchain)
[![Test](https://github.com/aeresov/pytest-httpchain/actions/workflows/test.yml/badge.svg?branch=main)](https://github.com/aeresov/pytest-httpchain/actions/workflows/test.yml)
[![Docs](https://github.com/aeresov/pytest-httpchain/actions/workflows/docs.yml/badge.svg?branch=main)](https://aeresov.github.io/pytest-httpchain/)

# pytest-httpchain

A pytest plugin for testing HTTP endpoints.

## Overview

`pytest-httpchain` is an integration testing framework for HTTP APIs based on [httpx](https://www.python-httpx.org) lib.  
It aims at helping with common HTTP API testing scenarios, where user needs to make several calls in specific order using data obtained along the way, like auth tokens or resource ids.

## Why pytest-httpchain?

Testing HTTP APIs with plain pytest often leads to these pain points:

-   **Boilerplate accumulates** — Every test repeats the same setup: create client, set headers, make request, parse response, assert. The actual test intent gets buried.
-   **Data threading is manual** — When one call returns a token or ID needed by the next, you end up with fragile helper functions passing state around.
-   **Common patterns get copy-pasted** — Auth flows, base URLs, shared headers end up duplicated across test files. Fixtures might help, but they are not designed for that.
-   **Code reviews are noisy** — The actual test logic is rarely clear because of all the boilerplate and helpers, following changes gets overwhelming quickly.

`pytest-httpchain` offers a more structured approach.

## Features

### Declarative JSON format

Test scenarios are JSON documents that describe _what_ to test, not _how_. No setup code to scroll through — the request and assertions are right there. Comments (`//`, `/* */`) and trailing commas are welcome in every scenario and every file it pulls in; name a file `test_<name>.http.jsonc` and editors treat it as JSON with comments.

### `$include` / `$merge` with deep merging

Reuse arbitrary parts of your scenarios with JSONRef. Properties merge with type checking, so you can compose scenarios from shared fragments (auth flows, common headers, base URLs). `$ref` is a legacy alias that still works, but prefer `$include`/`$merge`: VS Code gives `$ref` its own JSON Schema handling, which fights the editor integration below.

### Multi-stage execution

Each scenario contains 1+ stages executed in order. One stage failure stops the chain. Use `always_run` for cleanup stages that should execute regardless, and `skip_if` to skip a stage on a condition known only once the chain is running, such as a value an earlier stage saved.

### Retries and polling

A stage's `retry` attempts it again while it fails, after a wait that can grow each time: poll an asynchronous job until it reports `done`, or ride out eventual consistency and a flaky network (`"retry": {"attempts": 10, "delay": 0.5, "backoff": 2}`). Each attempt sends a freshly rendered request and runs every response step; only the attempt that passes saves anything.

### Parallel stages and load checks

A stage's `parallel` sends its request many times at once (`repeat`) or once per parameter set (`foreach`), with a concurrency cap and a rate limit. Its report sums the run up: iterations passed, failed and cancelled, wall time, throughput and p50/p95/p99 latency. `thresholds` fail the stage below a success ratio or above a latency (`"thresholds": {"min_success_ratio": 0.99, "max_p95_ms": 300}`), letting it run on after failed requests as long as enough pass, and `stats_as` saves the numbers for a later stage.

### Common data context

A key-value store persists throughout scenario execution. Variables, fixtures, and saved response data all live here. Use template expressions (`{{ var }}`) in any request **value** — substitution happens dynamically before each stage. (Dict keys are not substituted; `HTTPCHAIN029` flags a template in a key.) Built-in functions give the values tests keep needing without a fixture: the time (`now()`, `timestamp()`), base64, JSON and URL encoding, and SHA-256, MD5 and HMAC-SHA256 digests for signing a request.

### Request bodies

JSON, MessagePack, form, XML, text, base64, a binary file and GraphQL, and multipart uploads that mix form fields with files: each file read from a path or given inline, several under one name if need be, with its own filename and content type.

### Response processing

-   **JMESPath** — Assert on values in JSON or MessagePack responses directly (`"jmespath": {"data.id": 42, "items": {"length": 3}}`), or extract them for later stages
-   **Regex** — Save values from bodies that are not JSON, such as a CSRF token from an HTML form (`"regex": {"csrf": "name=\"csrf\" value=\"([^\"]+)\""}`)
-   **JSON Schema** — Validate response structure against a schema, inline or from a file, or one inside a document you already have: `"schema": "./openapi.json#/components/schemas/User"` checks the response against an OpenAPI component, its `$ref`s resolved across the document and into local files, never over the network
-   **User functions** — Call Python functions for custom extraction, verification, or [authentication](https://www.python-httpx.org/advanced/authentication/#custom-authentication-schemes)
-   **Failure reports** — A failing verify step lists every check that failed, not only the first, and the report gives the request as a ready-to-run `curl` command beside the request and response it shows

### Socket protocols via adapters

Not every service a test talks to speaks HTTP. A `connection` stage drives a long-lived connection through an adapter, a small Python class you write that connects, sends one message and decodes the next: `"connection": {"name": "device", "send": {"op": "ping"}, "expect": {"match": {"op": "pong"}, "timeout": 2}}`. Every message received is queued for the stages that wait for it; `expect` takes the one that matches, asserts that none arrives (`absent`) or that the other side hangs up (`closed`), and the same `verify` and `save` steps an HTTP stage uses check it. HTTP and connection stages mix in one chain, sharing what they save. See [Connections](https://aeresov.github.io/pytest-httpchain/usage/connections/).

### Scenario-wide client settings

A scenario's `client` block sets up the HTTP client all its stages share, once: a base URL their relative URLs are appended to, headers and query parameters sent with every request, timeout, redirects, proxy, HTTP/2 and connection pool. A stage overrides what it needs.

### Authentication

Basic, digest and bearer authentication are built in, for the whole scenario or one request: `"auth": {"bearer": "{{ token }}"}` sends the token a login stage saved, or a fixture returned. `"auth": false` exempts a public endpoint, and a Python function covers any other scheme. Put the login and the base URL in one file, and each scenario takes them over with one line: see [Shared Login and Base URL](https://aeresov.github.io/pytest-httpchain/usage/shared-login/).

### Import recorded traffic

Start from traffic you already have: `pytest-httpchain import har session.har` turns a browser's HAR export into a scenario, a stage per request, and `pytest-httpchain import curl '...'` does the same for curl commands from an API's docs or a failing stage's report. It sets the base URL, maps query strings, JSON, form and multipart bodies and Basic or Bearer credentials into the dialect, leaves out the transport headers and static assets, and leaves out the credentials it recognizes: tokens, passwords, API keys and cookies become placeholders read from environment variables. What it writes passes `validate`.

### Full pytest integration

Markers, fixtures, parametrization, and other plugins work as expected. You're not locked into a separate ecosystem.

## Quick Start

Install the plugin (it needs Python 3.12 or newer):

```bash
pip install pytest-httpchain
```

Create a JSON test file named like `test_<name>.<suffix>.json` (default suffix is `http`). This one, `test_pypi.http.json`, asks PyPI's public API for a project's latest version, then looks that version up:

```json
{
    "client": {
        "base_url": "https://pypi.org/pypi"
    },
    "substitutions": [
        {"vars": {"project": "httpx"}}
    ],
    "stages": [
        {
            "name": "find the latest version",
            "request": {
                "url": "/{{ project }}/json"
            },
            "response": [
                {"verify": {"status": 200}},
                {"save": {"jmespath": {"latest": "info.version"}}}
            ]
        },
        {
            "name": "look that version up",
            "request": {
                "url": "/{{ project }}/{{ latest }}/json"
            },
            "response": [
                {
                    "verify": {
                        "status": 200,
                        "jmespath": {
                            "info.name": "{{ project }}",
                            "info.version": "{{ latest }}"
                        }
                    }
                }
            ]
        }
    ]
}
```

Run it with pytest, like any other test:

```bash
pytest test_pypi.http.json -v
```

```text
test_pypi.http.json::pypi::test 0 - find the latest version PASSED       [ 50%]
test_pypi.http.json::pypi::test 1 - look that version up PASSED          [100%]
```

The first stage saves `latest` from the response, and the second one uses it in its URL and its checks. If the first stage fails, the second is skipped.

### A longer example

Stages can also send a body, and clean up after the others. `api.example.com` stands for your own API here:

```json
{
    "client": {
        "base_url": "https://api.example.com"
    },
    "substitutions": [
        {
            "vars": {
                "user_id": 1
            }
        }
    ],
    "stages": {
        "get_user": {
            "request": {
                "url": "/users/{{ user_id }}"
            },
            "response": [
                {
                    "verify": {
                        "status": 200
                    }
                },
                {
                    "save": {
                        "jmespath": {
                            "user_name": "user.name"
                        }
                    }
                }
            ]
        },
        "update_user": {
            "request": {
                "url": "/users/{{ user_id }}",
                "method": "PUT",
                "body": {
                    "json": {
                        "user": {
                            "name": "{{ user_name }}_updated",
                            "timestamp": "{{ now() }}"
                        }
                    }
                }
            },
            "response": [
                {
                    "verify": {
                        "status": 200
                    }
                }
            ]
        },
        "cleanup": {
            "always_run": true,
            "request": {
                "url": "/cleanup",
                "method": "POST"
            },
            "response": [
                {
                    "verify": {
                        "status": 200
                    }
                }
            ]
        }
    }
}
```

Scenario we created:

-   the scenario's HTTP client gets a base URL, so every stage gives only its path
-   common data context is seeded with the first variable `user_id`
-   **get_user**  
    url is assembled using `user_id` variable from common data context, and appended to the base URL  
    HTTP GET call is made  
    we verify the call returned code 200  
    assuming JSON body is returned, we extract a value by JMESPath expression `user.name` and save it to common data context under `user_name` key
-   **update_user**  
    url is assembled using `user_id` variable from common data context  
    we create JSON body in place using values from common data context, and the current UTC time from the built-in `now()`  
    HTTP PUT call with body is made  
    we verify the call returned code 200
-   **cleanup**  
    finalizing call meant for graceful exit  
    `always_run` parameter means this stage will be executed regardless of errors in previous stages

For detailed usage guide see the [full documentation](https://aeresov.github.io/pytest-httpchain), and the [CLI reference](https://aeresov.github.io/pytest-httpchain/cli/) for the offline authoring commands.

## Installation

Install normally via package manager of your choice from PyPi:

```bash
pip install pytest-httpchain
```

or directly from Github, in case you need a particular ref:

```bash
pip install 'git+https://github.com/aeresov/pytest-httpchain@main'
```

## Configuration

-   Test file discovery is based on this name pattern: `test_<name>.<suffix>.json`, or `test_<name>.<suffix>.jsonc`.
    The suffix is configurable via the `httpchain_suffix` pytest ini option, default value is **http**.
-   `$include`/`$merge` instructions (and their legacy alias `$ref`) can point to other files using relative paths; absolute paths are rejected for security, and every reference must resolve inside the root path (pytest's `rootdir` when collecting; `--root-path` for the CLI).
    You can limit the depth of relative path traversal using the `httpchain_ref_parent_traversal_depth` ini option, default value is **3**.
-   Template expressions support list/dict comprehensions. You can limit the maximum comprehension length using the `httpchain_max_comprehension_length` ini option, default value is **50000**.
-   Parallel stage iterations (repeat/foreach) have a safety limit configurable via the `httpchain_max_parallel_iterations` ini option, default value is **10000**.
-   A failing stage's report prints the values of credentials in headers, URLs and bodies as `[REDACTED]`, keeping their names. A name is a credential's when it is listed or ends in a word for a secret (`clientSecret`, `X-Vault-Token`). The lists are set by three ini options: `httpchain_redact_headers`, default **Authorization Proxy-Authorization Cookie Set-Cookie X-API-Key API-Key X-Auth-Token**; `httpchain_redact_query_params`, default **access_token refresh_token id_token api_key apikey client_secret password token**; and `httpchain_redact_message_keys`, for the fields of bodies and of a connection stage's messages, default both lists lowercased. A `!name` entry shows one name, and an empty value disables a list. A response that quotes one of the values hidden in its request has it hidden too. Otherwise bodies other than JSON, MessagePack, forms and multipart are not redacted, and DEBUG logs never are. See [Secrets in reports](https://aeresov.github.io/pytest-httpchain/getting-started/#secrets-in-reports).

### HAR export

Pass `--httpchain-output-dir DIR` on the pytest command line to write an [HAR](http://www.softwareishard.com/blog/har-12-spec/) file (and a "HAR File" report section) capturing each test's HTTP traffic:

```bash
pytest --httpchain-output-dir ./har-output
```

HAR files contain full requests/responses **including credential headers and saved tokens**: a HAR is usually replayed, which needs the real values, so nothing is redacted unless the `httpchain_har_redact` ini option is `true` (it applies the report's rules, bodies included, and such a file cannot be replayed as it is). Scrub them before sharing. Bodies are embedded complete and uncapped (binary bodies grow ~33% as base64), so scenarios that transfer large payloads produce large `.har` files. See the [HAR export docs](https://aeresov.github.io/pytest-httpchain/getting-started/#har-export).

## AI agent support

`pytest-httpchain` ships a scenario validator to help AI coding agents (and humans) author and check test scenarios.

### Scenario validation

Validate scenario files for structure and common problems — undefined variables, variables referenced before they are saved (data-flow ordering), duplicate stage names, fixture/variable conflicts, no-op `verify` steps, and contradictory body checks. Name the files, or a directory to check every scenario pytest would collect in it:

```bash
uvx pytest-httpchain validate tests/test_login.http.json
uvx pytest-httpchain validate tests/
```

Each finding carries a stable diagnostic code (`HTTPCHAINxxx`) and a severity — the [full code reference](https://aeresov.github.io/pytest-httpchain/diagnostics/) is on the docs site, along with a recipe for filtering the `ScenarioValidationWarning` warnings the same checks emit at pytest collection. It exits non-zero when any file is invalid, so it doubles as a CI gate. Use `--format json` for machine-readable output (editor/CI integration):

```bash
uvx pytest-httpchain validate --format json tests/test_login.http.json
```

The same checks also run automatically at **pytest collection time** — semantic errors fail collection and warnings are reported — so `pytest --collect-only` validates every scenario in your suite.

For deeper, opt-in checks, add `--deep`: it imports your `module:func` references to confirm they resolve, checks their call signatures (including the injected `response` for save/verify functions), and verifies referenced files and schemas exist. Because it imports your code it is never run at collection time; pair it with `--strict` to fail CI on any warning, and `--syspath` to add import roots:

```bash
uvx pytest-httpchain validate --deep --strict tests/test_login.http.json
```

### Editor schema

A JSON Schema is published for as-you-type validation and autocomplete. Reference it from your test files:

```json
{
    "$schema": "https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json"
}
```

The hosted schema at the unversioned URL tracks the `main` branch (it is redeployed on every push, so it may describe unreleased changes). To pin the schema for a release, use its versioned URL:

```json
{
    "$schema": "https://aeresov.github.io/pytest-httpchain/schema/v0.27.0/scenario.schema.json"
}
```

or emit the schema matching your installed version locally:

```bash
uvx pytest-httpchain schema > scenario.schema.json
```

### Inspecting scenarios

More read-only commands help author and debug scenarios offline — no network, no test run:

```bash
# Print a scenario with all $ref/$include/$merge inlined and deep-merged, as strict JSON (comments dropped)
uvx pytest-httpchain resolve tests/test_login.http.json

# Summarize stages and the variable data-flow (which stage saves what, who consumes it)
uvx pytest-httpchain show tests/test_login.http.json

# Render the stage data-flow as a Mermaid flowchart
uvx pytest-httpchain graph tests/test_login.http.json
```

## Documentation

-   [Full Documentation](https://aeresov.github.io/pytest-httpchain) - Complete usage guide
-   [Changelog](https://github.com/aeresov/pytest-httpchain/blob/main/CHANGELOG.md) - Release notes

## Thanks

This project was inspired by [Tavern](https://github.com/taverntesting/tavern) and [pytest-play](https://github.com/davidemoro/pytest-play).  

[httpx](https://www.python-httpx.org) does comms.  
[Pydantic](https://docs.pydantic.dev) keeps structure.  
[simpleeval](https://github.com/danthedeckie/simpleeval) powers templates.  
[pytest-datadir](https://github.com/gabrielcnr/pytest-datadir) saved me a lot of elbow grease while testing.
