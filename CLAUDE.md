# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

pytest-httpchain is a pytest plugin for declarative HTTP API integration testing. Test scenarios are defined in JSON files with `$ref` support, template expressions (`{{ expr }}`), and multi-stage request chaining.

## Commands

```bash
# Run all tests
uv run pytest

# Run a single test file or test
uv run pytest tests/integration/test_primer.py -v
uv run pytest tests/unit/test_foo.py::test_specific -v

# Faster full run. Most of the wall time is integration tests, each running a
# pytester session and an HTTP server per stage, and they are independent, so the
# suite parallelizes cleanly. CI passes `-n auto`; `addopts` has the workers
# share out what is left (`--dist=worksteal`).
uv run pytest -n auto

# Faster feedback loop while iterating. The unit suite alone is ~8,000 tests in
# a minute or two; `-m "not slow"` then drops the subprocess-spawning and
# sleep-bound integration tests (~85 of the ~620).
# Both are for iterating only — run the whole suite before pushing.
uv run pytest tests/unit
uv run pytest -m "not slow"

# Lint — `make lint` runs every gate of CI's Lint job, in its order, and stops at
# the first failure; run it before pushing.
make lint
# Each gate on its own (or without make):
uv lock --check         # uv.lock is current (CI's `uv sync --locked` fails on a stale one; a local `uv run` re-locks silently)
uv run ruff format --check .
uv run ruff check .
uv run ty check         # type check (ty is a dev dependency, locked in uv.lock)
uv run lint-imports     # import layering contracts (exhaustive: new modules fail until placed)
# The committed JSON Schema must match the pydantic models. `--check` writes
# nothing and exits non-zero naming each stale or missing file — without it a
# model change passes locally and then reddens CI on a generated file you never
# edited. After ANY pydantic model change, regenerate it with a plain run
# (`uv run python scripts/generate_schema.py`) and commit the regenerated files.
uv run python scripts/generate_schema.py --check

# Format
uv run ruff format .

# The documentation site: Zensical, configured by mkdocs.yml. The docs workflow
# runs both of these on a PR. The second reads the pages the first wrote to
# site/, for what --strict lets through: a `nav` entry without a page, a link to
# a missing file other than a .md page.
uv run zensical build --strict
uv run python scripts/check_site_links.py
uv run zensical serve   # local preview

# Validate scenario file(s), or every scenario under a directory (exits non-zero if invalid)
uv run pytest-httpchain validate tests/integration/examples/save/test_save_jmespath.http.json
uv run pytest-httpchain validate tests/integration/examples

# Deep validation (opt-in): import user functions + check signatures + referenced files
uv run pytest-httpchain validate --deep --syspath tests/integration/examples tests/integration/examples/save/test_save_user_function.http.json

# Run tests with coverage report.
# Use `coverage run -m pytest` (NOT `pytest --cov`, which is not installed): the
# plugin is imported via its pytest11 entry point before a pytest plugin could start
# recording, so `--cov` would count as missed the module-level lines of what loads
# as pytest starts (the package's `__init__.py`, plugin.py, scenario_files.py, redaction.py, adapter.py, constants.py, errors.py, warnings.py). CI uses this form.
# `parallel` + `patch=subprocess` measure pytester subprocesses too and write
# pid-suffixed data files — always `combine` before `report`.
# Run the WHOLE suite, as CI does: `fail_under = 96` applies to every `coverage
# report`, and the whole suite reaches ~99. Unit tests alone reach ~97.5, so a
# `tests/unit` report clears the floor too, but it says little of the modules
# only a pytest session runs (selection.py, scenario_hooks.py and chains.py are
# at 70-82% there).
uv run coverage run -m pytest tests
uv run coverage combine
uv run coverage report --show-missing

