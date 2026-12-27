"""Scenario scope resolution: which names are visible to which phase.

The single encoding of the visibility rules, in three parts: name extraction
from a scenario (or its raw JSON), the static per-stage `StageScopes` used by
``validation`` and ``dataflow``, and the runtime ``ChainMap`` builders used by
``carrier``. Each context builder names the static phase it realizes, so a
change to either view is visibly a change to both.

The rules, in resolution order within a stage:

========================  ====================================================
Phase                     In scope
========================  ====================================================
``always_run``            fixtures, parametrize parameters, scenario
                          substitutions, earlier stages' saves
stage ``substitutions``   same as ``always_run``, plus PRIOR steps' names
                          (steps resolve strictly in order)
``skip_if``               the above plus this stage's substitutions
``parallel`` config       same as ``skip_if``
``retry`` config          same as ``skip_if``
request (per iteration)   the above plus ``foreach`` parameters
response (per iteration)  the above plus the ``response`` metadata namespace,
                          plus PRIOR steps' saves (steps resolve in order)
========================  ====================================================

The scenario's own ``substitutions`` and ``ssl`` see the scenario's
substitutions alone. Its ``client`` and ``auth`` see the scenario's fixtures
too, and ``auth``, resolved as a stage sends it (`sends_scenario_auth`), what
the stages before that one saved (`StageScopes.scenario_auth`); neither sees a
stage's own names. `shared_reads` says which names one of them reads, and
`shared_context` is what it resolves against at runtime.

A connection stage's response steps see, in place of ``response``, the
``message`` it took (when it takes one: an ``expect`` that is not ``absent``,
or an ``open``) and what its ``send()`` returned, ``sent`` (when it sends):
`response_meta_names`, and at runtime `connection_bindings`. Its ``send``
renders in the request phase; its ``expect.timeout`` and the values of a
match object with ``sent`` in scope too (`connection_step_templates`). Which
phase each template of a stage renders in is `stage_templates`'s. A
connection's own ``params`` render when a stage opens it, against
`StageScopes.connection_params`; which stages may open it, and which find it
closed, is `connection_lifecycles`'s walk.

A stage's ``parallel.stats_as`` is saved with its response steps' saves, once
every iteration has ended: the stages after it see it, none of its own phases.

Stage ``parametrize`` *values* are the exception: they resolve at collection
time against scenario substitutions only, which is why `StageScopes` exposes
``scenario_substitutions`` separately.

An earlier stage's saves are in scope because it passed: one that failed
aborted the chain, so only an ``always_run`` stage runs without them. One
that skipped leaves the chain healthy, so every later stage runs without them:
a ``skip_if``, or a ``skip``, ``skipif`` or ``xfail`` mark of the stage's own
(a `SkipCause`; an expected failure is reported skipped too).
`StageScopes.skippable_saves` holds the names only such stages save, and
`StageScopes.when_skipped` the scope without them.

The template built-ins (``now()``, ``len()``, ``true``, ...) are in scope in
every phase, beneath the user's names: a user name shadows a built-in of the
same name, except that a call to ``get()`` or ``exists()`` always reaches the
built-in (see `extract_template_variables` and `extract_builtin_stand_ins`).
"""

import ast
from collections import ChainMap
from collections.abc import Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from enum import IntEnum
from typing import Any, Literal, NamedTuple, override

import pytest

from pytest_httpchain.models import (
    CombinationsParameter,
    ConnectionStep,
    FunctionsSubstitution,
    IndividualParameter,
    JMESPathSave,
    ParallelConfig,
    ParallelForeachConfig,
    Parameters,
    RegexSave,
    ResponseStep,
    SaveStep,
    Scenario,
    Stage,
    Substitutions,
    SubstitutionsSave,
    VarsSubstitution,
    normalize_list_input,
)
from pytest_httpchain.models.types import convert_dict_to_namespace
from pytest_httpchain.templates import CALL_ONLY_BUILTINS, CONTEXT_HELPERS, TEMPLATE_BUILTINS, TemplatesError, find_templates, parse_expression, template_form
from pytest_httpchain.utils import parse_marker

# The name under which response metadata is injected into response-step contexts.
RESPONSE_META_NAME = "response"
# A connection stage's instead: the message it took, and what its send() returned.
MESSAGE_META_NAME = "message"
SENT_NAME = "sent"
# What each shadows a user's name of the same name with, in a connection
# stage's response steps (HTTPCHAIN045): the validator's and the carrier's words.
CONNECTION_BINDINGS: Mapping[str, str] = {MESSAGE_META_NAME: "the message the stage took", SENT_NAME: "what the stage's send() returned"}

# The fields resolved for the whole scenario, not for a stage.
SCENARIO_TEMPLATE_FIELDS = ("substitutions", "auth", "ssl", "client")
# Those of them that may read more than the scenario's substitutions (`shared_reads`).
type SharedField = Literal["client", "auth"]

# --------------------------------------------------------------------------- #
# Name extraction: which names a scenario fragment defines or references.
# --------------------------------------------------------------------------- #


class _TemplateNames(NamedTuple):
    """The free identifiers of some template text, by how each is used. A read
    name is in each set of the ways it is used (see
    `_extract_names_from_expr`)."""

    read: set[str]
    """Names used as a value anywhere but as a call's function."""
    called: set[str]
    """Names called (``now()``)."""
    loose: set[str]
    """The read names used where no function may take one: ``{{ now }}``,
    ``str(now)``, ``dict(at=now)``, ``', '.join(now)``."""
    keys: set[str]
    """The read names handed as the ``key=`` of a built-in or a method
    (``sorted(rows, key=len)``, ``rows.sort(key=len)``), which takes a
    function."""
    to_functions: set[str]
    """The read names handed to a user's function (``sign(now)``,
    ``sign(clock=now)``), which may take a function."""
    to_methods: set[tuple[str, str]]
    """``(receiver, name)`` for a read name handed to a method, not as its
    ``key=``, of an object reached from the name ``receiver``
    (``helper.ids(uuid4)``, ``helper().ids(uuid4)``: ``("helper",
    "uuid4")``). It may take a function where ``receiver`` may be the user's
    object (`DefinedNames.callables`); a method of data (a save, a variable)
    takes none (`_used_as_values`)."""

    @classmethod
    def empty(cls) -> "_TemplateNames":
        return cls(set(), set(), set(), set(), set(), set())

    def update(self, other: "_TemplateNames") -> None:
        """Add ``other``'s names, each to its set."""
        self.read.update(other.read)
        self.called.update(other.called)
        self.loose.update(other.loose)
        self.keys.update(other.keys)
        self.to_functions.update(other.to_functions)
        self.to_methods.update(other.to_methods)


def _receiver(node: ast.expr) -> ast.Name | None:
    """The name node a method's object is reached from (``helper`` for
    ``helper.api.ids``, ``helper().ids``, ``helper['x'].ids``), or None for an
    object written in place (``', '.join``)."""
    while True:
        match node:
            case ast.Attribute(value=inner) | ast.Subscript(value=inner) | ast.Call(func=inner):
                node = inner
            case ast.Name():
                return node
            case _:
                return None


