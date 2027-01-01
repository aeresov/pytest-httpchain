"""pytest plugin entry point (the ``pytest11`` hook module).

Registers the ini options and ``--httpchain-output-dir``, checks their values,
and has ``test_<name>.<suffix>.json`` and ``.jsonc`` files collected
(`JsonModule`). What the hooks do with the scenarios is `scenario_hooks`'. That
module and the libraries under it (httpx, pydantic, graphql-core, jsonschema)
take twice as long to import as pytest does, and pytest imports this one in
every run of an environment that has the plugin. So they are loaded in a run
that has scenarios (`pytest_load_initial_conftests`), and nothing at the top
here takes long. The hooks themselves are all here, and registered as pytest
starts: pluggy calls them in an order that hangs on when each was.
"""

import contextlib
import copy
import glob
import logging
import os
import re
import types
import warnings
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeGuard, override

import pytest

from pytest_httpchain.constants import (
    ADDED_BY_WORKER,
    DEFAULT_MAX_PARALLEL_ITERATIONS,
    DEFAULT_REDACT_HEADERS,
    DEFAULT_REDACT_MESSAGE_KEYS,
    DEFAULT_REDACT_QUERY_PARAMS,
    DEFAULT_REF_PARENT_TRAVERSAL_DEPTH,
    DEFAULT_SUFFIX,
    ConfigOptions,
    check_suffix,
    scenario_file_pattern,
)
from pytest_httpchain.redaction import Redaction
from pytest_httpchain.scenario_files import DiscoveryError, find_scenario_files

if TYPE_CHECKING:
    import httpx


def load_scenario_hooks() -> types.ModuleType:
    """The `scenario_hooks` module, and with it all the plugin has. Without a
    word of the libraries' own warnings: the run's filters, ``error`` among
    them, are about the project's code."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        from pytest_httpchain import scenario_hooks
    return scenario_hooks


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_load_initial_conftests(early_config: pytest.Config, parser: pytest.Parser, args: list[str]) -> Iterator[None]:
    """Load it as pytest starts, in a run that is to collect scenarios: ahead of
    the first conftest. Among the project's own modules, one named like a
    library, a stand-in for one, or an import hook would be the plugin's too.

    `JsonModule.collect` loads it in a run that collects a scenario this did not
    see: one in a directory that is a link, or in a package named with
    ``--pyargs``, or added by a conftest.

    What goes wrong here is reported where the run comes to it, if it does: a
    setting that cannot be read, by pytest, and a library that cannot be
    imported, as an error of the scenario file.

    A wrapper, which pluggy calls ahead of every plugin's own hook: pytest-cov
    would measure the import, and take longer.
    """
    with contextlib.suppress(Exception):
        if not _is_xdist_controller(early_config) and _collects_scenarios(early_config, parser, args):
            load_scenario_hooks()
    return (yield)


def _collects_scenarios(config: pytest.Config, parser: pytest.Parser, args: list[str]) -> bool:
    """Leaves nothing behind in the config: pytest keeps a setting it has read,
    and a plugin or a conftest may yet set these."""
    known = set(kept := getattr(config, "_inicache", {}))
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # pytest warns of the same as it reads them.
            return _has_scenarios(config, _paths(config, parser, args))
    finally:
        for name in set(kept) - known:
            del kept[name]


def _is_xdist_controller(config: pytest.Config) -> bool:
    """Whether the workers of pytest-xdist collect in place of this process.
    One of them is given the same options, and named in the environment."""
    options = config.known_args_namespace
    return bool(getattr(options, "numprocesses", None)) and not (options.collectonly or getattr(options, "usepdb", False)) and "PYTEST_XDIST_WORKER" not in os.environ


def _has_scenarios(config: pytest.Config, paths: list[Path]) -> bool:
    pattern = scenario_file_pattern(suffix := str(config.getini(ConfigOptions.SUFFIX)))  # Not checked yet (`pytest_configure`).
    norecursedirs: list[str] = config.getini("norecursedirs")
    try:
        return any(pattern.fullmatch(path.name) or (path.is_dir() and any(find_scenario_files(path, suffix, norecursedirs))) for path in paths)
    except DiscoveryError:
        return True  # As far as one can tell: a run may ignore the directory that cannot be listed.


def _paths(config: pytest.Config, parser: pytest.Parser, args: list[str]) -> list[Path]:
    """What the run collects from, worked out as pytest does to find the first
    conftests: its arguments, else ``testpaths`` in the rootdir, else the
    current directory. All of them after an option that a conftest is yet to
    add, whose value, a path or not, passes for an argument until then."""
    current = config.invocation_params.dir
    arguments = [current / argument.partition("::")[0] for argument in config.known_args_namespace.file_or_dir]
    existing = [path for path in arguments if os.path.exists(path)]
    unknown = parser.parse_known_and_unknown_args(args, copy.copy(config.option))[1]
    if existing and all("=" in option for option in unknown):
        return existing
    testpaths: list[str] = config.getini("testpaths") if current == config.rootpath else []
    return existing + ([current / path for pattern in testpaths for path in glob.iglob(pattern, root_dir=current, recursive=True)] or [current])


def pytest_plugin_registered(plugin: object) -> None:
    """Load it at once in the tests of a pytest plugin. pytester's in-process
    runs drop the modules they were the first to import, and the next one's user
    functions would import another ``httpx`` than the plugin has. Where it does
    not load, that is for a run with scenarios to report."""
    if getattr(plugin, "__name__", None) == "_pytest.pytester":
        with contextlib.suppress(Exception):
            load_scenario_hooks()


# The `scenario_hooks` module, in a run that has collected a scenario.
_SCENARIO_HOOKS: pytest.StashKey[types.ModuleType] = pytest.StashKey()


def _scenario_hooks(config: pytest.Config) -> types.ModuleType | None:
    """What this run's hooks do with scenarios, or None: there are none."""
    return config.stash.get(_SCENARIO_HOOKS, None)


