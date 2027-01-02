"""Semantic checks a JSON Schema cannot express, run by both the CLI and pytest collection.

Each check family is a generator of `Diagnostic`; `check_scenario` composes them.
"""

import json
import re
from collections import Counter
from collections.abc import Generator, Iterable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from typing import Any

import pytest

from pytest_httpchain.jsonref import json_equal
from pytest_httpchain.models import (
    FunctionsSubstitution,
    HeaderMatcher,
    JMESPathMatcher,
    JMESPathSave,
    RegexSave,
    ResponseBody,
    SaveStep,
    Scenario,
    Stage,
    Substitution,
    SubstitutionsSave,
    UserFunctionKwargs,
    UserFunctionsSave,
    Verify,
    VerifyStep,
    is_relative_url,
    parametrize_values_contain_template,
)
from pytest_httpchain.scoping import (
    CONNECTION_BINDINGS,
    MESSAGE_META_NAME,
    RESPONSE_META_NAME,
    SCENARIO_TEMPLATE_FIELDS,
    SENT_NAME,
    ConnectionLifecycle,
    DefinedNames,
    NameUnion,
    SharedField,
    SkipCause,
    StageScopes,
    connection_lifecycles,
    connection_rendered_fields,
    defined_names,
    extract_defined_variables,
    extract_invalid_expressions,
    extract_saved_variables,
    extract_template_variables,
    extract_uncalled_builtins,
    fixture_names,
    never_runs,
    own_variables_of_auth,
    raw_connections,
    rendered_response_steps,
    saved_in_response,
    saved_in_step,
    saves_unnamed,
    sends_scenario_auth,
    stage_scopes,
    stage_templates,
    stages_with_raw,
    stats_name,
    substitution_names,
    substitution_step_templates,
    template_references,
)
from pytest_httpchain.templates import CALL_ONLY_BUILTINS, TEMPLATE_BUILTINS, call_form, contains_escape, contains_template, find_templates, is_complete_template, needs_rendering
from pytest_httpchain.utils import optional_as_list, parse_marker, path_segment, xdist_group_names
from pytest_httpchain.validation.diagnostics import Diagnostic, DiagnosticCode, ScenarioInfo, diag
from pytest_httpchain.validation.loader import expectations_field


def check_scenario(scenario: Scenario, test_data: dict[str, Any]) -> list[Diagnostic]:
    """Semantic checks on an already-loaded, schema-valid scenario.

    Takes the parsed ``test_data`` alongside the validated model so template
    references can be read from the raw text. The composition order below is the
    reported order.
    """
    fixtures = fixture_names(scenario)
    vars_saved = extract_saved_variables(scenario)
    scenario_sub_names = substitution_names(scenario.substitutions)
    defined = defined_names(scenario)
    scopes = stage_scopes(scenario)
    lifecycles = connection_lifecycles(scenario, scopes)

    return [
        *_stage_name_diagnostics(scenario),
        *_fixture_diagnostics(scenario, scopes, vars_saved),
        *_invalid_expression_diagnostics(scenario, test_data),
        *_scenario_template_diagnostics(scenario, test_data, fixtures, scenario_sub_names, defined, scopes),
        *_reserved_name_diagnostics(scenario, defined.names),
        *_reserved_message_name_diagnostics(scenario, scopes),
        *_stats_as_diagnostics(scenario),
        *_dataflow_diagnostics(scenario, test_data, defined, scopes),
        *_connection_params_diagnostics(scenario, test_data, defined, scopes, lifecycles),
        *_uncalled_builtin_diagnostics(scenario, test_data, defined),
        *_relative_url_diagnostics(scenario),
        *_connection_stage_diagnostics(scenario, test_data, defined, scopes, lifecycles),
        *_verify_diagnostics(scenario),
        *_inline_schema_diagnostics(scenario),
        *_marker_diagnostics(scenario),
        *_parametrize_timing_diagnostics(scenario),
        *_template_key_diagnostics(test_data),
        *_template_kwargs_diagnostics(scenario),
    ]


def describe_scenario(scenario: Scenario, test_data: dict[str, Any]) -> ScenarioInfo:
    """Structural summary for the CLI's ``--format json`` payload.

    Separate from `check_scenario` because only the CLI wants it: pytest
    collection needs the diagnostics alone, and used to discard this as ``_``.
    """
    variables, stand_ins = template_references(test_data, defined=defined_names(scenario))
    return ScenarioInfo(
        num_stages=len(scenario.stages),
        stage_names=[stage.name for stage in scenario.stages],
        vars_referenced=sorted(variables | stand_ins),
        vars_saved=sorted(extract_saved_variables(scenario)),
        vars_defined=sorted(extract_defined_variables(scenario)),
        fixtures=sorted(fixture_names(scenario)),
        connections=sorted(scenario.connections),
    )


