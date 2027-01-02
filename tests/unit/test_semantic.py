"""Unit tests for `validation.check_scenario` (validation/semantic.py) on
in-memory scenarios. The file-based, end-to-end validator tests live in
test_validation.py."""

import pytest

from pytest_httpchain.models import Scenario
from pytest_httpchain.validation import DiagnosticCode, check_scenario
from tests.unit.helpers import BEYOND_RECURSION_LIMIT, nested, strict_markers

C = DiagnosticCode
_STAGE = {"name": "s", "request": {"url": "https://x.test/"}, "response": [{"verify": {"status": 200}}]}


def _check(stages, **top):
    data = {"stages": stages, **top}
    return check_scenario(Scenario.model_validate(data), data)


@pytest.mark.parametrize(
    ("stages", "conflict"),
    [
        # A fixture used only in stage A and a same-named parametrize parameter
        # used only in stage B never coexist (M12).
        pytest.param(
            [
                {**_STAGE, "name": "a", "fixtures": ["token"]},
                {**_STAGE, "name": "b", "parametrize": [{"individual": {"token": [1, 2]}}], "request": {"url": "https://x.test/{{ token }}"}},
            ],
            False,
            id="across-stages",
        ),
        pytest.param([{**_STAGE, "fixtures": ["token"], "substitutions": [{"vars": {"token": "x"}}]}], True, id="same-stage"),
    ],
)
def test_fixture_var_conflict_is_scoped_per_stage(stages, conflict):
    codes = {d.code for d in _check(stages)}
    assert (DiagnosticCode.FIXTURE_CONFLICT in codes) is conflict


@pytest.mark.parametrize(
    ("substitutions", "expected"),
    [
        # Scenario-level substitutions resolve before any stage runs, so an
        # unavailable name is a guaranteed crash at initialization (M13).
        pytest.param([{"vars": {"a": "{{ missing }}"}}], "Undefined variable(s) in scenario-level 'substitutions' templates: ['missing']", id="undefined"),
        pytest.param([{"vars": {"base": "https://x.test"}}, {"vars": {"url": "{{ base }}/a"}}], None, id="prior-entry"),
        # Entries resolve strictly in order, each before its own vars land, so
        # a forward or same-entry reference crashes like an undefined one.
        pytest.param([{"vars": {"a": "{{ b }}"}}, {"vars": {"b": "hello"}}], "before the substitution step that defines them: ['b']", id="forward-entry"),
        pytest.param([{"vars": {"a": "x", "b": "{{ a }}"}}], "before the substitution step that defines them: ['a']", id="same-entry"),
        # `functions` kwargs are passed to wrap_function raw — never rendered.
        pytest.param([{"functions": {"tok": {"name": "somemod:make_token", "kwargs": {"payload": "literal {{ not_a_var }} text"}}}}], None, id="function-kwargs"),
        # Templated function import names ARE rendered at seed time.
        pytest.param([{"vars": {"mod": "x"}}, {"functions": {"f": "{{ mod }}:fn"}}], None, id="function-name-prior-entry"),
        pytest.param([{"functions": {"f": "{{ missing_mod }}:fn"}}], "templates: ['missing_mod']", id="function-name-undefined"),
        # The built-in helpers are there before any substitution step.
        pytest.param([{"vars": {"started": "{{ now() }}", "day": "{{ now('%Y-%m-%d') }}", "sig": "{{ sha256(str(timestamp())) }}"}}], None, id="builtin-helpers"),
    ],
)
def test_scenario_substitution_references(substitutions, expected):
    found = [d for d in _check([_STAGE], substitutions=substitutions) if d.code == DiagnosticCode.SCENARIO_UNDEFINED_VAR]
    if expected is None:
        assert found == []
    else:
        assert [(d.severity, d.location) for d in found] == [("error", "substitutions")], found
        assert expected in found[0].message


NOW_STANDS_IN = "uses the function now(), but the scenario's own definition of 'now'"


@pytest.mark.parametrize(
    ("stages", "top", "message"),
    [
        # A scenario-level template sees no fixture and nothing a stage defines:
        # the call runs the built-in, where a READ of the fixture crashes (016).
        pytest.param([_STAGE], {"fixtures": ["now"]}, NOW_STANDS_IN, id="scenario-fixture"),
        pytest.param([{**_STAGE, "fixtures": ["now"]}], {}, NOW_STANDS_IN, id="stage-fixture"),
        pytest.param([{**_STAGE, "substitutions": [{"functions": {"now": "clock:fixed"}}]}], {}, NOW_STANDS_IN, id="stage-function"),
        # Names that were built-ins before the helpers came: this validated
        # clean, then became a collection error, though it runs.
        pytest.param(
            [{**_STAGE, "fixtures": ["str"], "substitutions": [{"functions": {"len": "builtins:len"}}]}],
            {},
            "uses the functions len(), str(), but the scenario's own definitions of ['len', 'str'] are not in scope there",
            id="older-builtins",
        ),
    ],
)
def test_scenario_level_call_of_a_builtin_named_definition_is_a_warning(stages, top, message):
    """A call under a built-in's name the scenario defines only where no
    scenario-level template can see it never fails: the built-in runs. So it is
    a warning (HTTPCHAIN036), never the 016/017 errors that stopped collection
    of a scenario that runs."""
    substitutions = [{"vars": {"started": "{{ now() }}", "size": "{{ len([1, 2]) }}", "label": "{{ str(3) }}"}}]
    diags = _check(stages, substitutions=substitutions, **top)
    assert [(d.code, d.severity, d.location) for d in diags] == [(C.BUILTIN_STANDS_IN, "warning", "substitutions")]
    assert diags[0].message.startswith(f"Scenario-level 'substitutions' {message}"), diags[0].message


def test_client_calls_the_builtin_a_scenario_fixture_is_named_as():
    """The client reads the scenario's fixtures, but a call under a built-in's
    name stays the built-in's, so that no fixture changes what a scenario
    calling ``uuid4()`` there has always sent."""
    diags = _check([_STAGE], fixtures=["uuid4"], client={"headers": {"X-Id": "{{ uuid4() }}"}})
    assert [(d.code, d.location) for d in diags] == [(C.BUILTIN_STANDS_IN, "client")]
    assert "there a function under a built-in's name is the built-in, unless the scenario's substitutions define it" in diags[0].message


