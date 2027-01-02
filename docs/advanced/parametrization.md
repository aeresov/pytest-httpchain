# Parametrization

Stage parametrization allows running a stage multiple times with different values, similar to pytest's `@pytest.mark.parametrize`.

## Individual Parameters

Run a stage with different values for a single parameter:

```json
{
    "stages": [
        {
            "name": "test_users",
            "parametrize": [
                {
                    "individual": {
                        "user_id": [1, 2, 3, 4, 5]
                    }
                }
            ],
            "request": {
                "url": "https://api.example.com/users/{{ user_id }}"
            },
            "response": [
                {"verify": {"status": 200}}
            ]
        }
    ]
}
```

This creates 5 test runs, one for each user ID.

### With Custom IDs

```json
{
    "parametrize": [
        {
            "individual": {
                "status_code": [200, 404, 500]
            },
            "ids": ["success", "not_found", "server_error"]
        }
    ]
}
```

## Combinations

Run a stage with multiple parameter combinations:

```json
{
    "stages": [
        {
            "name": "test_endpoints",
            "parametrize": [
                {
                    "combinations": [
                        {"method": "GET", "endpoint": "/users"},
                        {"method": "GET", "endpoint": "/posts"},
                        {"method": "POST", "endpoint": "/users"},
                        {"method": "DELETE", "endpoint": "/users/1"}
                    ]
                }
            ],
            "request": {
                "url": "https://api.example.com{{ endpoint }}",
                "method": "{{ method }}"
            }
        }
    ]
}
```

Every combination must have the same keys, and each key becomes a stage
parameter. A single key works too: the step then behaves exactly like
`individual` with the same values.

### With Custom IDs

```json
{
    "parametrize": [
        {
            "combinations": [
                {"role": "admin", "can_delete": true},
                {"role": "user", "can_delete": false},
                {"role": "guest", "can_delete": false}
            ],
            "ids": ["admin_perms", "user_perms", "guest_perms"]
        }
    ]
}
```

## Multiple Parameter Sets

Chain multiple parameter definitions:

```json
{
    "parametrize": [
        {
            "individual": {
                "env": ["dev", "staging", "prod"]
            }
        },
        {
            "individual": {
                "format": ["json", "xml"]
            }
        }
    ]
}
```

This creates a cross-product: 3 environments × 2 formats = 6 test runs.

## Parametrizing the Whole Scenario

Stage `parametrize` repeats one stage within the scenario's single chain. Every
run shares the chain's saved values and HTTP client, and the stages after it see
what the last run saved. To run the whole chain once per value instead, each
run starting fresh, give the scenario a `parametrize` mark with `scope='class'`
and list the parameter's name in its `fixtures`:

```json
{
    "fixtures": ["tenant"],
    "marks": ["parametrize('tenant', ['acme', 'globex'], scope='class')"],
    "stages": [
        {
            "name": "create",
            "request": {"url": "https://api.example.com/{{ tenant }}/items", "method": "POST"},
            "response": [
                {"verify": {"status": 201}},
                {"save": {"jmespath": {"item_id": "id"}}}
            ]
        },
        {
            "name": "read",
            "request": {"url": "https://api.example.com/{{ tenant }}/items/{{ item_id }}"},
            "response": [{"verify": {"status": 200}}]
        }
    ]
}
```