def _stage_name_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN001/032: duplicate stage names, and a ``::`` in one.

    Unnamed stages are excluded: ``Stage.name`` is optional and defaults to ``""``,
    so counting the default made two stages that simply omit it collide — a hard
    rejection of schema-valid input, naming a field the author never wrote.

    The name becomes the stage's test name, so a ``::`` in it lands in the node
    id, where it is pytest's separator. Rejected rather than rewritten: the
    report, ``-k`` and ``validate`` then all show the name as written.
    """
    counts = Counter(stage.name for stage in scenario.stages if stage.name)
    duplicates = {name for name, count in counts.items() if count > 1}
    if duplicates:
        yield diag(DiagnosticCode.DUPLICATE_STAGE, f"Duplicate stage names found: {sorted(duplicates)}", location="stages")

    for i, stage in enumerate(scenario.stages):
        if "::" in stage.name:
            yield diag(
                DiagnosticCode.NODE_ID_SEPARATOR_IN_STAGE_NAME,
                f"Stage name {stage.name!r} contains '::', which separates the parts of a pytest node id: the stage's test cannot be run "
                f"by its node id, and pytest-xdist --dist loadscope would run it apart from the rest of the scenario, without the earlier "
                f"stages' saved values. Rename the stage without '::'.",
                location=f"stages[{i}].name",
            )


def _fixture_diagnostics(scenario: Scenario, scopes: list[StageScopes], vars_saved: set[str]) -> Iterator[Diagnostic]:
    """HTTPCHAIN002/009: fixtures colliding with same-named variables, and
    scenario-level fixtures shadowing same-named saves.

    002 is scoped per stage, so a fixture and a variable that never coexist in
    one stage are not flagged.
    """
    var_conflicts: set[str] = set()
    for scope in scopes:
        fixtures_in_stage = scope.scenario_fixtures | scope.stage_fixtures
        # The fixtures looked up, not the vars copied: a stage has few
        # fixtures, and a scenario may have thousands of vars.
        vars_in_stage = NameUnion(scope.scenario_substitutions, scope.stage_substitutions, scope.parametrize_params, scope.foreach_params)
        var_conflicts.update(name for name in fixtures_in_stage if name in vars_in_stage)
    if var_conflicts:
        yield diag(DiagnosticCode.FIXTURE_CONFLICT, f"Conflicting fixtures and vars with same names: {sorted(var_conflicts)}")

    shadowed_saves = set(scenario.fixtures) & vars_saved
    if shadowed_saves:
        yield diag(
            DiagnosticCode.FIXTURE_SHADOWS_SAVE,
            f"Saved variables shadowed by scenario-level fixtures: {sorted(shadowed_saves)} (fixture values win in every stage; these saves can never be read)",
        )


# What the runtime's refusal of a template that renders to a call-only
# built-in fails (`_builtin_fallback`, HTTPCHAIN035): the stage, or, where a
# template resolves outside any stage, scenario initialization or the
# scenario's collection.
_FAILS_SCENARIO_INIT = "crashes scenario initialization"
_FAILS_COLLECTION = "fails the scenario's collection"
_FAILS_STAGE = "fails the stage"
# The failures before any stage runs, which fail every stage with them: an
# invalid expression there is an error (HTTPCHAIN038), not a warning (037).
_FAILS_BEFORE_ANY_STAGE = (_FAILS_SCENARIO_INIT, _FAILS_COLLECTION)


def _builtin_fallback(names: set[str], *, fails: str = _FAILS_STAGE) -> str:
    """What an out-of-scope read of a built-in's name gets instead: the
    built-in function. Appended to the reference messages, where "undefined"
    alone would be a mystery for a name the template can evaluate.

    Most built-ins (``max``) are then used as the value. A call-only one
    (`CALL_ONLY_BUILTINS`: ``now``, ``env``, ...) is no value, and the runtime
    refuses a template that renders to it, so for those the note says what that
    refusal ``fails``: the stage, or where the template resolves outside one,
    collection or scenario initialization.
    """
    notes: list[str] = []
    if used := sorted(names & (TEMPLATE_BUILTINS - CALL_ONLY_BUILTINS)):
        if len(used) == 1:
            notes.append(f"where no definition of '{used[0]}' is in scope, the template built-in of that name is used instead")
        else:
            notes.append(f"where no definition of {used} is in scope, the template built-ins of those names are used instead")
    if refused := sorted(names & CALL_ONLY_BUILTINS):
        if len(refused) == 1:
            notes.append(f"where no definition of '{refused[0]}' is in scope, the name is the template built-in function, not a value, and a template that renders to it {fails}")
        else:
            notes.append(f"where no definition of {refused} is in scope, the names are the template built-in functions, not values, and a template that renders to one {fails}")
    return "".join(f"; {note}" for note in notes)


def _fails_opening(connection: str) -> str:
    """What a template that fails in connection ``connection``'s ``params``
    fails: they render when a stage opens it."""
    return f"fails the stage that opens connection '{connection}'"


def _scenario_level_fails(scenario: Scenario, key: str) -> str:
    """What a template that fails in the scenario-level field ``key`` fails.

    The ``substitutions`` of a scenario with a stage whose parametrize values
    are templates resolve at collection (HTTPCHAIN025, on the factory's own
    predicate), so a failure there fails the scenario's collection. Otherwise
    they, and ``auth``, ``ssl`` and ``client`` always, resolve at scenario
    initialization."""
    if key == "substitutions" and any(parametrize_values_contain_template(stage.parametrize) for stage in scenario.stages):
        return _FAILS_COLLECTION
    return _FAILS_SCENARIO_INIT


def _template_refs(templates: Any, defined: DefinedNames) -> tuple[set[str], set[str]]:
    """``(references, stand-ins)`` of some template text: the names whose
    absence the undefined-name codes report, and the built-ins' names used only
    as functions, which out of scope get the built-in in their place (036)."""
    variables, stand_ins = template_references(templates, defined=defined)
    return variables - stand_ins, stand_ins


def _stand_in_diagnostic(where: str, names: AbstractSet[str], location: str, *, scope_note: str = "") -> Diagnostic:
    """HTTPCHAIN036: built-ins' names the scenario defines too, used only as
    functions (`scoping.extract_builtin_stand_ins`) where the scenario's own
    definition is not in scope.

    A warning, whatever the phase: the built-in runs in its place, which never
    fails, so it is reported as the built-in standing in, never through the
    undefined-name codes, whose scenario-level 016/017 are errors.
    """
    listed = sorted(names)
    calls = ", ".join(f"{name}()" for name in listed)
    if len(listed) == 1:
        own = f"the scenario's own definition of '{listed[0]}' is not in scope there{scope_note}, so the template built-in runs instead"
    else:
        own = f"the scenario's own definitions of {listed} are not in scope there{scope_note}, so the template built-ins run instead"
    uses = f"the function {calls}" if len(listed) == 1 else f"the functions {calls}"
    return diag(DiagnosticCode.BUILTIN_STANDS_IN, f"{where} uses {uses}, but {own}", location=location)


def _scenario_template_diagnostics(
    scenario: Scenario, test_data: dict[str, Any], fixtures: set[str], scenario_sub_names: set[str], defined: DefinedNames, scopes: list[StageScopes]
) -> Iterator[Diagnostic]:
    """HTTPCHAIN016/017/036: scenario-level templates resolve against only the
    scenario substitutions (``client`` and ``auth`` excepted, which
    `_shared_template_diagnostics` checks), so a fixture (016) or undefined (017) reference
    there is a crash at scenario initialization (at collection, for the
    ``substitutions`` of a scenario that resolves them there,
    `_scenario_level_fails`), or for a read of a built-in's name the built-in
    function in the value.

    The ``substitutions`` list itself resolves strictly in order (the runtime
    computes each step's context before that step's names land), so its entries
    are checked against only PRIOR steps' names — a forward or same-step
    reference crashes exactly like an undefined one. The other fields resolve
    after the whole list and see every name.

    A built-in's name the scenario defines too, called or passed as a function
    (036), is the exception: out of that definition's scope the built-in runs
    in its place, which is no crash, so it is a warning.
    """
    for key in SCENARIO_TEMPLATE_FIELDS:
        if key in ("client", "auth"):
            yield from _shared_template_diagnostics(scenario, key, test_data.get(key), fixtures, scenario_sub_names, defined, scopes)
            continue
        if key == "substitutions":
            templates_and_scopes = list(substitution_step_templates(test_data.get(key)))
        else:
            templates_and_scopes = [(test_data.get(key), frozenset(scenario_sub_names))]
        fails = _scenario_level_fails(scenario, key)

        fixture_refs: set[str] = set()
        forward_refs: set[str] = set()
        undefined_refs: set[str] = set()
        stand_ins: set[str] = set()
        for templates, in_scope in templates_and_scopes:
            entry_refs, entry_stand_ins = _template_refs(templates, defined)
            fixture_refs |= entry_refs & fixtures
            unavailable = entry_refs - fixtures - in_scope
            forward_refs |= unavailable & scenario_sub_names
            undefined_refs |= unavailable - scenario_sub_names
            stand_ins |= entry_stand_ins - in_scope

        if fixture_refs:
            yield diag(
                DiagnosticCode.FIXTURE_IN_SCENARIO_TEMPLATE,
                f"Fixtures referenced in scenario-level '{key}' templates: {sorted(fixture_refs)} (the scenario-level context never includes fixture values"
                f"{_builtin_fallback(fixture_refs, fails=fails)})",
                location=key,
            )
        if forward_refs:
            # A built-in's name crashes only where a template renders to it,
            # which is what the fallback note says for it.
            crash = ""
            if forward_refs - TEMPLATE_BUILTINS:
                crash = "; this crashes at scenario initialization" if fails == _FAILS_SCENARIO_INIT else f"; this {fails}"
            yield diag(
                DiagnosticCode.SCENARIO_UNDEFINED_VAR,
                f"Scenario-level '{key}' references name(s) before the substitution step that defines them: {sorted(forward_refs)} "
                f"(steps resolve strictly in order{crash}{_builtin_fallback(forward_refs, fails=fails)})",
                location=key,
            )
        if undefined_refs:
            yield diag(
                DiagnosticCode.SCENARIO_UNDEFINED_VAR,
                f"Undefined variable(s) in scenario-level '{key}' templates: {sorted(undefined_refs)} (resolved against only scenario substitutions, before any stage runs"
                f"{_builtin_fallback(undefined_refs, fails=fails)})",
                location=key,
            )
        if stand_ins:
            seen = "a scenario-level substitution step sees only the steps before it" if key == "substitutions" else "scenario-level templates see only scenario substitutions"
            note = f" ({seen}: no fixture, and nothing a stage defines)"
            yield _stand_in_diagnostic(f"Scenario-level '{key}'", stand_ins, key, scope_note=note)


def _shared_template_diagnostics(
    scenario: Scenario, field: SharedField, templates: Any, fixtures: set[str], scenario_sub_names: set[str], defined: DefinedNames, scopes: list[StageScopes]
) -> Iterator[Diagnostic]:
    """HTTPCHAIN003/004/016/017/036/047 for the scenario's ``client`` or ``auth``:
    the names it reads, looked up as it resolves (`scoping.shared_reads`).

    Both see the scenario's substitutions and its own fixtures: a fixture only
    some stages request is out of their reach (016), and so is any other name
    (017). ``auth`` sees what stages save besides, as each stage that sends it
    starts (`_auth_save_diagnostics`), but for one the scenario's
    substitutions define too (`_auth_variable_diagnostics`), and what a user
    function saves is not known here (003). In ``client`` a saved name is
    undefined.

    A function used under a built-in's name is the built-in (036), whatever
    fixture or save has the name too: only the names the field reads are taken
    from those.
    """
    fails = _scenario_level_fails(scenario, field)
    refs, stand_ins = _template_refs(templates, defined)
    refs = refs.difference(scenario_sub_names, scenario.fixtures)
    saved = extract_saved_variables(scenario)
    known = f"'{field}' reads the scenario's substitutions and the fixtures its \"fixtures\" list names"
    if field == "auth":
        for name in sorted(own_variables_of_auth(scenario) & saved):
            yield from _auth_variable_diagnostics(scenario, scopes, name)
        for name in sorted(refs & saved):
            yield from _auth_save_diagnostics(scenario, scopes, name)
        refs -= saved
        known = "'auth' reads the scenario's substitutions, the fixtures its \"fixtures\" list names and the values stages save"

    if stage_fixtures := refs & fixtures:
        them = "it" if len(stage_fixtures) == 1 else "them"
        yield diag(
            DiagnosticCode.FIXTURE_IN_SCENARIO_TEMPLATE,
            f"Fixtures referenced in scenario-level '{field}' templates: {sorted(stage_fixtures)} (only stages request {them}, and '{field}' is the "
            f"scenario's: list {them} in the scenario's fixtures{_builtin_fallback(stage_fixtures, fails=fails)})",
            location=field,
        )
    refs -= fixtures

    if field == "auth" and any(saves_unnamed(step) for stage in scenario.stages for step in stage.response):
        for name in sorted(refs):
            yield diag(
                DiagnosticCode.UNDEFINED_VAR,
                f"Scenario-level 'auth' references '{name}', which nothing in the scenario defines by that name: a user function's save may define it, "
                f"and a stage that sends the auth before one has fails{_builtin_fallback({name}, fails=fails)}",
                location=field,
            )
        refs = set()
    for names, why in ((refs & saved, "the client is built before any stage saves a value"), (refs - saved, known)):
        if names:
            yield diag(
                DiagnosticCode.SCENARIO_UNDEFINED_VAR,
                f"Undefined variable(s) in scenario-level '{field}' templates: {sorted(names)} ({why}{_builtin_fallback(names, fails=fails)})",
                location=field,
            )
    if stand_ins := stand_ins - scenario_sub_names:
        note = " (there a function under a built-in's name is the built-in, unless the scenario's substitutions define it)"
        yield _stand_in_diagnostic(f"Scenario-level '{field}'", stand_ins, field, scope_note=note)


def _running(scenario: Scenario) -> Iterator[int]:
    """The stages, by index, but those that never run, which send and save
    nothing."""
    return (i for i, stage in enumerate(scenario.stages) if not never_runs(scenario, stage))


def _auth_senders(scenario: Scenario) -> list[int]:
    """The stages that send the scenario's ``auth`` (`scoping.sends_scenario_auth`), by index."""
    return [i for i in _running(scenario) if sends_scenario_auth(scenario, scenario.stages[i])]