@pytest.mark.parametrize(
    ("substitutions", "code", "message"),
    [
        # A read of a fixture crashes at scenario initialization: the built-in
        # function is no value ("Uncalled function").
        pytest.param(
            [{"vars": {"started": "{{ now }}"}}],
            C.FIXTURE_IN_SCENARIO_TEMPLATE,
            "Fixtures referenced in scenario-level 'substitutions' templates: ['now'] (the scenario-level context never includes fixture values; "
            "where no definition of 'now' is in scope, the name is the template built-in function, not a value, and a template that renders to it "
            "crashes scenario initialization)",
            id="read-of-a-fixture",
        ),
        # So does a read ahead of the step defining it.
        pytest.param(
            [{"vars": {"started": "{{ now }}"}}, {"vars": {"now": "x"}}],
            C.SCENARIO_UNDEFINED_VAR,
            "Scenario-level 'substitutions' references name(s) before the substitution step that defines them: ['now'] "
            "(steps resolve strictly in order; where no definition of 'now' is in scope, the name is the template built-in function, not a value, "
            "and a template that renders to it crashes scenario initialization)",
            id="forward-read-of-a-call-only-builtin-name",
        ),
        # A read of any other built-in's name gets the built-in function as
        # its value, and nothing crashes: no crash note.
        pytest.param(
            [{"vars": {"top": "{{ max }}"}}, {"vars": {"max": 3}}],
            C.SCENARIO_UNDEFINED_VAR,
            "Scenario-level 'substitutions' references name(s) before the substitution step that defines them: ['max'] "
            "(steps resolve strictly in order; where no definition of 'max' is in scope, the template built-in of that name is used instead)",
            id="forward-read-of-a-builtin-name",
        ),
        pytest.param(
            [{"vars": {"top": "{{ b }}"}}, {"vars": {"b": 3}}],
            C.SCENARIO_UNDEFINED_VAR,
            "Scenario-level 'substitutions' references name(s) before the substitution step that defines them: ['b'] "
            "(steps resolve strictly in order; this crashes at scenario initialization)",
            id="forward-read",
        ),
        # A call ahead of the step defining the function runs the built-in.
        pytest.param(
            [{"vars": {"started": "{{ now() }}"}}, {"functions": {"now": "clock:fixed"}}],
            C.BUILTIN_STANDS_IN,
            "Scenario-level 'substitutions' uses the function now(), but the scenario's own definition of 'now' is not in scope there "
            "(a scenario-level substitution step sees only the steps before it: no fixture, and nothing a stage defines), so the template built-in runs instead",
            id="forward-call",
        ),
    ],
)
def test_scenario_level_builtin_names_read_and_called(substitutions, code, message):
    """The scenario requests a `now` fixture, or later defines a `now`
    function, which no scenario-level template sees."""
    fixtures = [] if any("now" in {**step.get("vars", {}), **step.get("functions", {})} for step in substitutions) else ["now"]
    diags = _check([_STAGE], substitutions=substitutions, fixtures=fixtures)
    assert [(d.code, d.location, d.message) for d in diags] == [(code, "substitutions", message)]


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # Handed to sorted(), the built-in len stands in for the save.
        pytest.param("{{ sorted(names, key=len) }}", [(C.BUILTIN_STANDS_IN, "substitutions")], id="passed-as-a-function"),
        # As a value, it is the built-in function: undefined, as any read.
        pytest.param("{{ len }}", [(C.SCENARIO_UNDEFINED_VAR, "substitutions")], id="read-as-a-value"),
    ],
)
def test_scenario_level_builtin_name_passed_as_a_function(template, expected):
    """A save named `len` is never in scope at scenario level. A template that
    hands `len` to a function there gets the built-in, which works, so it is
    the HTTPCHAIN036 warning; one using it as a value gets the function
    itself, the 017 error."""
    saves_len = {**_STAGE, "response": [{"verify": {"status": 200}}, {"save": {"jmespath": {"len": "size"}}}]}
    diags = _check([saves_len], substitutions=[{"vars": {"names": ["bb", "a"]}}, {"vars": {"x": template}}])
    assert [(d.code, d.location) for d in diags] == expected


_SAVES_TIMESTAMP = {**_STAGE, "name": "clock", "response": [{"verify": {"status": 200}}, {"save": {"jmespath": {"timestamp": "data.ts"}}}]}
_SIGN = [{"functions": {"sign": "hmacs:sign"}}]


@pytest.mark.parametrize(
    ("stages", "top", "expected"),
    [
        pytest.param(
            [{**_STAGE, "name": "early", "substitutions": _SIGN, "request": {"url": "https://x.test/", "headers": {"X": "{{ sign(timestamp) }}"}}}, _SAVES_TIMESTAMP],
            {},
            (C.FORWARD_REF, "warning", "stages[0].request", "Stage 'early': variable 'timestamp' is referenced before it is saved (saved in stage 'clock')"),
            id="stage",
        ),
        pytest.param(
            [_SAVES_TIMESTAMP],
            {"substitutions": [*_SIGN, {"vars": {"sig": "{{ sign(timestamp) }}"}}]},
            (C.SCENARIO_UNDEFINED_VAR, "error", "substitutions", "Undefined variable(s) in scenario-level 'substitutions' templates: ['timestamp']"),
            id="scenario-level",
        ),
    ],
)
def test_builtin_named_save_handed_to_a_user_function_is_a_reference(stages, top, expected):
    """Out of the save's scope `sign` gets the built-in function in its
    value's place, and fails on it: the save is missing there, as any, and
    never the built-in standing in for it (HTTPCHAIN036), which only a
    fixture or function substitution, a definition that may hold a function,
    has."""
    [diag] = _check(stages, **top)
    assert (diag.code, diag.severity, diag.location) == expected[:3]
    assert diag.message.startswith(expected[3]), diag.message


def test_builtin_named_fixture_handed_to_a_user_function_stands_in():
    """A fixture may hold a function: out of its scope the built-in function
    is what `sign` gets in its place."""
    stages = [
        {**_STAGE, "name": "early", "substitutions": _SIGN, "request": {"url": "https://x.test/", "headers": {"X": "{{ sign(timestamp) }}"}}},
        {**_STAGE, "name": "clock", "fixtures": ["timestamp"]},
    ]
    assert [(d.code, d.location) for d in _check(stages)] == [(C.BUILTIN_STANDS_IN, "stages[0].request")]


