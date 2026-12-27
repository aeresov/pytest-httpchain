"""Unit tests for the shared scope model (pytest_httpchain.scoping).

The scope rules are encoded twice — statically (`StageScopes`, name sets) and
at runtime (the context builders, value ChainMaps). These tests pin each view
and, crucially, assert the two views correspond on a concrete scenario.
"""

import pytest

from pytest_httpchain.models import Scenario
from pytest_httpchain.scoping import TEMPLATE_BUILTINS as SCOPING_BUILTINS
from pytest_httpchain.scoping import (
    DefinedNames,
    NameUnion,
    Phase,
    SkipCause,
    base_global_context,
    connection_bindings,
    connection_lifecycles,
    connection_step_context,
    connection_step_templates,
    defined_names,
    extract_builtin_stand_ins,
    extract_invalid_expressions,
    extract_template_variables,
    extract_uncalled_builtins,
    fixture_names,
    iteration_context,
    marks_skip_cause,
    own_variables_of_auth,
    parametrize_instances,
    raw_connections,
    rendered_response_steps,
    response_step_context,
    response_step_templates,
    saved_in_response,
    saved_in_stage,
    shared_context,
    shared_reads,
    stage_scopes,
    stage_start_context,
    stage_templates,
    stages_with_raw,
    stats_name,
    template_references,
    with_saves,
    with_stage_substitutions,
)
from pytest_httpchain.templates import TEMPLATE_BUILTINS, TemplatesError, walk
from tests.unit.helpers import BEYOND_RECURSION_LIMIT, nested, strict_markers

NOTHING_DEFINED = DefinedNames(names=frozenset(), callables=frozenset())

# A scenario that saves `timestamp` and `len`, has a variable `rows`, a function
# substitution `fetch`, a fixture `sha256` and a function substitution `get`.
DEFINED = DefinedNames(
    names=frozenset({"timestamp", "len", "rows", "fetch", "sha256", "get"}),
    callables=frozenset({"fetch", "sha256", "get"}),
)


def make_scenario() -> Scenario:
    return Scenario.model_validate(
        {
            "fixtures": ["sfix"],
            "substitutions": [{"vars": {"svar": 1}}],
            "stages": [
                {
                    "name": "first",
                    "fixtures": ["f1"],
                    "parametrize": [{"individual": {"p1": [1, 2]}}],
                    "substitutions": [{"vars": {"sub1": "x"}}],
                    "parallel": {"foreach": [{"individual": {"item": [1, 2]}}]},
                    "request": {"url": "http://server/a"},
                    "response": [{"save": {"jmespath": {"saved1": "a"}}}],
                },
                {
                    "name": "second",
                    "request": {"url": "http://server/b"},
                    "response": [{"save": {"jmespath": {"saved2": "b"}}}],
                },
            ],
        }
    )


