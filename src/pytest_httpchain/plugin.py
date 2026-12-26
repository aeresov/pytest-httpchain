"""pytest plugin entry point (the ``pytest11`` hook module).

Registers the ini options and ``--httpchain-output-dir``, collects
``test_<name>.<suffix>.json`` and ``.jsonc`` files into `JsonModule`, keeps
each scenario's stages contiguous and ordered, and attaches the HTTP exchange
(plus an optional HAR file, and a parallel stage's stats) to test reports,
credentials redacted.
"""

import functools
import logging
import re
import sys
import traceback
import types
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any, Literal, override

import httpx
import pytest

from pytest_httpchain.body_schema import ReferenceBounds
from pytest_httpchain.carrier import Carrier, ItemStart, StageEntry
from pytest_httpchain.chains import (
    CHAIN_KEY,
    apply_xdist_group_nodeids,
    carrier_class,
    chain_args,
    regroup_carrier_items,
    scenario_nodeid,
    stage_index,
    warn_on_params_varying_across_stages,
    warn_on_split_chains,
)
from pytest_httpchain.constants import DEFAULT_MAX_PARALLEL_ITERATIONS, DEFAULT_REF_PARENT_TRAVERSAL_DEPTH, DEFAULT_SUFFIX, ConfigOptions, check_suffix, scenario_file_pattern
from pytest_httpchain.factory import create_test_class
from pytest_httpchain.har_writer import write_har_file
from pytest_httpchain.models import Scenario
from pytest_httpchain.parallel_stats import ParallelStats
from pytest_httpchain.redaction import DEFAULT_REDACT_HEADERS, DEFAULT_REDACT_MESSAGE_KEYS, DEFAULT_REDACT_QUERY_PARAMS, NO_REDACTION, Redaction
from pytest_httpchain.report_formatter import format_connection_exchange, format_curl, format_request, format_response
from pytest_httpchain.selection import ENTRY, SELECTION, Added, Selection, summary_lines
from pytest_httpchain.templates import get_max_comprehension_length, set_max_comprehension_length
from pytest_httpchain.utils import INTERRUPTS, describe_exception, make_marker, xdist_group_names
from pytest_httpchain.validation import check_scenario, load_with_diagnostics
from pytest_httpchain.warnings import ScenarioValidationWarning

logger = logging.getLogger(__name__)


