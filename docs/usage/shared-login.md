# Shared Login and Base URL

A suite usually talks to one server as one user. Say both once, in a file of their own, and each
scenario takes them over with one line:

```json
{
    "$merge": "shared.json",
    "stages": {
        "profile": {
            "request": {"url": "/me"},
            "response": [{"verify": {"status": 200}}]
        }
    }
}
```

Every stage goes to the shared address and is logged in, and says neither. `$merge` is a
[reference](../advanced/ref-merging.md): what the shared file holds is merged with the keys beside
it. The shared file comes in
two forms: the login is a [pytest fixture](#login-in-python), once per run, or a
[stage](#login-in-json), once per scenario file.

| | In Python | In JSON |
|---|---|---|
| Logins | One per run, one per process with [pytest-xdist](../advanced/parallel.md#running-scenarios-in-parallel-with-pytest-xdist) | One per scenario file |
| The server's address | From a fixture, which may start the server | From the environment, or from a fixture too |
| A token that expires during the run | Every file after that fails | Each file gets a new one |
| A new login ends the user's last session | Works in one process | Works in one process |
| A failed login | Each stage is an error at its setup, with the fixture's message | The `login` stage fails and the rest of its file is skipped; its report has the request and the response, the password hidden |

Choose Python when logging in is slow or limited, or takes more than a request. Choose JSON when a
token does not last, or to see a failed login's request and response. It needs no Python where the
server is already running.

## Login in Python

`shared.json` lists two fixtures and reads them in `client` and `auth`:

```json
{
    "fixtures": ["server_url", "token"],
    "client": {"base_url": "{{ server_url }}"},
    "auth": {"bearer": "{{ token }}"}
}
```

```python
# conftest.py
import os

import httpx
import pytest


@pytest.fixture(scope="session")
def server_url():
    # Or start your server here, and yield its address.
    return os.environ["API_URL"]


@pytest.fixture(scope="session")
def token(server_url):
    # Read here, not passed in: pytest prints a failing function's arguments.
    credentials = {"username": "demo", "password": os.environ["API_PASSWORD"]}
    try:
        response = httpx.post(f"{server_url}/login", json=credentials)
        response.raise_for_status()
        return response.json()["token"]
    except Exception as e:
        # The message alone: with --tb=long or -l, pytest would print the password too.
        pytest.fail(f"login failed: {e!r}", pytrace=False)
```

-   **List the fixtures in the scenario's `fixtures`**, as above. One that only stages request is
    refused (`HTTPCHAIN016`), since `client` and `auth` are the scenario's.
-   **They need `class` scope or wider.** A fixture of function scope is torn down after each stage,
    and the client and the login outlive it. Reading one fails the run with a message that says so.
    The same goes for a value that a `parametrize` mark sets in a fixture's place: give the mark
    `scope='class'`.
-   **A fixture with `params`** gives each param its own address and login: the scenario
    [runs once per param](scenarios.md#parametrized-fixtures). Where one stage has a fixture set up
    anew, by a mark like `parametrize('tenant', ['other'], indirect=True)`, that stage gets the
    address and the login of its own param, and the next one those of the scenario's again.
-   **Any scheme works**, not only `bearer`. A user function can take a fixture:
    `"auth": {"name": "sso:log_in", "kwargs": {"url": "{{ server_url }}"}}`. It runs once for the
    scenario, or once per param. If it fails, the login is not tried again: the stages after it are
    skipped, and an `always_run` stage that sends the login fails with the same message. pytest
    prints the arguments of a function that calls `pytest.fail()`, so have it read a password itself,
    or pass `pytrace=False` as above.

## Login in JSON

`shared.json` has the login as a stage, which saves the token that `auth` reads:

```json
{
    "client": {"base_url": "{{ env('API_URL') }}"},
    "auth": {"bearer": "{{ token }}"},
    "stages": {
        "login": {
            "request": {
                "url": "/login",
                "method": "POST",
                "auth": false,
                "body": {"json": {"username": "demo", "password": "{{ env('API_PASSWORD') }}"}}
            },
            "response": [
                {"verify": {"status": 200}},
                {"save": {"jmespath": {"token": "token"}}}
            ]
        }
    }
}
```

-   **`"auth": false`** is what lets `login` run: there is no token to send yet. Without it the
    stage fails before it sends anything, and `validate` says so beforehand (`HTTPCHAIN004`).
-   **`login` comes first.** The stages of a referenced file go before the ones beside the `$merge`.
-   **Write `stages` the same way in both files**, as an object here. One object and one list do not
    [merge](../advanced/ref-merging.md#merge-rules): the scenario fails to load.
-   **The login follows the save.** When a later stage saves `token` again, the stages after it send
    the new one.
-   **If a fixture starts the server**, list it in `fixtures` and read it in `client`, as in the
    Python form. The rest stays as it is.
-   **[Picking one stage](scenarios.md#running-part-of-a-scenario)**, as `pytest --lf` or an IDE
    does, runs its login too.

## Stages Without the Login, or With Another

A public endpoint sets `"auth": false`. A stage that needs another user sets an `auth` of its own:

```json
{
    "$merge": "shared.json",
    "stages": {
        "health": {
            "request": {"url": "/health", "auth": false},
            "response": [{"verify": {"status": 200}}]
        },
        "report": {
            "request": {
                "url": "/admin/report",
                "auth": {"basic": {"username": "admin", "password": "{{ env('ADMIN_PASSWORD') }}"}}
            },
            "response": [{"verify": {"status": 200}}]
        }
    }
}
```

## A File With Another Login

References [add, they do not override](../advanced/ref-merging.md#merge-rules), so a file
cannot take all of `shared.json` and change its `auth`. It takes the address alone, and says the
rest itself. With the login in Python, that includes the fixtures `client` and `auth` read:

```json
{
    "fixtures": ["server_url", "admin_token"],
    "client": {"$include": "shared.json#/client"},
    "auth": {"bearer": "{{ admin_token }}"},
    "stages": {
        "report": {
            "request": {"url": "/admin/report"},
            "response": [{"verify": {"status": 200}}]
        }
    }
}
```

`$include` is the same reference under its other name, written where it stands alone. If several
files need this, give them a shared file too.

## What `client` and `auth` Can Read

| | Scenario `substitutions` | The scenario's `fixtures` | Values stages save |
|---|---|---|---|
| `client` | yes | yes | no: the client is there before any stage runs |
| `auth` | yes | yes | yes |
| `ssl`, `substitutions` | yes | no | no |

-   Neither reads a stage's own `substitutions`, `fixtures` or parameters: a stage variable named
    `token` does not change the login.
-   `get()` and `exists()` need the name written out, as in `get('token')`. They look up a name put
    together at run time among the scenario's variables only.
-   Where `auth` finds a name twice, a fixture or the scenario's variable comes before the saved
    value. A stage's templates read the saved value before the variable, so a file with a variable
    named like the token its login saves sends that variable. `validate` and the run warn of it
    (`HTTPCHAIN047`): give the variable another name.
-   A login that reads a fixture or a saved value is built by the first stage that sends it, and
    kept until a stage saves one of the values it reads, or pytest sets one of the fixtures up again.
    So a function runs once per token, and a digest login keeps the server's nonce.
