"""What the plugin's hooks do in a run that has scenarios.

Turns the files `plugin` finds into test classes, keeps each scenario's stages
contiguous and ordered, and attaches the HTTP exchange (plus an optional HAR
file, and a parallel stage's stats) to test reports, credentials redacted.

`plugin` loads this module in a run that has scenarios (`start`), and
each ``pytest_*`` function here is called by the hook of that name there: pytest
itself never registers it. The one hook that is registered from here is
`_CallPositions`'s.
"""

import functools
import logging
import os
import sys
import traceback
import types
import warnings
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, override

import httpx
import pytest

from pytest_httpchain.body_schema import ReferenceBounds
from pytest_httpchain.carrier import Carrier, GivenParameter, ItemStart, StageEntry
from pytest_httpchain.chains import (
    CHAIN_KEY,
    apply_xdist_group_nodeids,
    call_positions,
    carrier_class,
    chain_args,
    number_direct_params,
    param_scopes,
    regroup_carrier_items,
    scenario_nodeid,
    stage_index,
    warn_on_params_varying_across_stages,
    warn_on_split_chains,
)
from pytest_httpchain.constants import ADDED_BY_WORKER, ConfigOptions
from pytest_httpchain.factory import create_test_class
from pytest_httpchain.har_writer import write_har_file
from pytest_httpchain.models import Scenario
from pytest_httpchain.parallel_stats import ParallelStats
from pytest_httpchain.redaction import NO_REDACTION, Redaction
from pytest_httpchain.report_formatter import format_connection_exchange, format_curl, format_request, format_response
from pytest_httpchain.selection import ENTRY, SELECTION, Selection, summary_lines
from pytest_httpchain.templates import get_max_comprehension_length, set_max_comprehension_length
from pytest_httpchain.utils import INTERRUPTS, describe_exception, make_marker, xdist_group_names
from pytest_httpchain.validation import check_scenario, load_with_diagnostics
from pytest_httpchain.warnings import ScenarioValidationWarning

logger = logging.getLogger(__name__)

# The cap found by `start`, restored by `stop`: the setting writes a
# process-wide simpleeval global, which an in-process pytester run (or any nested
# pytest session) must not leak to the enclosing process.
_PREVIOUS_MAX_COMPREHENSION_LENGTH: pytest.StashKey[int] = pytest.StashKey()

# The httpchain_redact_* rules, for the report sections and the failure messages
# (through the carrier), and what the HAR export applies: the same rules under
# httpchain_har_redact, none otherwise.
_REDACTION: pytest.StashKey[Redaction] = pytest.StashKey()
_HAR_REDACTION: pytest.StashKey[Redaction] = pytest.StashKey()


def start(config: pytest.Config, redaction: Redaction) -> None:
    """The run has a scenario, the first one. Its settings are good:
    `plugin.pytest_configure` has checked them."""
    config.stash[_REDACTION] = redaction
    config.stash[_HAR_REDACTION] = redaction if config.getini(ConfigOptions.HAR_REDACT) else NO_REDACTION
    if config.getini(ConfigOptions.COMPLETE_CHAINS):
        config.stash[SELECTION] = Selection(config)
    config.stash[_PREVIOUS_MAX_COMPREHENSION_LENGTH] = get_max_comprehension_length()
    set_max_comprehension_length(config.getini(ConfigOptions.MAX_COMPREHENSION_LENGTH))


def stop(config: pytest.Config) -> None:
    """The run that called `start` is over."""
    set_max_comprehension_length(config.stash[_PREVIOUS_MAX_COMPREHENSION_LENGTH])


def _dist_mode(config: pytest.Config) -> str:
    """The pytest-xdist ``--dist`` mode of this run: "no" without xdist, and
    when it distributes nothing, as xdist decides it, by its workers (``tx``,
    which ``-n`` sets): a mode in `addopts` says nothing of a run without ``-n``.
    Nor does one under ``--collect-only``, for which xdist starts no worker.

    Inside a worker the real mode is only visible via workerinput, seeded by
    `pytest_configure_node`.
    """
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        return workerinput.get("httpchain_dist", "no")
    distributes = config.getoption("tx", default=None) and not config.getoption("collectonly", default=False)
    return config.getoption("dist", default="no") if distributes else "no"


# Collection order, recorded before any sorter runs: the regroup tiebreaker.
# Keyed by id(item), not the item: up to pytest 9.1 an item hashes its `_nodeid`,
# which an xdist loadgroup worker rewrites between recording and lookup.
_ORIGINAL_POSITIONS: pytest.StashKey[dict[int, int]] = pytest.StashKey()

# Connection cleanup is registered once per registry on the class node, and
# once per live parent fixture instance. Keep the cached-result object itself:
# its identity changes when pytest replaces a parametrized fixture.
_REGISTERED_CONNECTIONS: pytest.StashKey[object] = pytest.StashKey()
_CONNECTION_PARENT_FINALIZERS: pytest.StashKey[dict[object, tuple[object, object]]] = pytest.StashKey()
# A cleanup interrupt must leave pytest's native finalizer stack intact. Raise
# it only after the surrounding setup/teardown hook has finished draining it.
_CONNECTION_CLEANUP_INTERRUPT: pytest.StashKey[BaseException] = pytest.StashKey()