def test_reads_of_several_builtin_names_name_every_builtin_used_instead():
    """Called ``max`` and ``min`` are used as the value; a call-only built-in
    (`test_reads_of_call_only_and_other_builtin_names_get_a_note_each`) is not."""
    saves = {**_STAGE, "response": [{"verify": {"status": 200}}, {"save": {"jmespath": {"max": "hi", "min": "lo"}}}]}
    diags = _check([saves], substitutions=[{"vars": {"bounds": "{{ [min, max] }}"}}])
    assert [(d.code, d.message) for d in diags] == [
        (
            C.SCENARIO_UNDEFINED_VAR,
            "Undefined variable(s) in scenario-level 'substitutions' templates: ['max', 'min'] (resolved against only scenario substitutions, before any "
            "stage runs; where no definition of ['max', 'min'] is in scope, the template built-ins of those names are used instead)",
        )
    ]


def test_reads_of_call_only_and_other_builtin_names_get_a_note_each():
    """A built-in used as a value and a call-only one, which a template must
    not render to, read in one template: each note says what that read gets."""
    saves = {**_STAGE, "response": [{"verify": {"status": 200}}, {"save": {"jmespath": {"max": "hi", "now": "at", "env": "e"}}}]}
    diags = _check([saves], substitutions=[{"vars": {"bounds": "{{ [max, now, env] }}"}}])
    assert [(d.code, d.message) for d in diags] == [
        (
            C.SCENARIO_UNDEFINED_VAR,
            "Undefined variable(s) in scenario-level 'substitutions' templates: ['env', 'max', 'now'] (resolved against only scenario substitutions, "
            "before any stage runs; where no definition of 'max' is in scope, the template built-in of that name is used instead; where no definition "
            "of ['env', 'now'] is in scope, the names are the template built-in functions, not values, and a template that renders to one crashes "
            "scenario initialization)",
        )
    ]


@pytest.mark.parametrize(
    ("stage", "expected"),
    [
        # Parametrize values resolve against scenario substitutions only.
        pytest.param(
            {"parametrize": [{"individual": {"n": ["{{ [timestamp(), 1] }}"]}}]},
            (
                C.BUILTIN_STANDS_IN,
                "stages[0].parametrize",
                "Stage 's': parametrize value uses the function timestamp(), but the scenario's own definition of 'timestamp' is not in scope "
                "there (values resolve against scenario-level substitutions only), so the template built-in runs instead",
            ),
            id="parametrize-call",
        ),
        pytest.param(
            {"parametrize": [{"individual": {"n": ["{{ timestamp }}"]}}]},
            (
                C.UNDEFINED_VAR,
                "stages[0].parametrize",
                "Stage 's': parametrize value references 'timestamp' — only scenario-level substitutions are in scope when values are resolved; "
                "where no definition of 'timestamp' is in scope, the name is the template built-in function, not a value, and a template that "
                "renders to it fails the scenario's collection",
            ),
            id="parametrize-read",
        ),
        pytest.param(
            {"always_run": "{{ timestamp() > 0 }}"},
            (
                C.BUILTIN_STANDS_IN,
                "stages[0].always_run",
                "Stage 's': always_run uses the function timestamp(), but the scenario's own definition of 'timestamp' is not in scope there, "
                "so the template built-in runs instead",
            ),
            id="always-run-call",
        ),
        pytest.param(
            {"always_run": "{{ timestamp != 0 }}"},
            (
                C.UNDEFINED_VAR,
                "stages[0].always_run",
                "Stage 's': always_run references 'timestamp' — potentially not in scope; only fixtures, parametrize parameters, scenario substitutions, "
                "and variables saved by earlier stages are available; where no definition of 'timestamp' is in scope, the name is the template built-in "
                "function, not a value, and a template that renders to it fails the stage",
            ),
            id="always-run-read",
        ),
    ],
)
def test_builtin_named_definition_out_of_scope_in_parametrize_and_always_run(stage, expected):
    """A later stage's `timestamp` fixture is out of scope in this one: a call
    runs the built-in (HTTPCHAIN036), a read gets the built-in function, and
    every message says which built-in stands in."""
    diags = _check([{**_STAGE, **stage}, {**_STAGE, "name": "clock", "fixtures": ["timestamp"]}])
    assert [(d.code, d.location, d.message) for d in diags if d.code != C.PARAMETRIZE_COLLECTION_RESOLUTION] == [expected]


@pytest.mark.parametrize(
    "stage",
    [
        # A functions substitution's kwargs reach the function raw (HTTPCHAIN030).
        pytest.param({"substitutions": [{"functions": {"f": {"name": "os:getcwd", "kwargs": {"x": "{{ now }}"}}}}]}, id="function-kwargs"),
        # process_save renders a substitutions save's entries, nothing else.
        pytest.param(
            {"response": [{"save": {"description": "{{ now }}", "substitutions": [{"vars": {"a": 1}}]}}, {"verify": {"status": 200}}]},
            id="substitutions-save-description",
        ),
    ],
)
def test_uncalled_helper_in_text_never_rendered_is_not_reported(stage):
    """HTTPCHAIN035 reads what the runtime renders, as the reference checks do:
    a helper in dead text cannot fail the stage it says it fails."""
    assert C.UNCALLED_BUILTIN not in {d.code for d in _check([{**_STAGE, **stage}])}