def _listed(scenario: Scenario, stages: list[int]) -> str:
    return f"stage{'s' if len(stages) > 1 else ''} {', '.join(repr(scenario.stages[i].name) for i in stages)}"


def _auth_variable_diagnostics(scenario: Scenario, scopes: list[StageScopes], name: str) -> Iterator[Diagnostic]:
    """HTTPCHAIN047 for ``name``, which the scenario's ``auth`` reads, its
    substitutions define and stages save: ``auth`` takes the scenario's own,
    where a stage's templates read the save, so a stage that sends the auth
    after one saved the name goes out with another login than it seems to. The
    carrier warns the same where this cannot see the name: a user function's
    save returns any."""
    savers = [i for i in _running(scenario) if name in scopes[i].saves]
    if senders := [i for i in _auth_senders(scenario) if any(saver < i for saver in savers)]:
        savers = [i for i in savers if i < senders[-1]]
        save, send = "saves" if len(savers) == 1 else "save", "sends" if len(senders) == 1 else "send"
        yield diag(
            DiagnosticCode.AUTH_IGNORES_SAVE,
            f"Scenario-level 'auth' reads '{name}', which the scenario's substitutions define and {_listed(scenario, savers)} {save} too: "
            f"'auth' takes the scenario's own, so {_listed(scenario, senders)} {send} that, not the saved value. "
            f"Give the one 'auth' is not meant to read another name.",
            location="auth",
        )


def _auth_save_diagnostics(scenario: Scenario, scopes: list[StageScopes], name: str) -> Iterator[Diagnostic]:
    """HTTPCHAIN003/004 for ``name``, which the scenario's ``auth`` reads and
    stages save: a stage that sends the auth (`_auth_senders`) before one has
    (004), most often the login itself, or after only stages that may skip
    (003). One finding each, however many stages send it."""
    senders = _auth_senders(scenario)
    early = [i for i in senders if name not in scopes[i].scenario_auth]
    unsure = [i for i in senders if name in scopes[i].skippable_saves]
    fallback = _builtin_fallback({name}, fails=_FAILS_SCENARIO_INIT)
    guard = f"unless the template checks exists('{name}') first"
    if early:
        saver = next(stage.name for stage, scope in zip(scenario.stages, scopes, strict=True) if name in scope.saves)
        send, fail = ("sends", "fails") if len(early) == 1 else ("send", "fail")
        yield diag(
            DiagnosticCode.FORWARD_REF,
            f"Scenario-level 'auth' references '{name}', but {_listed(scenario, early)} {send} it before '{name}' is saved (saved in stage '{saver}'), and so {fail} {guard}: "
            f'a stage that needs no login, such as the one that logs in, sets "auth": false in its request{fallback}',
            location="auth",
        )
    if unsure:
        send, fail = ("sends", "fails") if len(unsure) == 1 else ("send", "fail")
        yield diag(
            DiagnosticCode.UNDEFINED_VAR,
            f"Scenario-level 'auth' references '{name}', {_skippable_savers(scenario, scopes, unsure[-1], name)}, '{name}' is undefined, "
            f"and {_listed(scenario, unsure)}, which {send} the auth, {fail} {guard}{fallback}",
            location="auth",
        )


def _reserved_name_diagnostics(scenario: Scenario, user_names: frozenset[str]) -> Iterator[Diagnostic]:
    """HTTPCHAIN027 (static half): names shadowed by the reserved ``response``
    namespace inside response steps. The carrier covers dynamically-produced
    save keys this cannot see.

    Only an HTTP stage's response steps see ``response``: in a scenario
    whose only stages with response steps are connection stages nothing is
    shadowed by it (theirs see ``message`` and ``sent``, HTTPCHAIN045). A
    scenario of HTTP stages alone is judged as it always was."""
    if any(stage.connection is not None for stage in scenario.stages) and not any(stage.request is not None and stage.response for stage in scenario.stages):
        return
    reserved_conflicts = user_names & {RESPONSE_META_NAME}
    if reserved_conflicts:
        yield diag(
            DiagnosticCode.RESERVED_NAME,
            f"Name(s) {sorted(reserved_conflicts)} are shadowed by the reserved response metadata namespace inside response steps "
            f"(save/verify templates see the HTTP response there, not your value)",
        )


def _user_name_source(scope: StageScopes, name: str) -> str:
    """Where a name a stage sees comes from, for a message: the innermost
    ingredient that holds it, as the runtime layers them."""
    for names, source in (
        (scope.foreach_params, "a parallel.foreach parameter"),
        (scope.stage_substitutions, "a substitution of this stage"),
        (scope.parametrize_params, "a parametrize parameter"),
        (scope.stage_fixtures | scope.scenario_fixtures, "a fixture"),
        (scope.earlier_saves, "saved by an earlier stage"),
    ):
        if name in names:
            return source
    return "a scenario substitution"


def _reserved_message_name_diagnostics(scenario: Scenario, scopes: list[StageScopes]) -> Iterator[Diagnostic]:
    """HTTPCHAIN045: a user's name ``message`` or ``sent`` where a connection
    stage binds it (`scoping.response_meta_names`), layered over every user
    name, so the user's value is unreadable there: a name the stage sees
    from anywhere (a substitution, a fixture, a parametrize or foreach
    parameter, an earlier stage's save) in its response steps, or, for
    ``sent``, in its ``expect`` too, whose timeout and match values see it;
    and a save of that name in the stage itself, which the steps after it
    cannot read. The carrier warns the same of a save whose keys this cannot
    see (a user function's). A stage that does not bind the name shadows
    nothing, nor does one that never runs (`scoping.never_runs`), and an HTTP
    stage's ``response`` is HTTPCHAIN027's."""
    for i, stage in enumerate(scenario.stages):
        step = stage.connection
        scope = scopes[i]
        if step is None or never_runs(scenario, stage):
            continue
        visible = scope.phases().request
        for name in sorted(scope.response_names):
            what = CONNECTION_BINDINGS[name]
            # Where the binding is layered over the user's names: `sent`
            # over the expect's too (`carrier.Carrier._expect`).
            places = [place for place, binds in (("expect", name == SENT_NAME and step.expect is not None), ("response steps", bool(stage.response))) if binds]
            if name in visible and places:
                yield diag(
                    DiagnosticCode.RESERVED_MESSAGE_NAME,
                    f"Stage '{stage.name}': '{name}' is {_user_name_source(scope, name)}, but in this connection stage's {' and '.join(places)} '{name}' is {what}, "
                    f"which shadows it: they read that, not your value. Rename '{name}'.",
                    location=f"stages[{i}].response" if stage.response else f"stages[{i}].connection.expect",
                )
            for k, response_step in enumerate(stage.response):
                if name in saved_in_step(response_step):
                    yield diag(
                        DiagnosticCode.RESERVED_MESSAGE_NAME,
                        f"Stage '{stage.name}': save step produced the reserved name '{name}': inside this connection stage's response steps it is shadowed by {what}, "
                        f"so the steps after it read that, not the saved value. Rename the save.",
                        location=f"stages[{i}].response[{k}].save",
                    )


