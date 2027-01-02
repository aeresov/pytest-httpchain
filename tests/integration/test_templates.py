import json

import pytest

from tests.integration.helpers import HAR_ARGS, stage


# uuid4(); Python expressions; complete templates keep their type (int, dict,
# ...); the exists()/get() helpers.
@pytest.mark.parametrize("scenario", ["uuid", "expressions", "type_preservation", "helpers"])
def test_template_features(run_scenario, scenario):
    run_scenario(f"templates/test_template_{scenario}.http.json").assert_outcomes(passed=1)


def test_value_nested_hundreds_deep_collects_and_runs(run_scenario):
    """A `vars` value 600 levels deep loads fine. Collection used to crash with a
    RecursionError: the validator walked it recursively, two frames per level.
    The stage's template walk spent two frames per level of it as well."""
    deep = "{{ 'x' }}"
    for _ in range(600):
        deep = {"k": deep}
    run_scenario({"stages": [stage("deep", substitutions=[{"vars": {"deep": deep}}])]}).assert_outcomes(passed=1)


def test_builtin_functions_in_a_round_trip(run_scenario):
    """The time, encoding, hashing and URL helpers build a request, and check in
    its response steps what the server received; `urlencode` builds a query the
    server reads back. Collection's validator takes each helper for a built-in,
    so the run carries no undefined-variable warning."""
    run_scenario("templates/test_template_functions.http.json").assert_outcomes(passed=2, warnings=0)


def test_objects_read_by_key(run_scenario):
    """A saved JSON object and `vars` objects read by key, keys with a dash
    included, into request headers and verify expressions, with `in`, len(),
    iteration and the keys/values/items/get methods; a `vars` object whose
    templates render per stage keeps its key access, and `response` reads by
    key too. Collection's validator flags none of it."""
    run_scenario("templates/test_template_mapping_access.http.json").assert_outcomes(passed=2, warnings=0)


def test_missing_key_fails_the_stage_naming_it(run_scenario):
    """A subscript of a key the object does not have fails its stage as a
    missing attribute does, naming the key, not with a bare KeyError."""
    result = run_scenario(
        {
            "substitutions": [{"vars": {"trace": {"X-Request-Id": "req-42"}}}],
            "stages": [stage("traced", request={"headers": {"X-Trace": "{{ trace['X-Trace-Id'] }}"}})],
        }
    )
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Key error in expression '{{ trace[[]'X-Trace-Id'] }}': Key 'X-Trace-Id' does not exist in expression 'trace[[]'X-Trace-Id']'*"])
    result.stdout.no_fnmatch_line("*Traceback*")


def test_a_save_that_found_nothing_is_not_sent_as_text(run_scenario, har_dir):
    """A misspelt JMESPath path saves null, which the next stage's URL would
    hold as the word None: that stage fails before it sends the request, and
    says which stage saved the null, from which expression."""
    result = run_scenario(
        {
            "stages": [
                stage("find", "/user/1", response=[{"save": {"jmespath": {"user_id": "ident"}}}]),
                stage("read", "/user/{{ user_id }}"),
            ]
        },
        args=HAR_ARGS,
    )
    result.assert_outcomes(passed=1, failed=1)
    result.stdout.fnmatch_lines(
        [
            "Null value in expression '{{ user_id }}': it rendered to None inside text, *",
            "user_id is null: stage 'find' saved it from save.jmespath 'ident', which matched nothing, or a null",
        ]
    )
    result.stdout.no_fnmatch_line("*Traceback*")
    assert [path.name.partition("_-_")[2].partition("-")[0] for path in har_dir.glob("*.har")] == ["find"]