@pytest.mark.parametrize(
    ("top", "stage", "location", "message"),
    [
        pytest.param(
            {},
            {"request": {"url": "https://x.test/", "headers": {"X-Env": "e={{ env }}"}}},
            "stages[0].request",
            "Stage 's': request uses the built-in function 'env' without calling it: the template gets the function itself, not its value, "
            "and one that renders to a function fails the stage. Write env(...)",
            id="stage",
        ),
        # retry renders with the parallel config, before any request.
        pytest.param(
            {},
            {"retry": {"attempts": 3, "delay": "{{ rand }}"}},
            "stages[0].retry",
            "Stage 's': retry uses the built-in function 'rand' without calling it: the template gets the function itself, not its value, "
            "and one that renders to a function fails the stage. Write rand()",
            id="retry",
        ),
        # Parametrize values render at collection, scenario-level templates at
        # scenario initialization: a refusal there fails that.
        pytest.param(
            {},
            {"parametrize": [{"individual": {"n": ["{{ uuid4 }}"]}}]},
            "stages[0].parametrize",
            "Stage 's': parametrize uses the built-in function 'uuid4' without calling it: the template gets the function itself, not its value, "
            "and one that renders to a function fails the scenario's collection. Write uuid4()",
            id="parametrize",
        ),
        pytest.param(
            {"substitutions": [{"vars": {"started": "{{ now }}"}}]},
            {},
            "substitutions",
            "Scenario-level 'substitutions' uses the built-in function 'now' without calling it: the template gets the function itself, not its "
            "value, and one that renders to a function crashes scenario initialization. Write now()",
            id="scenario-level",
        ),
        # A templated parametrize value resolves the scenario's substitutions
        # at collection (HTTPCHAIN025), which their failure then fails.
        pytest.param(
            {"substitutions": [{"vars": {"started": "{{ now }}"}}]},
            {"parametrize": [{"individual": {"n": ["{{ 1 + 1 }}"]}}]},
            "substitutions",
            "Scenario-level 'substitutions' uses the built-in function 'now' without calling it: the template gets the function itself, not its "
            "value, and one that renders to a function fails the scenario's collection. Write now()",
            id="scenario-substitutions-resolved-at-collection",
        ),
        # auth, ssl and client resolve at initialization all the same.
        pytest.param(
            {"auth": "{{ now }}"},
            {"parametrize": [{"individual": {"n": ["{{ 1 + 1 }}"]}}]},
            "auth",
            "Scenario-level 'auth' uses the built-in function 'now' without calling it: the template gets the function itself, not its "
            "value, and one that renders to a function crashes scenario initialization. Write now()",
            id="scenario-auth-with-collection-resolution",
        ),
    ],
)
def test_uncalled_builtin_says_what_fails(top, stage, location, message):
    diags = [d for d in _check([{**_STAGE, **stage}], **top) if d.code == C.UNCALLED_BUILTIN]
    assert [(d.location, d.message) for d in diags] == [(location, message)]


@pytest.mark.parametrize(
    ("substitutions", "code", "message"),
    [
        pytest.param(
            [{"vars": {"started": "{{ now }}"}}],
            C.FIXTURE_IN_SCENARIO_TEMPLATE,
            "Fixtures referenced in scenario-level 'substitutions' templates: ['now'] (the scenario-level context never includes fixture values; "
            "where no definition of 'now' is in scope, the name is the template built-in function, not a value, and a template that renders to it "
            "fails the scenario's collection)",
            id="read-of-a-fixture",
        ),
        pytest.param(
            [{"vars": {"top": "{{ b }}"}}, {"vars": {"b": 3}}],
            C.SCENARIO_UNDEFINED_VAR,
            "Scenario-level 'substitutions' references name(s) before the substitution step that defines them: ['b'] "
            "(steps resolve strictly in order; this fails the scenario's collection)",
            id="forward-read",
        ),
    ],
)
def test_scenario_substitutions_resolved_at_collection_say_so(substitutions, code, message):
    """The notes of HTTPCHAIN016/017 name the failure as 035's does: the
    scenario's collection, where a templated parametrize value resolves the
    substitutions there (`test_scenario_level_builtin_names_read_and_called`
    has them at initialization)."""
    stage = {**_STAGE, "parametrize": [{"individual": {"n": ["{{ 1 + 1 }}"]}}]}
    fixtures = [] if len(substitutions) > 1 else ["now"]
    diags = [d for d in _check([stage], substitutions=substitutions, fixtures=fixtures) if d.code != C.PARAMETRIZE_COLLECTION_RESOLUTION]
    assert [(d.code, d.location, d.message) for d in diags] == [(code, "substitutions", message)]


@pytest.mark.parametrize(
    ("top", "stage", "code", "location", "message"),
    [
        # `=` for `==`: its one finding. Read as a regex's identifiers, it had
        # `True` reported undefined too (HTTPCHAIN003).
        pytest.param(
            {},
            {"response": [{"verify": {"status": 200, "expressions": ["{{ ok = True }}"]}}]},
            C.INVALID_EXPRESSION,
            "stages[0].response",
            "Stage 's': response has an invalid expression '{{ ok = True }}', and rendering it fails the stage: "
            "a template holds one expression, not an assignment; to compare two values, write '=='",
            id="stage",
        ),
        # Collection resolves parametrize values, so the whole scenario fails
        # to collect: nothing runs, as at scenario level.
        pytest.param(
            {},
            {"parametrize": [{"individual": {"n": ["{{ n + }}"]}}]},
            C.SCENARIO_INVALID_EXPRESSION,
            "stages[0].parametrize",
            "Stage 's': parametrize has an invalid expression '{{ n + }}', and rendering it fails the scenario's collection: invalid syntax",
            id="parametrize",
        ),
        # Python's reason ends in a `?`, and so does the message.
        pytest.param(
            {},
            {"request": {"url": "https://x.test/", "params": {"ids": "{{ [1 2] }}"}}},
            C.INVALID_EXPRESSION,
            "stages[0].request",
            "Stage 's': request has an invalid expression '{{ [1 2] }}', and rendering it fails the stage: invalid syntax. Perhaps you forgot a comma?",
            id="reason-ending-in-a-question-mark",
        ),
        # Read as identifiers, `user` and `pw` were undefined: the error
        # HTTPCHAIN017. Initialization fails, and every stage with it, so the
        # finding is an error too, and `validate` exits 1 on it.
        pytest.param(
            {"auth": "{{ user; pw }}"},
            {},
            C.SCENARIO_INVALID_EXPRESSION,
            "auth",
            "Scenario-level 'auth' has an invalid expression '{{ user; pw }}', and rendering it crashes scenario initialization: "
            "a template holds one expression, not 2 statements separated by ';'",
            id="scenario-level",
        ),
    ],
)
def test_invalid_expression_is_its_one_finding(top, stage, code, location, message):
    diags = [d for d in _check([{**_STAGE, **stage}], **top) if d.code != C.PARAMETRIZE_COLLECTION_RESOLUTION]
    assert [(d.code, d.location, d.message) for d in diags] == [(code, location, message)]