This runs `create[acme]`, `read[acme]`, `create[globex]`, `read[globex]`: one
chain per value, each with its own saved values and HTTP client. The mark is
pytest's own, so it takes `ids`, and several names at once, each of them listed
in `fixtures`: `parametrize('tenant,plan', [('acme', 'free'), ('globex', 'pro')], scope='class')`.
The scenario's `client` and `auth` can read the parameter, as they read a
[fixture](../usage/shared-login.md#login-in-python). A stage may have a
`parametrize` of its own as well, which repeats it within each run:
`create[s-acme]`, `create[l-acme]`, `read[acme]`, then the same for `globex`.
A value listed twice is two runs: `['acme', 'acme']` runs `create[acme0]`,
`read[acme0]`, then `create[acme1]`, `read[acme1]`.

Both parts are needed:

-   **Without `scope='class'`** the stages vary in place, as with stage
    `parametrize`: `create[acme]`, `create[globex]`, `read[acme]`,
    `read[globex]`, all in one chain. `read[acme]` then requests
    `/acme/items/` with the `item_id` that `create[globex]` saved, and neither
    `validate` nor the run warns of it.
-   **Without the name in `fixtures`** collection fails, in pytest's words:
    `In test_tenants.http.json::tenants::test 0 - create: function uses no argument 'tenant'`.
    `validate` does not say so beforehand. It only warns that `tenant` may be
    undefined (`HTTPCHAIN003`).

[pytest-repeat](https://github.com/pytest-dev/pytest-repeat) is the first case:
`pytest --count 2` repeats each stage in place (`login[1-2]`, `login[2-2]`,
`create[1-2]`, `create[2-2]`, ...), so a scenario that creates and deletes
creates twice, then deletes twice. `--count 2 --repeat-scope class` runs the
whole scenario twice, one chain after the other. A scenario run once per value
repeats each stage within each value's run: `create[acme-1-2]`,
`create[acme-2-2]`, `delete[acme-1-2]`, `delete[acme-2-2]`, then the same for
`globex`.

The values can come from Python instead: list a `class`-scoped fixture with
`params` in the scenario's `fixtures`. Listed on only some stages, it varies in
place like stage `parametrize` (and draws a warning when two or more stages
request it). See [Parametrized fixtures](../usage/scenarios.md#parametrized-fixtures).

## Template Expressions in Parameters

Parameter values can use template expressions:

```json
{
    "substitutions": [
        {
            "vars": {
                "test_users": [
                    {"id": 1, "name": "Alice"},
                    {"id": 2, "name": "Bob"}
                ]
            }
        }
    ],
    "stages": [
        {
            "name": "dynamic_params",
            "parametrize": [
                {
                    "individual": {
                        "user": "{{ test_users }}"
                    }
                }
            ],
            "request": {
                "url": "https://api.example.com/users/{{ user.id }}",
                "headers": {
                    "X-User-Name": "{{ user.name }}"
                }
            }
        }
    ]
}
```

An object from scenario `vars` reads by attribute (`{{ user.id }}`) or by key
(`{{ user['id'] }}`), as a dict from a fixture or a `combinations` parameter
does (see [Reading objects](../usage/substitutions.md#reading-objects)).

A `combinations` step can be one template for the whole list, such as
`"combinations": "{{ test_users }}"`: each object in it is one combination, whose
keys name the stage parameters (`{{ id }}`, `{{ name }}`). An object nested inside
a combination from `vars` is a namespace like any other `vars` value.

A template given for a whole list must render a list, or a tuple such as
`{{ tuple(test_users) }}`. One that renders another template string fails
collection, naming the step and the stage.

## Parameter Values from a File

A list of values can live in a file of its own, which
[`$include`](ref-merging.md) puts in its place:

```json
{
    "stages": [
        {
            "name": "get_user",
            "parametrize": [
                {"individual": {"user_id": {"$include": "data/user_ids.json"}}}
            ],
            "request": {"url": "https://api.example.com/users/{{ user_id }}"},
            "response": [{"verify": {"status": 200}}]
        }
    ]
}
```

With `[101, 102, 103]` in `data/user_ids.json`, a path relative to the
scenario file, this runs `get_user[101]`, `get_user[102]` and `get_user[103]`.
A `combinations` list is included the same way, from a file holding a list of
objects (`"combinations": {"$include": "data/roles.json"}`), and a
[JSON pointer](ref-merging.md#json-pointer-references) takes one list out of a
file that holds several (`{"$include": "data/users.json#/ids"}`). A `parallel`
stage's [`foreach`](parallel.md#foreach-mode) takes its lists from a file
likewise.

## Test IDs

Without `ids`, each run's test id is built from its values, as with pytest's own
parametrize: a string, number or boolean appears as is (`[1]`, `[GET-/users]`),
anything else as its parameter name and position (`[user0]`).

A template that draws values at random (`uuid4()`, `rand()`, `randint()`) or
reads the clock (`now()`, `timestamp()`) is resolved when the scenario is
collected, and every
[pytest-xdist](parallel.md#running-scenarios-in-parallel-with-pytest-xdist)
worker collects on its own. Each worker then gets different ids, and the run
stops with "Different tests were collected between gw0 and gw1". Give such a
step explicit `ids`:

```json
{
    "parametrize": [
        {
            "combinations": "{{ [{'token': uuid4()} for _ in range(2)] }}",
            "ids": ["token_a", "token_b"]
        }
    ]
}
```

Under `--dist loadscope`, an id containing `::`, such as the one built from the
value `"::1"`, fails collection: loadscope would run that stage apart from the
rest of the scenario (see
[pytest-xdist](parallel.md#running-scenarios-in-parallel-with-pytest-xdist)).
Give the step explicit `ids` there too.

## Complete Example

A request body is a structured, typed value (a JSON body, a form body, …), not a plain string — so template expressions go **inside** a body type, such as `{"json": "{{ payload }}"}`, never as the whole `body` value. Because the body type is fixed by structure, a stage that sends a body and one that doesn't are written as separate stages.

This scenario combines scenario-level substitutions, two parametrized stages (a body-less read and a templated-body write), custom ids, and templated `url`/`status`:

```json
{
    "substitutions": [
        {
            "vars": {
                "base_url": "https://api.example.com"
            }
        }
    ],
    "stages": [
        {
            "name": "read_operations",
            "parametrize": [
                {
                    "combinations": [
                        {"path": "/users", "expected_status": 200},
                        {"path": "/users/999", "expected_status": 404}
                    ],
                    "ids": ["list_users", "user_not_found"]
                }
            ],
            "request": {
                "url": "{{ base_url }}{{ path }}",
                "method": "GET"
            },
            "response": [
                {
                    "verify": {
                        "status": "{{ expected_status }}"
                    }
                }
            ]
        },
        {
            "name": "create_user",
            "parametrize": [
                {
                    "combinations": [
                        {"payload": {"name": "Alice"}, "expected_status": 201},
                        {"payload": {"name": "Bob"}, "expected_status": 201}
                    ],
                    "ids": ["create_alice", "create_bob"]
                }
            ],
            "request": {
                "url": "{{ base_url }}/users",
                "method": "POST",
                "body": {"json": "{{ payload }}"}
            },
            "response": [
                {
                    "verify": {
                        "status": "{{ expected_status }}"
                    }
                }
            ]
        }
    ]
}
```