class TestStageScopes:
    def test_first_stage_phases(self):
        scope = stage_scopes(make_scenario())[0]

        assert scope.earlier_saves == frozenset()
        assert scope.always_run == {"svar", "sfix", "f1", "p1"}
        assert scope.pre_iteration == scope.always_run | {"sub1"}
        assert scope.request == scope.pre_iteration | {"item"}
        # Response steps additionally see the reserved `response` metadata
        # namespace; this stage's own saves are NOT in scope wholesale — each
        # step sees only what strictly earlier steps saved.
        assert scope.response == scope.request | {"response"}
        assert "saved1" not in scope.response

    def test_saves_accumulate_into_later_stages(self):
        scopes = stage_scopes(make_scenario())

        assert scopes[1].earlier_saves == {"saved1"}
        assert "saved1" in scopes[1].always_run
        # A later stage's saves are never in an earlier stage's scopes.
        assert "saved2" not in scopes[0].response

    def test_empty_scenario(self):
        assert stage_scopes(Scenario.model_validate({"stages": []})) == []

    def test_phases_are_the_properties_uncopied(self):
        """`phases` gives every phase at once as `NameUnion`s of the
        ingredients, the same names the properties give as frozensets (the
        validator's checks ask for all of them, stage by stage, and a
        frozenset union copied a scenario's thousands of vars each time)."""
        for scope in stage_scopes(make_scenario()):
            phases = scope.phases()
            assert (set(phases.always_run), set(phases.pre_iteration), set(phases.request), set(phases.response)) == (
                scope.always_run,
                scope.pre_iteration,
                scope.request,
                scope.response,
            )
            # Nothing skippable: the scope is its own when_skipped.
            assert scope.when_skipped is scope

    def test_shadows_are_the_phases_above_the_global_context(self):
        """`shadows` gives each phase's names without the scenario
        substitutions and the earlier saves, which a phase's own names are
        layered over (a same-named earlier save is unreadable behind them);
        `phases` is the two together."""
        scopes = stage_scopes(make_scenario())
        shadows = scopes[0].shadows()
        assert set(shadows.always_run) == {"sfix", "f1", "p1"}
        assert set(shadows.pre_iteration) == {"sfix", "f1", "p1", "sub1"}
        assert set(shadows.request) == {"sfix", "f1", "p1", "sub1", "item"}
        assert set(shadows.response) == {"sfix", "f1", "p1", "sub1", "item", "response"}
        for scope in scopes:
            global_context = scope.scenario_substitutions | scope.earlier_saves
            assert [set(phase) for phase in scope.phases()] == [global_context | set(shadow) for shadow in scope.shadows()]

    def test_name_union(self):
        """Membership asks each part; ``|`` adds one, uncopied; any other set
        operation gives a frozenset."""
        union = NameUnion(frozenset({"a", "b"}), frozenset({"b", "c"}))
        assert "c" in union
        assert "d" not in union
        assert sorted(union) == ["a", "b", "c"]
        assert len(union) == 3
        wider = union | {"d"}
        assert isinstance(wider, NameUnion)
        assert "d" in wider
        assert "d" not in union
        assert {"a", "x"} - union == {"x"}
        assert union - {"a"} == frozenset({"b", "c"})
        assert union & {"a", "z"} == frozenset({"a"})
        assert union == {"a", "b", "c"}

    def test_names_only_stages_that_may_skip_save_are_skippable(self):
        """A skipped stage saves nothing and the chain goes on, so a name only
        such stages save is in scope only when one of them ran. One a stage
        without skip_if (or with skip_if: false) saves too is always there."""

        def saving(name: str, *saved: str, **fields) -> dict:
            return {"name": name, "request": {"url": "http://server/"}, "response": [{"save": {"jmespath": dict.fromkeys(saved, "a")}}], **fields}

        scopes = stage_scopes(
            Scenario.model_validate(
                {
                    "stages": [
                        saving("maybe", "token", "both", skip_if="{{ flag }}"),
                        saving("never", "kept", skip_if=False),
                        saving("sure", "both"),
                        saving("skipped", "gone", skip_if=True),
                        saving("last"),
                    ]
                }
            )
        )
        assert [scope.skippable_saves for scope in scopes] == [set(), {"token", "both"}, {"token", "both"}, {"token"}, {"token", "gone"}]
        last = scopes[-1]
        assert last.earlier_saves == {"token", "both", "kept", "gone"}
        assert last.when_skipped.earlier_saves == {"both", "kept"}
        assert last.request - last.when_skipped.request == {"token", "gone"}
        assert last.when_skipped.skippable_saves == set()

    def test_a_stage_mark_that_may_skip_makes_its_saves_skippable(self):
        """A skipped or xfailed stage is reported skipped, which leaves the
        chain going, just as a skip_if skip does."""

        def saving(name: str, marks: list[str]) -> dict:
            return {"name": name, "marks": marks, "request": {"url": "http://server/"}, "response": [{"save": {"jmespath": {"token": "a"}}}]}

        scopes = stage_scopes(
            Scenario.model_validate(
                {
                    "stages": [
                        saving("marked", ["skip"]),
                        saving("expected_failure", ["xfail"]),
                        saving("inactive", ["skipif(False, reason='never')"]),
                        saving("last", []),
                    ]
                }
            )
        )
        assert [scope.skippable_saves for scope in scopes] == [set(), {"token"}, {"token"}, set()]
        assert [scope.skip_cause for scope in scopes] == [
            SkipCause(mark="skip", never_called=True),
            SkipCause(mark="xfail", fails_as_expected=True),
            None,
            None,
        ]

    @pytest.mark.parametrize(
        ("fields", "expected"),
        [
            # One pytest never calls first: it reads nothing.
            pytest.param({"skip_if": "{{ flag }}", "marks": ["xfail", "skip"]}, SkipCause(mark="skip", never_called=True), id="never-called-first"),
            pytest.param({"skip_if": "{{ flag }}", "marks": ["xfail"]}, SkipCause(mark=None), id="then-skip-if"),
            # pytest looks at skip and skipif at setup, before any xfail.
            pytest.param({"marks": ["slow", "xfail", "skipif('sys.version_info < (3, 99)')"]}, SkipCause(mark="skipif('sys.version_info < (3, 99)')"), id="then-skip-or-skipif"),
            pytest.param({"marks": ["slow", "xfail"]}, SkipCause(mark="xfail", fails_as_expected=True), id="then-xfail"),
        ],
    )
    def test_skip_cause_of_a_stage_with_several(self, fields, expected):
        stage = {"name": "s", "request": {"url": "http://server/"}, **fields}
        assert stage_scopes(Scenario.model_validate({"stages": [stage]}))[0].skip_cause == expected

    @pytest.mark.parametrize(
        ("stage_marks", "scenario_marks", "never_called"),
        [
            pytest.param(["skip"], [], True, id="own-skip"),
            pytest.param(["xfail(run=False)"], [], True, id="own-xfail-not-run"),
            pytest.param(["xfail"], [], False, id="own-xfail-runs"),
            # The scenario's marks apply to every stage: here they count.
            pytest.param([], ["skip"], True, id="scenario-skip"),
            pytest.param([], ["xfail(run=False)"], True, id="scenario-xfail-not-run"),
            # The stage's own xfail comes first, and decides.
            pytest.param(["xfail"], ["xfail(run=False)"], False, id="own-xfail-before-scenario-xfail"),
        ],
    )
    def test_never_called_reads_the_stage_and_scenario_marks(self, stage_marks, scenario_marks, never_called):
        stage = {"name": "s", "marks": stage_marks, "request": {"url": "http://server/"}}
        assert stage_scopes(Scenario.model_validate({"marks": scenario_marks, "stages": [stage]}))[0].never_called is never_called

    def test_scenario_marks_are_no_skip_cause(self):
        """They apply to the stage that reads a save as much as to the one that
        saves it, so they cannot skip one and not the other."""
        stage = {"name": "s", "request": {"url": "http://server/"}, "response": [{"save": {"jmespath": {"token": "a"}}}]}
        scopes = stage_scopes(Scenario.model_validate({"marks": ["skip"], "stages": [stage, {**stage, "name": "t"}]}))
        assert [(scope.skip_cause, scope.skippable_saves) for scope in scopes] == [(None, frozenset())] * 2

    def test_stats_as_is_a_save_no_phase_of_its_stage_sees(self):
        """A stage's stats exist once every iteration has ended: the stages
        after it read them, none of its own response steps does, even after
        a save whose names are unknown (a user function's), which makes every
        name the steps save visible."""
        scenario = Scenario.model_validate(
            {
                "stages": [
                    {
                        "name": "load",
                        "parallel": {"repeat": 2, "stats_as": "stats"},
                        "request": {"url": "http://server/"},
                        "response": [{"save": {"user_functions": ["mod:fn"]}}, {"save": {"jmespath": {"id": "a"}}}, {"verify": {"status": 200}}],
                    },
                    {"name": "after", "request": {"url": "http://server/"}},
                ]
            }
        )
        load, after = scenario.stages
        assert (saved_in_response(load), stats_name(load), saved_in_stage(load)) == ({"id"}, "stats", {"id", "stats"})
        assert (saved_in_response(after), stats_name(after), saved_in_stage(after)) == (set(), None, set())
        assert [prior for _, prior in response_step_templates(load, None)] == [set(), {"id"}, {"id"}]
        scopes = stage_scopes(scenario)
        assert scopes[0].saves == {"id", "stats"}
        assert "stats" not in scopes[0].response
        assert "stats" in scopes[1].request