_DEAD_KWARGS = [{"functions": {"f": {"name": "os:getcwd", "kwargs": {"x": "{{ x = 1 }}"}}}}]


@pytest.mark.parametrize(
    ("top", "stage"),
    [
        pytest.param({}, {"substitutions": _DEAD_KWARGS}, id="function-kwargs"),
        pytest.param({"substitutions": _DEAD_KWARGS}, {}, id="scenario-function-kwargs"),
        pytest.param(
            {},
            {"response": [{"save": {"description": "{{ 1 + }}", "substitutions": [{"vars": {"a": 1}}]}}, {"verify": {"status": 200}}]},
            id="substitutions-save-description",
        ),
        pytest.param({}, {"parametrize": [{"individual": {"n": [1]}, "ids": ["{{ n = 1 }}"]}]}, id="parametrize-ids"),
    ],
)
def test_invalid_expression_in_text_never_rendered_is_not_reported(top, stage):
    """Dead text cannot fail the stage it would say it fails."""
    codes = {d.code for d in _check([{**_STAGE, **stage}], **top)}
    assert not codes & {C.INVALID_EXPRESSION, C.SCENARIO_INVALID_EXPRESSION}


def test_substitution_referencing_foreach_param_is_flagged():
    """Stage substitutions resolve before any foreach iteration variable exists,
    so referencing a foreach parameter there is undefined — even though the
    request (resolved per iteration) may reference it fine (M11). The phase is
    the whole explanation: `wid` IS defined a few lines below, just not yet when
    substitutions resolve, so the message must name the phase."""
    diags = _check(
        [
            {
                **_STAGE,
                "substitutions": [{"vars": {"derived": "{{ wid }}-x"}}],
                "parallel": {"foreach": [{"individual": {"wid": [1, 2]}}]},
                "request": {"url": "https://x.test/{{ wid }}"},
            }
        ]
    )
    undefined = [(d.location, d.message) for d in diags if d.code == DiagnosticCode.UNDEFINED_VAR]
    assert undefined == [("stages[0].substitutions", "Stage 's': substitutions references potentially undefined variable(s): ['wid']")]


def test_undefined_names_are_reported_per_phase():
    """Two phases referencing different undefined names are two findings, each
    pointing at its own phase — not one bag naming the stage."""
    diags = _check([{**_STAGE, "request": {"url": "https://x.test/{{ nope_req }}"}, "response": [{"verify": {"status": 200, "expressions": ["{{ nope_resp }}"]}}]}])
    undefined = {d.location: d.message for d in diags if d.code == DiagnosticCode.UNDEFINED_VAR}
    assert set(undefined) == {"stages[0].request", "stages[0].response"}, undefined
    assert "nope_req" in undefined["stages[0].request"]
    assert "nope_resp" in undefined["stages[0].response"]


def _saving(name: str, *saved: str, **fields) -> dict:
    return {**_STAGE, "name": name, "response": [{"save": {"jmespath": dict.fromkeys(saved, "a")}}, {"verify": {"status": 200}}], **fields}


READ_TOKEN = "https://x.test/{{ token }}"


@pytest.mark.parametrize(
    ("reader", "location"),
    [
        pytest.param({"request": {"url": READ_TOKEN}}, "stages[1].request", id="request"),
        pytest.param({"always_run": "{{ token != '' }}"}, "stages[1].always_run", id="always-run"),
        pytest.param({"substitutions": [{"vars": {"t": "{{ token }}"}}]}, "stages[1].substitutions", id="substitutions"),
        pytest.param({"skip_if": "{{ token == '' }}"}, "stages[1].skip_if", id="skip-if"),
        pytest.param({"parallel": {"repeat": 2, "max_concurrency": "{{ token }}"}}, "stages[1].parallel", id="parallel"),
        pytest.param({"retry": {"attempts": 2, "delay": "{{ token }}"}}, "stages[1].retry", id="retry"),
        pytest.param({"response": [{"verify": {"expressions": ["{{ token != '' }}"]}}]}, "stages[1].response", id="response"),
    ],
)
def test_name_only_a_stage_that_may_skip_saves_is_potentially_undefined(reader, location):
    """In every phase of every later stage: a skipped stage, unlike a failed
    one, does not stop the stages after it."""
    diags = _check([_saving("login", "token", skip_if="{{ flag }}"), {**_STAGE, "name": "use", **reader}], substitutions=[{"vars": {"flag": True}}])
    phase = location.rsplit(".", 1)[1]
    assert [(d.code, d.location, d.message) for d in diags if d.code != C.NO_VERIFY] == [
        (
            C.UNDEFINED_VAR,
            location,
            f"Stage 'use': {phase} references 'token', which only stage 'login' saves, and it has skip_if: when it skips, 'token' is undefined here "
            f"— read it with get('token', <default>)",
        )
    ]


@pytest.mark.parametrize(
    ("stages", "flagged"),
    [
        # Absent only when both skipped.
        pytest.param(
            [_saving("a", "token", skip_if="{{ flag }}"), _saving("b", "token", skip_if=True), {**_STAGE, "request": {"url": READ_TOKEN}}],
            "which only stages 'a' (skip_if), 'b' (skip_if) save: when none of them saves it, 'token' is undefined here",
            id="several-stages-that-may-skip",
        ),
        # A stage that never skips saves it too, before or after the one that may.
        pytest.param([_saving("a", "token"), _saving("b", "token", skip_if="{{ flag }}"), {**_STAGE, "request": {"url": READ_TOKEN}}], None, id="saved-for-sure-before"),
        pytest.param([_saving("a", "token", skip_if="{{ flag }}"), _saving("b", "token"), {**_STAGE, "request": {"url": READ_TOKEN}}], None, id="saved-for-sure-after"),
        pytest.param([_saving("a", "token", skip_if=False), {**_STAGE, "request": {"url": READ_TOKEN}}], None, id="skip-if-false"),
        # Where something else of the name is in scope, it is read instead.
        pytest.param(
            [_saving("a", "token", skip_if="{{ flag }}"), {**_STAGE, "substitutions": [{"vars": {"token": "anon"}}], "request": {"url": READ_TOKEN}}],
            None,
            id="shadowed-by-a-stage-substitution",
        ),
        pytest.param([_saving("a", "token", skip_if="{{ flag }}"), {**_STAGE, "fixtures": ["token"], "request": {"url": READ_TOKEN}}], None, id="shadowed-by-a-fixture"),
        pytest.param(
            [_saving("a", "token", skip_if="{{ flag }}"), {**_STAGE, "response": [{"save": {"jmespath": {"token": "t"}}}, {"verify": {"expressions": ["{{ token }}"]}}]}],
            None,
            id="saved-by-an-earlier-step",
        ),
        # get() and exists() name it in a string: no reference.
        pytest.param([_saving("a", "token", skip_if="{{ flag }}"), {**_STAGE, "request": {"url": "https://x.test/{{ get('token', 'anon') }}"}}], None, id="read-with-get"),
    ],
)
def test_potentially_undefined_only_where_every_saver_may_skip(stages, flagged):
    found = [d.message for d in _check(stages, substitutions=[{"vars": {"flag": True}}]) if d.code == C.UNDEFINED_VAR]
    if flagged is None:
        assert found == []
    else:
        assert len(found) == 1, found
        assert flagged in found[0]


