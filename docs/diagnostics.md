# Validation diagnostics

Every finding from the scenario validator carries a **stable diagnostic code**
(`HTTPCHAINxxx`), a severity, a human-readable message and (where meaningful) a
location, so tooling can filter, sort and route diagnostics deterministically.

You meet these codes in three places:

- `pytest-httpchain validate` output (and its `--format json` payload);
- **pytest collection**: error-severity findings fail collection, warnings are
  emitted as `ScenarioValidationWarning` in the form `[HTTPCHAINxxx] ...`;
- CI gates: `validate --strict` exits non-zero on warnings too.

Codes are append-only: a code's meaning never changes, and retired checks do
not free their numbers for reuse.

## Code reference

| Code | Severity | Meaning |
| --- | --- | --- |
| `HTTPCHAIN000` | error | Schema validation failed (Pydantic `Scenario` model), one finding per error. A field that takes a literal or a template (a GraphQL `query` or `operation_name`, an `xml` or `base64` body, a request URL, a JMESPath expression, a regex, ...) given a literal its check refuses reports that check's error alone (`Invalid GraphQL query: ...`), not also `Must contain at least one template expression`: written as a template, the value would escape the check it failed. Both are reported where the second helps: a string where the field's literal is an object or a list (GraphQL `variables`, a connection's `send`), a value holding an empty `{{ }}`, and a value holding braces that open no template (an unclosed `{{ id }`). That is as the scenario loads: a value a template rendered, checked when its stage runs (a parametrize step's at collection), is refused with its field's own error alone, a string where an object goes included: it was written as a template, and its rendered text is final |
| `HTTPCHAIN001` | error | Duplicate stage names |
| `HTTPCHAIN002` | error | Fixture and variable share the same name |
| `HTTPCHAIN003` | warning | Variable referenced but never defined/saved/fixture (typo), or saved only by earlier stages with a [`skip_if`](usage/scenarios.md#skipping-a-stage-at-runtime) or a [`skip`, `skipif` or `xfail` mark](usage/scenarios.md#stages-a-mark-may-skip) of their own, which leave it undefined when they skip (read it with `get()`). At `auth`: the scenario's `auth` reads a value that only such a stage saves, or that only a user function may save |
| `HTTPCHAIN004` | warning | Variable referenced before it is saved or defined — saved by a later stage or by a later step of the same stage's response, or defined by a later substitution step (ordering / data-flow). At `auth`: a stage sends the scenario's `auth` before the value it reads is saved, often the login itself, which needs [`"auth": false`](usage/shared-login.md#login-in-json) |
| `HTTPCHAIN005` | warning | Stage has no verify step (no response validation) |
| `HTTPCHAIN006` | warning | Verify step asserts nothing (no-op) |
| `HTTPCHAIN007` | error | Body or header matcher `contains`/`not_contains` list the same substring, or a `verify.jmespath` matcher's `contains` and `not_contains` are the same JSON value |
| `HTTPCHAIN008` | error | Body, header or `verify.jmespath` matcher `matches`/`not_matches` list the same pattern |
| `HTTPCHAIN009` | warning | Saved variable is shadowed by a scenario-level fixture |
| `HTTPCHAIN010` | error | File not found |
| `HTTPCHAIN011` | error | Path is not a file |
| `HTTPCHAIN012` | error | `$ref` resolution failed |
| `HTTPCHAIN013` | warning | File extension is neither `.json` nor `.jsonc` |
| `HTTPCHAIN014` | error | Invalid JSON in the scenario or a file it includes, which the message then names: a syntax error (a `/*` comment never closed is one, reported at its opening; see [Comments and trailing commas](usage/scenarios.md#comments-and-trailing-commas)), a duplicate object key, bytes that are not UTF-8, or an integer too long to parse |
| `HTTPCHAIN015` | error | Failed to parse JSON file (for example, nested too deeply to parse) |
| `HTTPCHAIN016` | error | Fixture referenced in a scenario-level template that cannot read it: any in `substitutions` or `ssl`, and in `client` or `auth` one the scenario's `fixtures` does not list (see [Shared Login and Base URL](usage/shared-login.md#what-client-and-auth-can-read)) |
| `HTTPCHAIN017` | error | Scenario-level template references an undefined name, or one a stage saves, which only `auth` can read |
| `HTTPCHAIN018` | warning | Verify expression is not a template (`{{ }}`) — cannot evaluate to the required bool |
| `HTTPCHAIN019` | error | Invalid pytest marker expression (scenario or stage `marks`); at collection also a mark pytest refuses: one the run does not register under strict markers, or `parameterize` for `parametrize` |
| `HTTPCHAIN020` | warning | Referenced file does not exist (deep, opt-in): a file path (`ssl`, a `binary` body, a file a `files` or `multipart` body uploads), a body schema file, or a local file a body schema's `$ref` or `$dynamicRef` names. A path or a schema file the operating system refuses to look for (a name too long, a directory you may not search) is not found either; up to Python 3.13 the finding ends with the system's reason, such as `: File name too long`. A file a `$ref` names that the system refuses to look for is one that does not exist, on every Python |
| `HTTPCHAIN021` | warning | A body schema cannot be used (deep): its file is not JSON, its JSON pointer leads nowhere, an `$id` on the pointer's way or in the schema cannot be read (not a string, or not a URI), the schema it selects is not valid, or a `$ref` or `$dynamicRef` it reaches does not resolve (not a string, remote, an absolute path, more `../` than `httpchain_ref_parent_traversal_depth`, outside the root, a pointer to nothing, a malformed `$id`) or points to an invalid schema |
| `HTTPCHAIN022` | warning | User function cannot be imported (deep) |
| `HTTPCHAIN023` | warning | Unexpected argument passed to a user function (deep) |
| `HTTPCHAIN024` | warning | Missing required argument for a user function (deep) |
| `HTTPCHAIN025` | info | Template parametrize values force collection-time resolution |
| `HTTPCHAIN026` | warning | `$ref` path matches files under both lookup bases (ambiguous) |
| `HTTPCHAIN027` | warning | User-defined name shadowed by the reserved `response` namespace |
| `HTTPCHAIN028` | warning | Scenario directive (`$include`/`$merge`) inside an inline JSON Schema — not resolved there; a JSON Schema `$ref` is, to a local file too |
| `HTTPCHAIN029` | warning | Template expression in a dict **key** — only values are substituted, so the key is sent literally (a `verify.jmespath` key is evaluated as written; one that is not valid JMESPath fails validation instead). Also raised for an [escaped](usage/substitutions.md#literal-braces) `\{{` in a key, which does nothing there: the key keeps its backslash, and its braces need no escape |
| `HTTPCHAIN030` | warning | Template expression in a `functions` substitution's **kwargs** — kwargs are passed to the function unrendered, so it arrives as literal text. Also raised for an [escaped](usage/substitutions.md#literal-braces) `\{{` there, which arrives with its backslash |
| `HTTPCHAIN031` | error | `xdist_group` marker in a **stage's** `marks`, naming a group the scenario does not declare — under `--dist loadgroup` it runs that stage apart from the rest of the scenario; put it in the scenario's `marks` (see [pytest-xdist](advanced/parallel.md#running-scenarios-in-parallel-with-pytest-xdist)) |
| `HTTPCHAIN032` | error | Stage name contains `::`, pytest's node-id separator — the stage cannot be run by its node id, and `--dist loadscope` runs it apart from the rest of the scenario |
| `HTTPCHAIN033` | error | Scenario's `xdist_group` name has a `]` after its last `@` — pytest-xdist ignores such a group, so `--dist loadgroup` does not keep the scenario's stages together |
| `HTTPCHAIN034` | error | Stage `request.url` is relative (`/users/1`, or `/users/{{ id }}`), but the scenario's `client` sets no `base_url` to resolve it against (see [Client configuration](usage/scenarios.md#client-configuration)) |
| `HTTPCHAIN035` | warning | A [built-in function](usage/substitutions.md#built-in-functions) that is no use as a value (a time, encoding, URL or hashing helper, `uuid4`, `env`, `rand` or `randint`) used without calling it (`{{ now }}` for `{{ now() }}`, `{{ env }}`, or `str(timestamp)`) — the template gets the function itself, not its value, and one that renders to a function fails the stage (a parametrize value, collection; a scenario-level template, scenario initialization, or collection for the `substitutions` of a scenario whose parametrize values are templates, which resolves them there) |
| `HTTPCHAIN036` | warning | A [built-in's](usage/substitutions.md#your-names-come-first) name the scenario defines too, used as a function where that definition is not in scope (in another stage, in a scenario-level template, in a step before the one defining it): called (`timestamp()`) where the scenario's is a fixture or function substitution, or handed to a function that takes one: as a `key=` (`sorted(rows, key=len)`), or to your own function or a method of your fixture's object (`sign(timestamp)`, `helper.ids(uuid4)`) where the scenario's is a fixture or function substitution — the built-in runs in its place, silently. A save or variable handed to your function out of scope is a missing name (`HTTPCHAIN003`/`004`, `016`/`017`): the function gets the built-in function in its value's place |
| `HTTPCHAIN037` | warning | A template in a stage (not a parametrize value: see `HTTPCHAIN038`) that is no single [expression](usage/substitutions.md#template-expressions) the engine evaluates, as its text alone shows: a syntax error (`{{ 1 + }}`, or a dict literal whose `}` runs into the template's closing `}}`, as in `{{ {'a': 1}}}`), more than one statement (`{{ a; b }}`), an assignment (`{{ user.active = True }}` where `==` was meant, `+=`, `:=`) or another statement, a kind of expression the engine does not evaluate (a lambda, a set comprehension, `*` unpacking outside a list literal, `yield`, `await`), an attribute it does not read (`doc._id`, for which write `doc['_id']`, or `'{}'.format(x)`), or a call of anything but a name or an attribute (`fns[0]()`), wherever in the template it sits, a branch never taken included — the template fails the stage. This is its only finding: the names in it are not checked. A refusal that depends on a value (a module, a function the engine forbids) comes when the stage runs |
| `HTTPCHAIN038` | error | The same in a template resolved before any stage runs, so that nothing runs: a scenario-level one (`substitutions`, `auth`, `ssl`, `client`), which fails scenario initialization and every stage with it (the scenario's collection, for `substitutions` a templated parametrize value resolves there), or a stage's parametrize value, which fails the scenario's collection |
| `HTTPCHAIN039` | error | A directory given to [`validate`](cli.md#validate) holds no scenario file: none named `test_<name>.<suffix>.json` or `.jsonc` for the suffix searched by, outside the directories pytest skips — so a mistyped path, or a suffix that names no file, cannot pass the gate as an empty run |
| `HTTPCHAIN040` | warning | A parallel stage's [`stats_as`](advanced/parallel.md#saving-the-stats) names a variable its own response saves too — the stats are saved after the response steps' saves and replace that one, which no later stage can read. When the stage runs, a name only a `user_functions` save returns, which `validate` cannot see, raises the same warning |
| `HTTPCHAIN041` | error | A connection stage sets what only an HTTP stage has, which fails it (or, for `response_codec`, does nothing): `parallel`, `response_codec` (`json` or `msgpack`; its default, `auto`, is no setting), a verify step's `status`, `headers` or `body` text matchers (`contains`, `not_contains`, `matches`, `not_matches`), `save.regex`, or a response step that reads the `response` namespace. One finding per field; check the message with `verify.jmespath` instead |
| `HTTPCHAIN042` | error | A stage's `connection.name` is not one of the scenario's `connections` |
| `HTTPCHAIN043` | error | A connection stage that takes no message (no `expect`, or an `absent` one, and no `open: true` without an `expect`) has a response step that reads one: `verify.jmespath`, `verify.body.schema`, `save.jmespath`, or verify or save `user_functions` (called with `message=`). Other steps run there; a read of `message` in one is undefined (`HTTPCHAIN003`) |
| `HTTPCHAIN044` | error | A stage without `open: true` uses a connection that is closed by then whatever ran before it: an earlier stage that cannot skip closed it (`close: true`) and nothing reopened it, or, from its second parametrize instance on, the stage's own `close: true`. A closed connection is never reopened implicitly, so the stage fails; set `open: true` to connect again. A close in a stage that may skip is not reported |
| `HTTPCHAIN045` | warning | User-defined name `message` or `sent` (a substitution, fixture, parametrize or foreach parameter, or a save) where a connection stage binds that name: in its response steps (and, for `sent`, its `expect`) the stage's message, or what its `send()` returned, shadows it. Also raised for a save of that name on such a stage, at runtime too for a name only a `user_functions` save returns |
| `HTTPCHAIN046` | warning | A connection's adapter cannot be used (deep): it cannot be imported, or is no class; a method the plugin calls (`connect(timeout)`, `send(message)`, `receive(timeout)`, `close()`) is missing, only `ProtocolAdapter`'s stub, or cannot take those arguments; or the constructor does not take the connection's `params` (an unknown one, or a required one missing) |
| `HTTPCHAIN047` | warning | The scenario's `auth` reads a name that is both a variable of the scenario's `substitutions` and saved by a stage, and a later stage sends the `auth`. [`auth` takes the scenario's variable](usage/shared-login.md#what-client-and-auth-can-read), where the stages' own templates read the saved value, so the login that goes out is not the saved one: rename one of the two. When the scenario runs, a name only a `user_functions` save returns, which `validate` cannot see, raises the same warning |

## Deep (opt-in) checks

These codes come from *deep* validation (`validate --deep`), which imports
your user modules and touches the filesystem — so it is opt-in and never runs
at pytest collection time:

- `HTTPCHAIN020`, `HTTPCHAIN021`: referenced files and body schemas;
- `HTTPCHAIN022`, `HTTPCHAIN023`, `HTTPCHAIN024`: user functions, their
  imports and signatures (a verify or save function on a connection stage is
  checked as called with `message=`);
- `HTTPCHAIN046`: connection adapters.

Deep findings are always warnings; pair `--deep` with `--strict` to fail CI on
them.

A deep check that raises does not end the run: what it raised is one more
finding of the file, `Cannot finish checking the user functions: ...`, under
the code of the check that raised (`HTTPCHAIN020` for the referenced files,
`HTTPCHAIN021` for a body schema, `HTTPCHAIN022` for the user functions,
`HTTPCHAIN046` for the connection adapters), in place of the findings that
check did not get to. The file's other checks, and the other files, are
reported as usual.

## Filtering collection warnings

At collection time, **warning**-severity findings are emitted as
`pytest_httpchain.ScenarioValidationWarning` (error-severity findings fail
collection outright, and **info** findings — `HTTPCHAIN025` — never affect
validity, are exempt from `--strict`, and are not warned about at collection).
Standard warning filters apply — e.g. to silence one code project-wide:

```ini
# pytest.ini
[pytest]
filterwarnings =
    ignore:.*HTTPCHAIN005.*:pytest_httpchain.ScenarioValidationWarning
```