class TestContextBuilders:
    def test_layering_order(self):
        """Each later layer shadows every earlier one: step saves over iteration
        params over stage substitutions over fixtures over saves over scenario vars."""
        context = base_global_context({"name": "scenario", "svar": 1})
        context = with_saves(context, {"name": "save"})
        assert context["name"] == "save"
        context = stage_start_context(context, {"name": "fixture"})
        assert context["name"] == "fixture"
        context = with_stage_substitutions(context, {"name": "substitution"})
        assert context["name"] == "substitution"
        context = iteration_context(context, {"name": "iteration"})
        assert context["name"] == "iteration"
        context = with_saves(context, {"name": "step-save"})
        assert context["name"] == "step-save"
        assert context["svar"] == 1  # unshadowed names stay visible throughout

    def test_runtime_static_correspondence(self):
        """The names visible in the runtime contexts equal the static phase
        sets — the invariant that makes the validator trustworthy."""
        scenario = make_scenario()
        scopes = stage_scopes(scenario)

        global_context = base_global_context({"svar": 1})

        for scope in scopes:
            # pytest injects fixtures and parametrize parameters through the
            # generated method signature; the carrier collects them into one dict.
            stage_fixtures = dict.fromkeys(scope.scenario_fixtures | scope.stage_fixtures | scope.parametrize_params, "value")

            stage_start = stage_start_context(global_context, stage_fixtures)
            assert set(stage_start) == scope.always_run

            local = with_stage_substitutions(stage_start, dict.fromkeys(scope.stage_substitutions, "value"))
            assert set(local) == scope.pre_iteration

            iteration = iteration_context(local, dict.fromkeys(scope.foreach_params, "value"))
            assert set(iteration) == scope.request

            # The carrier rebuilds the step context per step, so `response`
            # sits above whatever earlier steps saved into the iteration context.
            responded = response_step_context(iteration, response_meta=object())
            assert set(responded) == scope.response
            after_saves = response_step_context(with_saves(iteration, dict.fromkeys(scope.saves, "value")), response_meta=object())
            assert set(after_saves) == scope.response | scope.saves

            global_context = with_saves(global_context, dict.fromkeys(scope.saves, "value"))

    @pytest.mark.parametrize(
        ("step", "names"),
        [
            pytest.param({"open": True}, {"message"}, id="open-message-is-connect-result"),
            pytest.param({"expect": {}}, {"message"}, id="expect"),
            pytest.param({"expect": {"closed": True}}, {"message"}, id="expect-closed"),
            pytest.param({"expect": {"absent": True}}, set(), id="absent-takes-none"),
            pytest.param({"open": True, "expect": {"absent": True}}, set(), id="open-absent-takes-none"),
            pytest.param({"send": {"a": 1}, "expect": {}}, {"message", "sent"}, id="send-expect"),
            pytest.param({"send": {"a": 1}}, {"sent"}, id="send-only"),
            pytest.param({"drain": True}, set(), id="drain-only"),
        ],
    )
    def test_connection_stage_runtime_static_correspondence(self, step, names):
        """A connection stage's response steps see ``message`` and ``sent``,
        each when the stage has it, in place of ``response``: the static
        phase and the runtime context agree."""
        scenario = Scenario.model_validate(
            {
                "connections": {"dev": {"adapter": "m:A"}},
                "stages": [{"name": "c", "connection": {"name": "dev", **step}, "response": [{"save": {"jmespath": {"x": "x"}}}]}],
            }
        )
        [scope] = stage_scopes(scenario)
        assert scope.response_names == names
        iteration = iteration_context(with_stage_substitutions(stage_start_context(base_global_context({}), {}), {}), {})
        responded = connection_step_context(iteration, connection_bindings(**dict.fromkeys(names, {"k": 1})))
        assert set(responded) == scope.response
        assert "response" not in scope.response

    def test_connection_bindings_read_keys_as_data(self):
        """``message.items`` is the key's value, not a dict's method; ``sent`` of None stays None."""
        bindings = connection_bindings(message={"items": [1], "header": {"id": "a"}}, sent=None)
        assert bindings["message"].items == [1]
        assert bindings["message"].header.id == "a"
        assert bindings["sent"] is None

    def test_response_namespace_shadows_user_variable(self):
        """`response` is layered last, so neither a user var nor an earlier
        step's save of that name can hide the HTTP metadata in response steps."""
        meta = object()
        iteration = iteration_context(base_global_context({"response": "scenario var"}), {})
        assert response_step_context(with_saves(iteration, {"response": "step save"}), meta)["response"] is meta

    def test_base_global_context_is_pristine_base(self):
        """Saves layer on top; maps[-1] stays the original scenario context,
        which teardown_class relies on to reset between reruns."""
        base = {"svar": 1}
        context = with_saves(with_saves(base_global_context(base), {"a": 1}), {"b": 2})
        assert context.maps[-1] == base


@pytest.mark.parametrize(
    ("mark", "expected"),
    [
        pytest.param("skip", SkipCause(mark="skip", never_called=True), id="skip"),
        pytest.param("skip(reason='wip')", SkipCause(mark="skip(reason='wip')", never_called=True), id="skip-with-reason"),
        pytest.param("skipif(True, reason='off')", SkipCause(mark="skipif(True, reason='off')", never_called=True), id="skipif-true"),
        # No condition at all is unconditional, as in pytest's skipping plugin.
        pytest.param("skipif(reason='off')", SkipCause(mark="skipif(reason='off')", never_called=True), id="skipif-no-condition"),
        # pytest applies the mark when ANY condition is true.
        pytest.param("skipif(False, 1, reason='off')", SkipCause(mark="skipif(False, 1, reason='off')", never_called=True), id="skipif-any-true"),
        # A string condition is an expression pytest evaluates at run time...
        pytest.param("skipif('sys.version_info < (3, 99)')", SkipCause(mark="skipif('sys.version_info < (3, 99)')"), id="skipif-string"),
        # ... unless it is a literal, which evaluates the same here.
        pytest.param("skipif('True', reason='off')", SkipCause(mark="skipif('True', reason='off')", never_called=True), id="skipif-literal-string"),
        pytest.param("skipif('False', reason='on')", None, id="skipif-false-literal-string"),
        pytest.param("skipif(False, reason='on')", None, id="skipif-false"),
        pytest.param("skipif(condition=0, reason='on')", None, id="skipif-falsy-kwarg"),
        # An xfail runs the stage, and an expected failure discards its saves.
        pytest.param("xfail", SkipCause(mark="xfail", fails_as_expected=True), id="xfail"),
        pytest.param("xfail('sys.version_info < (3, 99)')", SkipCause(mark="xfail('sys.version_info < (3, 99)')", fails_as_expected=True), id="xfail-string"),
        pytest.param("xfail(run=False)", SkipCause(mark="xfail(run=False)", never_called=True), id="xfail-not-run"),
        pytest.param("xfail(condition=False, reason='on')", None, id="xfail-false"),
        # pytest fails the stage for a non-string condition without reason=,
        # true or not, and a failure aborts the chain.
        pytest.param("skipif(True)", None, id="skipif-bool-without-reason"),
        pytest.param("xfail(condition=True)", None, id="xfail-bool-without-reason"),
        pytest.param("skipif('True')", SkipCause(mark="skipif('True')", never_called=True), id="skipif-string-needs-no-reason"),
        # A mark can give raises= only a literal, never an exception type, so
        # pytest reports every failure as a real one.
        pytest.param("xfail(raises='ValueError')", None, id="xfail-raises"),
        pytest.param("xfail(run=False, raises='ValueError')", SkipCause(mark="xfail(run=False, raises='ValueError')", never_called=True), id="xfail-raises-not-run"),
        pytest.param("slow", None, id="unrelated"),
        # A mark that does not parse is HTTPCHAIN019's to report.
        pytest.param("skip(", None, id="unparseable"),
        # So is a name pytest.mark holds an attribute of its own under, which
        # was read in a mark's place: `show` and `graph` ended in a traceback.
        pytest.param("_config", None, id="pytest-marks-own-name"),
    ],
)
def test_marks_skip_cause(mark, expected):
    """Which stage marks leave a stage reported skipped, the chain going and
    its saves missing, read as pytest's skipping plugin reads them."""
    assert marks_skip_cause([mark]) == expected