# The scenario item set up last in the run, and what it started from. In the
# config's stash, one for all scenarios: it outlives the class teardown a rerun
# plugin may put between two attempts, and holds one item's saves at most.
_LAST_ITEM: pytest.StashKey[tuple[pytest.Item, ItemStart]] = pytest.StashKey()

# `chain_args` over each scenario class's every stage, recorded by `JsonClass`
# before any selection narrows them: which fixtures every stage requests is a
# property of the scenario, so dropping the stages without one must not split
# the rest.
_SCENARIO_CHAIN_ARGS: pytest.StashKey[dict[type[Carrier], frozenset[str]]] = pytest.StashKey()

# A scenario's resolved data, on its class node, for `Selection` to read its
# data flow from.
_SCENARIO_DATA: pytest.StashKey[dict[str, Any]] = pytest.StashKey()


def _reject_ids_splitting_loadscope(items: list[pytest.Item]) -> None:
    """Fail collection when a ``::`` in a stage's test id would make
    ``--dist loadscope`` run that stage apart from its scenario.

    loadscope schedules a test by its node id up to the last ``::``, which for
    a stage is meant to be the scenario class. A stage name cannot add one
    (HTTPCHAIN032), but the id in brackets can: a stage's parametrize id, from
    ``ids`` or from a value such as ``"::1"``, or a fixture param's, from the
    fixture's ``ids`` or ``params``. The stage would then run on any worker,
    without the saves of the stages before it. pytest itself handles such an
    id, so only this mode rejects it, and, as for the modes
    `_reject_chain_splitting_dist_mode` does, only where there is a chain to split.
    """
    split = [item for item in items if "::" in item.name]
    cls = carrier_class(split[0]) if split else None
    if cls is None or cls.scenario is None or len(cls.scenario.stages) <= 1:
        return
    raise pytest.Collector.CollectError(
        f"pytest-xdist --dist loadscope would run {[item.name for item in split]} apart from the rest of scenario '{scenario_nodeid(split[0])}': "
        f"loadscope groups tests by node id up to the last '::', and these test ids contain '::' "
        f"(from a stage's parametrize step, or from a fixture's params). "
        f"Give that parametrize step or fixture explicit ids without '::', or use --dist loadfile or loadgroup."
    )


def _place_in_scenario_file(item: pytest.Item) -> None:
    """Have ``item`` report its scenario file as where it is.

    pytest asks an item where it is (``reportinfo``) for ``item.location``:
    the file a ``-vv`` line adds after ``<-``, a JUnit testcase's ``file`` and
    ``line``, where a skip mark skipped the test. A Python test is where its
    function is, which for every stage is the one `factory` makes each stage
    method of. A stage is in its scenario file, on no line of it, as the
    loader keeps no positions: 0, which pytest's own example of a non-Python
    test reports. The name, which heads a failure, stays the one pytest made.

    A warning raised on the item (``item.warn``: pytest's ``record_property``
    under ``--junitxml``, a fixture's ``request.node.warn``) pytest puts on
    the line after the item's, taken for a real one, and its warnings summary
    quotes that line of the file. So it is raised here, in the file as pytest
    names it and on no line of it, as a scenario's validation warnings are
    (`collect_scenario`): the first line may be the whole file. Where a
    filter makes it an error, the report ends on the line that raised it on
    the item, as it does under pytest's own ``warn``.

    Both set on the item, as pytest makes a class's items itself, of its own
    class. The scenario's class and its file raise theirs the same
    (`JsonClass.warn`, `plugin.JsonModule.warn`), by the file's whole path,
    as pytest names a Python test's class or module.
    """
    python_reportinfo, python_warn = item.reportinfo, item.warn

    def reportinfo() -> tuple[os.PathLike[str] | str, int | None, str]:
        return item.path, 0, python_reportinfo()[2]

    def warn(warning: Warning) -> None:
        __tracebackhide__ = True
        if not isinstance(warning, Warning):
            return python_warn(warning)  # pytest's to refuse, in its words
        warnings.warn_explicit(warning, category=None, filename=item.location[0], lineno=0)

    item.reportinfo = reportinfo
    item.warn = warn


class _CallPositions:
    """A plugin that reads where each call of a scenario's stages stands in
    its ``parametrize`` calls (`chains.call_positions`): once every plugin's
    ``pytest_generate_tests`` hook has made the calls, and before pytest
    numbers anew the values given in place of a fixture, which it does as soon
    as the hooks return.

    `JsonClass` has it registered while pytest makes the scenario's items, and
    no longer. Registered last, it is the outermost of the wrappers, and reads
    what a conftest's gives a stage after its own ``yield``. And a Python
    test's hooks are called without it: a wrapper they are called in is in the
    traceback of their errors, where ``--tb=native`` shows it, hidden or not.
    """

    def __init__(self) -> None:
        self.recorded: list[tuple[object, dict[str, int]]] = []

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_generate_tests(self, metafunc: pytest.Metafunc) -> Generator[None, Any, Any]:
        __tracebackhide__ = True  # It is no call on the way to another hook's error.
        result = yield
        self.recorded += call_positions(metafunc)
        return result