def _start_scenario_hooks(config: pytest.Config) -> types.ModuleType:
    if (hooks := _scenario_hooks(config)) is None:
        hooks = load_scenario_hooks()
        hooks.start(config, config.stash[_REDACTION])
        config.stash[_SCENARIO_HOOKS] = hooks
    return hooks


class JsonModule(pytest.Module):
    """Collector for one scenario file. pytest makes one of each it comes
    across, those beside the only test file a run names too, and calls `collect`
    where the run wants its tests."""

    @override
    def collect(self) -> Iterable[pytest.Item | pytest.Collector]:
        return _start_scenario_hooks(self.config).collect_scenario(self)

    @override
    def _getobj(self) -> types.ModuleType:
        """Nothing, until `collect` has set ``obj`` to a module that carries the
        test class. ``Module._getobj`` would import ``self.path`` as a Python
        module, a .json or .jsonc file, so it is overridden (the extension point
        ``_pytest.python.PyobjMixin`` documents)."""
        raise AttributeError(f"{self.nodeid} is not collected yet")

    @override
    def warn(self, warning: Warning) -> None:
        """Raise a warning on the scenario's file (a module-scoped fixture's
        ``request.node.warn``) in the scenario file, on no line of it, as a
        stage's is (`scenario_hooks`). pytest raises it where the node's
        Python object is, and this one's is a stand-in module, in no file:
        the warnings summary listed it under ``:0``. Where a filter makes it
        an error, the report ends on the line that raised it."""
        __tracebackhide__ = True
        if not isinstance(warning, Warning):
            return super().warn(warning)  # pytest's to refuse, in its words
        warnings.warn_explicit(warning, category=None, filename=str(self.path), lineno=0)


def pytest_collect_file(file_path: Path, parent: pytest.Collector) -> pytest.Collector | None:
    """Collect ``test_<name>.<suffix>.json`` and ``.jsonc`` files.

    A ``.json`` and a ``.jsonc`` file of the same name in one directory are two
    scenarios, both collected: the node id holds the file name, extension and
    all, so their tests, xdist groups and HAR files stay apart, and a message
    naming one names it by its class's node id (`chains.scenario_nodeid`).
    """
    suffix: str = parent.config.getini(ConfigOptions.SUFFIX)
    if file_match := scenario_file_pattern(suffix).fullmatch(file_path.name):
        return JsonModule.from_parent(parent, path=file_path, name=file_match["name"])
    return None