@pytest.mark.parametrize(
    ("marks", "expected"),
    [
        # Of the xfail marks, the first that applies decides whether pytest runs the stage.
        pytest.param(["xfail(reason='a')", "xfail(run=False, reason='b')"], SkipCause(mark="xfail(reason='a')", fails_as_expected=True), id="first-xfail-decides"),
        pytest.param(
            ["xfail(False, reason='a')", "xfail(run=False, reason='b')"], SkipCause(mark="xfail(run=False, reason='b')", never_called=True), id="inapplicable-xfail-passed-over"
        ),
        # One that may apply comes first, so pytest may run the stage.
        pytest.param(
            ["xfail('sys.version_info < (3, 99)')", "xfail(run=False)"],
            SkipCause(mark="xfail('sys.version_info < (3, 99)')", fails_as_expected=True),
            id="xfail-that-may-apply-first",
        ),
        pytest.param(["xfail(raises='ValueError')", "xfail"], None, id="deciding-xfail-never-fails-as-expected"),
        # skip and skipif are looked at before any xfail.
        pytest.param(["xfail", "skip"], SkipCause(mark="skip", never_called=True), id="skip-before-xfail"),
    ],
)
def test_marks_skip_cause_reads_marks_in_pytests_order(marks, expected):
    assert marks_skip_cause(marks) == expected


def test_marks_skip_cause_leaves_out_a_mark_pytest_refuses():
    """At collection pytest refuses a mark it does not register under strict
    markers with Failed, which is no Exception, and it escaped the reading of
    a stage's marks. Like a mark that does not parse, it is HTTPCHAIN019's to
    report: left out, and the marks after it still read."""
    with strict_markers():
        assert marks_skip_cause(["slwo", "skip"]) == SkipCause(mark="skip", never_called=True)


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        pytest.param("{{ [y for y in items] }}", {"items"}, id="comprehension-targets-are-local"),
        pytest.param("{{ [x for x in items] + [x] }}", {"items", "x"}, id="target-does-not-hide-read-outside-comprehension"),
        pytest.param("{{ [x for x in x] }}", {"x"}, id="target-does-not-hide-its-own-iterable"),
        pytest.param("{{ [y for x in items for y in x] }}", {"items"}, id="earlier-target-is-visible-to-later-generator"),
        pytest.param("{{ [f() for f in items] }}", {"f", "items"}, id="call-uses-function-even-when-target-has-same-name"),
        # Text the engine refuses to evaluate fails wherever it renders, which
        # HTTPCHAIN037 reports; it names nothing. A regex fallback read every
        # identifier in it, and had `True` and `status_code` reported undefined.
        pytest.param("{{ items[ }}", set(), id="unparseable-names-nothing"),
        pytest.param("{{ response.status_code == True and ok) }}", set(), id="unparseable-names-no-keyword-or-attribute"),
        pytest.param("{{ ok = items }}", set(), id="assignment-names-nothing"),
        # The engine evaluates no lambda: its parameters, and `items`, are
        # never looked up.
        pytest.param("{{ sorted(items, key=lambda row: row.score) }}", set(), id="lambda-names-nothing"),
        # A list literal spreads a `*` itself, where the engine evaluates it.
        pytest.param("{{ [*items, *more] }}", {"items", "more"}, id="list-spread-names-its-operands"),
        # One statement, as the engine parses it: `x;` is `x`.
        pytest.param("{{ items; }}", {"items"}, id="trailing-semicolon-is-one-expression"),
        pytest.param("{{ len(items) }}", {"items"}, id="builtins-are-not-references"),
        # An escaped template is text, never evaluated, so it names nothing,
        # nor does a template's syntax in the text it escapes (up to its
        # `}}`); after a doubled backslash, or after that `}}`, one is read.
        pytest.param(r"\{{ items }}", set(), id="escaped-names-nothing"),
        pytest.param(r"\\{{ items }}", {"items"}, id="doubled-backslash-then-template"),
        pytest.param(r"\{{{{ items }}", set(), id="braces-inside-escaped-text-name-nothing"),
        pytest.param(r"\{{ a {{ items }} }}", set(), id="template-inside-escaped-text-names-nothing"),
        pytest.param(r"\{{ a }}{{ items }}", {"items"}, id="template-after-escaped-text"),
    ],
)
def test_template_references(template, expected):
    """Which names a `{{ }}` expression actually references. Undefined-variable
    and forward-reference diagnostics and the data-flow graph are all built on
    this set: a name wrongly included is a false warning on working scenarios, a
    name wrongly dropped is a missed one."""
    assert extract_template_variables(template, defined=NOTHING_DEFINED) == expected


def test_comprehension_target_scope_matches_runtime():
    context = {"items": [1], "x": 2, "f": lambda: 3}
    assert walk("{{ [x for x in items] + [x] }}", context) == [1, 2]
    assert walk("{{ [x for x in items] }}", context) == [1]
    assert walk("{{ [f() for f in items] }}", context) == [3]


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # The scenario saves `timestamp`: the runtime looks a read up among the
        # user's names first, so it is the save.
        pytest.param("{{ timestamp }}", {"timestamp"}, id="read-of-a-user-name-is-a-reference"),
        pytest.param("{{ sorted(rows, key=len) }}", {"rows", "len"}, id="builtin-passed-as-a-value-is-read"),
        # A call falls back to the built-in when no user function of the name
        # is in scope, and a saved value is none: it consumes nothing.
        pytest.param("{{ timestamp() }}", set(), id="call-under-a-user-value-reaches-the-builtin"),
        pytest.param("{{ str(timestamp()) + timestamp }}", {"timestamp"}, id="read-and-call-is-read"),
        pytest.param("{{ now() }}", set(), id="undefined-builtin-call"),
        # Reported as an uncalled helper (HTTPCHAIN035), not as a reference.
        pytest.param("{{ now }}", set(), id="read-of-a-builtin-the-scenario-leaves-alone"),
        pytest.param("{{ fetch() }}", {"fetch"}, id="call-of-a-user-function-is-a-reference"),
        # A fixture may hold a function, which a call reaches first; out of the
        # fixture's scope the built-in runs instead, which is no failure, so it
        # is no reference (see extract_builtin_stand_ins).
        pytest.param("{{ sha256(body) }}", {"body"}, id="call-of-a-builtin-named-fixture-is-no-reference"),
        pytest.param("{{ [len for len in rows] }}", {"rows"}, id="comprehension-target-is-local-builtin-name-too"),
        pytest.param("{{ [len for len in rows] + [len] }}", {"rows", "len"}, id="builtin-named-target-does-not-hide-outside-read"),
    ],
)
def test_template_references_to_builtin_names(template, expected):
    """A built-in's name counts as a reference only where the scenario defines
    that name itself and a template reads it. Dropping it always — as before
    the time and hashing helpers took common names — lost a save named
    `timestamp` from `show`/`graph`, and let a bare `{{ timestamp }}` ahead of
    that save render the built-in function into the request unreported."""
    assert extract_template_variables(template, defined=DEFINED) == expected


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        # `sha256` is a fixture: out of its scope, a call runs the built-in.
        pytest.param("{{ sha256(body) }}", {"sha256"}, id="call-of-a-builtin-named-fixture"),
        # A saved value is no function: the call always reaches the built-in.
        pytest.param("{{ timestamp() }}", set(), id="call-under-a-builtin-named-save"),
        pytest.param("{{ now() }}", set(), id="builtin-the-scenario-leaves-alone"),
        pytest.param("{{ fetch() }}", set(), id="not-a-builtin-name"),
        # Handed to a function that takes one, the name is read, and a value
        # the scenario saves under it would be what the key gets where in
        # scope; out of scope the built-in stands in, and works.
        pytest.param("{{ sorted(rows, key=len) }}", {"len"}, id="builtin-named-save-passed-as-key"),
        pytest.param("{{ sign(sha256) }}", {"sha256"}, id="builtin-named-fixture-passed-to-a-user-function"),
        pytest.param("{{ fetch().ids(sha256) }}", {"sha256"}, id="builtin-named-fixture-passed-to-a-method-of-a-users-object"),
        # A save is data: out of its scope the user's function gets the
        # built-in function in the value's place, and fails on it. The save is
        # missing there, which the reference checks report.
        pytest.param("{{ sign(timestamp) }}", set(), id="builtin-named-save-passed-to-a-user-function"),
        pytest.param("{{ fetch().ids(timestamp) }}", set(), id="builtin-named-save-passed-to-a-method-of-a-users-object"),
        pytest.param("{{ sorted(rows, key=timestamp) + sign(timestamp) }}", set(), id="builtin-named-save-passed-as-key-and-to-a-user-function"),
        # A method of data takes no function: the argument is a value.
        pytest.param("{{ rows.index(sha256) }}", set(), id="builtin-named-fixture-passed-to-a-method-of-data"),
        # Also used as a value: out of scope that use gets the built-in
        # function, which the reference checks report.
        pytest.param("{{ sha256(body) + str(sha256) }}", set(), id="also-a-value"),
        # get()/exists() are merged over the user's callables: always the built-in.
        pytest.param("{{ get('rows', []) }}", set(), id="get-is-never-shadowed"),
    ],
)
def test_builtin_stand_ins(template, expected):
    """The built-ins' names a template uses only as functions where the
    scenario defines them too: out of the scope of that definition the built-in
    stands in silently, which the validator reports as such (HTTPCHAIN036)
    rather than as an undefined name, since nothing fails."""
    assert extract_builtin_stand_ins(template, defined=DEFINED) == expected