class JsonClass(pytest.Class):
    """Collector for a scenario's generated test class.

    It is the one place that sees every stage of the scenario: a selection
    narrows them only afterwards, ``-k``, ``-m``, ``--deselect`` and ``--lf``
    at ``pytest_collection_modifyitems``, and a node id on the command line
    (how an IDE runs one test) when the session matches the class's items to
    it. So the fixtures that split the scenario into chains are recorded here,
    for `regroup_carrier_items`, and all its items, for `Selection` to put back
    those a picked stage needs; and every stage's test id is checked here.
    Each item is given its place here too (`_place_in_scenario_file`), before
    pytest first asks for it, and which parameter set it has, which pytest's
    own index does not say of a value given in place of a fixture
    (`number_direct_params`): where its call stood in each ``parametrize``
    call when the stage's ``pytest_generate_tests`` hooks had run
    (`_CallPositions`).
    """

    @override
    def collect(self) -> Iterable[pytest.Item | pytest.Collector]:
        positions = _CallPositions()
        self.config.pluginmanager.register(positions)
        try:
            collected = list(super().collect())
        finally:
            self.config.pluginmanager.unregister(positions)
        items = [node for node in collected if isinstance(node, pytest.Item)]
        for item in items:
            _place_in_scenario_file(item)
        number_direct_params(items, positions.recorded)
        positions.recorded.clear()  # pytest keeps every plugin that was ever registered.
        if _dist_mode(self.config) == "loadscope":
            _reject_ids_splitting_loadscope(items)
        split_by = chain_args(items)
        self.config.stash.setdefault(_SCENARIO_CHAIN_ARGS, {}).update(split_by)
        for cls, names in split_by.items():
            warn_on_params_varying_across_stages(cls, items, names, self.nodeid)
            if (selection := self.config.stash.get(SELECTION, None)) is not None:
                selection.record(items, self.stash[_SCENARIO_DATA], names)
        return collected

    @override
    def warn(self, warning: Warning) -> None:
        """Raise a warning on the scenario's class (a class-scoped fixture's
        ``request.node.warn``) in the scenario file, on no line of it, as
        its file's node does (`plugin.JsonModule.warn`). pytest raises it
        where the class is made, which for every scenario is the plugin's
        `factory`."""
        __tracebackhide__ = True
        if not isinstance(warning, Warning):
            return super().warn(warning)  # pytest's to refuse, in its words
        warnings.warn_explicit(warning, category=None, filename=str(self.path), lineno=0)


def _reject_chain_splitting_dist_mode(config: pytest.Config, scenario: Scenario, path: Path) -> None:
    """Fail collection when pytest-xdist would scatter a stage chain.

    Modes that distribute tests individually would break a multi-stage
    chain silently: no in-worker ordering can reunite a scattered chain.
    Class-preserving modes are fine, and single-stage scenarios have no
    chain to break. The message names the scenario's file, ``path``: xdist
    reports a collection error once for each text, whichever file it is of.
    """
    if len(scenario.stages) <= 1:
        return
    dist_mode = _dist_mode(config)
    if dist_mode in {"load", "each", "worksteal"}:
        raise pytest.Collector.CollectError(
            f"pytest-httpchain scenarios cannot run under pytest-xdist --dist={dist_mode}: "
            f"a multi-stage scenario's stages must run in order on a single worker, and {path} has {len(scenario.stages)} stages. "
            f"Use --dist loadscope, loadfile, or loadgroup (scenario classes are grouped automatically), "
            f"or deselect scenario files when running with -n."
        )