def _stats_as_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN040: a parallel stage's ``stats_as`` naming a variable its own
    response saves too. The stats are saved with the iterations' saves, after
    them, so they replace that save, which no later stage can read. The
    carrier warns the same where this cannot see the name: a user function's
    save returns any."""
    for i, stage in enumerate(scenario.stages):
        name = stats_name(stage)
        if name is not None and name in saved_in_response(stage):
            yield diag(
                DiagnosticCode.STATS_REPLACE_SAVE,
                f"Stage '{stage.name}': parallel.stats_as '{name}' is also a name its response saves: the stats are saved after the "
                f"response steps' saves and replace that one, which no later stage can read. Rename one of them.",
                location=f"stages[{i}].parallel.stats_as",
            )


def _only_stats(stage: Stage, name: str) -> bool:
    """Whether ``stage`` saves ``name`` only as its ``parallel.stats_as``,
    which none of its own phases can read: the stats exist once every
    iteration has ended."""
    return name == stats_name(stage) and name not in saved_in_response(stage)


def _skip_cause_text(cause: SkipCause) -> str:
    return "skip_if" if cause.mark is None else f"the mark {cause.mark!r}"


def _skippable_savers(scenario: Scenario, scopes: list[StageScopes], i: int, name: str) -> str:
    """The stages before stage ``i`` that save ``name``, all with a
    `scoping.SkipCause`, each named with its cause, its ``skip_if`` or the mark
    as written, and when the name is then undefined: ``which only stage 'a'
    saves, and it has skip_if: when it skips``."""
    savers = [(scenario.stages[j].name, cause) for j in range(i) if name in scopes[j].saves and (cause := scopes[j].skip_cause)]
    if len(savers) == 1:
        [(saver, cause)] = savers
        return f"which only stage '{saver}' saves, and it has {_skip_cause_text(cause)}: when it {'fails as expected' if cause.fails_as_expected else 'skips'}"
    listed = ", ".join(f"'{saver}' ({_skip_cause_text(cause)})" for saver, cause in savers)
    return f"which only stages {listed} save: when none of them saves it"


def _skippable_save_diagnostic(scenario: Scenario, scopes: list[StageScopes], i: int, where: str, name: str, location: str) -> Diagnostic:
    """HTTPCHAIN003 for a reference to ``name`` that only earlier stages with a
    `scoping.SkipCause` save (`scoping.StageScopes.skippable_saves`): a skip
    leaves the chain healthy, so stage ``i`` runs, and finds the name undefined,
    whenever those stages skipped (`_skippable_savers`). ``where`` is the
    phase that reads it."""
    saved = _skippable_savers(scenario, scopes, i, name)
    return diag(
        DiagnosticCode.UNDEFINED_VAR,
        f"Stage '{scenario.stages[i].name}': {where} references '{name}', {saved}, '{name}' is undefined here — read it with get('{name}', <default>){_builtin_fallback({name})}",
        location=location,
    )


def _parametrize_ref_diagnostics(stage: Stage, i: int, templates: Any, scope: StageScopes, defined: DefinedNames) -> Iterator[Diagnostic]:
    """HTTPCHAIN003/036 for stage ``i``'s parametrize values (``templates``,
    as `scoping.stage_templates` reads them), which resolve at collection
    against the scenario substitutions alone."""
    refs, stand_ins = _template_refs(templates, defined)
    for name in sorted(refs):
        if name in scope.scenario_substitutions:
            continue
        yield diag(
            DiagnosticCode.UNDEFINED_VAR,
            f"Stage '{stage.name}': parametrize value references '{name}' — only scenario-level substitutions are in scope when values are resolved"
            f"{_builtin_fallback({name}, fails=_FAILS_COLLECTION)}",
            location=f"stages[{i}].parametrize",
        )
    if stand_ins := stand_ins - scope.scenario_substitutions:
        yield _stand_in_diagnostic(
            f"Stage '{stage.name}': parametrize value",
            stand_ins,
            f"stages[{i}].parametrize",
            scope_note=" (values resolve against scenario-level substitutions only)",
        )


def _dataflow_diagnostics(scenario: Scenario, test_data: dict[str, Any], defined: DefinedNames, scopes: list[StageScopes]) -> Iterator[Diagnostic]:
    """HTTPCHAIN003/004/036: order-aware data-flow analysis.

    Checks every template reference against the phase scopes of
    ``scoping.stage_scopes``. An unavailable reference is a FORWARD_REF when the
    name is saved later (by a later stage, or by a later step of this stage's
    own response) or defined by a later substitution step, else an UNDEFINED_VAR.
    An available one is an UNDEFINED_VAR too where only earlier stages that may
    skip (a ``skip_if``, or a ``skip``, ``skipif`` or ``xfail`` mark) save it,
    and nothing else of that name is in scope: a skipped stage, unlike a failed
    one, does not stop the stages after it. Not in a stage a mark keeps pytest
    from ever calling, which reads nothing, nor past the always_run of one whose
    skip_if is true. A built-in's
    name the scenario defines too, called or passed as a function where that
    definition is not in scope, gets the built-in instead: a BUILTIN_STANDS_IN.

    Each template is read as the runtime renders it, in its phase
    (`scoping.stage_templates`): a connection stage's ``send`` in the
    request phase, its ``expect.timeout`` and match values with ``sent``
    too, when it sends. A read of ``response`` in its response steps is
    HTTPCHAIN041's.
    """
    first_save_stage: dict[str, int] = {}
    for i, scope in enumerate(scopes):
        for name in scope.saves:
            first_save_stage.setdefault(name, i)

    for i, (stage, raw) in enumerate(stages_with_raw(scenario, test_data)):
        scope = scopes[i]
        phases = scope.phases()
        # The same phases, as they are when every earlier stage that may skip
        # skipped. Unchanged where the stage reads nothing: pytest never calls
        # it, or, past always_run, its skip_if is true (the carrier skips it
        # right after always_run, before anything else renders).
        skipped = phases if scope.when_skipped is scope or scope.never_called else scope.when_skipped.phases()
        skipped_always_run = skipped.always_run
        if stage.skip_if is True:
            skipped = phases

        # Each template is checked against its own scope, not the whole
        # stage's: its phase's names and those the steps before it define or
        # save (`scoping.StageTemplate.extra`), and the same as they are when
        # every earlier stage that may skip skipped. Checking cumulatively is
        # what catches intra-list forward references. A name referenced by
        # several steps of a field is reported once. The field is carried
        # rather than a bare "is this pre-response?" flag because it is also
        # what the author needs told: "undefined in this stage" sends them
        # hunting, "undefined in this stage's request" does not. The
        # parametrize values and always_run have checks of their own.
        # Insertion order, so output stays deterministic across runs.
        undefined_by_field: dict[str, set[str]] = {}
        stand_ins_by_field: dict[str, set[str]] = {}
        seen_refs: dict[str, set[str]] = {}
        for field, phase, templates, extra in stage_templates(stage, raw):
            if phase is None:
                yield from _parametrize_ref_diagnostics(stage, i, templates, scope, defined)
                continue
            refs, stand_ins = _template_refs(templates, defined)
            if field == "always_run":
                for name in sorted(refs):
                    if name in phases.always_run:
                        if name not in skipped_always_run:
                            yield _skippable_save_diagnostic(scenario, scopes, i, "always_run", name, f"stages[{i}].always_run")
                        continue
                    if (j := first_save_stage.get(name)) is not None:
                        if j == i:
                            saved = "as this stage's parallel.stats_as" if _only_stats(stage, name) else "in this stage's response"
                            msg = f"Stage '{stage.name}': always_run references '{name}', which is only saved {saved} — always_run is evaluated before the stage runs"
                        else:
                            msg = f"Stage '{stage.name}': always_run references '{name}' before it is saved (saved in stage '{scenario.stages[j].name}')"
                        yield diag(DiagnosticCode.FORWARD_REF, msg + _builtin_fallback({name}), location=f"stages[{i}].always_run")
                    else:
                        yield diag(
                            DiagnosticCode.UNDEFINED_VAR,
                            f"Stage '{stage.name}': always_run references '{name}' — potentially not in scope; only fixtures, "
                            f"parametrize parameters, scenario substitutions, and variables saved by earlier stages are available{_builtin_fallback({name})}",
                            location=f"stages[{i}].always_run",
                        )
                if stand_ins := stand_ins - phases.always_run:
                    yield _stand_in_diagnostic(f"Stage '{stage.name}': always_run", stand_ins, f"stages[{i}].always_run")
                continue

            available, available_when_skipped = phases[phase] | extra, skipped[phase] | extra
            refs -= seen_refs.setdefault(field, set())
            seen_refs[field] |= refs
            for name in sorted(refs):
                if name in available:
                    if name not in available_when_skipped:
                        yield _skippable_save_diagnostic(scenario, scopes, i, field, name, f"stages[{i}].{field}")
                    continue
                if field == "response" and name == RESPONSE_META_NAME and stage.connection is not None:
                    continue  # HTTPCHAIN041: no HTTP response to read
                if name in scope.stage_substitutions:
                    yield diag(
                        DiagnosticCode.FORWARD_REF,
                        f"Stage '{stage.name}': substitution references '{name}' before the substitution step that defines it — steps resolve in order{_builtin_fallback({name})}",
                        location=f"stages[{i}].substitutions",
                    )
                elif (j := first_save_stage.get(name)) is not None:
                    if j != i:
                        msg = f"Stage '{stage.name}': variable '{name}' is referenced before it is saved (saved in stage '{scenario.stages[j].name}')"
                    elif _only_stats(stage, name):
                        where = "response step" if field == "response" else field
                        msg = f"Stage '{stage.name}': {where} references '{name}', which is only saved as this stage's parallel.stats_as, once every iteration has ended"
                    elif field == "response":
                        msg = f"Stage '{stage.name}': response step references '{name}' before the save that produces it — steps resolve in order"
                    else:
                        msg = f"Stage '{stage.name}': {field} references '{name}', which is only saved in this stage's response"
                    yield diag(DiagnosticCode.FORWARD_REF, msg + _builtin_fallback({name}), location=f"stages[{i}].{field}")
                else:
                    undefined_by_field.setdefault(field, set()).add(name)
            if stand_ins := stand_ins - available:
                stand_ins_by_field.setdefault(field, set()).update(stand_ins)

        for field, names in undefined_by_field.items():
            yield diag(
                DiagnosticCode.UNDEFINED_VAR,
                f"Stage '{stage.name}': {field} references potentially undefined variable(s): {sorted(names)}{_builtin_fallback(names)}",
                location=f"stages[{i}].{field}",
            )
        for field, names in stand_ins_by_field.items():
            yield _stand_in_diagnostic(f"Stage '{stage.name}': {field}", names, f"stages[{i}].{field}")


def _rendered_template_fields(scenario: Scenario, test_data: dict[str, Any]) -> Iterator[tuple[Any, str, str, str]]:
    """``(text, where, location, fails)`` for each field a template renders in,
    scenario-level, per connection and per stage: the part of it the runtime
    renders, as the reference checks read it (`scoping.stage_templates`: a
    function's kwargs and a substitutions-save's ``description`` are never
    rendered, so a template there is dead text), how a message names the
    field, its location, and what a template that fails there fails
    (collection for a parametrize value, scenario initialization or
    collection at scenario level, `_scenario_level_fails`, and for a
    connection's ``params`` the stage that opens it, `_fails_opening`)."""
    for key in SCENARIO_TEMPLATE_FIELDS:
        subtree = test_data.get(key)
        if key == "substitutions":
            subtree = [templates for templates, _ in substitution_step_templates(subtree)]
        yield subtree, f"Scenario-level '{key}'", key, _scenario_level_fails(scenario, key)
    for name, raw_config in raw_connections(test_data).items():
        for field, subtree in connection_rendered_fields(raw_config):
            yield subtree, f"Connection '{name}': {field}", f"connections.{name}.{field}", _fails_opening(name)
    for i, (stage, raw) in enumerate(stages_with_raw(scenario, test_data)):
        # One entry per field, its steps' templates together, in order.
        fields: dict[str, list[Any]] = {}
        for template in stage_templates(stage, raw):
            fields.setdefault(template.field, []).append(template.templates)
        for field, templates in fields.items():
            fails = _FAILS_COLLECTION if field == "parametrize" else _FAILS_STAGE
            yield templates, f"Stage '{stage.name}': {field}", f"stages[{i}].{field}", fails


def _invalid_expression_diagnostics(scenario: Scenario, test_data: dict[str, Any]) -> Iterator[Diagnostic]:
    """HTTPCHAIN037/038: a template that holds no expression the engine
    evaluates (`templates.parse_expression`): a syntax error (``{{ 1 + }}``,
    or a dict literal cut short by its ``}}}``), ``{{ a; b }}``, an assignment
    (``{{ user.active = True }}``, ``+=``, ``:=``), another statement, or
    anything else the engine refuses from its text alone (a lambda,
    ``doc._id``, ``fns[0]()``).

    The runtime refuses it with the same reason, wherever it renders. Such a
    template names nothing, so this is its one finding, where reading its text
    as a regex's identifiers had the reference checks report ``True`` and
    attribute names as undefined too. Read where the reference checks read
    (`_rendered_template_fields`); each template once per field.

    The severity follows what it fails. Where it fails a stage (037, a
    warning, as an undefined name there is; a connection's ``params`` fail the
    stage that opens it), the stages before it still run.
    Where it fails before any stage runs (038, an error, as 017 is), nothing
    does: at scenario level it fails initialization, and with it every stage,
    and in a stage's parametrize value the collection of the whole scenario,
    which resolves the values. The reason ends the message, as it ends the
    runtime's: Python's own often ends in a ``?``.
    """
    for subtree, where, location, fails in _rendered_template_fields(scenario, test_data):
        code = DiagnosticCode.SCENARIO_INVALID_EXPRESSION if fails in _FAILS_BEFORE_ANY_STAGE else DiagnosticCode.INVALID_EXPRESSION
        for template, reason in extract_invalid_expressions(subtree).items():
            yield diag(code, f"{where} has an invalid expression '{template}', and rendering it {fails}: {reason}", location=location)


def _uncalled_builtin_diagnostics(scenario: Scenario, test_data: dict[str, Any], defined: DefinedNames) -> Iterator[Diagnostic]:
    """HTTPCHAIN035: a call-only built-in written without its parentheses
    (``{{ now }}``, ``{{ env }}``).

    A template that renders to the function itself fails its stage at runtime
    (collection for a parametrize value; at scenario level, initialization or
    collection, `_scenario_level_fails`), and inside an expression
    (``str(now)``) the function goes wherever the value would. None of these
    built-ins (`CALL_ONLY_BUILTINS`) is any use as a value, so each such use
    is flagged where it is written; `scoping.extract_uncalled_builtins` leaves
    out a built-in handed to a function that may take one (a ``key=``, a user
    function's argument, a fixture's method's) and a name the scenario defines
    itself, which the reference checks (003/004) cover. Only text the runtime renders is read, as
    the reference checks read it (`_rendered_template_fields`).
    """
    for subtree, where, location, fails in _rendered_template_fields(scenario, test_data):
        names = sorted(extract_uncalled_builtins(subtree, defined=defined))
        if names:
            what = f"the built-in function '{names[0]}' without calling it" if len(names) == 1 else f"the built-in functions {names} without calling them"
            yield diag(
                DiagnosticCode.UNCALLED_BUILTIN,
                f"{where} uses {what}: the template gets the function itself, not its value, and one that renders to a function {fails}. "
                f"Write {', '.join(call_form(name) for name in names)}",
                location=location,
            )


def _relative_url_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN034: a stage URL relative to a ``client.base_url`` the scenario
    does not set, so the request has nowhere to go.

    A templated URL counts once its literal text before the first template
    makes it relative (``/users/{{ id }}``). One starting with a template
    (``{{ server }}/users``) is known only once rendered: the request builder
    fails that stage instead, with the same message.
    """
    if scenario.client.base_url is not None:
        return
    for i, stage in enumerate(scenario.stages):
        if stage.request is None:
            continue
        url = stage.request.url
        template = next(find_templates(url), None)
        # The literal text before a template is relative when it already ends
        # the first segment (a `/`, `?` or `#`) without a `:`, which a scheme needs.
        if is_relative_url(url) if template is None else re.match(r"[^:/?#]*[/?#]", url[: template.start()]):
            yield diag(
                DiagnosticCode.RELATIVE_URL_WITHOUT_BASE_URL,
                f"Stage '{stage.name}': request URL {url!r} is relative, but the scenario sets no client.base_url to resolve it against. "
                f"Set client.base_url, or make the URL absolute.",
                location=f"stages[{i}].request.url",
            )


def _stage_list(scenario: Scenario, indices: Iterable[int]) -> str:
    """``stage 'a'``, or ``stages 'a', 'b'``, for a message."""
    names = [f"'{scenario.stages[i].name}'" for i in sorted(indices)]
    return f"stage {names[0]}" if len(names) == 1 else f"stages {', '.join(names)}"


# HTTPCHAIN041: what an HTTP stage has that a connection stage's message does
# not, each with how the scenario says the same of a message.
_READ_THE_MESSAGE = "Check the message with verify.jmespath, or move the check to an HTTP stage."


def _http_only_fields(stage: Stage, i: int, rendered_steps: list[Any], response_visible: bool, defined: DefinedNames) -> Iterator[tuple[str, str]]:
    """``(location, what goes wrong and the fix)`` for each field HTTPCHAIN041
    refuses on connection stage ``stage``, in document order."""
    if stage.parallel is not None:
        yield f"stages[{i}].parallel", "parallel repeats an HTTP request, and a connection stage takes none: the stage fails when it runs. Remove it."
    if stage.response_codec != "auto":
        yield (
            f"stages[{i}].response_codec",
            "response_codec decodes an HTTP response's body, and a connection stage's message comes decoded: it does nothing here. Remove it.",
        )
    for k, step in enumerate(stage.response):
        where = f"stages[{i}].response[{k}]"
        match step:
            case VerifyStep(verify=verify):
                if verify.status is not None:
                    yield f"{where}.verify.status", f"verify.status checks an HTTP response, and a connection stage has a message instead: the step fails. {_READ_THE_MESSAGE}"
                if verify.headers:
                    yield f"{where}.verify.headers", f"verify.headers checks an HTTP response, and a connection stage has a message instead: the step fails. {_READ_THE_MESSAGE}"
                for field in ResponseBody.TEXT_CHECKS:
                    if getattr(verify.body, field):
                        yield (
                            f"{where}.verify.body.{field}",
                            f"verify.body.{field} checks an HTTP response's body text, and a connection stage has a message instead: the step fails. {_READ_THE_MESSAGE}",
                        )
            case SaveStep(save=RegexSave()):
                yield (
                    f"{where}.save.regex",
                    "save.regex reads an HTTP response's body text, and a connection stage has a message instead: the step fails. Save from the message with save.jmespath.",
                )
        if not response_visible and k < len(rendered_steps) and RESPONSE_META_NAME in extract_template_variables(rendered_steps[k], defined=defined):
            yield (
                where,
                "response step reads 'response', an HTTP response's metadata, and a connection stage has none: rendering it fails the stage. "
                "Read the message the stage took as 'message'.",
            )


def _message_readers(stage: Stage, i: int) -> Iterator[str]:
    """The location of each response step field of ``stage`` that reads the
    stage's message, as its subject (HTTPCHAIN043)."""
    for k, step in enumerate(stage.response):
        where = f"stages[{i}].response[{k}]"
        match step:
            case VerifyStep(verify=verify):
                if verify.jmespath:
                    yield f"{where}.verify.jmespath"
                if verify.body.schema is not None:
                    yield f"{where}.verify.body.schema"
                if verify.user_functions:
                    yield f"{where}.verify.user_functions"
            case SaveStep(save=JMESPathSave()):
                yield f"{where}.save.jmespath"
            case SaveStep(save=UserFunctionsSave()):
                yield f"{where}.save.user_functions"


def _connection_stage_diagnostics(
    scenario: Scenario,
    test_data: dict[str, Any],
    defined: DefinedNames,
    scopes: list[StageScopes],
    lifecycles: dict[str, ConnectionLifecycle],
) -> Iterator[Diagnostic]:
    """HTTPCHAIN041/042/043/044: what a connection stage cannot do, as the
    carrier runs one. A stage that never runs (`scoping.never_runs`) is
    reported for none of it.

    042, a connection the scenario does not declare: the stage fails. 044, a
    stage without ``open: true`` that finds its connection closed whatever
    ran before it (`scoping.connection_lifecycles`): one an earlier stage
    closed, unskippably, with nothing reopening it, or its own close, from
    its second parametrize instance on. A closed connection is never
    reopened implicitly, so the stage fails. A close a stage may skip leaves
    it maybe-closed, which the runtime reports if it comes to that.

    041, per field, what only an HTTP stage has: ``parallel``,
    ``response_codec`` (set to a codec: its default, ``auto``, is how a model
    dumped whole writes a stage that never set it), a verify step's
    status, headers and body text matchers, ``save.regex``, and a read of the
    ``response`` namespace in a response step. 043, per field, a step that
    reads the stage's message as its subject (``verify.jmespath``, a body
    schema, ``save.jmespath``, user functions, called with ``message=``) on
    a stage that takes none: no ``expect``, or an ``absent`` one, and no
    ``open: true`` (only an explicit open without ``expect`` has
    ``connect()``'s result as its message). Other steps run there; a read of
    ``message`` in one is undefined (003).
    """
    declared = sorted(scenario.connections)
    for i, (stage, raw) in enumerate(stages_with_raw(scenario, test_data)):
        step = stage.connection
        scope = scopes[i]
        if step is None or never_runs(scenario, stage):
            continue

        if step.name not in scenario.connections:
            names = f"it declares {', '.join(repr(name) for name in declared)}" if declared else "it declares none"
            yield diag(
                DiagnosticCode.UNDEFINED_CONNECTION,
                f"Stage '{stage.name}': connection '{step.name}' is not one of the scenario's connections ({names}), so the stage fails when it runs. "
                f"Declare it under connections, or name one that is.",
                location=f"stages[{i}].connection.name",
            )
        elif closers := lifecycles[step.name].not_open.get(i):
            if closers == {i}:
                why = (
                    f"its own close: true closes connection '{step.name}' after its first parametrize instance, and the next one, which does not open it, finds it closed and fails"
                )
            else:
                closed_by = _stage_list(scenario, closers - {i}) + (" (and this stage's own earlier instance)" if i in closers else "")
                why = f"connection '{step.name}' is closed by then, by {closed_by}, and a stage without open: true never reopens it, so this one fails"
            yield diag(
                DiagnosticCode.CONNECTION_NOT_OPEN,
                f"Stage '{stage.name}': {why}. Set open: true on this stage to connect again, or remove the close: true.",
                location=f"stages[{i}].connection",
            )

        response_visible = RESPONSE_META_NAME in scope.phases().request
        for location, problem in _http_only_fields(stage, i, rendered_response_steps(stage, raw.get("response")), response_visible, defined):
            yield diag(DiagnosticCode.CONNECTION_STAGE_UNSUPPORTED, f"Stage '{stage.name}': {problem}", location=location)

        if MESSAGE_META_NAME not in scope.response_names:
            # An open without an expect has connect()'s result: only these take none.
            if step.expect is not None:
                why = "its expect is absent: true, which passes when no message comes"
            else:
                why = "it has no expect, and only open: true without one has connect()'s result as its message"
            for location in _message_readers(stage, i):
                field = location.rsplit("].", 1)[-1]
                yield diag(
                    DiagnosticCode.NO_MESSAGE,
                    f"Stage '{stage.name}': {field} reads the stage's message, but the stage takes none ({why}), so the step fails when it runs. "
                    f"Add an expect that takes a message, or move the step to a stage that has one.",
                    location=location,
                )


def _connection_params_diagnostics(
    scenario: Scenario,
    test_data: dict[str, Any],
    defined: DefinedNames,
    scopes: list[StageScopes],
    lifecycles: dict[str, ConnectionLifecycle],
) -> Iterator[Diagnostic]:
    """HTTPCHAIN003/004/036 for a connection's ``params`` and
    ``connect_timeout``, which render when a stage opens it, against that
    stage's `scoping.StageScopes.connection_params`: the scenario's
    substitutions and fixtures, and what earlier stages saved, never the
    opening stage's own fixtures, parameters or substitutions, which the
    connection outlives.

    Checked at every stage that may open it (`scoping.connection_lifecycles`),
    skip-aware as stage templates are: a name only skippable stages save
    before an opener is undefined there when they skipped. Each name is
    reported once, at the field, naming the opening stages where it fails.
    A connection nothing opens renders nothing.
    """
    configs = raw_connections(test_data)
    if not configs:
        return
    all_saved = extract_saved_variables(scenario)
    stage_names = frozenset().union(*(scope.stage_fixtures | scope.parametrize_params | scope.stage_substitutions | scope.foreach_params for scope in scopes))
    for name, lifecycle in lifecycles.items():
        openers = lifecycle.openers
        if not openers:
            continue
        fails = _fails_opening(name)
        for field, templates in connection_rendered_fields(configs.get(name)):
            location = f"connections.{name}.{field}"
            where = f"Connection '{name}': {field}"
            refs, stand_ins = _template_refs(templates, defined)
            for var in sorted(refs):
                missing = [i for i in openers if var not in scopes[i].connection_params]
                if missing:
                    opening = f"{_stage_list(scenario, missing)} {'opens' if len(missing) == 1 else 'open'} it"
                    if var in all_saved:
                        savers = [j for j, scope in enumerate(scopes) if var in scope.saves and j >= missing[0]]
                        code = DiagnosticCode.FORWARD_REF
                        saved_by = _stage_list(scenario, savers[:1])
                        message = (
                            f"{where} references '{var}' before it is saved: {opening} before {saved_by} saves it (in its response, after the open)"
                            if savers[0] in missing
                            else f"{where} references '{var}' before it is saved: {opening} before {saved_by} saves it"
                        )
                    elif var in stage_names:
                        code = DiagnosticCode.UNDEFINED_VAR
                        message = (
                            f"{where} references '{var}', which only a stage defines (a stage's fixture, parametrize parameter or substitution), "
                            f"and {opening}: params never see the opening stage's own names, as the connection outlives it. "
                            f"Define '{var}' in the scenario's substitutions or fixtures, or save it in an earlier stage"
                        )
                    else:
                        code = DiagnosticCode.UNDEFINED_VAR
                        message = (
                            f"{where} references potentially undefined variable '{var}': {opening}, and params see only scenario substitutions, "
                            f"scenario fixtures and what earlier stages saved"
                        )
                    yield diag(code, message + _builtin_fallback({var}, fails=fails), location=location)
                elif skippable := [i for i in openers if var not in scopes[i].when_skipped.connection_params]:
                    i = skippable[0]
                    yield diag(
                        DiagnosticCode.UNDEFINED_VAR,
                        f"{where} references '{var}' when stage '{scenario.stages[i].name}' opens it, {_skippable_savers(scenario, scopes, i, var)}, "
                        f"'{var}' is undefined there — read it with get('{var}', <default>){_builtin_fallback({var}, fails=fails)}",
                        location=location,
                    )
            if unavailable := {var for var in stand_ins if any(var not in scopes[i].connection_params for i in openers)}:
                yield _stand_in_diagnostic(where, unavailable, location, scope_note=" (params see only scenario substitutions, scenario fixtures and earlier saves)")


def _verify_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN005/006/007/008/018: stages without verification, verify steps
    that assert nothing, non-template expressions, and contradictory body,
    header or jmespath matcher declarations, and contradictory matchers in a
    connection's ``expect.match`` object, which is written as
    ``verify.jmespath`` is.

    A connection stage needs no verify step (005): a step that only opens,
    sends or closes has nothing to check, and an ``expect`` is a check
    itself. Its body and header matchers are HTTPCHAIN041's, so they are not
    judged for contradictions too."""
    for i, stage in enumerate(scenario.stages):
        connection = stage.connection
        if connection is None and not any(isinstance(step, VerifyStep) for step in stage.response):
            yield diag(DiagnosticCode.NO_VERIFY, f"Stage '{stage.name}' has no response validation (no verify step)", location=f"stages[{i}]")
        if connection is not None and connection.expect is not None and isinstance(connection.expect.match, dict):
            for expression, expected in connection.expect.match.items():
                if isinstance(expected, JMESPathMatcher):
                    location = f"stages[{i}].connection.expect.match{path_segment(expression)}"
                    yield from _jmespath_contradiction_diagnostics(stage.name, expression, location, expected, field="expect.match")

        for k, step in enumerate(stage.response):
            if not isinstance(step, VerifyStep):
                continue
            verify = step.verify
            location = f"stages[{i}].response[{k}].verify"

            if _is_noop_verify(verify):
                yield diag(
                    DiagnosticCode.NOOP_VERIFY,
                    f"Stage '{stage.name}': verify step asserts nothing (no status, headers, jmespath, expressions, user functions, or body checks)",
                    location=location,
                )

            # A non-template expression is a plain string, never the bool an
            # expression must evaluate to, so it fails the stage at runtime.
            for expr in verify.expressions:
                if isinstance(expr, str) and not is_complete_template(expr):
                    yield diag(
                        DiagnosticCode.NONTEMPLATE_EXPRESSION,
                        f"Stage '{stage.name}': verify expression {expr!r} is not a template ({{{{ }}}}); an expression must evaluate to a bool, so this fails at runtime",
                        location=location,
                    )

            # On a connection stage these checks are HTTPCHAIN041's.
            if connection is None:
                yield from _text_matcher_contradictions(stage.name, verify, location)

            for expression, expected in verify.jmespath.items():
                if isinstance(expected, JMESPathMatcher):
                    yield from _jmespath_contradiction_diagnostics(stage.name, expression, f"{location}.jmespath{path_segment(expression)}", expected)


def _text_matcher_contradictions(stage_name: str, verify: Verify, location: str) -> Iterator[Diagnostic]:
    """HTTPCHAIN007/008 for a verify step's body and header text matchers."""
    yield from _contradiction_diagnostics(
        stage_name,
        "body verification",
        f"{location}.body",
        contains=verify.body.contains,
        not_contains=verify.body.not_contains,
        matches=verify.body.matches,
        not_matches=verify.body.not_matches,
    )
    for header_name, expected in verify.headers.items():
        if not isinstance(expected, HeaderMatcher):
            continue
        yield from _contradiction_diagnostics(
            stage_name,
            f"header '{header_name}' verification",
            f"{location}.headers.{header_name}",
            contains=optional_as_list(expected.contains),
            not_contains=optional_as_list(expected.not_contains),
            matches=optional_as_list(expected.matches),
            not_matches=optional_as_list(expected.not_matches),
        )


def _is_noop_verify(verify: Verify) -> bool:
    body = verify.body
    return (
        verify.status is None
        and not verify.headers
        and not verify.jmespath
        and not verify.expressions
        and not verify.user_functions
        and body.schema is None
        and not any(getattr(body, check) for check in ResponseBody.TEXT_CHECKS)
    )


def _contradiction_diagnostics(
    stage_name: str,
    what: str,
    location: str,
    *,
    contains: list[Any],
    not_contains: list[Any],
    matches: list[Any],
    not_matches: list[Any],
) -> Iterator[Diagnostic]:
    """HTTPCHAIN007/008, shared by body verification and header matchers.

    Overlap is compared on the raw (unrendered) strings; a contradiction that
    only emerges after rendering is not pursued, since rendering with a partial
    static context risks false positives.
    """
    for required, forbidden, code, noun in (
        (contains, not_contains, DiagnosticCode.CONTAINS_CONTRADICTION, "substring(s)"),
        (matches, not_matches, DiagnosticCode.MATCHES_CONTRADICTION, "pattern(s)"),
    ):
        overlap = {str(value) for value in required} & {str(value) for value in forbidden}
        if overlap:
            yield diag(code, f"Stage '{stage_name}': {what} both requires and forbids {noun}: {sorted(overlap)}", location=location)


def _jmespath_contradiction_diagnostics(stage_name: str, expression: str, location: str, matcher: JMESPathMatcher, *, field: str = "jmespath") -> Iterator[Diagnostic]:
    """HTTPCHAIN007/008 for a ``verify.jmespath`` matcher (or one in a
    connection's ``expect.match`` object, ``field``), whose keys hold one
    operand each: contains and not_contains the same JSON value, matches and
    not_matches the same pattern. No value passes both.

    A key counts as set by ``model_fields_set``, since null is an operand of
    contains and not_contains. The contains operands are JSON values, compared
    as the check compares them (`json_equal`: 1 is 1.0, true is not 1); the
    patterns are compared as written. Either may be a template, compared as
    unrendered text, as `_contradiction_diagnostics` does.
    """
    what = f"Stage '{stage_name}': {field} {expression!r} verification both requires and forbids"
    keys = matcher.model_fields_set
    if {"contains", "not_contains"} <= keys and json_equal(matcher.contains, matcher.not_contains):
        yield diag(DiagnosticCode.CONTAINS_CONTRADICTION, f"{what} {json.dumps(matcher.contains, ensure_ascii=False)} (contains and not_contains)", location=location)
    if {"matches", "not_matches"} <= keys and matcher.matches == matcher.not_matches:
        yield diag(DiagnosticCode.MATCHES_CONTRADICTION, f"{what} pattern {json.dumps(matcher.matches, ensure_ascii=False)} (matches and not_matches)", location=location)


def _inline_schema_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN028: scenario reference directives inside an inline JSON Schema,
    which the resolver treats as opaque and therefore never processes.

    A ``$ref`` is not one: it is the schema's own, and resolves at runtime,
    to a local file too (`body_schema`), where ``$include`` and ``$merge``
    are no JSON Schema keyword at all.
    """

    def directive_keys(root: Any) -> set[str]:
        # String values only: a schema whose `properties` legitimately declares
        # an "$include" property maps it to a schema object.
        # Iterative: the meta-check never descends into `enum`/`const`/`default`
        # values, so a recursive walk overflowed on one nested a few hundred
        # levels deep.
        found: set[str] = set()
        pending = [root]
        while pending:
            match pending.pop():
                case dict() as node:
                    for key, value in node.items():
                        if key in ("$include", "$merge") and isinstance(value, str):
                            found.add(key)
                        pending.append(value)
                case list() as items:
                    pending.extend(items)
        return found

    for i, stage in enumerate(scenario.stages):
        for k, step in enumerate(stage.response):
            if isinstance(step, VerifyStep) and isinstance(step.verify.body.schema, dict):
                found = directive_keys(step.verify.body.schema)
                if found:
                    yield diag(
                        DiagnosticCode.SCHEMA_SCENARIO_DIRECTIVE,
                        f"Inline JSON schema contains scenario reference directive(s) {sorted(found)}. "
                        f"Inline schemas are standard JSON Schema: scenario directives are not resolved there. "
                        f"Use a JSON Schema $ref instead (a local file resolves relative to the scenario's directory, "
                        f"with a JSON pointer after its '#'), or reference the schema by file path.",
                        location=f"stages[{i}].response[{k}].verify.body.schema",
                    )


def _marker_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN019/031/033: marker expressions, parsed here with the same
    parser collection uses, so ``validate`` stays a faithful pre-flight check;
    and ``xdist_group`` marks that would make ``--dist loadgroup`` split the chain.

    pytest-xdist joins every group name on a test into one group. Every stage
    carries the scenario's group, declared or automatic, so a stage adding a
    name of its own is in a group apart from its siblings; one repeating a
    declared name changes nothing. xdist also reads the group back from the
    text after the node id's last ``@``, and drops it when a ``]`` follows
    that ``@``: a declared name with a ``]`` after its own last ``@`` leaves
    every stage in a work unit of its own. With several declared names, testing
    each on its own can over-report but never miss: the last ``]`` of the joined
    name falls in a name that fails the test by itself.
    """

    def parse(marks: list[str], location: str) -> Generator[Diagnostic, None, list[tuple[str, pytest.MarkDecorator]]]:
        parsed = []
        for mark in marks:
            # Any parse failure must become a diagnostic, not a validator
            # crash: pytest's Failed at collection included (`parse_marker`).
            marker = parse_marker(mark)
            if isinstance(marker, BaseException):
                yield diag(DiagnosticCode.INVALID_MARKER, f"Invalid marker {mark!r}: {marker}", location=location)
            else:
                parsed.append((mark, marker))
        return parsed

    scenario_marks = yield from parse(scenario.marks, "marks")
    for mark, marker in scenario_marks:
        for group in sorted(xdist_group_names([marker])):
            if group.rfind("]") > group.rfind("@"):
                yield diag(
                    DiagnosticCode.UNREADABLE_XDIST_GROUP,
                    f"Marker {mark!r}: pytest-xdist ignores a group whose name has a ']' after its last '@', so --dist loadgroup "
                    f"would not keep the scenario's stages on one worker, and a stage could run without the earlier stages' saved "
                    f"values. Remove the ']' from {group!r}.",
                    location="marks",
                )
    scenario_groups = xdist_group_names(marker for _, marker in scenario_marks)

    for i, stage in enumerate(scenario.stages):
        location = f"stages[{i}].marks"
        stage_marks = yield from parse(stage.marks, location)
        for mark, marker in stage_marks:
            if not xdist_group_names([marker]) <= scenario_groups:
                yield diag(
                    DiagnosticCode.STAGE_XDIST_GROUP,
                    f"Stage '{stage.name}': marker {mark!r} adds a pytest-xdist group the scenario does not declare, and xdist joins "
                    f"every group on a test into one, so --dist loadgroup would run this stage apart from the rest of the scenario, "
                    f"without the earlier stages' saved values. Put xdist_group in the scenario's marks instead: every stage inherits it.",
                    location=location,
                )


def _article(word: str) -> str:
    return "an" if word[:1] in "aeiou" else "a"


def _template_key_diagnostics(test_data: dict[str, Any]) -> Iterator[Diagnostic]:
    """HTTPCHAIN029: ``{{ }}`` in a dict KEY, which is never substituted.

    `templates.walk` renders values only, so a templated key reaches the wire
    verbatim — a header or query parameter literally named ``{{ name }}``. It is
    equally invisible to `contains_template` and `extract_template_variables`,
    so without this check nothing anywhere would mention it: no error, no
    warning, just a wrong request.

    An escaped ``\\{{`` in a key is reported too: never rendered, the key
    keeps the backslash that was meant to be removed, and no other check
    would mention that either.
    """

    def templated_keys(root: Any, root_location: str) -> Iterator[tuple[str, str, tuple[str | int, ...]]]:
        # Iterative, in document order: a recursive walk overflowed on a value
        # nested a few hundred levels deep. Each entry carries the key it sits
        # under, checked on visit, so a key is reported before its subtree,
        # with the location and path of the object holding it.
        Path = tuple[str | int, ...]
        pending: list[tuple[Any, str, Path, object, str, Path]] = [(root, root_location, (), None, "", ())]
        while pending:
            node, location, path, key, parent_location, parent_path = pending.pop()
            if isinstance(key, str) and (contains_template(key) or contains_escape(key)):
                yield key, parent_location, parent_path
            match node:
                case dict():
                    children = [(value, f"{location}.{k}" if location else str(k), (*path, k), k, location, path) for k, value in node.items()]
                case list():
                    children = [(item, f"{location}[{index}]", (*path, index), None, location, path) for index, item in enumerate(node)]
                case _:
                    continue
            pending.extend(reversed(children))

    for key, location, path in templated_keys(test_data, ""):
        expectations = expectations_field(path)
        if not contains_template(key):
            # An escape alone: never rendered, the key keeps its backslash.
            if expectations is not None:
                where = f"{_article(expectations)} {expectations} key is never rendered, so JMESPath evaluates it"
            else:
                where = "only values are rendered, so the key is sent"
            message = f"Key {key!r} has a backslash before '{{{{', but {where} as written, backslash included: the escape does nothing there. A key's braces need no escape."
        elif expectations is not None:
            # Only one that compiles gets here (a quoted string or field name):
            # the model refuses the rest, saying why.
            message = (
                f"Key {key!r} contains a template expression, but {_article(expectations)} {expectations} key is never rendered — JMESPath evaluates it as written. "
                f"Write the template in the value the key maps to."
            )
        else:
            message = (
                f"Key {key!r} contains a template expression, but only values are substituted — the key is sent literally. "
                f"Move the dynamic part into the value, or build the object in a user function."
            )
        yield diag(DiagnosticCode.TEMPLATE_IN_KEY, message, location=location or None)


def _template_kwargs_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN030: ``{{ }}`` inside a ``functions`` substitution's ``kwargs``,
    which `utils.process_substitutions` hands to ``wrap_function`` raw.

    Deliberate — the kwargs are the function's own defaults, not chain data — but
    it leaves the one template nothing ever renders, reaching the function as
    literal text. Like a templated key (029), no other check would mention it,
    nor an escaped ``\\{{`` there, which keeps its backslash.

    Driven off the validated model, not the raw JSON: a request body may
    legitimately carry a key named "functions", and only the model tells a
    substitution step from one.
    """

    def offending(substitutions: Sequence[Substitution], location: str) -> Iterator[Diagnostic]:
        for step in substitutions:
            if not isinstance(step, FunctionsSubstitution):
                continue
            for alias, func_def in step.functions.items():
                if not isinstance(func_def, UserFunctionKwargs):
                    continue
                for name, value in func_def.kwargs.items():
                    if contains_template(value):
                        yield diag(
                            DiagnosticCode.TEMPLATE_IN_KWARGS,
                            f"Function '{alias}' kwarg '{name}' contains a template expression, but a functions substitution's kwargs are passed to the "
                            f"function unrendered — it arrives as literal text. Render the value in a 'vars' substitution and pass that variable where the "
                            f"alias is called, or resolve the value inside the function.",
                            location=location,
                        )
                    elif needs_rendering(value):
                        yield diag(
                            DiagnosticCode.TEMPLATE_IN_KWARGS,
                            f"Function '{alias}' kwarg '{name}' has a backslash before '{{{{', but a functions substitution's kwargs are passed to the "
                            f"function unrendered, backslash included: the escape does nothing there. Braces in a kwarg need no escape.",
                            location=location,
                        )

    yield from offending(scenario.substitutions, "substitutions")
    for i, stage in enumerate(scenario.stages):
        yield from offending(stage.substitutions, f"stages[{i}].substitutions")
        for k, step in enumerate(stage.response):
            if isinstance(step, SaveStep) and isinstance(step.save, SubstitutionsSave):
                yield from offending(step.save.substitutions, f"stages[{i}].response[{k}].save.substitutions")


def _parametrize_timing_diagnostics(scenario: Scenario) -> Iterator[Diagnostic]:
    """HTTPCHAIN025 (info): template parametrize values force scenario
    substitutions to resolve at collection time. Shares its predicate with the
    factory, so validator and runtime agree by construction."""
    for i, stage in enumerate(scenario.stages):
        if parametrize_values_contain_template(stage.parametrize):
            yield diag(
                DiagnosticCode.PARAMETRIZE_COLLECTION_RESOLUTION,
                f"Stage '{stage.name}' has template parametrize values: scenario-level substitutions for this scenario "
                f"resolve at collection time (pytest needs concrete parameter values), including any user functions they call",
                location=f"stages[{i}].parametrize",
            )