def test_template_references_are_both_from_one_parse():
    """`template_references` is `extract_template_variables` and
    `extract_builtin_stand_ins` together, over a structure's every template."""
    templates = {"a": ["{{ sha256(body) + timestamp }}", "{{ sorted(rows, key=len) }}"], "b": "{{ fetch().ids(sha256) }} {{ get('x', now) }}"}
    variables, stand_ins = template_references(templates, defined=DEFINED)
    assert (variables, stand_ins) == (extract_template_variables(templates, defined=DEFINED), extract_builtin_stand_ins(templates, defined=DEFINED))
    assert stand_ins == {"sha256", "len"}


def test_runtime_resolves_builtin_names_as_the_reference_model_says():
    """The reference model's premises, on the evaluator itself: a user value
    shadows a read but not a call, a user function shadows a call, and a user
    function named get never does."""
    context = {"timestamp": "saved", "sha256": lambda _: "user sha256", "get": lambda *_: "user get", "rows": [1]}
    assert walk("{{ timestamp }}", context) == "saved"
    assert isinstance(walk("{{ timestamp() }}", context), int)
    assert walk("{{ sha256('x') }}", context) == "user sha256"
    assert walk("{{ get('rows') }}", context) == [1]


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        pytest.param("{{ now }}", {"now"}, id="whole-template"),
        pytest.param("sent {{ timestamp_ms }}", {"timestamp_ms"}, id="interpolated"),
        pytest.param("{{ 'at ' + now }}", {"now"}, id="operand"),
        # No built-in or method takes a function positionally: str() of one is its repr.
        pytest.param("{{ str(timestamp_ms) }}", {"timestamp_ms"}, id="argument-of-a-builtin"),
        pytest.param("{{ ', '.join(now) }}", {"now"}, id="argument-of-a-method"),
        # A key= or a user function's argument may take one.
        pytest.param("{{ sorted(rows, key=sha256) }}", set(), id="key-of-a-builtin"),
        pytest.param("{{ rows.sort(key=sha256) }}", set(), id="key-of-a-method"),
        pytest.param("{{ sign(now) }}", set(), id="argument-of-a-user-function"),
        pytest.param("{{ sign(clock=now) }}", set(), id="keyword-argument-of-a-user-function"),
        # A method of an object reached from a fixture or function
        # substitution may take one too; one of data, a save or a variable, not.
        pytest.param("{{ fetch().ids(uuid4) }}", set(), id="argument-of-a-method-of-a-users-object"),
        pytest.param("{{ sha256.api.ids(n=2, gen=uuid4) }}", set(), id="keyword-argument-of-a-method-of-a-users-object"),
        pytest.param("{{ rows.index(now) }}", {"now"}, id="argument-of-a-method-of-data"),
        pytest.param("{{ [row.get(now) for row in rows] }}", {"now"}, id="argument-of-a-method-of-a-comprehension-target"),
        # Any other keyword of a built-in or a method is a value: dict() is how
        # a mapping is built for urlencode() without the `}}` gotcha.
        pytest.param("{{ urlencode(dict(sort=timestamp_ms)) }}", {"timestamp_ms"}, id="keyword-argument-of-a-builtin"),
        pytest.param("{{ 'a,b'.split(sep=now) }}", {"now"}, id="keyword-argument-of-a-method"),
        pytest.param("{{ now() }}", set(), id="called"),
        # The older built-ins of no use as a value count too. env's repr was
        # os.environ's, every variable with its value.
        pytest.param("X-Env: {{ env }}", {"env"}, id="env"),
        pytest.param("{{ [uuid4, rand, randint] }}", {"uuid4", "rand", "randint"}, id="uuid4-rand-randint"),
        # Not call-only: `key=len` is how len is used as a value.
        pytest.param("{{ len }}", set(), id="not-call-only"),
        # The scenario's own name: a reference, checked as one.
        pytest.param("{{ timestamp }}", set(), id="user-name"),
        pytest.param("{{ [now for now in rows] }}", set(), id="comprehension-target"),
        pytest.param("{{ [now for now in rows] + [now] }}", {"now"}, id="target-does-not-hide-uncalled-builtin-outside-comprehension"),
        pytest.param("{{ now( }}", set(), id="unparseable"),
    ],
)
def test_uncalled_builtins(template, expected):
    """The call-only built-ins a template uses without calling them
    (HTTPCHAIN035): none of them is any use as a value, so `{{ now }}` is
    `{{ now() }}` with the parentheses forgotten."""
    assert extract_uncalled_builtins(template, defined=DEFINED) == expected


def test_defined_names_cover_every_definition():
    """What a built-in's name is looked up in: every kind of name a scenario
    introduces, at scenario and stage level, and the fixtures as the names that
    may hold a function."""
    assert defined_names(make_scenario()) == DefinedNames(
        names=frozenset({"sfix", "svar", "f1", "p1", "sub1", "item", "saved1", "saved2"}),
        callables=frozenset({"sfix", "f1"}),
    )