def _local_comprehension_reads(tree: ast.expr) -> set[int]:
    """The name nodes read from comprehension targets, rather than context.

    A generator's iterable is evaluated before its target is bound. The
    target is visible in its filters, later generators and result, but not in
    an expression outside the comprehension. Keep this walk iterative as the
    other expression walks are: valid expressions can be deeply nested.
    """
    local_reads: set[int] = set()
    pending: list[tuple[ast.AST, frozenset[str]]] = [(tree, frozenset())]
    while pending:
        node, bound = pending.pop()
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id in bound:
                local_reads.add(id(node))
        elif isinstance(node, ast.ListComp | ast.GeneratorExp | ast.DictComp):
            for generator in node.generators:
                pending.append((generator.iter, bound))
                bound |= frozenset(name.id for name in ast.walk(generator.target) if isinstance(name, ast.Name))
                pending.extend((condition, bound) for condition in generator.ifs)
            if isinstance(node, ast.DictComp):
                pending.extend(((node.key, bound), (node.value, bound)))
            else:
                pending.append((node.elt, bound))
        else:
            pending.extend((child, bound) for child in ast.iter_child_nodes(node))
    return local_reads


def _extract_names_from_expr(expr: str) -> _TemplateNames:
    """Free identifiers a Python expression reads, and those it calls.

    A name is called where it is the function of a call (``now()``) and read
    anywhere else, ``sorted(rows, key=len)``'s ``len`` included; one used both
    ways is in both sets. Comprehension targets are local bindings, not
    context references.

    Text that is no expression the engine evaluates (`parse_expression`: a
    syntax error, ``a; b``, an assignment, a lambda) holds no name at all. It
    fails wherever it renders, which is its one finding (HTTPCHAIN037/038,
    `extract_invalid_expressions`); read as a regex's identifiers, it had
    ``True``, keywords and attribute names reported undefined besides.

    A read may be handed to a function that takes a function: the ``key=`` of
    a built-in or a method (``sorted``, ``min``, ``max``, ``list.sort``), any
    argument of a user's function (``sign(now)``, ``sign(clock=now)``), or any
    argument of a method of an object reached from a name, which may be the
    user's (``helper.ids(uuid4)``). Any other argument of a built-in, or of a
    method of an object written in place (``str(now)``, ``dict(at=now)``,
    ``', '.join(now)``), is loose: none of those takes a function, so each
    would work on its repr.
    """
    names = _TemplateNames.empty()
    try:
        tree = parse_expression(expr)
    except TemplatesError:
        return names

    local_reads = _local_comprehension_reads(tree)
    # simpleeval calls a bare name through its function table, even where a
    # comprehension target of that name is bound as a value.
    callees = {id(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
    # What each argument that may be a function is handed to, by node.
    keys: set[int] = set()
    to_functions: set[int] = set()
    to_methods: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            key = [keyword.value for keyword in node.keywords if keyword.arg == "key"]
            others = [*node.args, *(keyword.value for keyword in node.keywords if keyword.arg != "key")]
            match node.func:
                case ast.Name(id=name) if name not in TEMPLATE_BUILTINS:
                    to_functions.update(id(argument) for argument in (*key, *others))
                case ast.Name():
                    keys.update(id(argument) for argument in key)
                case ast.Attribute(value=value):
                    keys.update(id(argument) for argument in key)
                    if (receiver := _receiver(value)) is not None and (id(receiver) not in local_reads or id(receiver) in callees):
                        to_methods.update(dict.fromkeys(map(id, others), receiver.id))

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if id(node) in callees:
                names.called.add(node.id)
                continue
            if id(node) in local_reads:
                continue
            names.read.add(node.id)
            if id(node) in keys:
                names.keys.add(node.id)
            elif id(node) in to_functions:
                names.to_functions.add(node.id)
            elif (receiver := to_methods.get(id(node))) is not None:
                names.to_methods.add((receiver, node.id))
            else:
                names.loose.add(node.id)
    return names


def _template_expressions(obj: Any) -> Iterator[str]:
    """The text of every ``{{ expr }}`` in a structure, stripped as the engine
    strips it, in document order.

    Iterative on purpose: a recursive walk spent two stack frames per level of
    nesting, so a value a few hundred levels deep, which loads fine, crashed
    validation with a RecursionError.
    """
    pending = [obj]
    while pending:
        match pending.pop():
            case str() as text:
                for match in find_templates(text):
                    yield match.group("expr").strip()
            case dict() as mapping:
                pending.extend(reversed(mapping.values()))
            case list() as items:
                pending.extend(reversed(items))


def _template_names(obj: Any) -> _TemplateNames:
    """`_extract_names_from_expr` over every ``{{ expr }}`` in a structure."""
    names = _TemplateNames.empty()
    for expr in _template_expressions(obj):
        names.update(_extract_names_from_expr(expr))
    return names


def extract_invalid_expressions(obj: Any) -> dict[str, str]:
    """The templates in ``obj`` that hold no expression the engine evaluates
    (`parse_expression`), each once, in document order, written as the
    runtime's message writes them (``{{ x = 1 }}``, `template_form`), with the
    reason it gives: a syntax error, ``a; b``, an assignment, a kind of
    expression the engine does not evaluate. One fails wherever it renders,
    and names nothing (`_extract_names_from_expr`)."""
    invalid: dict[str, str] = {}
    for expr in _template_expressions(obj):
        try:
            parse_expression(expr)
        except TemplatesError as e:
            invalid.setdefault(template_form(expr), str(e))
    return invalid


@dataclass(frozen=True)
class DefinedNames:
    """What a scenario defines anywhere, which a built-in's name in a template
    is looked up in (`extract_template_variables`,
    `extract_builtin_stand_ins`); from `defined_names`."""

    names: frozenset[str]
    """Every name: substitutions, parameters, saves and fixtures, scenario-level
    and per stage."""
    callables: frozenset[str]
    """The names that may hold a function, which a call reaches before a
    built-in: fixtures (a factory fixture returns one) and function
    substitutions."""


def _used_as_values(names: _TemplateNames, defined: DefinedNames) -> set[str]:
    """The read names used where no function may take one: loose, or handed
    to a method of an object reached from a name the scenario defines as data,
    or does not define at all. Only a fixture or function substitution
    (`DefinedNames.callables`) may be an object whose methods take functions:
    a save or a variable is JSON data, and none of its methods does."""
    return names.loose | {name for receiver, name in names.to_methods if receiver not in defined.callables}


def extract_template_variables(obj: Any, *, defined: DefinedNames) -> set[str]:
    """Variable names referenced by every ``{{ expr }}`` in a structure: the
    names a template reads, and those it calls that are no built-in's.

    A built-in's name (`TEMPLATE_BUILTINS`) read (``{{ timestamp }}``) counts
    where the scenario defines that name too: the runtime looks a read up among
    the user's names first, so in a scenario that saves ``timestamp`` it means
    the save, and is checked for scope and order, and consumes the save, like
    any other name. Where the save has not landed yet the read gets the
    built-in function instead, which is what gets reported.

    A call under a built-in's name (``timestamp()``) is never one of these: a
    saved value is no function to consume, and out of the scope of the user's
    function of that name the call runs the built-in. Where the scenario
    defines such a function, `extract_builtin_stand_ins` has the call.
    """
    return _referenced_variables(_template_names(obj), defined)


def extract_builtin_stand_ins(obj: Any, *, defined: DefinedNames) -> set[str]:
    """The built-ins' names the templates in ``obj`` use only as functions,
    where the scenario defines that name too: out of the scope of the user's
    definition, the built-in stands in for it, and nothing fails.

    A name counts where it is called (``timestamp()``) and the scenario defines
    it as a fixture or function substitution (``defined.callables``), the names
    a call reaches before the built-in; ``get()`` and ``exists()``
    (`CONTEXT_HELPERS`) never, since a call always reaches those. It counts too
    where it is handed to a function that takes one (`_extract_names_from_expr`),
    which that read, a reference too (`extract_template_variables`), finds in
    scope: as a ``key=`` (``sorted(rows, key=len)``) where the scenario
    defines it at all, and to the user's function or object (``sign(now)``,
    ``helper.ids(uuid4)``) where, as for a call, the scenario's definition may
    hold a function. Out of scope the user's function gets the built-in
    function: a stand-in for a function, never for a save's or a variable's
    value, which is then missing, the reference checks' business, as is a
    name the templates also use as a value (``{{ now }}``, ``str(now)``). The
    validator reports a stand-in out of scope as such (HTTPCHAIN036), never as
    an undefined name.
    """
    return _builtin_stand_ins(_template_names(obj), defined)


def template_references(obj: Any, *, defined: DefinedNames) -> tuple[set[str], set[str]]:
    """``(variables, stand-ins)``: `extract_template_variables` and
    `extract_builtin_stand_ins` of ``obj``, from one parse of its templates,
    for a check that needs both."""
    names = _template_names(obj)
    return _referenced_variables(names, defined), _builtin_stand_ins(names, defined)


def _looked_up_names(obj: Any) -> set[str]:
    """The names the templates in ``obj`` look up by ``get('name')`` or
    ``exists('name')`` (`CONTEXT_HELPERS`), which read a name without needing
    it defined. A name an expression computes is not known here."""
    names: set[str] = set()
    for expr in _template_expressions(obj):
        try:
            tree = parse_expression(expr)
        except TemplatesError:
            continue
        for node in ast.walk(tree):
            match node:
                case ast.Call(func=ast.Name(id=helper), args=[ast.Constant(value=str() as name), *_]) if helper in CONTEXT_HELPERS:
                    names.add(name)
    return names


def _shared_names(scenario: Scenario, field: SharedField) -> set[str]:
    """The names the scenario's ``client`` or ``auth`` reads, defined or not,
    and those ``get()`` and ``exists()`` look up. A function called under a
    built-in's name is none of them: it is the built-in, whatever has the name
    (`extract_builtin_stand_ins`)."""
    declared = getattr(scenario, field)
    if declared is None:
        return set()
    templates = declared.model_dump(exclude_unset=True)
    variables, stand_ins = template_references(templates, defined=defined_names(scenario))
    return (variables - stand_ins) | _looked_up_names(templates)


def shared_reads(scenario: Scenario, field: SharedField) -> frozenset[str]:
    """The names the scenario's ``client`` or ``auth`` reads (`_shared_names`)
    that it can get from one of the scenario's fixtures or, for ``auth``, from
    a stage's save.

    A field that has none resolves once per scenario, before any stage runs. A
    name a scenario substitution defines is not among them: there it wins over
    a save (`own_variables_of_auth`).

    Where a save does not give its names (`saves_unnamed`), any name may be
    one of them, so for ``auth`` each counts.
    """
    reads = _shared_names(scenario, field)
    if field == "client" or not any(saves_unnamed(step) for stage in scenario.stages for step in stage.response):
        supplied = set(scenario.fixtures)
        if field == "auth":
            supplied |= extract_saved_variables(scenario)
        reads &= supplied
    return frozenset(reads - substitution_names(scenario.substitutions))


def own_variables_of_auth(scenario: Scenario) -> frozenset[str]:
    """The names the scenario's ``auth`` reads from the scenario's
    substitutions, where a stage that saves one changes nothing of the login,
    while the templates of the stages after it read what it saved. A function
    counts only where a stage saves one under its name: a call in ``auth`` does
    not mean data."""
    functions: set[str] = set()
    for substitution in scenario.substitutions:  # the last one of a name wins
        functions = (functions - substitution_names([substitution])) | _function_substitution_names([substitution])
    functions = functions.difference(*(_saved_functions(stage) for stage in scenario.stages))
    return frozenset((_shared_names(scenario, "auth") & substitution_names(scenario.substitutions)).difference(functions, scenario.fixtures))


def never_runs(scenario: Scenario, stage: Stage) -> bool:
    """Whether a mark, or a ``skip_if`` that is true as it stands, always
    keeps ``stage`` from running, but for an ``xfail`` with ``run=False`` under
    ``--runxfail`` (`SkipCause.never_called`)."""
    cause = marks_skip_cause([*stage.marks, *scenario.marks])
    return stage.skip_if is True or (cause is not None and cause.never_called)


def sends_scenario_auth(scenario: Scenario, stage: Stage) -> bool:
    """Whether ``stage`` sends the scenario's ``auth``: there is one, and the
    stage makes a request that sets none of its own (``"auth": false`` does)."""
    return scenario.auth is not None and stage.request is not None and stage.request.auth is None


def _referenced_variables(names: _TemplateNames, defined: DefinedNames) -> set[str]:
    """`extract_template_variables`, of some template text's ``names``."""
    read = {name for name in names.read if name not in TEMPLATE_BUILTINS or name in defined.names}
    return read | (names.called - TEMPLATE_BUILTINS)


def _builtin_stand_ins(names: _TemplateNames, defined: DefinedNames) -> set[str]:
    """`extract_builtin_stand_ins`, of some template text's ``names``."""
    to_users = names.to_functions | {name for receiver, name in names.to_methods if receiver in defined.callables}
    called = (names.called & defined.callables) - CONTEXT_HELPERS
    passed = (names.keys & defined.names) | (to_users & defined.callables)
    return ((called | passed) & TEMPLATE_BUILTINS) - _used_as_values(names, defined) - (to_users - defined.callables)


def extract_uncalled_builtins(obj: Any, *, defined: DefinedNames) -> set[str]:
    """The call-only built-ins (`CALL_ONLY_BUILTINS`: ``now``, ``sha256``,
    ``env``, ...) a template in ``obj`` uses as a value without calling them,
    which renders the function itself (``{{ now }}`` for ``{{ now() }}``); the
    runtime refuses it.

    Handed to a function that may take one (``sorted(rows, key=sha256)``, a
    user's ``sign(now)``, a method of a fixture's ``helper.ids(uuid4)``) a
    built-in is used as a function, and a name the scenario defines is the
    user's (and a reference, `extract_template_variables`), so neither is
    reported.
    """
    return (_used_as_values(_template_names(obj), defined) & CALL_ONLY_BUILTINS) - defined.names


def substitution_names(substitutions: Substitutions) -> set[str]:
    """Names introduced by ``vars``/``functions`` substitution entries."""
    names: set[str] = set()
    for sub in substitutions:
        match sub:
            case VarsSubstitution():
                names.update(sub.vars.keys())
            case FunctionsSubstitution():
                names.update(sub.functions.keys())
    return names


def saved_in_step(response_step: ResponseStep) -> set[str]:
    """Names one response step saves. A ``user_functions`` save returns
    arbitrary keys, so it contributes none; verify steps save nothing."""
    if not isinstance(response_step, SaveStep):
        return set()
    match response_step.save:
        case JMESPathSave(jmespath=jmespath):
            return set(jmespath.keys())
        case RegexSave(regex=regex):
            return set(regex.keys())
        case SubstitutionsSave(substitutions=substitutions):
            return substitution_names(substitutions)
        case _:
            return set()


def saves_unnamed(response_step: ResponseStep) -> bool:
    """Whether the step saves under names the scenario does not give, as a
    ``user_functions`` save does (`saved_in_step`)."""
    return isinstance(response_step, SaveStep) and not isinstance(response_step.save, JMESPathSave | RegexSave | SubstitutionsSave)


def saved_in_response(stage: Stage) -> set[str]:
    """Names one stage's response steps save."""
    saved: set[str] = set()
    for response_step in stage.response:
        saved |= saved_in_step(response_step)
    return saved


def stats_name(stage: Stage) -> str | None:
    """The name a parallel stage saves its stats under (``parallel.stats_as``), if any."""
    return stage.parallel.stats_as if stage.parallel is not None else None


def saved_in_stage(stage: Stage) -> set[str]:
    """Names one stage saves: its response steps', and its stats' name
    (`stats_name`), which it saves with them. The stats exist only once every
    iteration has ended, so none of the stage's own templates can read them:
    `response_step_templates` goes by `saved_in_response`."""
    saved = saved_in_response(stage)
    if (name := stats_name(stage)) is not None:
        saved.add(name)
    return saved


def extract_saved_variables(scenario: Scenario) -> set[str]:
    """Names saved anywhere in the scenario."""
    saved_vars: set[str] = set()
    for stage in scenario.stages:
        saved_vars |= saved_in_stage(stage)
    return saved_vars


def parameter_names(params: Parameters | None) -> set[str]:
    """Names injected by parametrize/foreach entries. A template-string form
    defers its values to runtime and contributes no static names."""
    names: set[str] = set()
    for param in params or []:
        match param:
            case IndividualParameter(individual=individual):
                names.update(individual)
            case CombinationsParameter(combinations=combinations):
                if not isinstance(combinations, str):
                    for combo in combinations:
                        names.update(combo)
    return names


def foreach_parameter_names(parallel: ParallelConfig | None) -> set[str]:
    """Names injected per iteration by a ``parallel.foreach`` config."""
    match parallel:
        case ParallelForeachConfig(foreach=foreach):
            return parameter_names(foreach)
        case _:
            return set()


def _function_substitution_names(substitutions: Substitutions) -> set[str]:
    return {name for sub in substitutions if isinstance(sub, FunctionsSubstitution) for name in sub.functions}


def _saved_functions(stage: Stage) -> set[str]:
    """Names under which one stage's response steps save a function."""
    saves = (step.save for step in stage.response if isinstance(step, SaveStep))
    return {name for save in saves if isinstance(save, SubstitutionsSave) for name in _function_substitution_names(save.substitutions)}


def fixture_names(scenario: Scenario) -> set[str]:
    """Every fixture name the scenario or any stage requests."""
    return {*scenario.fixtures, *(name for stage in scenario.stages for name in stage.fixtures)}


def defined_names(scenario: Scenario) -> DefinedNames:
    """Every name the scenario introduces anywhere, and those that may hold a
    function. A built-in's name in a template is the user's where it is one of
    these (see `extract_template_variables` and `extract_builtin_stand_ins`)."""
    fixtures = fixture_names(scenario)
    functions = _function_substitution_names(scenario.substitutions)
    for stage in scenario.stages:
        functions |= _function_substitution_names(stage.substitutions) | _saved_functions(stage)
    return DefinedNames(
        names=frozenset(extract_defined_variables(scenario) | extract_saved_variables(scenario) | fixtures),
        callables=frozenset(fixtures | functions),
    )


def extract_defined_variables(scenario: Scenario) -> set[str]:
    """Every name substitutions and parameters define, scenario-wide. The
    order-aware checks use `stage_scopes` instead."""
    defined_vars = substitution_names(scenario.substitutions)

    for stage in scenario.stages:
        defined_vars |= substitution_names(stage.substitutions)
        defined_vars |= parameter_names(stage.parametrize)
        defined_vars |= foreach_parameter_names(stage.parallel)

    return defined_vars


def stages_with_raw(scenario: Scenario, test_data: Mapping[str, Any]) -> Iterator[tuple[Stage, dict[str, Any]]]:
    """Each of the scenario's stages with its raw (pre-validation) body, or
    ``{}`` where there is none to read. Raw stage K pairs with stage K: both
    are in declaration order, from either the list or the ``{name: stage}``
    form, by the same order-preserving normalization
    (``models._normalize_stages_input``)."""
    raw = test_data.get("stages")
    raws = list(raw.values()) if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    for k, stage in enumerate(scenario.stages):
        entry = raws[k] if k < len(raws) else None
        yield stage, entry if isinstance(entry, dict) else {}


def raw_connections(test_data: Mapping[str, Any]) -> dict[str, Any]:
    """The raw (pre-validation) ``connections`` entries, by name, or ``{}``
    where there are none to read."""
    connections = test_data.get("connections")
    return connections if isinstance(connections, dict) else {}


def raw_list_entries(raw: Any) -> list[Any]:
    """Raw entries of a list-or-mapping field in resolution order, so entry K
    pairs with the validated model's K.

    Shared by every raw-JSON reader of these fields — re-deriving the shape with
    a bare ``isinstance(..., list)`` silently drops the whole mapping form. The
    ``isinstance`` guard is what makes this different from the model's own use:
    the validator passes unrecognized input through for pydantic to reject,
    while a raw reader has no validator behind it and must degrade to ``[]``.
    """
    entries = normalize_list_input(raw)
    return list(entries) if isinstance(entries, list) else []


def _raw_substitution_entry_names(entry: Any) -> set[str]:
    if not isinstance(entry, dict):
        return set()
    names: set[str] = set()
    for key in ("vars", "functions"):
        value = entry.get(key)
        if isinstance(value, dict):
            names.update(value.keys())
    return names


def _raw_substitution_entry_templates(entry: Any) -> Any:
    """What the runtime renders at seed time: ``vars`` values and ``functions``
    import names; ``functions`` kwargs are passed to ``wrap_function`` raw."""
    if not isinstance(entry, dict):
        return None
    rendered: list[Any] = [entry.get("vars")]
    functions = entry.get("functions")
    if isinstance(functions, dict):
        for func_def in functions.values():
            if isinstance(func_def, str):
                rendered.append(func_def)
            elif isinstance(func_def, dict):
                rendered.append(func_def.get("name"))
    return rendered


def _parametrize_rendered_values(raw_parametrize: Any) -> Any:
    """The parametrize subtree minus each step's ``ids``, which pytest uses
    verbatim for display and never renders (the same carve-out
    ``models.parametrize_values_contain_template`` encodes)."""
    if isinstance(raw_parametrize, list):
        return [{k: v for k, v in entry.items() if k != "ids"} if isinstance(entry, dict) else entry for entry in raw_parametrize]
    return raw_parametrize


def substitution_step_templates(raw_substitutions: Any) -> Iterator[tuple[Any, frozenset[str]]]:
    """Walk raw substitution steps in resolution order, yielding
    ``(what the runtime renders of the step, names defined by PRIOR steps)``.

    Steps resolve strictly in order, so the prior-name set is both the scope
    addition (validation) and the shadow addition (dataflow) for that step. The
    rendered part is the ``vars`` values and ``functions`` import names, not a
    function's kwargs, which reach it raw: every reader of a step's templates
    (references, `extract_builtin_stand_ins`, `extract_uncalled_builtins`)
    reads the same text.
    """
    prior_names: frozenset[str] = frozenset()
    for entry in raw_list_entries(raw_substitutions):
        yield _raw_substitution_entry_templates(entry), prior_names
        prior_names |= frozenset(_raw_substitution_entry_names(entry))


def _raw_save_substitutions(step_raw: Any) -> Any:
    """The raw ``substitutions`` list of a substitutions-save step."""
    save = step_raw.get("save") if isinstance(step_raw, dict) else None
    return save.get("substitutions") if isinstance(save, dict) else None


def _paired_response_steps(stage: Stage, raw_response: Any) -> Iterator[tuple[ResponseStep, Any]]:
    """Each of the stage's response steps with its raw entry, or None where
    there is none: raw entry K pairs with step K (`raw_list_entries` keeps the
    name-keyed mapping form paired correctly)."""
    raw_steps = raw_list_entries(raw_response)
    for k, step in enumerate(stage.response):
        yield step, raw_steps[k] if k < len(raw_steps) else None


def response_step_templates(stage: Stage, raw_response: Any) -> Iterator[tuple[Any, frozenset[str]]]:
    """Walk response steps in resolution order, yielding ``(what the runtime
    renders of the step, names saved by STRICTLY EARLIER steps of this stage)``.

    The response-phase sibling of `substitution_step_templates`: a save lands
    only once its own step has run, so a step reading a name a LATER step saves
    is a forward reference, not a hit. The raw entries carry the template text
    and the validated steps say what each saves, so the two are walked in
    lockstep (`_paired_response_steps`).

    A substitutions-save step yields one tuple per ENTRY rather than one for the
    step, because `response_steps.process_save` renders those entries itself,
    strictly in order — so an entry does see its own step's prior entries, and
    nothing else in that step (not even ``description``) is rendered at all.
    """
    prior_saves: frozenset[str] = frozenset()
    # A save whose names cannot be enumerated (``user_functions`` returns
    # arbitrary keys) ends the order-aware claim: from there on a name this stage
    # saves anywhere may already exist, so the whole-stage set is restored rather
    # than report a forward reference the runtime would satisfy.
    opaque_save_seen = False
    all_stage_saves = frozenset(saved_in_response(stage))
    for step, step_raw in _paired_response_steps(stage, raw_response):
        visible = prior_saves | all_stage_saves if opaque_save_seen else prior_saves
        if isinstance(step, SaveStep) and isinstance(step.save, SubstitutionsSave):
            for entry_templates, prior_entry_names in substitution_step_templates(_raw_save_substitutions(step_raw)):
                yield entry_templates, visible | prior_entry_names
        else:
            yield step_raw, visible
        prior_saves |= frozenset(saved_in_step(step))
        if saves_unnamed(step):
            opaque_save_seen = True


def rendered_response_steps(stage: Stage, raw_response: Any) -> list[Any]:
    """What the runtime renders of each of the stage's response steps, step K
    at index K: the step, or a substitutions-save's entries, as
    `response_step_templates` reads them, for a check that names the step."""
    rendered: list[Any] = []
    for step, step_raw in _paired_response_steps(stage, raw_response):
        if isinstance(step, SaveStep) and isinstance(step.save, SubstitutionsSave):
            rendered.append([templates for templates, _ in substitution_step_templates(_raw_save_substitutions(step_raw))])
        else:
            rendered.append(step_raw)
    return rendered


# --------------------------------------------------------------------------- #
# Skip causes: which stages may end without their saves while the chain goes on.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SkipCause:
    """Why a stage may end without committing its saves while the stages after
    it still run: its ``skip_if``, or a ``skip``, ``skipif`` or ``xfail`` mark of
    its own. pytest reports all of them skipped (an expected failure is a skip
    carrying ``wasxfail``), which `scenario_hooks.pytest_runtest_makereport` leaves
    chain-healthy."""

    mark: str | None
    """The mark as written; ``None`` for the stage's ``skip_if``."""
    fails_as_expected: bool = False
    """An ``xfail`` that runs the stage: its saves are lost when it fails as
    expected, where the others' are lost when it skips."""
    never_called: bool = False
    """pytest never calls the stage: a skip at setup, or an ``xfail(run=False)``
    (unless pytest runs with ``--runxfail``, which ignores xfail marks)."""


# The marks pytest's skipping plugin turns into an outcome.
_OUTCOME_MARKS = ("skip", "skipif", "xfail")


def _outcome_marks(marks: Iterable[str]) -> list[tuple[str, pytest.Mark]]:
    """The ``skip``, ``skipif`` and ``xfail`` marks among ``marks``, in order,
    each with the mark as written. A mark that does not parse (`parse_marker`)
    is HTTPCHAIN019's to report, and left out."""
    parsed: list[tuple[str, pytest.Mark]] = []
    for mark_str in marks:
        marker = parse_marker(mark_str)
        if isinstance(marker, BaseException):
            continue
        if marker.mark.name in _OUTCOME_MARKS:
            parsed.append((mark_str, marker.mark))
    return parsed


def _conditions_apply(mark: pytest.Mark) -> bool | None:
    """Whether a ``skipif``/``xfail`` mark applies, read as pytest's skipping
    plugin reads it: with no condition it always does, otherwise when a
    condition is true, tried in order. ``None`` is pytest's to decide at run
    time: a string condition is an expression it evaluates, unless the string
    is a literal. A non-string condition needs ``reason=``: without it pytest
    fails the stage, true or not, and a failure aborts the chain, so from there
    on the mark never skips it."""
    conditions = (mark.kwargs["condition"],) if "condition" in mark.kwargs else mark.args
    if not conditions:
        return True
    verdict: bool | None = False
    for condition in conditions:
        if isinstance(condition, str):
            try:
                condition = ast.literal_eval(condition)
            except Exception:
                # Broad on purpose: whatever literal_eval rejects is an
                # expression only pytest can evaluate.
                verdict = None
                continue
        elif mark.kwargs.get("reason") is None:
            return verdict
        if condition:
            return True
    return verdict


def marks_skip_cause(marks: Iterable[str]) -> SkipCause | None:
    """The skip cause the marks on a stage give it, if any, read in the order
    pytest's skipping plugin reads them.

    At setup every ``skipif`` and ``skip`` is looked at before any ``xfail``:
    one that certainly applies means pytest never calls the stage. Of the
    ``xfail`` marks, the first that applies decides: with ``run=False`` pytest
    never calls the stage, otherwise it runs, and an expected failure discards
    its saves. One with ``raises=`` never fails as expected: a mark can give it
    only a literal, never an exception type, so pytest reports every failure as
    a real one. One pytest never calls is named first, then a ``skip``/``skipif``
    that may apply, then the first ``xfail`` that may end the stage.
    """
    outcome_marks = _outcome_marks(marks)
    may_skip: list[str] = []
    for mark_str, mark in outcome_marks:
        if mark.name == "xfail":
            continue
        applies = True if mark.name == "skip" else _conditions_apply(mark)
        if applies:
            return SkipCause(mark=mark_str, never_called=True)
        if applies is None:
            may_skip.append(mark_str)
    xfail: SkipCause | None = None
    for mark_str, mark in outcome_marks:
        if mark.name != "xfail":
            continue
        applies = _conditions_apply(mark)
        if applies is False:
            continue
        runs = bool(mark.kwargs.get("run", True))
        if xfail is None and (not runs or mark.kwargs.get("raises") is None):
            xfail = SkipCause(mark=mark_str, fails_as_expected=runs, never_called=applies is True and not runs)
        if applies:
            break  # this one decides; pytest looks at none after it
    if xfail is not None and xfail.never_called:
        return xfail
    return SkipCause(mark=may_skip[0]) if may_skip else xfail


def _stage_skip_cause(stage: Stage) -> SkipCause | None:
    """Why ``stage`` may end without its saves, or ``None`` when it never does:
    a mark that keeps pytest from calling it, else its ``skip_if``, else a mark
    that may skip it (`marks_skip_cause`).

    Scenario-level ``marks`` are not read. They apply to every stage, the one
    that reads a save as much as the one that saves it: a scenario-wide
    ``skipif`` skips both or neither, and under a scenario-wide ``xfail`` the
    reader's failure is an expected one too.
    """
    cause = marks_skip_cause(stage.marks)
    if cause is not None and cause.never_called:
        return cause
    if stage.skip_if is not False:
        return SkipCause(mark=None)
    return cause


# --------------------------------------------------------------------------- #
# Static scope model: per-stage, per-phase name availability.
# --------------------------------------------------------------------------- #


class NameUnion(AbstractSet[str]):
    """The union of name sets, kept as its parts: a name is in it when it is
    in one of them, asked of each in turn, and ``|`` adds a part. Nothing is
    copied, where a frozenset union copies every name of every part: a
    scenario an import wrote from a long HAR file has thousands of stages and
    of scenario ``vars``, and a union of those per stage, per phase, made
    validating it quadratic. Any other set operation gives a frozenset."""

    __slots__ = ("_parts",)

    def __init__(self, *parts: AbstractSet[str]) -> None:
        self._parts = parts

    @override
    def __contains__(self, name: object) -> bool:
        return any(name in part for part in self._parts)

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys(name for part in self._parts for name in part))

    @override
    def __len__(self) -> int:
        return len(frozenset().union(*self._parts))

    @override
    def __or__(self, other: AbstractSet[str]) -> "NameUnion":
        return NameUnion(*self._parts, other)

    @classmethod
    @override
    def _from_iterable(cls, iterable: Iterable[str]) -> frozenset[str]:
        return frozenset(iterable)


class Phases(NamedTuple):
    """One name set per phase of one `StageScopes`, in resolution order: the
    names each phase sees (`StageScopes.phases`, which the properties give as
    frozensets), or those of them it layers over the global context
    (`StageScopes.shadows`)."""

    always_run: NameUnion
    pre_iteration: NameUnion
    request: NameUnion
    response: NameUnion


class Phase(IntEnum):
    """A stage's phase, as the index of its names in `Phases`: where a
    stage template renders (`StageTemplate`)."""

    ALWAYS_RUN = 0
    PRE_ITERATION = 1
    REQUEST = 2
    RESPONSE = 3


@dataclass(frozen=True, slots=True)
class StageScopes:
    """Statically-known names visible to one stage, per resolution phase.

    Ingredients are stored separately so consumers can tell *why* a name is
    visible; `shadows` unions them in the order the runtime layers its
    contexts over the global context, `phases` adds the global context
    beneath, and each phase property, a view of `phases`, names its runtime
    twin.

    ``saves`` is the exception: no phase unions it, because a stage's own saves
    become visible step by step, which `response_step_templates` tracks, and
    its ``parallel.stats_as`` only to the stages after it. It remains a
    reporting input (`cli show`, `dataflow.StageFlow`, the first-save index) —
    reading it as in-stage visibility is what produced the bug that split it out.
    """

    scenario_substitutions: frozenset[str]
    scenario_fixtures: frozenset[str]
    stage_fixtures: frozenset[str]
    parametrize_params: frozenset[str]
    stage_substitutions: frozenset[str]
    foreach_params: frozenset[str]
    saves: frozenset[str]
    earlier_saves: frozenset[str]
    skippable_saves: frozenset[str]
    """The ``earlier_saves`` that only stages with a `SkipCause` save: none
    is there when those stages skipped."""
    skip_cause: SkipCause | None
    """This stage's own, if it may skip."""
    never_called: bool
    """pytest never calls this stage, by its own marks or the scenario's, which
    apply to every stage (`marks_skip_cause`): it reads nothing."""
    response_names: frozenset[str] = frozenset({RESPONSE_META_NAME})
    """The names the stage's kind layers over its response steps
    (`response_meta_names`): ``response``, or a connection stage's."""

    @property
    def when_skipped(self) -> "StageScopes":
        """This scope as it is when every earlier stage with a `SkipCause`
        skipped: without `skippable_saves`. A name in a phase's scope here but
        not in the same phase of ``when_skipped`` is defined only when such a
        stage ran."""
        if not self.skippable_saves:
            return self
        return replace(self, earlier_saves=self.earlier_saves - self.skippable_saves, skippable_saves=frozenset())

    @property
    def always_run(self) -> frozenset[str]:
        """``always_run`` and the stage's own substitutions as they resolve.
        Twin: `stage_start_context`."""
        return frozenset(self.phases().always_run)

    @property
    def pre_iteration(self) -> frozenset[str]:
        """``skip_if``, the ``parallel`` config and the ``retry`` config. Twin: `with_stage_substitutions`."""
        return frozenset(self.phases().pre_iteration)

    @property
    def request(self) -> frozenset[str]:
        """Request templates, per iteration. Twin: `iteration_context`."""
        return frozenset(self.phases().request)

    @property
    def response(self) -> frozenset[str]:
        """Response steps as they start, before any of this stage's own saves
        have landed: the request scope plus the ``response`` namespace. Steps
        resolve strictly in order, so each additionally sees PRIOR steps' saves
        (see `response_step_templates`, whose runtime twin is `with_saves`).
        Twin: `response_step_context`, or a connection stage's `connection_step_context`."""
        return frozenset(self.phases().response)

    @property
    def connection_params(self) -> NameUnion:
        """A connection's ``params`` (and ``connect_timeout``), rendered when
        this stage opens it: the scenario's substitutions and fixtures and the
        earlier saves, never the stage's own fixtures, parameters or
        substitutions, which the connection outlives. Twin:
        `carrier.Carrier._params_context`."""
        return self._global_context() | self.scenario_fixtures

    @property
    def scenario_auth(self) -> NameUnion:
        """The scenario's ``auth`` as this stage sends it
        (`sends_scenario_auth`): the scenario's substitutions and fixtures and
        the earlier saves, never the stage's own names, since the stages after
        it send it too. Twin: `shared_context`."""
        return self._global_context() | self.scenario_fixtures

    def shadows(self) -> Phases:
        """Every phase's names layered ABOVE the global context (the scenario
        substitutions and the earlier saves), behind which a same-named
        earlier save is unreadable: the fixtures and parametrize parameters,
        then the stage's substitutions, then the ``foreach`` parameters, then
        the names the stage's kind layers over its response steps
        (`response_names`). Each substitution step's shadows are
        ``always_run``'s, to which prior steps' names add cumulatively (see
        `substitution_step_templates`); each response step's, ``response``'s
        and the prior steps' saves (`response_step_templates`)."""
        always_run = NameUnion(self.scenario_fixtures, self.stage_fixtures, self.parametrize_params)
        pre_iteration = always_run | self.stage_substitutions
        request = pre_iteration | self.foreach_params
        return Phases(always_run, pre_iteration, request, request | self.response_names)

    def phases(self) -> Phases:
        """Every phase's names, the global context under each of `shadows`,
        as `NameUnion`s of the ingredients, not copies: for a check that asks
        for all of them of every stage (see `NameUnion` for why)."""
        global_context = self._global_context()
        return Phases._make(global_context | layers for layers in self.shadows())

    def _global_context(self) -> NameUnion:
        """The names every phase layers its own over: the scenario
        substitutions and the earlier saves. Twin: `base_global_context`, with
        each passed stage's saves layered over it by `with_saves`."""
        return NameUnion(self.scenario_substitutions, self.earlier_saves)


def response_meta_names(stage: Stage) -> frozenset[str]:
    """The names a stage's kind layers over its response steps: an HTTP
    stage's ``response``; a connection stage's ``message``, when it takes one
    (an ``expect`` that is not ``absent``, or an ``open`` without one, whose
    message is what ``connect()`` returned), and ``sent``, when it sends."""
    step = stage.connection
    if step is None:
        return frozenset({RESPONSE_META_NAME})
    names: set[str] = set()
    if (step.expect is not None and not step.expect.absent) or (step.expect is None and step.open):
        names.add(MESSAGE_META_NAME)
    if step.send is not None:
        names.add(SENT_NAME)
    return frozenset(names)


def stage_scopes(scenario: Scenario) -> list[StageScopes]:
    """Per-stage scopes in execution order. ``earlier_saves`` accumulates stage
    by stage, mirroring the runtime commit of saves after a stage passes, and
    ``skippable_saves`` holds those of them no stage without a `SkipCause`
    saves (``skip_if: false`` never skips)."""
    scenario_substitutions = frozenset(substitution_names(scenario.substitutions))
    scenario_fixtures = frozenset(scenario.fixtures)

    scopes: list[StageScopes] = []
    earlier_saves: frozenset[str] = frozenset()
    unskippable_saves: frozenset[str] = frozenset()
    for stage in scenario.stages:
        saves = frozenset(saved_in_stage(stage))
        skip_cause = _stage_skip_cause(stage)
        scopes.append(
            StageScopes(
                scenario_substitutions=scenario_substitutions,
                scenario_fixtures=scenario_fixtures,
                stage_fixtures=frozenset(stage.fixtures),
                parametrize_params=frozenset(parameter_names(stage.parametrize)),
                stage_substitutions=frozenset(substitution_names(stage.substitutions)),
                foreach_params=frozenset(foreach_parameter_names(stage.parallel)),
                saves=saves,
                earlier_saves=earlier_saves,
                skippable_saves=earlier_saves - unskippable_saves,
                skip_cause=skip_cause,
                never_called=(reader := marks_skip_cause([*stage.marks, *scenario.marks])) is not None and reader.never_called,
                response_names=response_meta_names(stage),
            )
        )
        earlier_saves |= saves
        if skip_cause is None:
            unskippable_saves |= saves
    return scopes


class StageTemplate(NamedTuple):
    """Template text one stage renders, and where: an entry of
    `stage_templates`."""

    field: str
    """The stage field it is in, which a finding's location names."""
    phase: Phase | None
    """The phase it renders in: the one whose names it sees
    (`StageScopes.phases`), and whose shadows hide an earlier save from it
    (`StageScopes.shadows`). None for the ``parametrize`` values, which
    resolve at collection, against the scenario substitutions alone."""
    templates: Any
    """What the runtime renders of the field, or of one step of it."""
    extra: frozenset[str]
    """The names it sees besides its phase's: a substitution step, those
    the steps before it define (`substitution_step_templates`); a response
    step, those the steps before it save (`response_step_templates`); a
    connection's ``expect``, ``sent`` when the stage sends
    (`response_meta_names`)."""


def stage_templates(stage: Stage, raw: Mapping[str, Any]) -> Iterator[StageTemplate]:
    """Every template ``stage`` renders (``raw``, its JSON), in resolution
    order, each with its phase (the table this module opens with): its
    ``parametrize`` values, its ``always_run``, each substitution step, its
    ``skip_if``, ``parallel`` and ``retry``, its ``request``, a connection
    step's ``send``, then its ``expect.timeout`` and match object values
    (`connection_step_templates`), and each response step.

    Each is the part of the field the runtime renders, as every check of a
    stage's templates reads it: parametrize values without their ``ids``; a
    substitution step's ``vars`` values and ``functions`` import names,
    never a function's kwargs; a substitutions-save's entries, never its
    ``description``; never a connection step's ``name`` or a match string.
    A substitution step and a response step (a substitutions-save's entry)
    are entries of their own, each seeing what the ones before it define."""
    yield StageTemplate("parametrize", None, _parametrize_rendered_values(raw.get("parametrize")), frozenset())
    yield StageTemplate("always_run", Phase.ALWAYS_RUN, raw.get("always_run"), frozenset())
    for templates, prior_names in substitution_step_templates(raw.get("substitutions")):
        yield StageTemplate("substitutions", Phase.ALWAYS_RUN, templates, prior_names)
    for field in ("skip_if", "parallel", "retry"):
        yield StageTemplate(field, Phase.PRE_ITERATION, raw.get(field), frozenset())
    yield StageTemplate("request", Phase.REQUEST, raw.get("request"), frozenset())
    if stage.connection is not None:
        send, after_send = connection_step_templates(raw.get("connection"))
        yield StageTemplate("connection", Phase.REQUEST, send, frozenset())
        yield StageTemplate("connection", Phase.REQUEST, after_send, response_meta_names(stage) & {SENT_NAME})
    for templates, prior_saves in response_step_templates(stage, raw.get("response")):
        yield StageTemplate("response", Phase.RESPONSE, templates, prior_saves)


# --------------------------------------------------------------------------- #
# Connection lifecycle: which stages may open a connection, and which find it
# closed.
# --------------------------------------------------------------------------- #


def parametrize_instances(params: Parameters | None) -> int | None:
    """How many instances a stage's ``parametrize`` runs it as: the product of
    its steps' value counts, ``1`` without one, or None when a step's values
    are a template, known only once rendered."""
    count = 1
    for param in params or []:
        match param:
            case IndividualParameter(individual=individual):
                values = next(iter(individual.values()))
            case CombinationsParameter(combinations=values):
                pass
            case _:
                return None
        if isinstance(values, str):
            return None
        count *= len(values)
    return count


@dataclass(frozen=True, slots=True)
class ConnectionLifecycle:
    """What the stages do to one connection, as the runtime has it
    (`connection_lifecycles`), by stage index."""

    openers: tuple[int, ...]
    """The stages that may open it, in order: one with ``open: true``, and
    one that may find it never opened (the runtime's implicit open), unless
    it would only close it again."""
    sessions: Mapping[int, frozenset[int]]
    """For each stage using it, the openers before it whose session it may
    use (never itself)."""
    not_open: Mapping[int, frozenset[int]]
    """The stages without ``open: true`` that find it closed whatever ran
    before them, which fails them, each with the stages that may have closed
    it."""


# A connection's state at a point in the chain: never opened, open (by the
# stage at the index), or closed (by the stage at the index).
type _ConnectionState = tuple[Literal["never", "open", "closed"], int]
_NEVER_OPENED: _ConnectionState = ("never", -1)


def _opens_implicitly(step: ConnectionStep) -> bool:
    """Whether the runtime opens a connection never opened for the step: for
    any but one that would only close it again (`ConnectionStep.only_closes`),
    which has nothing to close."""
    return not step.only_closes


def _after_connection_step(state: _ConnectionState, step: ConnectionStep, i: int) -> _ConnectionState:
    """The state stage ``i``'s connection ``step`` leaves, run from ``state``."""
    kind, at = state
    if step.open or (kind == "never" and _opens_implicitly(step)):
        return ("closed", i) if step.close else ("open", i)
    if kind == "open":
        return ("closed", i) if step.close else ("open", at)
    return state  # never opened: nothing to close; closed: the stage fails


def _run_stage(states: frozenset[_ConnectionState], step: ConnectionStep, i: int) -> frozenset[_ConnectionState]:
    """The states stage ``i``'s connection ``step`` leaves, run from each
    of ``states`` (`_after_connection_step`)."""
    return frozenset(_after_connection_step(state, step, i) for state in states)


def connection_lifecycles(scenario: Scenario, scopes: list[StageScopes] | None = None) -> dict[str, ConnectionLifecycle]:
    """Each declared connection's `ConnectionLifecycle`: a walk over the
    stages that name it, tracking every state it may be in, as the carrier
    moves it (`carrier.Carrier._execute_connection_attempt`).

    A stage with ``open: true`` opens it, as does the first stage to find it
    never opened, unless it would only close it again (``close`` without a
    send or an expect: it does nothing then); one that closes it leaves it
    closed, whatever its outcome;
    one that finds it closed without ``open: true`` fails. A stage pytest
    never calls, or whose ``skip_if`` is true, does nothing to it; one with a
    `SkipCause` may do nothing, so it only widens the states (a skippable
    close is a maybe-closed, and a later stage that may find it open is not
    reported). A parametrized stage runs once per instance, the later ones
    from the state the earlier left: with ``close: true`` and no ``open:
    true``, its second instance finds it closed. An ``always_run`` stage is
    walked as any other: after an abort, one whose connection is not open is
    skipped and never connects, and a stage that fails aborts the chain, so
    the walk follows the chain that does not abort, as `stage_scopes` does.
    """
    scopes = scopes if scopes is not None else stage_scopes(scenario)
    lifecycles: dict[str, ConnectionLifecycle] = {}
    for name in scenario.connections:
        states: frozenset[_ConnectionState] = frozenset({_NEVER_OPENED})
        openers: list[int] = []
        sessions: dict[int, frozenset[int]] = {}
        not_open: dict[int, frozenset[int]] = {}
        for i, stage in enumerate(scenario.stages):
            step = stage.connection
            if step is None or step.name != name or scopes[i].never_called or stage.skip_if is True:
                continue

            # Two instances are as many as can differ: the state after the
            # second is the state after the first, run again.
            instances = parametrize_instances(stage.parametrize)
            starts = [states] if instances == 1 else [states, _run_stage(states, step, i)]
            definite = starts if instances is not None else starts[:1]
            seen = frozenset().union(*starts)
            if step.open or (_NEVER_OPENED in seen and _opens_implicitly(step)):
                openers.append(i)
            if not step.open:
                if used := frozenset(at for kind, at in seen if kind == "open" and at != i):
                    sessions[i] = used
                for start in definite:
                    if start and all(kind == "closed" for kind, _ in start):
                        not_open[i] = not_open.get(i, frozenset()) | frozenset(at for _, at in start)
            ran = _run_stage(starts[-1], step, i)
            if instances is None:
                ran |= _run_stage(starts[0], step, i)  # one instance, or more
            states = states | ran if scopes[i].skip_cause is not None else ran
        lifecycles[name] = ConnectionLifecycle(openers=tuple(openers), sessions=sessions, not_open=not_open)
    return lifecycles


def connection_step_templates(raw_connection: Any) -> tuple[Any, Any]:
    """What the runtime renders of a raw connection step: ``(send, the rest)``,
    the rest being ``expect.timeout`` and the values of an object
    ``expect.match``, which render with ``sent`` in scope. The connection's
    ``name`` and a string ``match`` are never rendered, nor a match object's
    keys, which JMESPath evaluates as written."""
    if not isinstance(raw_connection, dict):
        return None, None
    expect = raw_connection.get("expect")
    after_send: list[Any] = []
    if isinstance(expect, dict):
        after_send.append(expect.get("timeout"))
        if isinstance(match := expect.get("match"), dict):
            after_send.append(list(match.values()))
    return raw_connection.get("send"), after_send


def connection_rendered_fields(raw_connection_config: Any) -> list[tuple[str, Any]]:
    """``(field, raw value)`` for what the runtime renders of a raw
    ``connections.<name>`` entry when a stage opens it: its ``params`` and
    ``connect_timeout``, against `StageScopes.connection_params`."""
    if not isinstance(raw_connection_config, dict):
        return []
    return [(field, raw_connection_config[field]) for field in ("params", "connect_timeout") if field in raw_connection_config]


# --------------------------------------------------------------------------- #
# Runtime context builders: the value-level twins of the phases above.
# --------------------------------------------------------------------------- #


def base_global_context(scenario_substitutions: Mapping[str, Any]) -> ChainMap[str, Any]:
    """The pristine global context; saves accumulate on top via `with_saves`."""
    return ChainMap(dict(scenario_substitutions))


def shared_context(global_context: ChainMap[str, Any], fixtures: Mapping[str, Any], reads: frozenset[str]) -> ChainMap[str, Any]:
    """What the scenario's ``client`` or ``auth`` resolves against: each name
    it reads (`shared_reads`) that is defined by now, a fixture before the
    latest save, over the scenario's substitutions. Nothing else is there: a
    name it only calls as a built-in's stays the built-in."""
    values = ChainMap(dict(fixtures), global_context)
    return ChainMap({name: values[name] for name in reads if name in values}, global_context.maps[-1])


def stage_start_context(global_context: ChainMap[str, Any], stage_fixtures: Mapping[str, Any]) -> ChainMap[str, Any]:
    """Fixtures (and parametrize parameters, which pytest injects through the
    same signature) over the global context."""
    return ChainMap(dict(stage_fixtures), global_context)


def with_stage_substitutions(stage_start: ChainMap[str, Any], stage_substitutions: Mapping[str, Any]) -> ChainMap[str, Any]:
    """The stage-local context: what ``skip_if``, the ``parallel`` config and
    the ``retry`` config see, and the base for every iteration (each attempt
    of one starting from it afresh)."""
    return stage_start.new_child(dict(stage_substitutions))


def iteration_context(local_context: ChainMap[str, Any], iteration_params: Mapping[str, Any]) -> ChainMap[str, Any]:
    """Iteration parameters over the stage-local context."""
    return local_context.new_child(dict(iteration_params))


def response_step_context(iteration_ctx: ChainMap[str, Any], response_meta: Any) -> ChainMap[str, Any]:
    """The ``response`` namespace over the iteration context, layered last so a
    user variable cannot shadow it inside response steps."""
    return iteration_ctx.new_child({RESPONSE_META_NAME: response_meta})


def connection_bindings(**values: Any) -> dict[str, Any]:
    """What a connection stage binds over its response steps, by name
    (`MESSAGE_META_NAME`, `SENT_NAME`), each given only when the stage has it:
    a dict as a `VarsNamespace`, so ``{{ message.header.items }}`` reads the
    key, not a dict's method. JMESPath, a body schema and user functions get
    the plain dict instead."""
    return {name: convert_dict_to_namespace(value) for name, value in values.items()}


def connection_step_context(iteration_ctx: ChainMap[str, Any], bindings: Mapping[str, Any]) -> ChainMap[str, Any]:
    """A connection stage's `connection_bindings` over the iteration context,
    layered last, as `response_step_context` layers ``response``."""
    return iteration_ctx.new_child(dict(bindings))


def with_saves(context: ChainMap[str, Any], saves: Mapping[str, Any]) -> ChainMap[str, Any]:
    """Layer saved values over a context; later saves shadow earlier ones. Used
    both within a response and to commit a passed stage's saves."""
    return context.new_child(dict(saves))