def collect_scenario(module: pytest.Module) -> Iterator[JsonClass]:
    """Load, validate and turn the scenario file ``module`` stands for into a
    test class. Execution belongs to `Carrier`, under pytest's runner."""
    ref_parent_traversal_depth = module.config.getini(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH)

    # Load failures arrive as coded diagnostics, the same ones `validate`
    # reports, and go through the one partition below — so a broken file is
    # described identically by the CLI and by collection.
    loaded, diagnostics = load_with_diagnostics(
        module.path,
        root_path=Path(module.config.rootpath),
        ref_parent_traversal_depth=ref_parent_traversal_depth,
    )
    if loaded is not None:
        scenario, test_data = loaded
        _reject_chain_splitting_dist_mode(module.config, scenario, module.path)
        diagnostics += check_scenario(scenario, test_data)

    for diagnostic in diagnostics:
        if diagnostic.severity == "warning":
            # Raised in the scenario file, as far as pytest's warnings summary
            # can tell. On no line of it, as a diagnostic has no position:
            # pytest then quotes none, where line 1 may be the whole file.
            warnings.warn_explicit(ScenarioValidationWarning(f"{module.path}: [{diagnostic.code}] {diagnostic.message}"), ScenarioValidationWarning, str(module.path), 0)
    error_diagnostics = [d for d in diagnostics if d.severity == "error"]
    if error_diagnostics:
        detail = "\n".join(f"  - [{d.code}] {d.message}" for d in error_diagnostics)
        raise pytest.Collector.CollectError(f"Invalid test scenario in {module.path}:\n{detail}")
    assert loaded is not None, "a failed load always yields at least one error diagnostic"

    max_parallel_iterations = module.config.getini(ConfigOptions.MAX_PARALLEL_ITERATIONS)
    try:
        CarrierClass = create_test_class(
            scenario,
            module.name,
            max_parallel_iterations=max_parallel_iterations,
            scenario_dir=module.path.parent,
            # The bounds the scenario's $include was held to, for its body
            # schemas' references (body_schema).
            ref_bounds=ReferenceBounds(Path(module.config.rootpath), ref_parent_traversal_depth),
            # Retaining every iteration's exchange costs memory, so it is
            # done only when the HAR output that consumes them is on.
            record_all_exchanges=bool(module.config.getoption("httpchain_output_dir")),
            redaction=module.config.stash[_REDACTION],
        )
    except Exception as e:
        raise pytest.Collector.CollectError(f"Cannot build test class for {module.path}: {e}") from None
    module.obj = types.ModuleType("generated")
    setattr(module.obj, module.name, CarrierClass)
    json_class = JsonClass.from_parent(
        module,
        path=module.path,
        name=module.name,
    )
    # Not left to pytest, which reads it off the module as it is needed: a
    # file collected twice (--keep-duplicates) has another class each time.
    json_class.obj = CarrierClass
    json_class.stash[_SCENARIO_DATA] = test_data

    markers = []
    for mark_str in scenario.marks:
        try:
            markers.append(make_marker(mark_str))
        except Exception as e:
            raise pytest.Collector.CollectError(f"Invalid marker '{mark_str}' in {module.path}: {e}") from None

    # Keeps the scenario's stages on one worker under --dist loadgroup. A
    # group the scenario declares does that too, as every stage inherits it,
    # and is left alone: xdist joins every group on a test into one name, so
    # adding this one would give each scenario sharing it a group of its own.
    # xdist reads a group back as the text after the node id's last '@', and
    # not at all when a ']' follows that '@', so neither is kept in the name
    # (the validator rejects a declared name xdist cannot read, HTTPCHAIN033).
    # Guarded: without xdist the marker fails --strict-markers.
    if module.config.pluginmanager.hasplugin("xdist") and not xdist_group_names(markers):
        json_class.add_marker(pytest.mark.xdist_group(name=module.nodeid.replace("@", "_").replace("]", "_")))

    for marker in markers:
        json_class.add_marker(marker)

    yield json_class


def pytest_itemcollected(item: pytest.Item) -> None:
    if (selection := item.config.stash.get(SELECTION, None)) is not None:
        selection.collected(item)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> Generator[None, Any, Any]:
    """Enforce chain contiguity after the non-wrapper sorters have run.

    Pre-yield the items are still in collection order, which is recorded as the
    tiebreaker; post-yield runs after pytest-order, pytest-randomly and friends.
    Sorters written as tryfirst wrappers finish even later — `pytest_collection_finish`
    catches those. Post-yield is also after an xdist worker has written its
    loadgroup nodeid suffix, which `apply_xdist_group_nodeids` needs. For those
    other hooks alone, a scenario of which a node id picked some stages is
    shown whole (`Selection.show_left_out`).
    """
    config.stash[_ORIGINAL_POSITIONS] = {id(item): i for i, item in enumerate(items)}
    selection = config.stash.get(SELECTION, None)
    if selection is not None:
        selection.show_left_out(items)
    result = yield
    if selection is not None:
        selection.narrowed(items)
    apply_xdist_group_nodeids(items)
    regroup_carrier_items(items, config.stash[_ORIGINAL_POSITIONS], config.stash.get(_SCENARIO_CHAIN_ARGS, None))
    return result


def pytest_collection_finish(session: pytest.Session) -> None:
    """Re-enforce chain contiguity after every sorter, including tryfirst
    wrappers (``--ff``, ``--order-after-ff``), and after every selection, the
    last being ``--lf``'s, put back what the picked stages need.
    """
    stash = session.config.stash
    positions = stash.get(_ORIGINAL_POSITIONS, {})
    selection = stash.get(SELECTION, None)
    if selection is not None:
        selection.complete(session.items)
        if selection.added:
            positions = selection.positions
            if (output := _worker_output(session.config)) is not None:
                output[ADDED_BY_WORKER] = summary_lines(selection.summary(), session.config.get_verbosity())
    regroup_carrier_items(session.items, positions, stash.get(_SCENARIO_CHAIN_ARGS, None))
    if selection is not None:
        selection.warn_on_left_out()
    else:
        warn_on_split_chains(session.items)