def test_fixture_names_are_the_scenarios_and_every_stages():
    assert fixture_names(make_scenario()) == {"sfix", "f1"}


def test_defined_callables_include_every_function_substitution():
    scenario = Scenario.model_validate(
        {
            "substitutions": [{"functions": {"scenario_fn": "m:f"}}],
            "stages": [
                {
                    "name": "s",
                    "substitutions": [{"vars": {"value": 1}}, {"functions": {"stage_fn": "m:f"}}],
                    "request": {"url": "http://server/a"},
                    "response": [{"save": {"substitutions": [{"functions": {"save_fn": "m:f"}}]}}],
                }
            ],
        }
    )
    assert defined_names(scenario).callables == {"scenario_fn", "stage_fn", "save_fn"}


def test_invalid_expressions_are_listed_once_each_in_document_order():
    """What HTTPCHAIN037 reports: each template the engine refuses to
    evaluate, as its message writes it, with the engine's reason; a valid one,
    whatever `=` or `;` it holds in a keyword argument or a string, is none."""
    fragment = {
        "headers": {"X-A": "{{ a = 1 }}", "X-Ok": "{{ dict(k=v) }}-{{ ';' }}"},
        "params": ["{{ 1 + }}", "x {{a = 1}} y", {"q": "{{ b; c }}"}],
    }
    assert extract_invalid_expressions(fragment) == {
        "{{ a = 1 }}": "a template holds one expression, not an assignment; to compare two values, write '=='",
        "{{ 1 + }}": "invalid syntax",
        "{{ b; c }}": "a template holds one expression, not 2 statements separated by ';'",
    }


@pytest.mark.parametrize(
    "template",
    [
        "{{ a = 1 }}",
        "{{ 1 + }}",
        "{{ b; c }}",
        "x {{ }} y",
        "{{ sorted(a, key=lambda r: r) }}",
        # Beside an escaped one, which is neither reported nor rendered.
        r"\{{ a = 1 }} {{ b; c }}",
        # A lone surrogate (one JSON \u escape away) is no text to parse; each
        # message escapes it, where printing it crashed `validate`.
        "{{ 'a\ud800' }}",
    ],
)
def test_every_invalid_expression_fails_to_render(template):
    """The static and the runtime view agree: what the validator reports as
    invalid is what the engine refuses, with the same reason."""
    [(written, reason)] = extract_invalid_expressions(template).items()
    with pytest.raises(TemplatesError) as excinfo:
        walk(template, {"a": 1, "b": 1, "c": 1})
    assert str(excinfo.value) == f"Invalid expression '{written}': {reason}"
    # Printable on any UTF-8 stream.
    str(excinfo.value).encode("utf-8")


def test_template_references_found_at_any_depth():
    """Iterative: a recursive walk spent two frames per level of nesting, and
    crashed `validate`, collection, `show` and `graph` on a value a few hundred
    levels deep that loads fine."""
    assert extract_template_variables(nested("{{ token }}", BEYOND_RECURSION_LIMIT), defined=NOTHING_DEFINED) == {"token"}
    assert extract_uncalled_builtins(nested("{{ now }}", BEYOND_RECURSION_LIMIT), defined=NOTHING_DEFINED) == {"now"}
    assert extract_builtin_stand_ins(nested("{{ now() }}", BEYOND_RECURSION_LIMIT), defined=DefinedNames(names=frozenset({"now"}), callables=frozenset({"now"}))) == {"now"}
    assert list(extract_invalid_expressions(nested("{{ 1 + }}", BEYOND_RECURSION_LIMIT))) == ["{{ 1 + }}"]


def test_template_builtins_is_single_source():
    """M14: the reference extractor uses the canonical TEMPLATE_BUILTINS from the
    templates package, not a private copy that could drift from the engine."""
    assert SCOPING_BUILTINS is TEMPLATE_BUILTINS


def _on(name="dev", **step):
    """A stage on connection ``name``."""
    return {"name": step.pop("stage", "s"), "connection": {"name": name, **step}}


def _lifecycle(*stages, name="dev"):
    scenario = Scenario.model_validate({"connections": {"dev": {"adapter": "m:A"}, "other": {"adapter": "m:A"}}, "stages": list(stages)})
    return connection_lifecycles(scenario)[name]


class TestConnectionLifecycles:
    """The opener walk: which stages may open a connection, whose session a
    stage may use, and which find it closed whatever ran before, as the
    carrier moves a connection."""

    def test_first_stage_opens_implicitly_and_later_ones_use_its_session(self):
        lifecycle = _lifecycle(_on(send={"a": 1}), _on(expect={}), _on(close=True))
        assert lifecycle.openers == (0,)
        assert lifecycle.sessions == {1: {0}, 2: {0}}
        assert lifecycle.not_open == {}

    def test_open_true_opens_its_own_session(self):
        lifecycle = _lifecycle(_on(open=True), _on(open=True), _on(expect={}))
        assert lifecycle.openers == (0, 1)
        assert lifecycle.sessions == {2: {1}}

    def test_a_closed_connection_is_not_reopened_implicitly(self):
        lifecycle = _lifecycle(_on(open=True), _on(close=True), _on(expect={}), _on(drain=True))
        assert lifecycle.openers == (0,)
        assert lifecycle.not_open == {2: {1}, 3: {1}}

    def test_reopen_after_close(self):
        lifecycle = _lifecycle(_on(send={"a": 1}, close=True), _on(open=True), _on(expect={}))
        assert lifecycle.openers == (0, 1)
        assert lifecycle.not_open == {}
        assert lifecycle.sessions == {2: {1}}

    @pytest.mark.parametrize("idle", [{"close": True}, {"drain": True, "close": True}], ids=["close", "drain-close"])
    def test_a_stage_that_would_only_close_it_again_opens_nothing(self, idle):
        """The runtime does not connect for a stage that would only close the
        connection again: one never opened has nothing to close, and the next
        stage that names it is the one that opens it."""
        lifecycle = _lifecycle(_on(**idle), _on(expect={}))
        assert lifecycle.openers == (1,)
        assert lifecycle.not_open == {}
        assert lifecycle.sessions == {}

    def test_a_stage_that_only_drains_opens_it(self):
        """It leaves the connection open and listening: a push an HTTP stage
        after it causes is queued for the stage that expects it."""
        lifecycle = _lifecycle(_on(drain=True), _on(expect={}))
        assert lifecycle.openers == (0,)
        assert lifecycle.sessions == {1: {0}}

    def test_a_skippable_opener_leaves_the_next_stage_an_opener(self):
        lifecycle = _lifecycle({**_on(send={"a": 1}), "skip_if": "{{ x }}"}, _on(expect={}))
        assert lifecycle.openers == (0, 1)
        assert lifecycle.sessions == {1: {0}}

    def test_a_skippable_closer_is_maybe_closed(self):
        lifecycle = _lifecycle(_on(open=True), {**_on(close=True), "marks": ["skipif('sys.platform == \"x\"')"]}, _on(expect={}))
        assert lifecycle.not_open == {}
        assert lifecycle.sessions == {1: {0}, 2: {0}}

    @pytest.mark.parametrize("ignored", [{"skip_if": True}, {"marks": ["skip"]}, {"marks": ["xfail(run=False)"]}])
    def test_a_stage_that_never_runs_does_nothing(self, ignored):
        lifecycle = _lifecycle({**_on(open=True, close=True), **ignored}, _on(expect={}))
        assert lifecycle.openers == (1,)
        assert lifecycle.not_open == {}

    def test_a_parametrized_closer_finds_its_own_close(self):
        lifecycle = _lifecycle({**_on(send={"a": 1}, close=True), "parametrize": [{"individual": {"n": [1, 2]}}]})
        assert lifecycle.openers == (0,)
        assert lifecycle.not_open == {0: {0}}

    def test_a_parametrized_closer_of_one_instance_is_fine(self):
        assert _lifecycle({**_on(send={"a": 1}, close=True), "parametrize": [{"individual": {"n": [1]}}]}).not_open == {}

    def test_other_connections_are_not_touched(self):
        lifecycle = _lifecycle(_on("other", open=True, close=True), _on(expect={}), name="dev")
        assert lifecycle.openers == (1,)
        assert lifecycle.not_open == {}