def test_builtin_named_save_of_a_stage_that_may_skip_says_what_is_read_instead():
    diags = _check([_saving("clock", "timestamp", skip_if=True), {**_STAGE, "request": {"url": "https://x.test/?since={{ timestamp }}"}}])
    assert [d.message for d in diags if d.code == C.UNDEFINED_VAR] == [
        "Stage 's': request references 'timestamp', which only stage 'clock' saves, and it has skip_if: when it skips, 'timestamp' is undefined here "
        "— read it with get('timestamp', <default>); where no definition of 'timestamp' is in scope, the name is the template built-in function, "
        "not a value, and a template that renders to it fails the stage"
    ]


@pytest.mark.parametrize(
    ("mark", "cause"),
    [
        pytest.param("skip", "it has the mark 'skip': when it skips", id="skip"),
        pytest.param("skipif('sys.version_info < (3, 99)')", "it has the mark \"skipif('sys.version_info < (3, 99)')\": when it skips", id="skipif"),
        pytest.param("xfail", "it has the mark 'xfail': when it fails as expected", id="xfail"),
    ],
)
def test_name_only_a_stage_a_mark_may_skip_saves_is_potentially_undefined(mark, cause):
    """pytest reports a stage its own skip, skipif or xfail mark skips (or
    expects to fail) as skipped, which leaves the chain going, as a skip_if
    skip does; the message names the mark."""
    diags = _check([_saving("login", "token", marks=[mark]), {**_STAGE, "name": "use", "request": {"url": READ_TOKEN}}])
    assert [(d.code, d.location, d.message) for d in diags] == [
        (
            C.UNDEFINED_VAR,
            "stages[1].request",
            f"Stage 'use': request references 'token', which only stage 'login' saves, and {cause}, 'token' is undefined here — read it with get('token', <default>)",
        )
    ]


def test_every_saver_is_named_with_its_cause():
    stages = [_saving("a", "token", skip_if="{{ flag }}"), _saving("b", "token", marks=["xfail"]), {**_STAGE, "request": {"url": READ_TOKEN}}]
    [message] = [d.message for d in _check(stages, substitutions=[{"vars": {"flag": True}}]) if d.code == C.UNDEFINED_VAR]
    assert "which only stages 'a' (skip_if), 'b' (the mark 'xfail') save: when none of them saves it, 'token' is undefined here" in message


@pytest.mark.parametrize(
    ("reader", "flagged"),
    [
        # pytest never calls a stage its own mark skips, so it reads nothing.
        pytest.param({"marks": ["skip"]}, False, id="reader-a-mark-skips"),
        pytest.param({"marks": ["xfail(run=False)"]}, False, id="reader-an-xfail-never-runs"),
        # One a mark only may skip may run; an xfail one runs.
        pytest.param({"marks": ["skipif('sys.version_info < (3, 99)')"]}, True, id="reader-a-mark-may-skip"),
        pytest.param({"marks": ["xfail"]}, True, id="reader-xfail"),
        # pytest calls it under the first xfail, which runs it.
        pytest.param({"marks": ["xfail(reason='a')", "xfail(run=False, reason='b')"]}, True, id="reader-first-xfail-runs-it"),
        # skip_if: true skips the stage right after always_run, which an aborted chain reads.
        pytest.param({"skip_if": True}, False, id="reader-skip-if-true"),
        pytest.param({"skip_if": True, "always_run": "{{ token != '' }}", "request": {"url": "https://x.test/"}}, True, id="reader-skip-if-true-always-run"),
    ],
)
def test_reader_that_may_skip_itself(reader, flagged):
    stages = [_saving("login", "token", marks=["skip"]), {**_STAGE, "request": {"url": READ_TOKEN}, **reader}]
    assert any(d.code == C.UNDEFINED_VAR for d in _check(stages)) is flagged


@pytest.mark.parametrize(
    ("stages", "marks"),
    [
        pytest.param([_saving("a", "token", marks=["skipif(False, reason='on')"]), {**_STAGE, "request": {"url": READ_TOKEN}}], [], id="inactive-mark"),
        pytest.param([_saving("a", "token", marks=["slow"]), {**_STAGE, "request": {"url": READ_TOKEN}}], [], id="unrelated-mark"),
        # A stage no mark or skip_if may skip saves it too.
        pytest.param([_saving("a", "token", marks=["skip"]), _saving("b", "token"), {**_STAGE, "request": {"url": READ_TOKEN}}], [], id="saved-for-sure-after"),
        # Scenario-level marks skip (or xfail) the reader along with the saver.
        pytest.param([_saving("a", "token"), {**_STAGE, "request": {"url": READ_TOKEN}}], ["skip"], id="scenario-skip"),
        pytest.param([_saving("a", "token"), {**_STAGE, "request": {"url": READ_TOKEN}}], ["xfail"], id="scenario-xfail"),
        # A scenario-level skip keeps pytest from calling the reader at all.
        pytest.param([_saving("a", "token", marks=["xfail"]), {**_STAGE, "request": {"url": READ_TOKEN}}], ["skip"], id="scenario-skip-reader-never-called"),
    ],
)
def test_marks_that_cannot_leave_a_reader_without_the_save(stages, marks):
    assert [d.message for d in _check(stages, marks=marks) if d.code == C.UNDEFINED_VAR] == []