class JsonModule(pytest.Module):
    """Collector for one scenario file: loads, validates, and turns it into a
    test class. Execution belongs to `Carrier`, under pytest's runner."""

    # Seeded in collect(); consumed by _getobj().
    _generated_module: types.ModuleType

    @override
    def _getobj(self) -> types.ModuleType:
        """Return the in-memory module built in ``collect``.

        ``Module._getobj`` defaults to importing ``self.path`` as a Python
        module — a .json or .jsonc file — so it is overridden (the extension
        point ``_pytest.python.PyobjMixin`` documents) to hand pytest a
        generated module that already carries the test class.
        """
        return self._generated_module

    def _reject_chain_splitting_dist_mode(self, scenario: Scenario) -> None:
        """Fail collection when pytest-xdist would scatter a stage chain.

        Modes that distribute tests individually would break a multi-stage
        chain silently: no in-worker ordering can reunite a scattered chain.
        Class-preserving modes are fine, and single-stage scenarios have no
        chain to break.
        """
        if len(scenario.stages) <= 1:
            return
        dist_mode = _dist_mode(self.config)
        if dist_mode in {"load", "each", "worksteal"}:
            raise pytest.Collector.CollectError(
                f"pytest-httpchain scenarios cannot run under pytest-xdist --dist={dist_mode}: "
                f"a multi-stage scenario's stages must run in order on a single worker. "
                f"Use --dist loadscope, loadfile, or loadgroup (scenario classes are grouped automatically), "
                f"or deselect scenario files when running with -n."
            )

    @override
    def collect(self) -> Iterable[pytest.Item | pytest.Collector]:
        ref_parent_traversal_depth = self.config.getini(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH)

        # Load failures arrive as coded diagnostics, the same ones `validate`
        # reports, and go through the one partition below — so a broken file is
        # described identically by the CLI and by collection.
        loaded, diagnostics = load_with_diagnostics(
            self.path,
            root_path=Path(self.config.rootpath),
            ref_parent_traversal_depth=ref_parent_traversal_depth,
        )
        if loaded is not None:
            scenario, test_data = loaded
            self._reject_chain_splitting_dist_mode(scenario)
            diagnostics += check_scenario(scenario, test_data)

        for diagnostic in diagnostics:
            if diagnostic.severity == "warning":
                warnings.warn(ScenarioValidationWarning(f"{self.path}: [{diagnostic.code}] {diagnostic.message}"), stacklevel=2)
        error_diagnostics = [d for d in diagnostics if d.severity == "error"]
        if error_diagnostics:
            detail = "\n".join(f"  - [{d.code}] {d.message}" for d in error_diagnostics)
            raise pytest.Collector.CollectError(f"Invalid test scenario in {self.path}:\n{detail}")
        assert loaded is not None, "a failed load always yields at least one error diagnostic"

        max_parallel_iterations = self.config.getini(ConfigOptions.MAX_PARALLEL_ITERATIONS)
        try:
            CarrierClass = create_test_class(
                scenario,
                self.name,
                max_parallel_iterations=max_parallel_iterations,
                scenario_dir=self.path.parent,
                # The bounds the scenario's $include was held to, for its body
                # schemas' references (body_schema).
                ref_bounds=ReferenceBounds(Path(self.config.rootpath), ref_parent_traversal_depth),
                # Retaining every iteration's exchange costs memory, so it is
                # done only when the HAR output that consumes them is on.
                record_all_exchanges=bool(self.config.getoption("httpchain_output_dir")),
                redaction=self.config.stash[_REDACTION],
            )
        except Exception as e:
            raise pytest.Collector.CollectError(f"Cannot build test class for {self.path}: {e}") from None
        dummy_module = types.ModuleType("generated")
        setattr(dummy_module, self.name, CarrierClass)
        # Consumed by _getobj().
        self._generated_module = dummy_module
        json_class = JsonClass.from_parent(
            self,
            path=self.path,
            name=self.name,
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
                raise pytest.Collector.CollectError(f"Invalid marker '{mark_str}' in {self.path}: {e}") from None

        # Keeps the scenario's stages on one worker under --dist loadgroup. A
        # group the scenario declares does that too, as every stage inherits it,
        # and is left alone: xdist joins every group on a test into one name, so
        # adding this one would give each scenario sharing it a group of its own.
        # xdist reads a group back as the text after the node id's last '@', and
        # not at all when a ']' follows that '@', so neither is kept in the name
        # (the validator rejects a declared name xdist cannot read, HTTPCHAIN033).
        # Guarded: without xdist the marker fails --strict-markers.
        if self.config.pluginmanager.hasplugin("xdist") and not xdist_group_names(markers):
            json_class.add_marker(pytest.mark.xdist_group(name=self.nodeid.replace("@", "_").replace("]", "_")))

        for marker in markers:
            json_class.add_marker(marker)

        yield json_class


def _dist_mode(config: pytest.Config) -> str:
    """The pytest-xdist ``--dist`` mode of this run: "no" without xdist, and
    when it distributes nothing, as xdist decides it, by its workers (``tx``,
    which ``-n`` sets): a mode in `addopts` says nothing of a run without ``-n``.

    Inside a worker the real mode is only visible via workerinput, seeded by
    `pytest_configure_node`.
    """
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None:
        return workerinput.get("httpchain_dist", "no")
    return config.getoption("dist", default="no") if config.getoption("tx", default=None) else "no"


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
    id, so only this mode rejects it, and, as for the modes `JsonModule`
    rejects, only in a scenario with a chain to split.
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


class JsonClass(pytest.Class):
    """Collector for a scenario's generated test class.

    It is the one place that sees every stage of the scenario: a selection
    narrows them only afterwards, ``-k``, ``-m``, ``--deselect`` and ``--lf``
    at ``pytest_collection_modifyitems``, and a node id on the command line
    (how an IDE runs one test) when the session matches the class's items to
    it. So the fixtures that split the scenario into chains are recorded here,
    for `regroup_carrier_items`, and all its items, for `Selection` to put back
    those a picked stage needs; and every stage's test id is checked here.
    """

    @override
    def collect(self) -> Iterable[pytest.Item | pytest.Collector]:
        collected = list(super().collect())
        items = [node for node in collected if isinstance(node, pytest.Item)]
        if _dist_mode(self.config) == "loadscope":
            _reject_ids_splitting_loadscope(items)
        split_by = chain_args(items)
        self.config.stash.setdefault(_SCENARIO_CHAIN_ARGS, {}).update(split_by)
        for cls, names in split_by.items():
            warn_on_params_varying_across_stages(cls, items, names, self.nodeid)
            if (selection := self.config.stash.get(SELECTION, None)) is not None:
                selection.record(items, self.stash[_SCENARIO_DATA], names)
        return collected


def pytest_itemcollected(item: pytest.Item) -> None:
    if (selection := item.config.stash.get(SELECTION, None)) is not None:
        selection.collected(item)


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> Any:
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


@pytest.hookimpl(tryfirst=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    """Re-enforce chain contiguity after every sorter, including tryfirst
    wrappers (``--ff``, ``--order-after-ff``), and after every selection, the
    last being ``--lf``'s, put back what the picked stages need. ``tryfirst``
    so xdist workers report the final, regrouped order to the controller.
    """
    stash = session.config.stash
    positions = stash.get(_ORIGINAL_POSITIONS, {})
    selection = stash.get(SELECTION, None)
    if selection is not None:
        selection.complete(session.items)
        if selection.added:
            positions = selection.positions
            if (output := _worker_output(session.config)) is not None:
                output[_WORKER_ADDED] = {scenario: (stages.earlier, stages.cleanup) for scenario, stages in selection.summary().items()}
    regroup_carrier_items(session.items, positions, stash.get(_SCENARIO_CHAIN_ARGS, None))
    if selection is not None:
        selection.warn_on_left_out()
    else:
        warn_on_split_chains(session.items)


@pytest.hookimpl(tryfirst=True)
def pytest_report_collectionfinish(config: pytest.Config) -> list[str]:
    """Say which stages were added to the run. ``tryfirst``, as pytest prints
    the first plugin's lines last: below those of ``--lf`` and ``--sw``."""
    selection = config.stash.get(SELECTION, None)
    return summary_lines(selection.summary(), config.get_verbosity()) if selection is not None else []


# What an xdist worker tells the controller, which collects no items itself, of
# the stages it added: the key in what it sends, and where the controller keeps
# the first worker's. Every worker adds the same.
_WORKER_ADDED = "httpchain_added"
_ADDED_BY_WORKERS: pytest.StashKey[dict[str, Added]] = pytest.StashKey()


def _worker_output(config: pytest.Config) -> dict[str, Any] | None:
    """What an xdist worker sends the controller as it finishes, or None."""
    return getattr(config, "workeroutput", None)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    # A worker that crashed sent nothing.
    if added := getattr(node, "workeroutput", {}).get(_WORKER_ADDED):
        node.config.stash.setdefault(_ADDED_BY_WORKERS, {scenario: Added(tuple(earlier), tuple(cleanup)) for scenario, (earlier, cleanup) in added.items()})


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    for line in summary_lines(config.stash.get(_ADDED_BY_WORKERS, {}), config.get_verbosity()):
        terminalreporter.write_line(line)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Iterator[None]:
    """Start a scenario's next chain from fresh state, after the previous
    chain's last report (which may have aborted it). ``tryfirst`` puts this
    ahead of fixture setup: a setup error in a chain's first stage must abort
    that chain, not be reset away when its second stage enters it. An item
    set up again, right after itself, is a rerun plugin's next attempt at it,
    which starts from what the first one did. After
    fixtures are set up, register connection cleanup ahead of their exits."""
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
        cls.marked_parameters = _marked_parameters(item)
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


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Iterator[None]:
    try:
        yield
    finally:
        if (interrupt := _take_connection_cleanup_interrupt(item.config)) is not None:
            raise interrupt


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> Iterator[None]:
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
    the fixture definition's, as pytest records on the callspec. pytest keeps
    the definitions on the item's fixture info, which is not public API:
    without it, no scope is known and nothing is checked."""
    definitions = getattr(getattr(item, "_fixtureinfo", None), "name2fixturedefs", None)
    if not isinstance(definitions, Mapping):
        return {}
    scopes = {name: str(defs[-1].scope) for name, defs in definitions.items() if defs}
    if (callspec := getattr(item, "callspec", None)) is not None:
        scopes.update({name: scope.value for name, scope in callspec._arg2scope.items()})
    return scopes


def _marked_parameters(item: pytest.Item) -> frozenset[str]:
    """The names ``item`` has a value for from a ``parametrize`` mark, its own
    or the scenario's. A fixture's own ``params`` are none of them, though
    pytest's callspec does not tell the two apart."""
    names: set[str] = set()
    for mark in item.iter_markers("parametrize"):
        argnames = mark.args[0] if mark.args else mark.kwargs["argnames"]
        names.update(name.strip() for name in argnames.split(",")) if isinstance(argnames, str) else names.update(argnames)
    return frozenset(names)


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    """Pass the real dist mode to xdist workers, which cannot see it themselves
    (xdist resets their own ``dist`` option to "no")."""
    node.workerinput["httpchain_dist"] = node.config.getoption("dist", default="no")


def pytest_addoption(parser: pytest.Parser) -> None:
    ini_options: list[tuple[ConfigOptions, str, Literal["string", "int", "args", "bool"], Any]] = [
        (ConfigOptions.SUFFIX, "File suffix for HTTP test files.", "string", DEFAULT_SUFFIX),
        (ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, "Maximum number of parent directory traversals allowed in $ref paths.", "int", DEFAULT_REF_PARENT_TRAVERSAL_DEPTH),
        (ConfigOptions.MAX_COMPREHENSION_LENGTH, "Maximum length for list/dict comprehensions in template expressions.", "int", 50000),
        (ConfigOptions.MAX_PARALLEL_ITERATIONS, "Maximum number of parallel iterations allowed per stage.", "int", DEFAULT_MAX_PARALLEL_ITERATIONS),
        (
            ConfigOptions.REDACT_HEADERS,
            "Headers (case-insensitive, separated by whitespace or commas) whose values report sections and failure messages show as [REDACTED], "
            "besides those whose name ends in a word for a secret; !name shows one; empty disables.",
            "args",
            list(DEFAULT_REDACT_HEADERS),
        ),
        (
            ConfigOptions.REDACT_QUERY_PARAMS,
            "Query parameters (case-insensitive, separated by whitespace or commas) whose values URLs in report sections show as [REDACTED], "
            "besides those whose name ends in a word for a secret; !name shows one; empty disables.",
            "args",
            list(DEFAULT_REDACT_QUERY_PARAMS),
        ),
        (
            ConfigOptions.REDACT_MESSAGE_KEYS,
            "Fields of HTTP bodies and keys of connection messages (case-insensitive, separated by whitespace or commas) whose values report sections "
            "and failure messages show as [REDACTED], besides those whose name ends in a word for a secret; !name shows one; empty disables.",
            "args",
            list(DEFAULT_REDACT_MESSAGE_KEYS),
        ),
        (ConfigOptions.HAR_REDACT, "Apply the httpchain_redact_* rules to HAR files too.", "bool", False),
        (ConfigOptions.COMPLETE_CHAINS, "When only some of a scenario's stages are picked, run the stages before them and the cleanup after them as well.", "bool", True),
    ]
    for option, help_text, ini_type, default in ini_options:
        # pytest does not render ini defaults in --help, so repeat them there.
        shown = " ".join(default) if isinstance(default, list) else default
        parser.addini(name=option, help=f"{help_text} Default: {shown}.", type=ini_type, default=default)
    group = parser.getgroup("httpchain", "HTTP chain scenario testing")
    group.addoption(
        # No dest= override: argparse derives httpchain_output_dir, keeping the
        # plugin prefix in pytest's shared option namespace.
        "--httpchain-output-dir",
        default=None,
        help="Directory to write test output files (HAR format for HTTP communications).",
    )


# The cap found at configure time, restored at unconfigure: the setting writes a
# process-wide simpleeval global, which an in-process pytester run (or any nested
# pytest session) must not leak to the enclosing process.
_PREVIOUS_MAX_COMPREHENSION_LENGTH: pytest.StashKey[int] = pytest.StashKey()

# The httpchain_redact_* rules, for the report sections and the failure messages
# (through the carrier), and what the HAR export applies: the same rules under
# httpchain_har_redact, none otherwise.
_REDACTION: pytest.StashKey[Redaction] = pytest.StashKey()
_HAR_REDACTION: pytest.StashKey[Redaction] = pytest.StashKey()

# An HTTP field name is an RFC 9110 token.
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _redaction_names(config: pytest.Config, option: ConfigOptions, *, header_names: bool) -> list[str]:
    """A redaction list's entries: names, and ``!name`` exceptions.

    Split at commas too: shlex alone reads ``Authorization, Cookie`` as
    ``Authorization,`` and ``Cookie``, and a name that can never match would
    leave that credential in the report without a word. For the same reason a
    header entry that is not a header name is a usage error.

    A native ``[tool.pytest]`` table has pytest check a TOML list's items;
    ``[tool.pytest.ini_options]`` hands the list over as written, so a
    non-string item is refused here, in pytest's own words. So is a ``!`` that
    names nothing (``! token`` is two entries): it would show nothing.
    """
    try:
        entries = config.getini(option)
    except (TypeError, ValueError) as e:
        raise pytest.UsageError(f"{option}: {e}") from None
    for i, entry in enumerate(entries):
        if not isinstance(entry, str):
            raise pytest.UsageError(f"{option}: expects a list of strings, but item at index {i} is {type(entry).__name__}: {entry!r}")
    names = [name.strip() for entry in entries for name in entry.split(",") if name.strip()]
    for name in names:
        shown = name.removeprefix("!")
        if not shown:
            raise pytest.UsageError(f"{option}: '!' must be followed by a name")
        if header_names and not _HEADER_NAME.fullmatch(shown):
            raise pytest.UsageError(f"{option}: {name!r} is not a header name")
    return names


class _HttpxUrlRedaction(logging.Filter):
    """Redacts the URL httpx logs for every request at INFO (``HTTP Request:
    GET <url> ...``), which a run capturing INFO prints with a failure's report.

    Keyed on the argument's type, not on httpx's message text, so a reworded
    message is still covered. Added to the ``httpx`` logger for the session
    only: an in-process pytester run must not leave its rules behind.
    """

    def __init__(self, redaction: Redaction) -> None:
        super().__init__()
        self.redaction = redaction

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(isinstance(arg, httpx.URL) for arg in record.args):
            record.args = tuple(self.redaction.url(arg) if isinstance(arg, httpx.URL) else arg for arg in record.args)
        return True


_HTTPX_LOG_FILTER: pytest.StashKey[_HttpxUrlRedaction] = pytest.StashKey()


class _LoggedAborts:
    """Aborts a chain for a failure only the logged report tells of.

    `pytest_runtest_makereport` aborts it for every attempt pytest reports on,
    and a rerun plugin's next attempt undoes that (`Carrier.restart_item`).
    pytest-retry makes its later attempts inside a `makereport` wrapper of its
    own, without calling the hook, so where that wrapper is the outer one
    (which of the two is depends on the order the plugins load in) nothing
    said that the last attempt failed too, and the chain ran on. An object, to
    know the config: the hook is given the report alone.
    """

    def __init__(self, config: pytest.Config) -> None:
        self._config = config

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        last = self._config.stash.get(_LAST_ITEM, None)
        if last is None or not report.failed or report.nodeid != last[0].nodeid:
            return
        if (cls := carrier_class(last[0])) is not None:
            cls.abort(stage_index(last[0]))


class _BeforeStepwise:
    """Shows `Selection.before_stepwise` each report. An object, as is
    `_LoggedAborts`."""

    def __init__(self, selection: Selection) -> None:
        self._selection = selection

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self._selection.before_stepwise(report)


class _BeforeSplit:
    """Has pytest-split divide the picked stages alone. It goes by the number
    of items, and a group of only the stages `Selection.show_left_out` showed
    the other plugins would run no test. Both hooks are ``trylast``, of which
    the one registered later runs later: this one is registered after a
    conftest's, which may mark what is shown, and before pytest-split's."""

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        if config.pluginmanager.has_plugin("pytestsplitplugin") and (selection := config.stash.get(SELECTION, None)) is not None:
            selection.hide(items)


@pytest.hookimpl(specname="pytest_configure", tryfirst=True)
def pytest_httpchain_configure_first(config: pytest.Config) -> None:
    config.pluginmanager.register(_BeforeSplit())


def pytest_configure(config: pytest.Config) -> None:
    config.pluginmanager.register(_LoggedAborts(config))

    # Through pytest 9, type="int" options are converted with a bare int() whose
    # ValueError is rendered as an INTERNALERROR; wrap it into a clean usage
    # error. pytest 10 raises a UsageError itself, so the except branch stops
    # firing there — keep it until the floor moves past 9.
    def _getint(option: ConfigOptions, minimum: int, minimum_message: str, maximum: int | None = None) -> int:
        try:
            value = config.getini(option)
        except ValueError as e:
            raise pytest.UsageError(f"{option} must be an integer: {e}") from None
        if value < minimum:
            raise pytest.UsageError(f"{option} {minimum_message}")
        if maximum is not None and value > maximum:
            raise pytest.UsageError(f"{option} must not exceed {maximum:,}")
        return value

    # The same bare conversion for type="bool" (`maybe`), and in a native TOML
    # table pytest's TypeError for a value that is not a boolean; as for
    # _getint, newer pytest raises the UsageError itself.
    def _getbool(option: ConfigOptions) -> bool:
        try:
            return config.getini(option)
        except (TypeError, ValueError) as e:
            raise pytest.UsageError(f"{option} must be a boolean: {e}") from None

    try:
        check_suffix(str(config.getini(ConfigOptions.SUFFIX)))
    except ValueError as e:
        raise pytest.UsageError(f"{ConfigOptions.SUFFIX} {e}") from None

    _getint(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, minimum=0, minimum_message="must be non-negative")
    max_comprehension_length = _getint(ConfigOptions.MAX_COMPREHENSION_LENGTH, minimum=1, minimum_message="must be a positive integer", maximum=1_000_000)
    _getint(ConfigOptions.MAX_PARALLEL_ITERATIONS, minimum=1, minimum_message="must be a positive integer", maximum=1_000_000)

    redaction = Redaction(
        _redaction_names(config, ConfigOptions.REDACT_HEADERS, header_names=True),
        _redaction_names(config, ConfigOptions.REDACT_QUERY_PARAMS, header_names=False),
        _redaction_names(config, ConfigOptions.REDACT_MESSAGE_KEYS, header_names=False),
    )
    config.stash[_REDACTION] = redaction
    config.stash[_HAR_REDACTION] = redaction if _getbool(ConfigOptions.HAR_REDACT) else NO_REDACTION
    config.stash[_HTTPX_LOG_FILTER] = httpx_log_filter = _HttpxUrlRedaction(redaction)
    logging.getLogger("httpx").addFilter(httpx_log_filter)

    if _getbool(ConfigOptions.COMPLETE_CHAINS):
        config.stash[SELECTION] = selection = Selection(config)
        config.pluginmanager.register(_BeforeStepwise(selection))

    config.stash[_PREVIOUS_MAX_COMPREHENSION_LENGTH] = get_max_comprehension_length()
    set_max_comprehension_length(max_comprehension_length)


def pytest_unconfigure(config: pytest.Config) -> None:
    previous = config.stash.get(_PREVIOUS_MAX_COMPREHENSION_LENGTH, None)
    if previous is not None:
        set_max_comprehension_length(previous)
    httpx_log_filter = config.stash.get(_HTTPX_LOG_FILTER, None)
    if httpx_log_filter is not None:
        logging.getLogger("httpx").removeFilter(httpx_log_filter)


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> pytest.Collector | None:
    """Collect ``test_<name>.<suffix>.json`` and ``.jsonc`` files.

    A ``.json`` and a ``.jsonc`` file of the same name in one directory are two
    scenarios, both collected: the node id holds the file name, extension and
    all, so their tests, xdist groups and HAR files stay apart, and a message
    naming one names it by its class's node id (`scenario_nodeid`).
    """
    suffix: str = parent.config.getini(ConfigOptions.SUFFIX)
    if file_match := scenario_file_pattern(suffix).fullmatch(file_path.name):
        return JsonModule.from_parent(parent, path=file_path, name=file_match["name"])
    return None


def _sections_will_be_shown(config: pytest.Config, report: pytest.TestReport) -> bool:
    """Whether pytest will actually print this report's sections.

    Formatting an exchange re-parses and re-serializes its whole body, which on a
    suite of passing stages nobody ever reads: the terminal renders sections from
    the FAILURES block, and from the PASSES block only under -rP/-rA (XFAILURES
    needs --xfail-tb). An xdist worker unregisters the terminal reporter and ships
    its sections to the controller, which does the rendering — so there, yes.
    """
    return report.failed or _passed_sections_shown(config)


def _passed_sections_shown(config: pytest.Config) -> bool:
    """Whether pytest prints the sections of a report that did not fail (see
    `_sections_will_be_shown`): a connection stage that passes then takes its
    full snapshot (`Carrier.snapshot_passed_exchanges`)."""
    terminal_reporter = config.pluginmanager.get_plugin("terminalreporter")
    if terminal_reporter is None:
        return True
    return terminal_reporter.hasopt("P") or bool(config.option.xfail_tb)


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


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]) -> Any:
    # tryfirst makes this the outermost wrapper: its post-yield half sees the
    # final outcome after pytest has applied skip/xfail/strict semantics.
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

    # The report, not the stage body, is the source of truth. Fixture setup and
    # teardown can fail without execute_stage running, and strict XPASS plus
    # string xfail conditions are classified only by pytest. Expected xfails and
    # ordinary skips are `skipped`, so they deliberately leave the chain healthy.
    if cls is not None and report.failed:
        cls.abort(stage_index(item))

    return report