@pytest.mark.parametrize(
    ("parametrize", "instances"),
    [
        pytest.param(None, 1, id="none"),
        pytest.param([{"individual": {"a": [1, 2]}}, {"combinations": [{"b": 1}, {"b": 2}, {"b": 3}]}], 6, id="product"),
        pytest.param([{"individual": {"a": "{{ xs }}"}}], None, id="template"),
    ],
)
def test_parametrize_instances(parametrize, instances):
    stage = {"name": "s", "request": {"url": "http://x/"}}
    if parametrize is not None:
        stage["parametrize"] = parametrize
    [stage_model] = Scenario.model_validate({"stages": [stage]}).stages
    assert parametrize_instances(stage_model.parametrize) == instances


def test_connection_step_templates_are_what_renders():
    """``send``; then the timeout and a match object's values, never its
    keys, the connection's name or a match string."""
    raw = {"name": "{{ n }}", "send": {"a": "{{ a }}"}, "expect": {"match": {"{{ k }}": "{{ v }}"}, "timeout": "{{ t }}"}}
    assert connection_step_templates(raw) == ({"a": "{{ a }}"}, ["{{ t }}", ["{{ v }}"]])
    assert connection_step_templates({"name": "d", "expect": {"match": "{{ m }}"}}) == (None, [None])
    assert connection_step_templates(None) == (None, None)


def test_stage_templates_are_each_field_in_its_phase_in_resolution_order():
    """What a stage renders, field by field as the runtime renders them,
    each with its phase and the names it sees besides the phase's: what the
    substitution steps before it define, what the response steps before it
    save, and ``sent`` in the expect of a stage that sends. Parametrize
    values resolve at collection, in no phase, and their ``ids`` never
    render."""
    raw = {
        "name": "s",
        "parametrize": [{"individual": {"p": ["{{ a }}"]}, "ids": ["{{ never }}"]}],
        "always_run": "{{ b }}",
        "substitutions": [{"vars": {"v1": "{{ c }}"}}, {"vars": {"v2": "{{ v1 }}"}}],
        "skip_if": "{{ d }}",
        "retry": {"attempts": "{{ e }}"},
        "connection": {"name": "dev", "send": {"x": "{{ f }}"}, "expect": {"match": {"k": "{{ sent.id }}"}, "timeout": 1}},
        "response": [{"save": {"jmespath": {"s1": "a"}}}, {"verify": {"expressions": ["{{ s1 }}"]}}],
    }
    [stage] = Scenario.model_validate({"connections": {"dev": {"adapter": "m:A"}}, "stages": [raw]}).stages
    templates = list(stage_templates(stage, raw))
    assert [(template.field, template.phase, template.extra) for template in templates] == [
        ("parametrize", None, frozenset()),
        ("always_run", Phase.ALWAYS_RUN, frozenset()),
        ("substitutions", Phase.ALWAYS_RUN, frozenset()),
        ("substitutions", Phase.ALWAYS_RUN, frozenset({"v1"})),
        ("skip_if", Phase.PRE_ITERATION, frozenset()),
        ("parallel", Phase.PRE_ITERATION, frozenset()),
        ("retry", Phase.PRE_ITERATION, frozenset()),
        ("request", Phase.REQUEST, frozenset()),
        ("connection", Phase.REQUEST, frozenset()),
        ("connection", Phase.REQUEST, frozenset({"sent"})),
        ("response", Phase.RESPONSE, frozenset()),
        ("response", Phase.RESPONSE, frozenset({"s1"})),
    ]
    assert templates[0].templates == [{"individual": {"p": ["{{ a }}"]}}]
    assert [template.templates for template in templates if template.field == "connection"] == [{"x": "{{ f }}"}, [1, ["{{ sent.id }}"]]]
    # The phase indexes a scope's Phases, each member the layer of its name.
    # A stage whose four phases each hold names the one before does not, so
    # that every Phase member, not only the last, is pinned to its layer:
    # two members that swapped their values would each read the other's.
    phases = stage_scopes(make_scenario())[0].phases()
    assert len({frozenset(names) for names in phases}) == len(phases)
    assert (phases[Phase.ALWAYS_RUN], phases[Phase.PRE_ITERATION], phases[Phase.REQUEST], phases[Phase.RESPONSE]) == (
        phases.always_run,
        phases.pre_iteration,
        phases.request,
        phases.response,
    )


def test_stages_with_raw_pair_each_stage_with_its_body():
    """In the list form and in the ``{name: stage}`` form alike; where there
    is no body to read, each stage gets ``{}``, as the connections do. The
    two bodies differ, so a stage paired with the other's is told apart."""
    first, second = {"request": {"url": "http://x/a"}}, {"request": {"url": "http://x/b"}}
    for stages, raws in (
        ([{"name": "a", **first}, {"name": "b", **second}], [{"name": "a", **first}, {"name": "b", **second}]),
        ({"a": first, "b": second}, [first, second]),
    ):
        data = {"stages": stages}
        scenario = Scenario.model_validate(data)
        assert [(stage.name, raw) for stage, raw in stages_with_raw(scenario, data)] == [("a", raws[0]), ("b", raws[1])]
        assert [raw for _, raw in stages_with_raw(scenario, {"stages": "?"})] == [{}, {}]
    assert raw_connections({"connections": {"dev": {"adapter": "m:A"}}}) == {"dev": {"adapter": "m:A"}}
    assert raw_connections({"connections": ["dev"]}) == raw_connections({}) == {}


