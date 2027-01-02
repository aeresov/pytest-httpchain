# Context Layering Architecture

pytest-httpchain uses Python's `ChainMap` to manage variable scoping across scenario execution. Understanding this layering helps debug variable resolution issues and design complex test scenarios.

## Context Hierarchy

Variables are resolved through a layered context system. When you reference `{{ variable }}`, the system searches layers from top to bottom:

```mermaid
flowchart TB
    subgraph lookup["Variable Lookup Order"]
        direction TB
        saves["💾 Response Saves<br/><small>(current stage)</small>"]
        iter["🔄 Iteration Variables<br/><small>(parallel stage)</small>"]
        stage_sub["📝 Stage Substitutions"]
        fixtures["🔧 Fixtures<br/><small>(stage + scenario)</small>"]
        global["🌐 Global Context<br/><small>(previous saves)</small>"]
        scenario["📋 Scenario Substitutions"]

        saves --> iter --> stage_sub --> fixtures --> global --> scenario
    end

    style iter fill:#e1f5fe,color:#212121
    style saves fill:#e8f5e9,color:#212121
    style stage_sub fill:#fff3e0,color:#212121
    style fixtures fill:#fce4ec,color:#212121
    style global fill:#f3e5f5,color:#212121
    style scenario fill:#eceff1,color:#212121
```

- **Highest priority** → Response Saves (current stage, checked first)
- **Lowest priority** → Scenario Substitutions (checked last)

## How ChainMap Works

A `ChainMap` groups multiple dictionaries and searches them as one. The first match wins:

```python
from collections import ChainMap

base = {"url": "https://api.example.com", "timeout": 30}
stage = {"timeout": 10}  # Override
context = ChainMap(stage, base)

context["url"]  # "https://api.example.com" (from base)
context["timeout"]  # 10 (from stage, shadows base)
```

## Resolution Phases

Every `{{ }}` template is a placeholder that resolves in a specific phase, against
the context that phase has. Knowing the three phases explains both what a template
may reference and where an error for it will surface:

| Phase | When | What resolves | Context available | Failures surface as |
|---|---|---|---|---|
| **Collection** | `pytest` discovers tests (`--collect-only`, IDE discovery) | Nothing, by default. Exception: stage `parametrize` **values** containing templates (pytest needs concrete parameter values to generate test items) — this also forces scenario substitutions to resolve now, reported by the `HTTPCHAIN025` info diagnostic. Templates in parametrize `ids` are never substituted and don't count. | Scenario substitutions only | Collection error |
| **Scenario initialization** | The scenario's first stage executes | Scenario `substitutions`, `auth`, `ssl`, `client`; the shared HTTP client is built. Runs **at most once** per scenario — side-effectful user functions are never re-invoked, unless a [rerun plugin](retry.md#rerun-plugins) runs that stage again, after it failed to initialize the scenario or after the scenario's class was torn down. A scenario that runs once per param of a [parametrized fixture](../usage/scenarios.md#parametrized-fixtures) builds a new client for each param's chain, and resolves a `client` or an `auth` that reads a fixture anew for it, and wherever pytest sets that fixture up again. An `auth` that reads a fixture or a saved value resolves later: when a stage first sends it, and again once a stage has saved a value it reads. | Scenario substitutions. `client` and `auth` also read the scenario's `fixtures`, and `auth` what stages saved ([Shared Login and Base URL](../usage/shared-login.md#what-client-and-auth-can-read)). Any other fixture is `HTTPCHAIN016`, any other name `HTTPCHAIN017` | Clean `Failed to initialize scenario` failure of the first stage; no later stage runs (`always_run` ones and those of later param chains included), and each reports the root cause. An `auth` that resolves later fails the stages that send it, and a `client` that reads a fixture fails its param's chain |
| **Stage execution** | Each stage runs | Everything else: request fields, verify/save steps, stage substitutions, `always_run` and `skip_if` templates | Full layered context: fixtures + parametrize params + stage substitutions + global context (scenario vars and earlier saves) | Clean stage failure; chain aborts unless `always_run` |

Collection stays free of user code and HTTP clients so that test discovery is
safe and cheap; the validator's coded diagnostics (`HTTPCHAIN016/017/025`) make
phase mismatches visible before anything runs.

## Execution Flow

### 1. Scenario Initialization

When a test scenario starts, the global context is initialized with scenario-level substitutions:

```json
{
    "substitutions": [
        {"vars": {"base_url": "https://api.example.com"}}
    ]
}
```

Results in:
```
global_context = ChainMap({"base_url": "https://api.example.com"})
```

### 2. Stage Execution

For each stage, a local context is built by layering:

```json
{
    "stages": [
        {
            "name": "get_users",
            "fixtures": ["api_key"],
            "substitutions": [
                {"vars": {"endpoint": "/users"}}
            ],
            "request": {
                "url": "{{ base_url }}{{ endpoint }}"
            }
        }
    ]
}
```

Context layers (top = highest priority):
```
local_context = ChainMap(
    {"endpoint": "/users"},        # Stage substitutions
    {"api_key": "test-key-123"},   # Fixtures
    global_context                  # Inherited
)
```

Scenario-level fixtures are requested by every stage and land in the same fixtures layer as stage-level ones. Because that layer sits above the global context, a fixture value always shadows a previously saved variable of the same name.

### 3. Response Saves

After a request, saved values are added to the global context as a new layer:

```json
{
    "response": [
        {
            "save": {
                "jmespath": {
                    "user_ids": "[*].id"
                }
            }
        }
    ]
}
```

After this stage:
```
global_context = ChainMap(
    {"user_ids": [1, 2, 3]},           # New layer from save
    {"base_url": "https://..."}         # Original layer
)
```

### 4. Parallel Execution

In parallel stages, each iteration gets its own context layer with iteration-specific variables:

```json
{
    "parallel": {
        "foreach": [
            {"individual": {"user_id": [1, 2, 3]}}
        ]
    }
}
```

Each iteration has:
```
iter_context = ChainMap(
    {"user_id": 1},     # Iteration variable (unique per iteration)
    local_context       # Shared stage context
)
```

## Variable Shadowing

Later layers shadow earlier ones. This enables stage-level overrides:

```json
{
    "substitutions": [
        {"vars": {"timeout": 30}}
    ],
    "stages": [
        {
            "name": "slow_endpoint",
            "substitutions": [
                {"vars": {"timeout": 120}}
            ],
            "request": {
                "url": "{{ base_url }}/slow",
                "timeout": "{{ timeout }}"
            }
        }
    ]
}
```

Here `timeout` resolves to `120` because the stage substitution shadows the scenario-level one.

## Save Accumulation

Saves from all stages accumulate in the global context, making values available to later stages:

```json
{
    "stages": [
        {
            "name": "login",
            "request": {"url": "{{ base_url }}/auth/login", "method": "POST"},
            "response": [
                {"save": {"jmespath": {"token": "access_token"}}}
            ]
        },
        {
            "name": "get_profile",
            "request": {"url": "{{ base_url }}/profile"},
            "response": [
                {"save": {"jmespath": {"user_id": "id"}}}
            ]
        },
        {
            "name": "get_orders",
            "request": {
                "url": "{{ base_url }}/users/{{ user_id }}/orders",
                "headers": {
                    "Authorization": "Bearer {{ token }}"
                }
            }
        }
    ]
}
```

After stage 2, global context contains both `token` and `user_id`.

## Debugging Context Issues

### Variable Not Found

If you get "undefined variable" errors:

1. Check spelling in the template expression
2. Verify the variable is defined before the stage that uses it
3. Ensure saves from previous stages completed successfully

### Wrong Value

If a variable has an unexpected value:

1. Check for shadowing in stage substitutions
2. Verify parallel iteration variables aren't overwriting
3. Use explicit variable names to avoid conflicts

### Context Inspection

Enable debug logging to see context state (the full-context dumps are
DEBUG-level — they contain every saved value, secrets included, so they are
opt-in):

```bash
pytest test_scenario.http.json -v --log-cli-level=DEBUG
```

Log output shows:
```
DEBUG - global context on start: {"base_url": "https://..."}
DEBUG - local context on start: {"endpoint": "/users", "base_url": "..."}
DEBUG - updates for global context: {"user_ids": [1, 2, 3]}
```

[Debugging a Scenario](../debugging.md#logs) has what each log level prints,
and the other ways to look into a run.

## Secrets and sensitive output

pytest-httpchain is built for **full visibility while debugging**, and part of that visibility extends to secrets:

- **Logs** (`--log-cli-level=DEBUG`, as shown above) print the entire context as JSON — fixture values, substitution variables, and saved values such as auth tokens. At DEBUG, httpcore's connection trace also lists every response header as received, `Set-Cookie` included.
- **Report sections** attach the HTTP request (also as a curl command) and response of a failing stage. The values of credentials in their headers, URLs and bodies are shown as `[REDACTED]`, found by the names that hold them (`Authorization`, `access_token`, `password`, `clientSecret`, ...) — see [Secrets in reports](../getting-started.md#secrets-in-reports).
- **HAR export** (`--httpchain-output-dir`) writes complete requests and responses — headers, cookies, and bodies — to disk, unredacted unless `httpchain_har_redact` is on.

Redaction goes by names, so it does not cover every place a secret can travel: a field whose name says nothing (`pin`, `code`) and that you have not listed, a token in free text or in an XML body, or anything logged at DEBUG [still shows](../getting-started.md#what-still-shows) as it is. Treat logs, JUnit/terminal reports, and `.har` files produced against real credentials as sensitive:

- **Scrub or avoid uploading** CI logs, test reports, and HAR artifacts that were produced against real credentials.
- Prefer **throwaway/test credentials** in scenarios that run in shared CI.
- The template engine and user functions execute arbitrary Python by design — scenario files are **trusted input**, not a sandbox boundary.

## Best Practices

1. **Use descriptive variable names** to avoid accidental shadowing
2. **Define shared variables at scenario level** for consistency
3. **Use stage substitutions sparingly** for true overrides only
4. **Keep parallel iteration variables unique** to prevent conflicts
5. **Log context during debugging** to understand variable resolution