# A wrapper, and tryfirst: what it reads of a scenario's stage is there once the
# other plugins' hooks have returned, a conftest's too, and a wrapper's unless
# that one is tryfirst as well and registered later. Until they have it does
# nothing, so it is none of the functions pytest prints above an error of
# theirs, in a run that has scenarios or not.
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_generate_tests(metafunc: pytest.Metafunc) -> Any:
    __tracebackhide__ = True
    if (hooks := _scenario_hooks(metafunc.config)) is None:
        return (yield)
    return (yield from hooks.pytest_generate_tests(metafunc))


def pytest_itemcollected(item: pytest.Item) -> None:
    if (hooks := _scenario_hooks(item.config)) is not None:
        hooks.pytest_itemcollected(item)


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> Any:
    if (hooks := _scenario_hooks(config)) is None:
        return (yield)
    return (yield from hooks.pytest_collection_modifyitems(config, items))


# tryfirst so xdist workers report the final, regrouped order to the controller.
@pytest.hookimpl(tryfirst=True)
def pytest_collection_finish(session: pytest.Session) -> None:
    if (hooks := _scenario_hooks(session.config)) is not None:
        hooks.pytest_collection_finish(session)


# tryfirst, as pytest prints the first plugin's lines last: below those of
# ``--lf`` and ``--sw``.
@pytest.hookimpl(tryfirst=True)
def pytest_report_collectionfinish(config: pytest.Config) -> list[str]:
    hooks = _scenario_hooks(config)
    return hooks.pytest_report_collectionfinish(config) if hooks is not None else []


# tryfirst puts this ahead of fixture setup: a setup error in a chain's first
# stage must abort that chain, not be reset away when its second stage enters it.
# For a test that is no stage it does nothing, and is not one of the functions
# pytest prints between it and a fixture that failed, which it is for a stage
# (its line stands for `scenario_hooks`' too).
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> Any:
    __tracebackhide__ = item.getparent(JsonModule) is None
    if (hooks := _scenario_hooks(item.config)) is None:
        return (yield)
    return (yield from hooks.pytest_runtest_setup(item))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item: pytest.Item) -> Any:
    __tracebackhide__ = item.getparent(JsonModule) is None  # as in `pytest_runtest_setup`
    if (hooks := _scenario_hooks(item.config)) is None:
        return (yield)
    return (yield from hooks.pytest_runtest_teardown(item))


# tryfirst makes this the outermost wrapper: its post-yield half sees the final
# outcome after pytest has applied skip/xfail/strict semantics.
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[Any]) -> Any:
    if (hooks := _scenario_hooks(item.config)) is None:
        return (yield)
    return (yield from hooks.pytest_runtest_makereport(item, call))


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> Any:
    if (hooks := _scenario_hooks(session.config)) is None:
        return (yield)
    return (yield from hooks.pytest_sessionfinish(session))


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:
    """Pass the real dist mode to xdist workers, which cannot see it themselves
    (xdist resets their own ``dist`` option to "no")."""
    node.workerinput["httpchain_dist"] = node.config.getoption("dist", default="no")


# What the first xdist worker to finish told the controller, which collects no
# items itself, to say of the stages it added. Every worker adds the same.
_ADDED_BY_WORKERS: pytest.StashKey[list[str]] = pytest.StashKey()


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    # A worker that crashed sent nothing.
    if added := getattr(node, "workeroutput", {}).get(ADDED_BY_WORKER):
        node.config.stash.setdefault(_ADDED_BY_WORKERS, added)


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter, config: pytest.Config) -> None:
    for line in config.stash.get(_ADDED_BY_WORKERS, []):
        terminalreporter.write_line(line)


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


# The httpchain_redact_* rules: for a run's scenarios, and for the requests the
# project's own code sends with httpx (`_HttpxUrlRedaction`).
_REDACTION: pytest.StashKey[Redaction] = pytest.StashKey()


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
        if isinstance(record.args, tuple) and any(map(_is_httpx_url, record.args)):
            record.args = tuple(self.redaction.url(arg) if _is_httpx_url(arg) else arg for arg in record.args)
        return True


def _is_httpx_url(value: object) -> TypeGuard["httpx.URL"]:
    """By the name of its type: whichever ``httpx`` it is of, one that a test
    has since replaced or dropped included, it is not to be shown."""
    return any(t.__name__ == "URL" and t.__module__.partition(".")[0] == "httpx" for t in type(value).__mro__)


_HTTPX_LOG_FILTER: pytest.StashKey[_HttpxUrlRedaction] = pytest.StashKey()