def test_rendered_response_steps_pair_each_step():
    scenario = Scenario.model_validate(
        {
            "stages": [
                {
                    "name": "s",
                    "request": {"url": "http://x/"},
                    "response": {
                        "grab": {"save": {"jmespath": {"a": "a"}}},
                        "derive": {"save": {"substitutions": [{"vars": {"b": "{{ a }}"}}], "description": "{{ never }}"}},
                    },
                }
            ]
        }
    )
    raw = {"grab": {"save": {"jmespath": {"a": "a"}}}, "derive": {"save": {"substitutions": [{"vars": {"b": "{{ a }}"}}], "description": "{{ never }}"}}}
    assert rendered_response_steps(scenario.stages[0], raw) == [{"save": {"jmespath": {"a": "a"}}}, [[{"b": "{{ a }}"}]]]


def test_connection_params_see_scenario_names_and_earlier_saves_only():
    """A connection outlives the stage that opens it, so its params never
    see that stage's own fixtures, parameters or substitutions."""
    scenario = Scenario.model_validate(
        {
            "fixtures": ["sfx"],
            "substitutions": [{"vars": {"svar": 1}}],
            "connections": {"dev": {"adapter": "m:A"}},
            "stages": [
                {"name": "login", "request": {"url": "http://x/"}, "response": [{"save": {"jmespath": {"token": "t"}}}]},
                {
                    "name": "open",
                    "fixtures": ["stage_fx"],
                    "parametrize": [{"individual": {"p": [1]}}],
                    "substitutions": [{"vars": {"local": 1}}],
                    "connection": {"name": "dev", "open": True},
                },
            ],
        }
    )
    assert set(stage_scopes(scenario)[1].connection_params) == {"sfx", "svar", "token"}


_LOGIN = {"name": "login", "request": {"url": "https://x.test/login"}}
LOGIN = {**_LOGIN, "response": [{"save": {"jmespath": {"token": "token"}}}]}
LOGIN_BY_FUNCTION = {**_LOGIN, "response": [{"save": {"user_functions": ["m:save_token"]}}]}


@pytest.mark.parametrize(
    ("top", "expected"),
    [
        ({"client": {"base_url": "https://api.test"}}, set()),
        ({"client": {"base_url": "{{ server_url }}"}, "fixtures": ["server_url"]}, {"server_url"}),
        ({"client": {"base_url": "{{ root }}/v1"}, "substitutions": [{"vars": {"root": "https://api.test"}}]}, set()),
        ({"client": {"base_url": "{{ env('API_URL') }}"}}, set()),
        ({"client": {"headers": {"X-T": "{{ get('t', 'x') if exists(\"u\") else '' }}"}}, "fixtures": ["t", "u"]}, {"t", "u"}),
        # Nothing can supply it: resolved once per scenario, as ever.
        ({"client": {"headers": {"X-T": "{{ get('t', 'x') }}"}}}, set()),
        # A call under a built-in's name is the built-in's, whatever has the name.
        ({"client": {"base_url": "{{ env('API_URL') }}"}, "fixtures": ["env"]}, set()),
        # A saved value is not for the client, which is built before any stage runs.
        ({"client": {"base_url": "{{ token }}"}, "stages": [LOGIN]}, set()),
        ({"auth": {"bearer": "{{ token }}"}, "stages": [LOGIN]}, {"token"}),
        ({"auth": {"bearer": "{{ get('token', 'anon') }}"}, "stages": [LOGIN]}, {"token"}),
        ({"auth": {"bearer": "{{ token }}"}, "stages": [LOGIN], "substitutions": [{"vars": {"token": "fixed"}}]}, set()),
        # The function may save a token: the scenario does not say what it saves.
        ({"auth": {"bearer": "{{ token }}"}, "stages": [LOGIN_BY_FUNCTION]}, {"token"}),
        ({"auth": {"name": "m:login", "kwargs": {"user": "{{ get('user', 'demo') }}"}}, "stages": [LOGIN]}, set()),
        ({"stages": [LOGIN]}, set()),
    ],
)
def test_shared_reads(top, expected):
    scenario = Scenario.model_validate({"stages": [], **top})
    field = next(iter(top))
    assert shared_reads(scenario, "auth" if field == "stages" else field) == expected


@pytest.mark.parametrize(
    ("auth", "fixtures", "expected"),
    [
        ({"bearer": "{{ token }}"}, [], {"token"}),
        ({"bearer": "{{ get('token', 'anon') }}"}, [], {"token"}),
        ({"bearer": "{{ other }}"}, [], set()),
        # A call is the function's, whatever a stage saves under its name.
        ({"bearer": "{{ env('TOKEN') }}"}, [], set()),
        # The fixture wins over both (HTTPCHAIN002 has its say).
        ({"bearer": "{{ token }}"}, ["token"], set()),
        (None, [], set()),
    ],
)
def test_own_variables_of_auth(auth, fixtures, expected):
    """Those a save of the same name never reaches."""
    variables = {"token": "t", "env": "e"}
    scenario = Scenario.model_validate({"stages": [LOGIN], "substitutions": [{"vars": variables}], "fixtures": fixtures} | ({"auth": auth} if auth else {}))
    assert own_variables_of_auth(scenario) == expected


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        ({"vars": {"token": "new"}}, set()),
        ({"functions": {"other": "auth:get_token"}}, set()),
        ({"functions": {"token": "auth:refreshed"}}, {"token"}),
    ],
    ids=["data", "another", "function"],
)
def test_a_function_of_the_scenario_that_auth_calls(saved, expected):
    """Data under its name, as most saves are, is not meant to be called."""
    stages = [LOGIN, {"name": "again", "request": {"url": "/ok"}, "response": [{"save": {"substitutions": [saved]}}]}]
    scenario = Scenario.model_validate({"stages": stages, "substitutions": [{"functions": {"token": "auth:get_token"}}], "auth": {"bearer": "{{ token() }}"}})
    assert own_variables_of_auth(scenario) == expected


@pytest.mark.parametrize(("last", "expected"), [({"vars": {"token": "dev"}}, {"token"}), ({"functions": {"token": "auth:get_token"}}, set())], ids=["variable", "function"])
def test_the_last_substitution_of_a_name_that_auth_reads(last, expected):
    """As one of a file that includes a shared one overrides that's."""
    both = [{"functions": {"token": "auth:get_token"}}, {"vars": {"token": "shared"}}, last]
    scenario = Scenario.model_validate({"stages": [LOGIN], "substitutions": both, "auth": {"bearer": "{{ token }}"}})
    assert own_variables_of_auth(scenario) == expected


def test_shared_context_holds_the_names_read_and_the_scenario_substitutions():
    """A fixture wins over a save, the latest save over an earlier one, and a
    name the field does not read is not there: called, it is the built-in."""
    saves = with_saves(with_saves(base_global_context({"base": 1}), {"token": "old", "both": "saved", "unread": 1}), {"token": "new"})
    context = shared_context(saves, {"both": "fixture", "env": "staging"}, frozenset({"token", "both", "missing"}))
    assert dict(context) == {"base": 1, "token": "new", "both": "fixture"}