def pytest_report_collectionfinish(config: pytest.Config) -> list[str]:
    """Say which stages were added to the run."""
    selection = config.stash.get(SELECTION, None)
    return summary_lines(selection.summary(), config.get_verbosity()) if selection is not None else []


def _worker_output(config: pytest.Config) -> dict[str, Any] | None:
    """What an xdist worker sends the controller as it finishes, or None."""
    return getattr(config, "workeroutput", None)


def pytest_runtest_setup(item: pytest.Item) -> Generator[None, Any, Any]:
    """Start a scenario's next chain from fresh state, after the previous
    chain's last report (which may have aborted it). An item set up again,
    right after itself, is a rerun plugin's next attempt at it, which starts
    from what the first one did. After fixtures are set up, register connection
    cleanup ahead of their exits."""
    __tracebackhide__ = True  # `plugin`'s hook stands for both.
    cls = carrier_class(item)
    if cls is not None:
        cls.begin_chain(item.stash.get(CHAIN_KEY, ()))
        # The item itself, not its node id: pytest gives neighbours of a stage
        # parametrized twice the same one.
        last = item.config.stash.get(_LAST_ITEM, None)
        if last is not None and last[0] is item:
            cls.restart_item(last[1])
        else:
            item.config.stash[_LAST_ITEM] = (item, cls.start_item())
        cls.fixture_scopes = _fixture_scopes(item)
        cls.given_parameters = _given_parameters(item)
        cls.entry = item.stash.get(ENTRY, StageEntry())
        # A stage marked xfail is reported failed when it passes (strict).
        cls.snapshot_passed_exchanges = _passed_sections_shown(item.config) or item.get_closest_marker("xfail") is not None
    try:
        yield
    finally:
        if (interrupt := _take_connection_cleanup_interrupt(item.config)) is not None:
            raise interrupt
    if cls is not None:
        cls.fixture_setups = _fixture_setups(item)
        _register_connection_finalizers(item, cls)


def pytest_runtest_teardown(item: pytest.Item) -> Generator[None, Any, Any]:
    __tracebackhide__ = True  # as in `pytest_runtest_setup`
    try:
        yield
    finally:
        if (interrupt := _take_connection_cleanup_interrupt(item.config)) is not None:
            raise interrupt


def pytest_sessionfinish(session: pytest.Session) -> Generator[None, Any, Any]:
    try:
        yield
    finally:
        interrupt = _take_connection_cleanup_interrupt(session.config)
        if isinstance(interrupt, pytest.exit.Exception):
            raise interrupt
        if interrupt is not None:
            # pytest catches exit() during sessionfinish; raw interrupts there
            # would bypass its unconfiguration.
            code = interrupt.code if isinstance(interrupt, SystemExit) else pytest.ExitCode.INTERRUPTED
            returncode = code if isinstance(code, int) else 0 if code is None else 1
            pytest.exit(describe_exception(interrupt), returncode=returncode)


def _take_connection_cleanup_interrupt(config: pytest.Config) -> BaseException | None:
    interrupt = config.stash.get(_CONNECTION_CLEANUP_INTERRUPT, None)
    if interrupt is not None:
        del config.stash[_CONNECTION_CLEANUP_INTERRUPT]
    return interrupt


def _register_connection_finalizers(item: pytest.Item, cls: type[Carrier]) -> None:
    """Close the chain's sessions before their fixture parents finish.

    A late class finalizer runs before class fixtures' finalizers. A parent
    fixture can also be replaced during setup, without leaving the class,
    so its own finalizer closes connections before its resource or pool.
    Capture the registry: callbacks from an earlier parameter chain must
    never close the next chain's sessions. Closing leaves report state for
    the ordinary class teardown to reset.
    """
    class_node = item.getparent(pytest.Class)
    if class_node is None:
        return
    registry = cls.connections
    config = item.config

    def close_connections() -> None:
        try:
            registry.close_all()
        except INTERRUPTS as interrupt:
            config.stash.setdefault(_CONNECTION_CLEANUP_INTERRUPT, interrupt)

    if class_node.stash.get(_REGISTERED_CONNECTIONS, None) is not registry:
        class_node.addfinalizer(close_connections)
        class_node.stash[_REGISTERED_CONNECTIONS] = registry

    definitions = _active_fixtures(item)
    registered = class_node.stash.setdefault(_CONNECTION_PARENT_FINALIZERS, {})
    for name in cls.scenario.fixtures if cls.scenario is not None else ():
        if cls.fixture_scopes.get(name) not in {"class", "module", "package", "session"}:
            continue
        definition = definitions.get(name)
        if definition is None:
            continue
        cached_result = getattr(definition, "cached_result", None)
        if cached_result is None:
            continue
        previous = registered.get(definition)
        if previous is None or previous[0] is not registry or previous[1] is not cached_result:

            def before_parent_finish(definition=definition, cached_result=cached_result, registry=registry) -> None:
                current = registered.get(definition)
                if current is not None and current[0] is registry and current[1] is cached_result:
                    del registered[definition]
                close_connections()

            definition.addfinalizer(before_parent_finish)
            registered[definition] = (registry, cached_result)