class _LoggedAborts:
    """Has a chain aborted for a failure only the logged report tells of
    (`scenario_hooks.abort_reported`). An object, to know the config: the hook
    is given the report alone."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if (hooks := _scenario_hooks(self._config)) is not None:
            hooks.abort_reported(self._config, report)


class _BeforeStepwise:
    """Shows `Selection.before_stepwise` each report. An object, as is
    `_LoggedAborts`."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if (hooks := _scenario_hooks(self._config)) is not None:
            hooks.before_stepwise(self._config, report)


class _BeforeSplit:
    """Has pytest-split divide the picked stages alone. It goes by the number
    of items, and a group of only the stages `Selection.show_left_out` showed
    the other plugins would run no test. Both hooks are ``trylast``, of which
    the one registered later runs later: this one is registered after a
    conftest's, which may mark what is shown, and before pytest-split's."""

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config: pytest.Config, items: list[pytest.Item]) -> None:
        if config.pluginmanager.has_plugin("pytestsplitplugin") and (hooks := _scenario_hooks(config)) is not None:
            hooks.before_split(config, items)


@pytest.hookimpl(specname="pytest_configure", tryfirst=True)
def pytest_httpchain_configure_first(config: pytest.Config) -> None:
    config.pluginmanager.register(_BeforeSplit())


def pytest_configure(config: pytest.Config) -> None:
    """Check every setting, whether the run has scenarios or not. They are read
    again where they are used (`scenario_hooks`)."""
    config.pluginmanager.register(_LoggedAborts(config))
    config.pluginmanager.register(_BeforeStepwise(config))

    # Through pytest 9, type="int" options are converted with a bare int() whose
    # ValueError is rendered as an INTERNALERROR; wrap it into a clean usage
    # error. pytest 10 raises a UsageError itself, so the except branch stops
    # firing there — keep it until the floor moves past 9.
    def _check_int(option: ConfigOptions, minimum: int, minimum_message: str, maximum: int | None = None) -> None:
        try:
            value = config.getini(option)
        except ValueError as e:
            raise pytest.UsageError(f"{option} must be an integer: {e}") from None
        if value < minimum:
            raise pytest.UsageError(f"{option} {minimum_message}")
        if maximum is not None and value > maximum:
            raise pytest.UsageError(f"{option} must not exceed {maximum:,}")

    # The same bare conversion for type="bool" (`maybe`), and in a native TOML
    # table pytest's TypeError for a value that is not a boolean; as for
    # _check_int, newer pytest raises the UsageError itself.
    def _check_bool(option: ConfigOptions) -> None:
        try:
            config.getini(option)
        except (TypeError, ValueError) as e:
            raise pytest.UsageError(f"{option} must be a boolean: {e}") from None

    try:
        check_suffix(str(config.getini(ConfigOptions.SUFFIX)))
    except ValueError as e:
        raise pytest.UsageError(f"{ConfigOptions.SUFFIX} {e}") from None

    _check_int(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, minimum=0, minimum_message="must be non-negative")
    _check_int(ConfigOptions.MAX_COMPREHENSION_LENGTH, minimum=1, minimum_message="must be a positive integer", maximum=1_000_000)
    _check_int(ConfigOptions.MAX_PARALLEL_ITERATIONS, minimum=1, minimum_message="must be a positive integer", maximum=1_000_000)
    _check_bool(ConfigOptions.HAR_REDACT)
    _check_bool(ConfigOptions.COMPLETE_CHAINS)

    config.stash[_REDACTION] = redaction = Redaction(
        _redaction_names(config, ConfigOptions.REDACT_HEADERS, header_names=True),
        _redaction_names(config, ConfigOptions.REDACT_QUERY_PARAMS, header_names=False),
        _redaction_names(config, ConfigOptions.REDACT_MESSAGE_KEYS, header_names=False),
    )
    config.stash[_HTTPX_LOG_FILTER] = httpx_log_filter = _HttpxUrlRedaction(redaction)
    logging.getLogger("httpx").addFilter(httpx_log_filter)


def pytest_unconfigure(config: pytest.Config) -> None:
    if (hooks := _scenario_hooks(config)) is not None:
        hooks.stop(config)
    httpx_log_filter = config.stash.get(_HTTPX_LOG_FILTER, None)
    if httpx_log_filter is not None:
        logging.getLogger("httpx").removeFilter(httpx_log_filter)