def test_a_null_token_of_the_scenario_s_auth_names_the_stage_that_saved_it(run_scenario):
    """The scenario's ``auth`` sends what the login stage saves, and the path
    found nothing: each stage that sends the login fails before it sends a
    request, and says which stage saved the null, as it would for a template
    of its own request."""
    result = run_scenario(
        {
            "auth": {"bearer": "token-{{ token }}"},
            "stages": [
                stage("login", "/user/1", request={"auth": False}, response=[{"save": {"jmespath": {"token": "access_token"}}}]),
                stage("me", "/me"),
                stage("logout", always_run=True),
            ],
        }
    )
    result.assert_outcomes(passed=1, failed=2)
    for name in ("me", "logout"):
        result.stdout.fnmatch_lines(
            [
                f"Stage '{name}': the scenario's auth could not be built: Null value in expression '{{{{ token }}}}': it rendered to None inside text, *",
                "token is null: stage 'login' saved it from save.jmespath 'access_token', which matched nothing, or a null",
            ]
        )
    result.stdout.no_fnmatch_line("*Traceback*")


def test_helper_without_parentheses_fails_the_stage(run_scenario):
    """`{{ now }}` for `{{ now() }}` would send `<function now at 0x...>`: the
    validator warns of it at collection (HTTPCHAIN035), and the request that
    would carry it fails its stage cleanly, naming the call to write."""
    result = run_scenario({"stages": [stage("stamped", request={"headers": {"X-Sent-At": "{{ now }}"}})]})
    result.assert_outcomes(failed=1, warnings=1)
    result.stdout.fnmatch_lines(
        [
            "Uncalled function in expression '{{ now }}': no value named 'now' is defined here, so now is the built-in function, not a value; "
            "if the built-in is meant, call it: now()",
            "*HTTPCHAIN035] Stage 'stamped': request uses the built-in function 'now' without calling it*",
        ]
    )
    result.stdout.no_fnmatch_line("*Traceback*")


def test_assignment_for_a_comparison_fails_the_stage(run_scenario):
    """`=` for `==` against a 400: simpleeval evaluated the assignment to its
    right-hand side behind a mere warning, so the expression came out True
    and the stage passed. Collection warns of it (HTTPCHAIN037), and nothing
    else of it (reading its identifiers had `True` undefined), and the stage
    fails cleanly with the same reason."""
    result = run_scenario(
        {
            "stages": [
                stage(
                    "checked",
                    "/bad",
                    response=[{"save": {"substitutions": [{"vars": {"passed": "{{ response.status == 200 }}"}}]}}, {"verify": {"expressions": ["{{ passed = True }}"]}}],
                )
            ]
        }
    )
    result.assert_outcomes(failed=1, warnings=1)
    reason = "a template holds one expression, not an assignment; to compare two values, write '=='"
    result.stdout.fnmatch_lines(
        [
            f"*Invalid expression '{{{{ passed = True }}}}': {reason}",
            f"*HTTPCHAIN037] Stage 'checked': response has an invalid expression '{{{{ passed = True }}}}', and rendering it fails the stage: {reason}*",
        ]
    )
    result.stdout.no_fnmatch_line("*Traceback*")


def test_builtin_called_where_a_stage_defines_its_own_warns_and_runs(run_scenario):
    """One stage fakes the clock with a function substitution named
    `timestamp` (frozen at 0); the scenario-level substitutions, which no
    stage's definitions reach, call the built-in. Collection warns of that
    (HTTPCHAIN036) and the scenario runs, where the validator used to stop it
    at collection with an HTTPCHAIN017 error."""
    result = run_scenario(
        {
            "substitutions": [{"vars": {"started": "{{ timestamp() }}"}}],
            "stages": [
                stage("real", response=[{"verify": {"status": 200, "expressions": ["{{ started > 1700000000 }}"]}}]),
                stage(
                    "frozen",
                    substitutions=[{"functions": {"timestamp": "builtins:int"}}],
                    response=[{"verify": {"status": 200, "expressions": ["{{ timestamp() == 0 }}"]}}],
                ),
            ],
        }
    )
    result.assert_outcomes(passed=2, warnings=1)
    result.stdout.fnmatch_lines(["*HTTPCHAIN036] Scenario-level 'substitutions' uses the function timestamp(), but the scenario's own definition of 'timestamp'*"])