def _active_fixtures(item: pytest.Item) -> Mapping[str, Any]:
    """The definition behind each fixture ``item`` was set up with, by name.
    pytest keeps them on the item's request, which is not public API: without
    them there are none."""
    definitions = getattr(getattr(item, "_request", None), "_fixture_defs", None)
    return definitions if isinstance(definitions, Mapping) else {}


def _fixture_setups(item: pytest.Item) -> dict[str, object]:
    """Which set-up of each fixture ``item`` has, by name: the result pytest
    keeps for it until its teardown, and replaces when it sets the fixture up
    again. Only its identity counts, as the value may be the same object."""
    return {name: result for name, definition in _active_fixtures(item).items() if (result := getattr(definition, "cached_result", None)) is not None}


def _fixture_scopes(item: pytest.Item) -> dict[str, str]:
    """Each fixture ``item`` requests, by name, with its effective scope:
    a connection's params must read none narrower than the class
    (`Carrier._open_connection`). An indirect parametrize's scope overrides
    the fixture definition's, as pytest records on the callspec
    (`param_scopes`). pytest keeps the definitions on the item's fixture info,
    which is not public API: without it, no scope is known and nothing is
    checked."""
    definitions = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", None)
    if not isinstance(definitions, Mapping):
        return {}
    return {name: str(defs[-1].scope) for name, defs in definitions.items() if defs} | param_scopes(item)


def _given_parameters(item: pytest.Item) -> dict[str, GivenParameter]:
    """The names ``item`` has a value for from a ``parametrize`` mark, its own
    or the scenario's, or from a ``pytest_generate_tests`` hook. A fixture's
    own ``params`` are none of them, though pytest's callspec does not tell
    them apart. Nor is it public which fixture a name is: where pytest keeps
    that elsewhere, `GivenParameter.fixture_scope` is not known."""
    marked: set[str] = set()
    for mark in item.iter_markers("parametrize"):
        argnames = mark.args[0] if mark.args else mark.kwargs["argnames"]
        marked.update(name.strip() for name in argnames.split(",")) if isinstance(argnames, str) else marked.update(argnames)
    used = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", {})
    given: dict[str, GivenParameter] = {}
    for name in marked.union(getattr(getattr(item, "callspec", None), "params", ())):
        definitions = used.get(name) or ()
        if name not in marked and any(definition.params is not None for definition in definitions):
            continue
        # Of a value given in its place pytest has a definition too.
        fixture = _visible_fixture(item, name)
        indirect = fixture is not None and any(definition is fixture for definition in definitions)
        given[name] = GivenParameter(name in marked, indirect, None if fixture is None else str(fixture.scope))
    return given


def _visible_fixture(item: pytest.Item, name: str) -> Any:
    """The definition of the fixture ``item`` would get for ``name``, or None."""
    try:
        found = item.session._fixturemanager.getfixturedefs(name, item)
    except (AttributeError, TypeError):
        return None
    return found[-1] if found else None


def _sections_will_be_shown(config: pytest.Config, report: pytest.TestReport) -> bool:
    """Whether pytest will actually print this report's sections.

    Formatting an exchange re-parses and re-serializes its whole body, which on a
    suite of passing stages nobody ever reads: the terminal renders sections from
    the FAILURES block, from the PASSES block only under -rP/-rA, and from the
    XFAILURES block, which holds the expected failures alone, only under
    --xfail-tb. An xdist worker unregisters the terminal reporter and ships its
    sections to the controller, which does the rendering — so there, yes.
    """
    # As pytest's skipping plugin tells an expected failure: its report is
    # `skipped`, and has the reason.
    xfailed = report.skipped and hasattr(report, "wasxfail")
    return report.failed or _passed_sections_shown(config) or (xfailed and bool(config.option.xfail_tb))


def _passed_sections_shown(config: pytest.Config) -> bool:
    """Whether pytest prints the sections of a report that passed (see
    `_sections_will_be_shown`): a connection stage that passes then takes its
    full snapshot (`Carrier.snapshot_passed_exchanges`)."""
    terminal_reporter = config.pluginmanager.get_plugin("terminalreporter")
    if terminal_reporter is None:
        return True
    return terminal_reporter.hasopt("P")


def _earlier_hops(history: list[httpx.Response]) -> str:
    """`` (after ...)`` for the report of a response others came before, which
    httpx keeps in one history: the redirects followed, and the responses an
    auth flow answered by sending the request again (a digest challenge's
    401), which are not redirects."""
    redirects = sum(1 for hop in history if hop.is_redirect)
    counts = ((redirects, "redirect"), (len(history) - redirects, "auth exchange"))
    hops = [f"{count} {noun}{'s' if count != 1 else ''}" for count, noun in counts if count]
    return f" (after {' and '.join(hops)})" if hops else ""