@pytest.mark.parametrize("never_runs", [{"skip_if": True}, {"marks": ["skip"]}, {"marks": ["xfail(run=False)"]}], ids=["skip-if-true", "skip-mark", "xfail-never-run"])
@pytest.mark.parametrize(
    ("stage", "top", "code"),
    [
        pytest.param({"connection": {"name": "devv", "open": True}}, {}, C.UNDEFINED_CONNECTION, id="undeclared-connection"),
        pytest.param({"connection": {"name": "dev", "expect": {}}, "response": [{"verify": {"status": 200}}]}, {}, C.CONNECTION_STAGE_UNSUPPORTED, id="http-only-field"),
        pytest.param({"connection": {"name": "dev", "send": {"op": "ping"}}, "response": [{"verify": {"jmespath": {"op": "pong"}}}]}, {}, C.NO_MESSAGE, id="no-message"),
        pytest.param(
            {"connection": {"name": "dev", "expect": {}}, "response": [{"verify": {"expressions": ["{{ message == 'hi' }}"]}}]},
            {"substitutions": [{"vars": {"message": "hi"}}]},
            C.RESERVED_MESSAGE_NAME,
            id="shadowed-name",
        ),
    ],
)
def test_connection_stage_that_never_runs_is_not_reported_as_one_that_does(stage, top, code, never_runs):
    """What is reported of a connection stage is what it does when it runs:
    what fails it then (041, 042, 043), a name its bindings shadow (045). One
    that never runs does none of it, whether a mark keeps pytest from calling
    it or its skip_if is true, which skips it before it touches the
    connection."""
    top = {"connections": {"dev": {"adapter": "adapters:Device"}}, **top}
    assert [d.code for d in _check([{"name": "c", **stage}], **top)] == [code]
    assert [d.code for d in _check([{"name": "c", **stage, **never_runs}], **top)] == []


def test_uncalled_builtin_in_skip_if_is_reported_there():
    diags = [d for d in _check([{**_STAGE, "skip_if": "{{ str(now) == '' }}"}]) if d.code == C.UNCALLED_BUILTIN]
    assert [d.location for d in diags] == ["stages[0].skip_if"]


@pytest.mark.parametrize("status", ["{{ nope }}", ["{{ nope }}", 304], "{{ [nope, 304] }}"], ids=["whole", "list-entry", "list-rendered"])
def test_status_templates_are_checked_in_every_form(status):
    """A status list entry is read as the whole field is: the runtime renders
    both against the response step's scope."""
    diags = _check([{**_STAGE, "response": [{"verify": {"status": status}}]}])
    undefined = [(d.location, d.message) for d in diags if d.code == DiagnosticCode.UNDEFINED_VAR]
    assert undefined == [("stages[0].response", "Stage 's': response references potentially undefined variable(s): ['nope']")]


@pytest.mark.parametrize(
    "jmespath",
    [
        pytest.param({"id": "{{ nope }}"}, id="value"),
        pytest.param({"tags": ["{{ nope }}"]}, id="array-entry"),
        pytest.param({"id": {"gt": "{{ nope }}"}}, id="matcher-key"),
        pytest.param({"meta": {"eq": {"page": "{{ nope }}"}}}, id="eq-object-member"),
    ],
)
def test_jmespath_templates_are_checked_in_the_response_step_scope(jmespath):
    """``verify.jmespath`` values render in the response step's scope, as
    every verify field's do, wherever in the value the template sits."""
    diags = _check([{**_STAGE, "response": [{"verify": {"jmespath": jmespath}}]}])
    assert [(d.code, d.location, d.message) for d in diags] == [
        (DiagnosticCode.UNDEFINED_VAR, "stages[0].response", "Stage 's': response references potentially undefined variable(s): ['nope']")
    ]


def test_jmespath_templates_see_what_a_response_step_sees():
    """The response namespace and a prior step's save are in scope; a later
    step's save is a forward reference, as the runtime would find it."""
    response = [
        {"save": {"jmespath": {"owner": "data.owner"}}},
        {"verify": {"jmespath": {"data.id": "{{ owner }}", "code": "{{ response.status }}", "next": "{{ later }}"}}},
        {"save": {"jmespath": {"later": "data.next"}}},
    ]
    diags = _check([{**_STAGE, "response": response}])
    assert [(d.code, d.location, d.message) for d in diags] == [
        (DiagnosticCode.FORWARD_REF, "stages[0].response", "Stage 's': response step references 'later' before the save that produces it — steps resolve in order")
    ]


@pytest.mark.parametrize("key", ["'{{ nope }}'", '"{{ nope }}"'], ids=["string-literal", "quoted-field-name"])
def test_jmespath_key_is_never_a_reference(key):
    """A key is never rendered: a template in one that compiles as JMESPath (a
    string literal, a quoted field name) is HTTPCHAIN029's, not a reference to
    an undefined name, and it is evaluated as written, not sent."""
    diags = _check([{**_STAGE, "response": [{"verify": {"jmespath": {key: "x"}}}]}])
    assert [(d.code, d.location, d.message) for d in diags] == [
        (
            DiagnosticCode.TEMPLATE_IN_KEY,
            "stages[0].response[0].verify.jmespath",
            f"Key {key!r} contains a template expression, but a verify.jmespath key is never rendered — JMESPath evaluates it as written. "
            "Write the template in the value the key maps to.",
        )
    ]


def test_key_named_jmespath_elsewhere_is_sent_literally():
    """Only a verify step's jmespath holds expressions: a request body object
    under keys that happen to read verify.jmespath is sent as any other."""
    request = {"url": "http://server/x", "method": "POST", "body": {"json": {"verify": {"jmespath": {"{{ k }}": 1}}}}}
    diags = _check([{**_STAGE, "request": request}])
    assert [(d.code, d.message) for d in diags] == [
        (
            DiagnosticCode.TEMPLATE_IN_KEY,
            "Key '{{ k }}' contains a template expression, but only values are substituted — the key is sent literally. "
            "Move the dynamic part into the value, or build the object in a user function.",
        )
    ]


@pytest.mark.parametrize("jmespath", [{"id": 1}, {"id": None}, {"id": {"ne": None}}], ids=["value", "null", "matcher"])
def test_jmespath_alone_is_an_assertion(jmespath):
    """HTTPCHAIN006: a verify step with only jmespath asserts something."""
    diags = _check([{**_STAGE, "response": [{"verify": {"jmespath": jmespath}}]}])
    assert diags == []