def test_escaped_braces_reach_the_server_literally(run_scenario, har_dir):
    """`\\{{` sends a literal `{{`, in a JSON body and a header alike, and
    `\\\\{{ x }}` a backslash, then x's value. A value that holds braces or
    an escape, saved from the response, is sent on as it is: rendering reads
    the scenario's own text once, never a value. What an escape's braces open
    is text up to its `}}`, template syntax included (Jinja's `{{ '{{' }}`, a
    Handlebars raw block). Collection's validator reads no template in the
    escaped text, so `name` and `raw` are not undefined names, and `'{{'` no
    invalid expression."""
    body = {
        "greeting": "Hello \\{{name}}",
        "doubled": "\\\\{{ who }}",
        "kept": "\\\\\\{{ who }}",
        "jinja": "\\{{ '{{' }}",
        "raw": "\\{{{{raw}}}} {{ who }} \\{{{{/raw}}}}",
    }
    headers = {"X-Literal": "\\{{name}}", "X-Greeting": "{{ greeting }}", "X-Kept": "{{ kept }}"}
    result = run_scenario(
        {
            "substitutions": [{"vars": {"who": "you"}}],
            "stages": [
                stage(
                    "body",
                    "/echo/json",
                    request={"method": "POST", "body": {"json": body}},
                    response=[
                        {"verify": {"status": 200, "jmespath": {"received.greeting": "Hello \\{{name}}"}}},
                        {"save": {"jmespath": {"greeting": "received.greeting", "kept": "received.kept"}}},
                    ],
                ),
                stage("headers", "/headers", request={"headers": headers}),
            ],
        },
        args=HAR_ARGS,
    )
    result.assert_outcomes(passed=2, warnings=0)
    # A HAR file per stage, named in stage order.
    [sent_body], [sent_headers] = (json.loads(har.read_text(encoding="utf-8"))["log"]["entries"] for har in sorted(har_dir.glob("*.har")))
    assert json.loads(sent_body["request"]["postData"]["text"]) == {
        "greeting": "Hello {{name}}",
        "doubled": "\\you",
        "kept": "\\{{ who }}",
        "jinja": "{{ '{{' }}",
        "raw": "{{{{raw}}}} you {{{{/raw}}}}",
    }
    received = json.loads(sent_headers["response"]["content"]["text"])["received_headers"]
    assert {name: received[name] for name in headers} == {"X-Literal": "{{name}}", "X-Greeting": "Hello {{name}}", "X-Kept": "\\{{ who }}"}


def test_escaped_braces_in_a_file_path_name_the_file(run_scenario, pytester):
    """A file path with an escape is rendered once, as any value is: the file
    sent is the one named `{{name}}.bin`, braces and all, though a `name` is
    defined. As a binary body, an upload and a file object's path alike."""
    (pytester.path / "{{name}}.bin").write_bytes(b"braces")
    path = "\\{{name}}.bin"
    result = run_scenario(
        {
            "substitutions": [{"vars": {"name": "other"}}],
            "stages": [
                stage(
                    "binary",
                    "/echo/binary",
                    request={"method": "POST", "body": {"binary": path}},
                    response=[{"verify": {"status": 200, "jmespath": {"size": 6}}}],
                ),
                stage(
                    "files",
                    "/echo/multipart",
                    request={"method": "POST", "body": {"files": {"plain": path, "object": {"path": path}}}},
                    response=[{"verify": {"status": 200, "jmespath": {"fields.plain": {"eq": {"filename": "\\{{name}}.bin", "size": 6}}, "fields.object.size": 6}}}],
                ),
            ],
        }
    )
    result.assert_outcomes(passed=2, warnings=0)