def _shown_exchange_suffix(cls: type[Carrier], failed: bool) -> str:
    """What the titles of a stage's exchange sections add to say which
    exchange they show, nothing for a stage's only one: which of a parallel
    stage's iterations, which attempt of a retried stage, and the responses
    httpx got before the one shown (`_earlier_hops`). ``failed`` is the
    report's outcome."""
    # A parallel stage runs many exchanges but shows one; say so rather
    # than presenting it as the stage's only exchange. A failure that
    # never recorded a request (template error, rate-limit timeout)
    # shows the last COMPLETED iteration, which must not be labeled as
    # the failing one. Likewise a retried stage shows its last attempt,
    # the others being in the HAR output.
    details: list[str] = []
    if cls.last_iterations_attempted > 1:
        if cls.last_shown_exchange_is_failed:
            shown = "failing"
        elif failed:
            shown = "last completed"
        else:
            shown = "last"
        details.append(f"{shown} of {cls.last_iterations_attempted} parallel iterations")
    if (attempt := cls.last_shown_attempt) is not None:
        details.append(f"attempt {attempt[0]} of {attempt[1]}")
    suffix = f" ({', '.join(details)})" if details else ""

    # The shown request is the final hop's, which may differ from what
    # the stage authored; the full chain is in the HAR output.
    if cls.last_response is not None:
        suffix += _earlier_hops(cls.last_response.history)
    return suffix


def _format_section[T](what: str, formatter: Callable[[T], str], exchange: T) -> str:
    """A report section body. Reporting must never break the report, so a
    formatter failure becomes the section's text."""
    try:
        return formatter(exchange)
    except Exception as e:
        return f"<Error formatting {what}: {e}>"


# What stands between a stage and the user function it calls: the plugin, and
# what it calls the function through (httpx an auth, simpleeval one a template
# calls, the standard library a context manager or a parallel stage's worker).
# All it depends on, as a timeout may end a stage anywhere.
_CALLERS = frozenset(
    {
        *sys.stdlib_module_names,
        *("httpx", "httpcore", "h11", "h2", "simpleeval", "pyrate_limiter", "jmespath", "jsonschema", "jsonschema_specifications", "referencing"),
        *("pydantic", "msgpack", "graphql", "deepmerge", "attr", "attrs", "typer", "iniconfig", "pytest", "_pytest", "py"),
        __package__,
    }
)


def _package(frame: types.FrameType) -> str:
    # str(): code run by exec() may name its module anything.
    return str(frame.f_globals.get("__name__", "")).partition(".")[0]


def _users_first(frames: list[types.FrameType]) -> int | None:
    """Where in a traceback the user function that a stage called starts: its
    length when there is none, None when no stage is in it. Looked for from the
    stage on: a hook of the user's own may be around it."""
    stage = next((i for i, frame in enumerate(frames) if frame.f_globals.get("__name__") == Carrier.__module__), None)
    if stage is None:
        return None
    return next((i for i in range(stage, len(frames)) if _package(frames[i]) not in _CALLERS), len(frames))


def _earlier_exceptions(e: BaseException) -> Iterator[BaseException]:
    """Those pytest prints before ``e``: what caused it, or what was being
    handled when it was raised, and so on."""
    seen = {id(e)}
    while True:
        earlier = e.__cause__ if e.__cause__ is not None or e.__suppress_context__ else e.__context__
        if earlier is None or id(earlier) in seen:
            return
        seen.add(id(earlier))
        yield (e := earlier)


def _start_at_the_users_function(excinfo: pytest.ExceptionInfo[BaseException]) -> None:
    """Have pytest report the user function that ended a stage without what
    called it (`_CALLERS`): it prints the arguments of the first function it
    shows, which would be the stage's fixtures, a token included, or the body
    and headers httpx sends. The same for the exceptions before that one.
    Where there is no user function to show, as pytest.fail() or sys.exit() is
    called itself, or it asks pytest to hide it, the line that called it is all
    there is, without arguments.

    A failure of the plugin's own making has no traceback to print. Any other
    exception that gets here is the plugin's mistake, and its functions are
    what to report."""
    outcome = excinfo.value
    if not isinstance(outcome, SystemExit) and not (isinstance(outcome, pytest.fail.Exception) and outcome.pytrace):
        return
    for earlier in _earlier_exceptions(outcome):
        called = earlier.__traceback__
        for _ in range(_users_first([frame for frame, _ in traceback.walk_tb(called)]) or 0):
            assert called is not None, "walk_tb() went that far"
            called = called.tb_next
        earlier.__traceback__ = called
    entries = list(excinfo.traceback)
    first = _users_first([entry.frame.raw for entry in entries])
    if first is None:
        return
    shown = [entry for entry in entries[first:] if _package(entry.frame.raw) != __package__]
    if all(entry.ishidden(excinfo) for entry in shown):
        calls = [entry for entry in entries[:first] if _package(entry.frame.raw) != "_pytest" and not entry.ishidden(excinfo)]
        shown = [calls[-1].with_repr_style("short")]
    excinfo.traceback = type(excinfo.traceback)(shown)