# Unit-only variant (faster; the floor is the whole suite's, so opt out of the gate)
uv run coverage run -m pytest tests/unit
uv run coverage combine
uv run coverage report --show-missing --fail-under=0
```

## Architecture

The plugin is a single distribution; the domain subpackages (models, templates, jsonref) and the userfunc module live under `src/pytest_httpchain/` and must not import plugin modules (enforced by import-linter).

```
src/pytest_httpchain/
├── cli.py                     # Typer CLI (validate, schema, resolve, show, graph, import har|curl), and the encoding of its standard streams: a report in the stream's own, what that lacks escaped; what is printed to be kept as a file (`_echo_file`: schema, resolve, graph, `--format json`, an import without `--output`) and stdin as UTF-8; what reads the current directory in a command says so where it cannot be read (`_reading_the_current_directory`)
├── importers/                 # `import`: recorded traffic -> starter scenario. builder (RecordedRequest -> scenario dict: base_url, params, headers, body forms, auth shorthands, secrets, by the names the report hides and a value that reads `[REDACTED]` -> env-read vars placeholders, no recorded `$ref`/`$include`/`$merge` as a key; the text written validated as a file, through the loader, before it is written), curl (shlex-based POSIX reader of curl commands, incl. format_curl's: the pipeline's command named curl, redirections and here-documents as the stdin `@-` reads, curl's URL globbing, a URL's scheme as curl finds it (one to three slashes), a URL curl refuses as malformed (a control character, a space) refused without quoting it or its command, for the password they can hold: `_UnquotedError`), har (HAR entries, static-asset/--include/--exclude filters, response-set cookies left to the client); CLI side, nothing below imports it
├── validation/                # Shared validator (CLI + collection-time), a package: diagnostics (codes/result types), loader ($ref + model validation, and how HTTPCHAIN000 words a model error: the field an unknown key misspells, a body or response step without its key), semantic (checks incl. order-aware data-flow and connection stages), deep (imports/signatures/files and connection adapters, `validate --deep` only; `import_path`, the `sys.path` its imports run under, which validate compares between files), validate (entry points: one file, and the paths `validate` is given; under `--deep`, the files of one import path are checked together, and before the files of the next every module the run imported is forgotten, by its whole top-level package, but for the standard library's and the installed packages', told by where that package's files are: `_forget_projects_modules`, `_is_installed`; one deep call per process), discovery (the scenario suffix and the `$ref` parent traversal depth for a path given to `validate`, and the `pythonpath` directories `validate --deep` imports from after its `--syspath` ones, read from the config file pytest would read, and the rootdir pytest would determine, the CLI's default reference root)
├── dataflow.py                # DataFlow model + analyze_dataflow() (stage data-flow analysis, used by show/graph)
├── scoping.py                 # Single encoding of the scope/visibility rules: StageScopes static name sets and the phase each of a stage's templates renders in (stage_templates; both used by validation + dataflow), what the scenario's `client` and `auth` read beyond its substitutions (shared_reads: its fixtures, and for `auth` what stages save; shared_context, what they resolve against; sends_scenario_auth, which stages send the `auth`; never_runs, which a mark or a true `skip_if` always keeps from running), the connection opener walk (connection_lifecycles: which stages may open, use or find closed each connection), and runtime ChainMap context builders incl. a connection stage's message/sent bindings (used by carrier)
├── schema.py                  # build_schema() — JSON Schema generation shared by the schema command
├── plugin.py                  # the `pytest11` entry point, imported in every pytest run, so kept light: the ini options and their checks, which files are scenarios (JsonModule, whose node raises a warning on it in the scenario file), and the pytest hooks, registered as pytest starts (pluggy's order hangs on it; scenario_hooks registers the one that must be outermost), which call scenario_hooks in a run that has collected a scenario and leave no frame of their own in the report of a Python test's fixture error (setup, teardown); loads it, and with it the rest, ahead of the first conftest if a scenario file is in what the run is to collect (pytest_load_initial_conftests)
├── scenario_hooks.py          # What those hooks do in a run with scenarios, a function per hook under its name, from the first one collected on (start/stop): a scenario file made a test class (collect_scenario), the `pytest_generate_tests` wrapper that reads where each call of a stage stands in its `parametrize` (`_CallPositions`, registered by `JsonClass.collect` only while pytest makes that scenario's items: last, so around every other wrapper, and never called for a Python test), the chains' set-up and teardown, the report sections, and where a stage is reported to be: each item says it is in its scenario file (reportinfo, line 0), a warning raised on it, or on the scenario's class (`JsonClass.warn`), is listed there on no line, and a skip the plugin raised is moved there from the plugin's own line
├── scenario_files.py          # The scenario files under a directory, found as pytest collects them (find_scenario_files): for `validate`, and for the plugin to tell a run with scenarios; light, imported in every pytest run
├── selection.py               # Selection: what a run's selection left out of the chains, recorded at collection and put back into session.items (complete), pytest's totals corrected, and the warning for a stage an option rules out; one per run in config.stash while httpchain_complete_chains is on
├── chains.py                  # Which scenario, stage and chain a pytest item belongs to (chain_args, chain_key), which parameter set an item has of each name, told by where its value stands in its `parametrize` call, whatever the value is (number_direct_params; call_positions copies it from pytest's private `Metafunc._calls` as the `pytest_generate_tests` hooks end, since pytest then numbers a value given in place of a fixture by its test's calls; a pytest without it is refused by name), putting each chain's items back together and in stage order (regroup_carrier_items), xdist group node ids, the scope of each of an item's params as pytest's private callspec records it (param_scopes, which refuses a pytest without it by name), and the warnings about a chain whose stages cannot see what they rely on; called by the plugin's collection hooks
├── completion.py              # Which stages a chain gets back when a selection picked only some (complete_chain: the earlier ones, the cleanup, and why one stays out), and whether --deselect, -m or -k rules a stage out (left_out_by, rules_out: no further name or mark could make the expression true); on stage indices, no pytest hooks
├── factory.py                 # Collection-time test-class factory (create_test_class)
├── carrier.py                 # Runtime execution engine (Carrier class): chain state, with the layers in which a passed stage committed a null its save.jmespath found (`_null_saves`), which a later stage's null-in-text failure names (`_null_save_note`), the scenario's `auth` too, by the layer `_apply_scenario_auth` read the save from (`_null_saved_line`); running a stage's iterations and their retry attempts, threading, reporting; the scenario's client, opened once per scenario, or per chain when it reads a fixture, and its auth, which one that reads a fixture or a save has built by the first stage that sends it and again after a new save (_apply_scenario_auth), both renewed where pytest sets a fixture they read up again within the chain; forks a connection stage's attempt to its connection step (open, drain, send, expect) on the chain's connections
├── adapter.py                 # What a connection's adapter class provides: ProtocolAdapter, which the package exports, and the calls it must take (ADAPTER_METHODS, checked by `validate --deep`); needs none of the libraries, since pytest imports the package in every run
├── connections.py             # Connection stages' runtime: a chain's Connections registry, each open's Session (adapter, reader thread, bounded inbox), the expect wait (taken/absent/closed), message-value checks, the immutable ConnectionExchange report snapshot, teardown (close_all)
├── rendering.py               # The guard every declared model the carrier renders goes through (render_declared): walk() plus re-validation, refusing a field a template rendered to None, and a header of a request or of the client that one rendered to None or to a number (a header is text); a verify step rendered value by value (verify_renderer), a save step (render_save), a connection's expect.match (rendered_match); a value a template rendered that does not validate reported without it, by one rule for every model rendered here (`_refused`): no input, a fixed sentence for a message that can quote the value (`_may_quote`: any but an `UnquotedRefusal` and those of pydantic's written from the model alone), the location cut at the template where it rendered an object or a list (`_declared_at`, which tells a key the scenario chose from a pydantic tag of the same name by where the object is), and, for save, verify, parallel, retry and ssl (`_NAMED`), a first line for each template refused, with the type it rendered
├── stage_settings.py          # A stage's parallel and retry blocks once rendered (pure): each setting coerced, or refused as a stage failure naming it (setting_number, parallel_flag, threshold_limits), which says the type of what it got, and the value only of a plain number or bool, one past Python's digit limit as too long to show (`_got`), the iteration matrix and its max_parallel_iterations cap (build_iteration_substitutions), the retry policy (retry_policy: attempts, wait schedule, which failures it retries), the rate and concurrency settings, read only where they apply (rate_settings)
├── request_builder.py         # Resolved models -> httpx kwargs (build_client_kwargs, build_request_kwargs), multipart bodies encoded to bytes, and auth flows (build_auth: basic, digest, bearer, user functions); what httpx would send as a Python repr or cannot send is refused by name: an object in params or a form body (_require_scalars), a header outside ASCII (_require_ascii_headers), an encrypted ssl.cert key
├── response_steps.py          # Meaning of a single verify/save step (process_verify, process_save) on an HTTP response or a connection's message, and whether one message matches an expect (message_matches) — pure, no chain state; what its messages show of a body or message comes from failure_text's BodyView; a JMESPath function's refusal in the plugin's words (`_evaluation_error`, naming the class of a value that extends a JSON type the function takes: `_unread_class`), a `patternProperties` held to a binary MessagePack key said as the body's, not the schema's (`_pattern_met_binary_key`)
├── failure_text.py            # What a failure message may show of a body or a connection's message (BodyView: a value found, or expected, by a JMESPath expression, judged against the redacted copy member by member, `compared`, a MessagePack extension value kept or hidden whole; a schema violation in jsonschema's words while they take no more than the report shows of a body, `jsonschema_words`, and in the plugin's where they take more or would show a secret, `schema_violation`, its place written by `_place`, not asked of jsonschema, whose `json_path` raises on a key that is no text, and ending at an object or a list a connection's message hides whole (`_hidden_container`); the text of a user function's exception, searched for the hidden values, `exception_text`), how a message writes a value (_shown; `_shown_found` for one a comparison found, which names a MessagePack timestamp or extension; `_A_TYPE`, a type said in a value's place), and where two unequal objects or arrays first differ, read from the two as the line shows them (first_difference), and for a failed `contains` the element written as its operand that is not equal to it (element_written_as); under response_steps, which writes the messages
├── parallel_stats.py          # A parallel stage's stats (counts, wall time, throughput, nearest-rank latency percentiles) from how its iterations ended, the Parallel Summary report section, the stats_as object, and parallel.thresholds checks and failure message — pure; the carrier times and classifies the iterations
├── body_schema.py             # verify.body.schema made ready to validate (BodySchema): file + JSON pointer, one referencing registry resolving $refs across the document and into local files held to the `$include` path rules (relative, traversal depth, reference root; never remote), a `$ref`'s target validated in its document's dialect, the violations of `additionalProperties` told in the body's member order, by asking jsonschema's keyword of one member at a time, none after the first refused (`_in_the_body_order`: jsonschema walks them as a set, so the first a stage reports would differ between runs), dialect choice, per-file parse and registry caches, the schema file reader (read_json_schema_file) and jsonschema error text (schema_error_text) both readers use; shared by the runtime and `validate --deep`
├── utils.py                   # Marker construction, substitution processing, scenario-relative path resolution, location path segments, how an exception user code raised is described (shared by the carrier and connections), how a message writes a timeout's seconds (`seconds_text`: the carrier's HTTP timeout, a connection stage's failures and its report section)
├── report_formatter.py        # HTTP request/response (and curl) formatting for test reports, their bodies from the redacted copy (body_redaction), a MessagePack body decoded only where the body itself reads, and a connection stage's Connection Exchange section
├── har_writer.py              # HAR file export for HTTP request/response logging, bodies from the redacted copy while httpchain_har_redact is on, sizes always the real message's: a body's as sent or received, a response's content.size as decoded, with content.compression where that is larger
├── redaction.py               # Redaction: the one set of credential-hiding rules (which names are secret: the lists, their `!name` exceptions and `names_secret`; JWTs; headers, cookies, URLs, connection messages) shared by reports, HAR, failure messages and the importers, the failure-line display forms its message search relies on (shown_bytes, cut), and how long a message's value is, asked of the type it is read as, never of a subclass's own `__len__` (base_len, which failure_text and response_steps use too)
├── body_redaction.py          # The redacted copy of an HTTP body (copy_body: JSON edited in place by a scanner that keeps where each value stands, MessagePack, forms, multipart) and of a plain value (redacted_value), by one walk that recurses nowhere, made again for the sentences that quote a value which took its name from what is beside it, as a validation error's does the value it refuses (Repeated, which the exception search uses too); a response's body, searched for what the report hides of its request as well (copy_response, sent_secrets); also a multipart body taken apart, to be shown part by part (split_multipart) and a JSON text's values (json_scalars, by which the importers put placeholders in place)
├── constants.py               # ConfigOptions enum for pytest.ini settings, the redaction lists' defaults, the scenario file-name grammar (suffix + extensions, shared by collection and `validate`) + the shared user-function name grammar
├── errors.py                  # HttpChainError (base) + StageExecutionError (carries request/response, and whether a stage's retry may retry it) + subclasses RequestError, SaveError, VerificationError; SchemaFileError/SchemaPointerError (raised by body_schema); Exchange, the (request, response, started) a failure carries and the HAR export writes; and INTERRUPTS: what user code raises that the plugin's catch-alls let through to pytest, never taken for a stage's failure (KeyboardInterrupt and pytest.exit() end the run, a SystemExit fails the test that raised it; pytest.exit()'s is an Exception; at collection, scenario_hooks.collect_scenario's catch-all still reports a pytest.exit() as the file's collection error, while a SystemExit there ends pytest's session with its internal error; an adapter's receive() raising one, on the connection's reader thread, ends that connection only)
├── userfunc.py                # Dynamic function import/invocation, incl. the model-aware call_user_function dispatch, and connection adapter class import (import_adapter)
├── warnings.py                # Warning types, a leaf on the lowest layer: ScenarioValidationWarning (re-exported by the package) and AmbiguousReferenceWarning, which the `$ref` resolver emits and the validator reports as HTTPCHAIN026
├── wire_codec.py              # MessagePack pack/unpack (MSGPACK_DECODE_ERRORS; a map keyed by other than text or binary refused as NonTextKeys), the one text of a timestamp for the report and a failure's line (timestamp_text), and which codec reads a response body (selected_codec, ResponseCodec), with the extension key (RESPONSE_CODEC_EXTENSION) under which the carrier hands a stage's response_codec to the report
├── models/                    # Pydantic models (Scenario, Stage, Request, etc.)
├── templates/                 # {{ expression }} substitution engine
└── jsonref/                   # $ref resolution with deep merging, and the JSONC reader every file on disk is parsed with
```

The models, templates, and jsonref subpackages carry their own CLAUDE.md next to their code.

## Test File Pattern

Test scenarios are discovered by pattern: `test_<name>.http.json` or `test_<name>.http.jsonc` (suffix configurable via `httpchain_suffix` ini option; the extensions are `constants.SCENARIO_FILE_EXTENSIONS`). Every file read from disk, whatever its extension, is parsed as JSONC — comments and trailing commas allowed — by the one scanner in `jsonref/jsonc.py`, which also refuses `NaN`/`Infinity`; response bodies stay plain `json.loads` JSON (no comments, `NaN`/`Infinity` read as numbers, as httpx reads them).

## Key Execution Flow

1. **Collection**: `scenario_hooks.py:collect_scenario()` (called by `plugin.JsonModule.collect()`) loads JSON, resolves `$ref`, validates against `Scenario` model, then runs `validation.check_scenario()` which returns coded `Diagnostic` objects — error-severity → `CollectError`, warning-severity → `ScenarioValidationWarning`, raised as from the scenario file (line 0), so pytest's warnings summary lists it there
2. **Class generation**: `factory.py:create_test_class()` creates dynamic test class with stage methods
3. **Execution**: Each stage method calls `Carrier.execute_stage()` which:
   - Processes substitutions into context, then evaluates `skip_if` against it (a skip saves nothing and leaves the chain healthy)
   - Builds the scenario's `auth`, if this stage sends it, it reads a fixture or a saved value, and no login built from the same saves and fixture set-ups is kept
   - Walks request model through template engine, then `request_builder.build_request_kwargs()`
   - Executes HTTP request via httpx
   - Processes response steps via `response_steps.process_verify()` / `process_save()`; a verify step gets the declared model and the carrier's renderer (`rendering.verify_renderer`), which renders the step's values one at a time with one evaluator (`templates.walker`), all before the first check runs, so a value that does not render is one failure, listed in its check's place among the step's
   - With a stage `retry`, makes each iteration's attempts (`Carrier._execute_attempts`): a failure `retry.on` names and another attempt may change (`StageExecutionError.retryable`) waits and attempts again, the request rendered anew and the response steps run in a fresh context
   - For a parallel stage, records how each iteration ended and how long its requests spent in the HTTP client (`_ParallelRun`; without HAR output each passed iteration gives its exchange up as it ends, the run keeping whole the one the report shows), then holds the stats (`parallel_stats`) to `parallel.thresholds`; a `min_success_ratio` below 1 lets the iterations run on after failures instead of cancelling the pool
   - Updates global context with saved values (and a parallel stage's `stats_as` object)
   - A connection stage (`stage.connection` in place of `stage.request`) forks inside `_execute_single_iteration` to `_execute_connection_attempt`, so retry applies unchanged: it opens the connection (`connections.Connections`) on `open: true` or at the first stage naming it (unless that stage would only close it again), drains, sends, waits (`connections.Session.expect`, with a predicate built on `response_steps.message_matches`), runs the response steps on the message (`message`/`sent`), and snapshots a `ConnectionExchange` for the report; `close: true` runs after the attempts, and `_end_chain` closes every connection

Per-scenario mutable class state is defined once in `carrier`, in three nested layers: `fresh_stage_state()` (what one stage reports; `execute_stage` applies it before anything can fail or skip), `fresh_chain_state()` (adds the client, connections, abort flag and context managers; `_end_chain` applies it) and `fresh_scenario_state()` (adds the scenario's initialization). The factory seeds each generated subclass with `fresh_scenario_state()` and `teardown_class` re-applies it; new state goes in the narrowest layer that must start without it.

## Test suite conventions

**Unit vs integration.** `tests/unit` owns pure logic — models, templates, jsonref,
validation, and the error/edge paths of the engine. `tests/integration` owns
everything that needs a real pytest session and a real socket: collection,
ordering, fixtures, marks, and the HTTP round trip. Unit tests alone reach ~97.5%
coverage in a couple of minutes; integration carries the rest to ~99%. When a behavior can
be pinned in a unit test, pin it there — reach for an integration test when the
thing under test *is* the pytest or HTTP interaction.

**Integration tests** use pytest's `pytester` fixture. Prefer the `run_scenario`
fixture (`tests/integration/conftest.py`) over calling `copy_example` /
`runpytest` by hand; it takes extra pytest args via `args=`, switches to a
real subprocess via `subprocess=True`, and accepts a scenario dict built inline,
so almost every case fits:

```python
run_scenario("verify/test_verify_status.http.json")  # plain run
run_scenario("auth/test_request_auth.http.json", "auth.py")  # with aux files
run_scenario("save/test_save_jmespath.http.json", args="--collect-only")
run_scenario(*CHAIN_SCENARIOS, args=("-n", "2"), subprocess=True)
run_scenario({"stages": [stage("s", "/headers", request={"timeout": 0.2})]})  # inline
```

`tests/integration/helpers.py` holds the rest: `stage()` builds a stage against
the example `server` fixture (GET, expect 200) so an inline scenario spells out
only what its test is about; `HAR_ARGS` makes a run write one HAR file per
executed stage, under the `har_dir` fixture's directory, and `har_entries()`
reads a run's one file, or with `stage=` that stage's; `named()` builds
parametrize rows whose first value is the test id.
Scenarios that differ only in expected outcome share one parametrized test
(`test_verify_passes`, `test_save_fails_cleanly`, ...) with the rationale as a
comment on the row.

**Where a scenario lives.** A scenario that is *fixture scaffolding* for the
behavior under test goes in `tests/integration/examples/` as a real
`test_<name>.http.json`, so collection runs the validator over it like any
user scenario. A scenario that *is* the subject of the test — where reading it
next to the assertion is the point — may be built inline. Don't add an example
file that only one test will ever use inline-style, and don't inline a scenario
other tests could share.

**Unit test layout.** A unit test file mirrors the source module it pins
(`test_request_builder.py` for `request_builder.py`, and so on). Three do not:
`test_pytest_internals.py` pins, against real pytest objects, the private pytest
names the plugin reads, whichever module reads them; `test_docs_examples.py`
validates every complete scenario in `README.md` and `docs/`; and
`test_claude_md.py` holds the architecture tree above to the modules and packages
directly under `src/pytest_httpchain`, so a new module fails until it is listed. Validation
fixtures under `tests/unit/test_validation/` each trigger one finding (or none),
a few the two or three that come together; `test_fixture_diagnostics` pins each one's complete diagnostic list —
code, location, message — so a new fixture is a table row, not a test.

**`slow` marker.** Applies to every test that spawns a pytester subprocess or
waits on a real timeout/rate limit. Keep it accurate: it is what makes
`-m "not slow"` a usable inner loop. CI runs everything.

**"M\<n\>" in docstrings** (`M1`, `M14`, `M50`, ...) are internal review-round
finding IDs, kept as provenance for regression guards. They are not resolvable
outside the review that produced them, so they belong in a docstring (or a
table row's comment) next to a real explanation — never in a test's name or id,
and never as the only thing a docstring says.