@pytest.mark.parametrize(
    ("matcher", "contradicts"),
    [
        pytest.param({"contains": "x", "not_contains": "x"}, True, id="same-substring"),
        pytest.param({"contains": [1, {"a": 2}], "not_contains": [1.0, {"a": 2}]}, True, id="equal-as-json"),
        # null is an operand: an array must both hold and lack a null.
        pytest.param({"contains": None, "not_contains": None}, True, id="both-null"),
        pytest.param({"contains": "{{ response.status }}", "not_contains": "{{ response.status }}"}, True, id="same-template"),
        pytest.param({"contains": True, "not_contains": 1}, False, id="true-is-not-1"),
        pytest.param({"contains": "1", "not_contains": 1}, False, id="text-is-not-a-number"),
        pytest.param({"contains": None}, False, id="not_contains-unset"),
        pytest.param({"matches": "^A", "not_matches": "^a"}, False, id="different-patterns"),
    ],
)
def test_jmespath_contains_contradiction(matcher, contradicts):
    """HTTPCHAIN007 for a jmespath matcher: contains and not_contains the same
    JSON value, as the check compares them, can never both hold."""
    diags = _check([{**_STAGE, "response": [{"verify": {"jmespath": {"items": matcher}}}]}])
    assert [(d.code, d.location) for d in diags] == ([(DiagnosticCode.CONTAINS_CONTRADICTION, "stages[0].response[0].verify.jmespath.items")] if contradicts else [])


def test_empty_jmespath_asserts_nothing():
    diags = _check([{**_STAGE, "response": [{"verify": {"jmespath": {}}}]}])
    assert [(d.code, d.message) for d in diags] == [
        (DiagnosticCode.NOOP_VERIFY, "Stage 's': verify step asserts nothing (no status, headers, jmespath, expressions, user functions, or body checks)")
    ]


def test_dataflow_locations_are_indexed_json_paths():
    """`Diagnostic.location` is documented as a machine-routable address, so an
    unnamed stage must still produce a usable one (it used to be "")."""
    diags = _check([{"request": {"url": "https://x.test/{{ nope }}"}, "response": [{"verify": {"status": 200}}]}])
    assert all(d.location for d in diags), [d for d in diags if not d.location]
    assert {d.location for d in diags if d.code == DiagnosticCode.UNDEFINED_VAR} == {"stages[0].request"}


def test_reserved_marker_name_is_diagnostic_not_crash():
    """pytest's MarkGenerator raises AttributeError for underscore-prefixed
    names; the validator must report INVALID_MARKER, not blow up (only
    ValueError/SyntaxError used to be caught)."""
    diags = _check([{**_STAGE, "marks": ["_foo"]}])
    assert any(d.code == DiagnosticCode.INVALID_MARKER and d.severity == "error" for d in diags), diags


@pytest.mark.parametrize(
    ("mark", "refused"),
    [
        pytest.param("slwo", "'slwo' not found in `markers` configuration option", id="unregistered-under-strict-markers"),
        pytest.param("parameterize('id', [1])", "Unknown 'parameterize' mark, did you mean 'parametrize'?", id="misspelt-parametrize"),
    ],
)
@pytest.mark.parametrize(("where", "location"), [pytest.param("scenario", "marks", id="scenario"), pytest.param("stage", "stages[0].marks", id="stage")])
def test_mark_pytest_refuses_at_collection_is_a_diagnostic(mark, refused, where, location):
    """At collection `pytest.mark` reads the session's config and refuses
    these marks with pytest's Failed, which is no Exception: it went past the
    parse's `except Exception`, and the file failed collection with pytest's
    uncoded message (a traceback through the validator for the misspelling),
    its other diagnostics lost. It is HTTPCHAIN019 now, beside the others."""
    data = {"marks": [mark], "stages": [{**_STAGE, "response": []}]} if where == "scenario" else {"stages": [{**_STAGE, "response": [], "marks": [mark]}]}
    with strict_markers():
        diagnostics = check_scenario(Scenario.model_validate(data), data)
    assert [(d.code, d.location, d.message) for d in diagnostics] == [
        (DiagnosticCode.NO_VERIFY, "stages[0]", "Stage 's' has no response validation (no verify step)"),
        (DiagnosticCode.INVALID_MARKER, location, f"Invalid marker {mark!r}: {refused}"),
    ]


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        # Template references (extract_template_variables): the name at the bottom is still found.
        pytest.param({"request": {"url": "https://x.test/", "params": {"p": nested("{{ nowhere }}", BEYOND_RECURSION_LIMIT)}}}, C.UNDEFINED_VAR, id="reference"),
        # Templated keys (029) are searched in the raw JSON.
        pytest.param({"request": {"url": "https://x.test/", "params": {"p": nested({"{{ k }}": 1}, BEYOND_RECURSION_LIMIT)}}}, C.TEMPLATE_IN_KEY, id="templated-key"),
        # The schema meta-check never descends into `enum`, so this reaches the directive search (028).
        pytest.param(
            {"response": [{"verify": {"body": {"schema": {"enum": [nested(1, BEYOND_RECURSION_LIMIT)], "properties": {"a": {"$include": "a.json"}}}}}}]},
            C.SCHEMA_SCENARIO_DIRECTIVE,
            id="schema-directive",
        ),
        # A template that holds no expression (037), found at the bottom.
        pytest.param({"request": {"url": "https://x.test/", "params": {"p": nested("{{ 1 + }}", BEYOND_RECURSION_LIMIT)}}}, C.INVALID_EXPRESSION, id="invalid-expression"),
        # contains_template decides that parametrize values resolve at collection (025).
        pytest.param({"parametrize": [{"individual": {"p": [nested("{{ 1 }}", BEYOND_RECURSION_LIMIT)]}}]}, C.PARAMETRIZE_COLLECTION_RESOLUTION, id="parametrize-template"),
    ],
)
def test_checks_reach_values_of_any_depth(fields, expected):
    """Every walk over scenario values is iterative. The recursive ones crashed
    `validate` and collection with a RecursionError on a value a few hundred
    levels deep, which loads fine."""
    assert expected in {d.code for d in _check([{**_STAGE, **fields}])}