# Where the plugin's own code is: a skip that pytest reports there, the plugin
# raised.
_PLUGIN_DIR = Path(__file__).parent


def _skipped_where_the_stage_is(item: pytest.Item, report: pytest.TestReport) -> None:
    """Report a skip of the plugin's own where the stage is.

    pytest reports a skip at the line that raised it, and ``-rs`` folds the
    skipped tests by that: for a stage the plugin skips (a stopped chain, a
    ``skip_if``), a line of `carrier`, the same for every scenario. It is the
    stage that is skipped, so the report says where that is, as pytest has it
    for a test its skip mark skipped: the line after the item's, which counts
    from 0. A skip that user code raised stays on the line that called
    ``pytest.skip()``.
    """
    skip = report.longrepr
    if report.skipped and isinstance(skip, tuple) and Path(skip[0]).is_relative_to(_PLUGIN_DIR):
        path, line = item.reportinfo()[:2]
        report.longrepr = (os.fspath(path), (line or 0) + 1, skip[2])


def abort_reported(config: pytest.Config, report: pytest.TestReport) -> None:
    """Abort a chain for a failure only the logged report tells of.

    `pytest_runtest_makereport` aborts it for every attempt pytest reports on,
    and a rerun plugin's next attempt undoes that (`Carrier.restart_item`).
    pytest-retry makes its later attempts inside a `makereport` wrapper of its
    own, without calling the hook, so where that wrapper is the outer one
    (which of the two is depends on the order the plugins load in) nothing
    said that the last attempt failed too, and the chain ran on.
    """
    last = config.stash.get(_LAST_ITEM, None)
    if last is None or not report.failed or report.nodeid != last[0].nodeid:
        return
    if (cls := carrier_class(last[0])) is not None:
        cls.abort(stage_index(last[0]))


def before_stepwise(config: pytest.Config, report: pytest.TestReport) -> None:
    if (selection := config.stash.get(SELECTION, None)) is not None:
        selection.before_stepwise(report)


def before_split(config: pytest.Config, items: list[pytest.Item]) -> None:
    if (selection := config.stash.get(SELECTION, None)) is not None:
        selection.hide(items)


def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]) -> Generator[None, Any, Any]:
    cls = carrier_class(item)
    if call.when == "call" and cls is not None and call.excinfo is not None and not item.config.getoption("fulltrace", False):
        _start_at_the_users_function(call.excinfo)
    report: pytest.TestReport = yield

    if call.when == "call" and cls is not None:
        # An initialization failure breaks the whole scenario and must stay
        # red, so undo the xfail conversion pytest's skipping plugin already
        # applied (this wrapper is outermost, so every consumer sees the
        # flip). `wasxfail` holds a reason string: presence is the signal.
        # Only on the stage that ran it: a later one was stopped by it.
        if cls._init_failed is not None and item.config.stash[_LAST_ITEM][1].init_failed is None and report.skipped and hasattr(report, "wasxfail"):
            report.outcome = "failed"
            del report.wasxfail

        if _sections_will_be_shown(item.config, report):
            suffix = _shown_exchange_suffix(cls, report.failed)
            redaction = item.config.stash[_REDACTION]
            # A parallel stage's stats first: the one exchange below is one of many.
            if (stats := cls.last_parallel_stats) is not None:
                report.sections.append(("Parallel Summary", _format_section("parallel summary", ParallelStats.summary, stats)))
            if (request := cls.last_request) is not None:
                report.sections.append((f"HTTP Request{suffix}", _format_section("request", functools.partial(format_request, redaction=redaction), request)))
                report.sections.append((f"HTTP Request (curl){suffix}", _format_section("curl command", functools.partial(format_curl, redaction=redaction), request)))
            if (response := cls.last_response) is not None:
                report.sections.append((f"HTTP Response{suffix}", _format_section("response", functools.partial(format_response, redaction=redaction), response)))
            if (exchange := cls.last_connection_exchange) is not None:
                report.sections.append(
                    (f"Connection Exchange{suffix}", _format_section("connection exchange", functools.partial(format_connection_exchange, redaction=redaction), exchange))
                )

        output_dir = item.config.getoption("httpchain_output_dir")
        if output_dir and cls.last_exchanges:
            try:
                har_path = write_har_file(
                    output_dir=Path(output_dir),
                    test_name=item.nodeid,
                    exchanges=cls.last_exchanges,
                    redaction=item.config.stash[_HAR_REDACTION],
                )
                report.sections.append(("HAR File", str(har_path)))
            except Exception as e:
                logger.warning("Failed to write HAR file for %s: %s", item.nodeid, e)

    if cls is not None:
        _skipped_where_the_stage_is(item, report)

    # The report, not the stage body, is the source of truth. Fixture setup and
    # teardown can fail without execute_stage running, and strict XPASS plus
    # string xfail conditions are classified only by pytest. Expected xfails and
    # ordinary skips are `skipped`, so they deliberately leave the chain healthy.
    if cls is not None and report.failed:
        cls.abort(stage_index(item))

    return report
