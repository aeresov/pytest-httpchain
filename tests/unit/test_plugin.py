"""The plugin's start: its settings, what it collects, and what waits for a
scenario (`scenario_hooks`)."""

import inspect
import json
import logging
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from pytest_httpchain import scenario_hooks
from pytest_httpchain.constants import ConfigOptions
from pytest_httpchain.plugin import _HTTPX_LOG_FILTER, _SCENARIO_HOOKS, _LoggedAborts, _start_scenario_hooks, pytest_collect_file
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION
from pytest_httpchain.scenario_files import DiscoveryError


@pytest.fixture
def loads(pytester, monkeypatch):
    """Whether a run with these arguments, in a project with a scenario in
    ``api/`` and a Python test in ``tests/``, loads `scenario_hooks` as it
    starts: before its first conftest, which would say so otherwise."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    for name in ("api/test_a.http.json", "tests/test_b.py", "tests/build/test_c.http.json"):
        path = pytester.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    pytester.makeconftest("import builtins\nbuiltins.httpchain_loads.append('conftest')\ndef pytest_addoption(parser): parser.addoption('--env')")

    def _loads(*args):
        seen = []
        monkeypatch.setattr("builtins.httpchain_loads", seen, raising=False)
        monkeypatch.setattr("pytest_httpchain.plugin.load_scenario_hooks", lambda: seen.append("loaded"))
        pytester.parseconfig(*args)
        assert seen in (["conftest"], ["loaded", "conftest"])
        return "loaded" in seen

    return _loads


@pytest.mark.parametrize(
    ("args", "loaded"),
    [
        pytest.param([], True, id="current-directory"),
        pytest.param(["api"], True, id="directory"),
        pytest.param(["tests", "api"], True, id="second-directory"),
        pytest.param(["api/test_a.http.json"], True, id="file"),
        pytest.param(["api/test_a.http.json::a::test 0 - s[x::y]"], True, id="node-id"),
        # Of an option a conftest adds, which pytest knows only once it is loaded.
        pytest.param(["--env", "staging"], True, id="value-of-an-unknown-option"),
        pytest.param(["--env", "tests"], True, id="path-of-an-unknown-option"),
        pytest.param(["--env", "tests", "tests/test_b.py"], True, id="path-of-an-unknown-option-and-one-to-run"),
        pytest.param(["--env=staging", "tests/test_b.py"], False, id="unknown-option-with-its-value"),
        pytest.param(["-n", "0"], True, id="xdist-off"),
        pytest.param(["-n", "2", "--collect-only"], True, id="xdist-collects-itself"),
        pytest.param(["-n", "auto", "--pdb"], True, id="xdist-off-for-pdb"),
        pytest.param(["tests"], False, id="directory-without"),
        pytest.param(["tests/test_b.py"], False, id="python-file"),
        pytest.param(["tests/test_b.py::test_x"], False, id="python-node-id"),
        pytest.param(["-o", "httpchain_suffix=api"], False, id="other-suffix"),
        pytest.param(["-o", "norecursedirs=api tests"], False, id="not-recursed-into"),
        pytest.param(["-o", "norecursedirs=", "tests"], True, id="recursed-into"),
        pytest.param(["-n", "2"], False, id="xdist-controller"),
        pytest.param(["-n", "2", "-p", "no:debugging"], False, id="xdist-controller-without-pdb"),
    ],
)
def test_a_run_with_scenarios_loads_them_as_it_starts(loads, args, loaded):
    assert loads(*args) is loaded


def test_a_worker_loads_them_as_it_starts(loads, monkeypatch):
    """It is given the controller's arguments, ``-n`` too."""
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw0")
    assert loads("-n", "2")


@pytest.mark.parametrize(("testpaths", "loaded"), [("tests", False), ("tests a*", True), ("missing", True)])
def test_testpaths_stand_for_no_arguments(pytester, loads, monkeypatch, testpaths, loaded):
    """In the rootdir only. Where none is there, pytest searches the current directory."""
    pytester.makeini(f"[pytest]\ntestpaths = {testpaths}")
    (pytester.path / "api" / "tests").mkdir()
    assert loads() is loaded
    assert loads("--env", "api")  # A run of api, had `--env` no value.
    monkeypatch.chdir(pytester.path / "api")
    assert loads()


@pytest.mark.parametrize(("setting", "kind", "value"), [("norecursedirs", "args", ["api"]), ("httpchain_suffix", "string", "api")])
def test_a_conftest_may_set_what_the_search_read(pytester, setting, kind, value):
    """pytest keeps the value of a setting once it is read."""
    pytester.makeconftest(f"def pytest_addoption(parser): parser.addini({setting!r}, 'a project default', type={kind!r}, default={value!r})")
    assert pytester.parseconfig().getini(setting) == value


def test_a_plugin_may_set_what_the_search_read(pytester):
    class Plugin:
        def pytest_load_initial_conftests(self, parser):
            parser.addini("testpaths", "a project default", type="args", default=["api"])

    pytester.plugins.append(Plugin())
    assert pytester.parseconfig().getini("testpaths") == ["api"]


@pytest.mark.parametrize(
    ("name", "text"),
    [
        pytest.param("pyproject.toml", '[tool.pytest]\nnorecursedirs = "build"', id="wrong-type"),
        pytest.param("pytest.ini", "[pytest]\nnorecursedirs = john's", id="unpaired-quote"),
    ],
)
def test_a_setting_the_search_cannot_read(pytester, name, text):
    """pytest says so where it reads it: for a run that enters a directory."""
    pytester.path.joinpath(name).write_text(text)
    pytester.makepyfile("def test_a(): pass")
    pytester.inline_run("test_a_setting_the_search_cannot_read.py").assertoutcome(passed=1)


def test_the_arguments_count_once(pytester):
    """The search parses them too."""
    assert pytester.parseconfig("-v").get_verbosity() == 1


def test_a_suffix_that_is_a_list(pytester, loads):
    """`pytest_configure` refuses it, and says why."""
    pytester.makepyprojecttoml('[tool.pytest.ini_options]\nhttpchain_suffix = ["http"]')
    assert not loads()


def test_a_directory_that_cannot_be_listed_may_have_some(pytester, loads, monkeypatch):
    def denied(*_):
        raise DiscoveryError("cannot search directory api: Permission denied")

    monkeypatch.setattr("pytest_httpchain.plugin.find_scenario_files", denied)
    assert loads("tests")


@pytest.mark.parametrize(
    ("hook", "called"),
    [
        *((hook, hook) for hook in ("pytest_collection_modifyitems", "pytest_runtest_setup", "pytest_runtest_teardown", "pytest_runtest_makereport", "pytest_sessionfinish")),
        *((hook, hook) for hook in ("pytest_generate_tests", "pytest_itemcollected", "pytest_collection_finish", "pytest_report_collectionfinish")),
        ("pytest_runtest_logreport", "abort_reported"),
        ("pytest_runtest_logreport", "before_stepwise"),
        ("pytest_unconfigure", "stop"),
    ],
)
def test_a_run_with_scenarios_has_its_hooks_called(pytester, hook, called):
    """Those of `scenario_hooks`, which pytest does not register itself."""
    calls = []

    def wrapper(*_):
        calls.append(called)
        return (yield)

    config = pytester.parseconfigure()
    function = getattr(scenario_hooks, called)
    config.stash[_SCENARIO_HOOKS] = MagicMock(**{called: wrapper if inspect.isgeneratorfunction(function) else lambda *_: calls.append(called)})
    known = {
        "config": config,
        "session": SimpleNamespace(config=config),
        "item": SimpleNamespace(config=config, getparent=lambda _: None),
        "metafunc": SimpleNamespace(config=config),
    }
    ours = [plugin for plugin in config.pluginmanager.get_plugins() if getattr(plugin, "__module__", getattr(plugin, "__name__", "")) == "pytest_httpchain.plugin"]
    others = [plugin for plugin in config.pluginmanager.get_plugins() if plugin not in ours]
    caller = config.pluginmanager.subset_hook_caller(hook, others)
    caller(**{name: known.get(name, MagicMock()) for name in caller.spec.argnames})
    assert calls == [called]


def test_a_failed_report_in_a_run_without_scenarios(pytester):
    _LoggedAborts(pytester.parseconfig()).pytest_runtest_logreport(SimpleNamespace(nodeid="t", failed=True))


@pytest.mark.parametrize("beside", [None, "test_a.http.json"], ids=["alone", "beside-a-scenario"])
@pytest.mark.parametrize(
    ("fixture", "phase", "passed"),
    [("raise RuntimeError('no database')", "setup", 0), ("yield\n    raise RuntimeError('no database')", "teardown", 1)],
    ids=["setup", "teardown"],
)
def test_a_python_tests_fixture_error_shows_nothing_of_the_plugin(pytester, fixture, phase, passed, beside):
    """pytest prints the functions between it and a fixture that is not in
    the test's own file, and the plugin's hooks wrap every test's setup and
    teardown, where they do nothing for one that is no stage: the report of
    a conftest fixture's error began with the plugin's hook in every project
    that has the plugin installed. In a run that has scenarios too: one test
    read differently in a full run and under ``--lf``, which left them out."""
    pytester.makeconftest(f"import pytest\n\n@pytest.fixture\ndef database():\n    {fixture}\n")
    pytester.makepyfile("def test_plain(database): pass")
    if beside is not None:
        (pytester.path / beside).write_text(json.dumps({"stages": [{"name": "s", "marks": ["skip"], "request": {"url": "http://localhost/"}}]}))
    result = pytester.runpytest("--tb=short")
    result.assert_outcomes(errors=1, passed=passed, skipped=int(beside is not None))
    result.stdout.fnmatch_lines([f"*ERROR at {phase} of test_plain*", "conftest.py:*: in database"], consecutive=True)
    result.stdout.no_fnmatch_line("*pytest_httpchain*")


@pytest.mark.parametrize("scenario", [None, {"stages": [{"name": "s", "request": {"url": "https://x.test"}}]}], ids=["without-scenarios", "beside-a-scenario"])
def test_a_generate_tests_error_shows_nothing_of_the_plugin(pytester, scenario):
    """The plugin's hook wraps every test's ``pytest_generate_tests``, to
    read a scenario's calls when the others have made them. Another hook's
    error, for a Python test, is reported from that hook on, in a run without
    scenarios and in one that has some: the plugin's does nothing for the
    test."""
    pytester.makeconftest("def pytest_generate_tests(metafunc):\n    if metafunc.function.__name__ == 'test_plain':\n        raise RuntimeError('no values')\n")
    pytester.makepyfile(test_z="def test_plain(): pass")
    if scenario is not None:
        pytester.path.joinpath("test_a.http.json").write_text(json.dumps(scenario))
    result = pytester.runpytest("--tb=short", "--collect-only", "-q")
    result.stdout.fnmatch_lines(["*ERROR collecting test_z.py*", "conftest.py:3: in pytest_generate_tests", "E   RuntimeError: no values"])
    result.stdout.no_fnmatch_line("*pytest_httpchain*")
    assert ("test_a.http.json::a::test 0 - s" in result.stdout.str()) == (scenario is not None)


class TestPytestConfigure:
    """Configuration validation through REAL pytest machinery.

    ``pytester.parseconfigure`` builds a genuine Config from an ini file, so
    option registration, pytest's type="int" coercion (whose bare ValueError
    the plugin must wrap into a clean UsageError), and the range checks are
    exercised end to end instead of emulated on a mock."""

    def test_defaults_configure_cleanly(self, pytester):
        pytester.parseconfigure()

    @pytest.mark.parametrize(
        ("option", "value"),
        [
            pytest.param(ConfigOptions.SUFFIX, "mytest123", id="suffix-alphanumeric"),
            pytest.param(ConfigOptions.SUFFIX, "my_test", id="suffix-underscore"),
            pytest.param(ConfigOptions.SUFFIX, "my-test", id="suffix-hyphen"),
            pytest.param(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, 0, id="ref-depth-zero"),
            pytest.param(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, 10, id="ref-depth-positive"),
            pytest.param(ConfigOptions.MAX_COMPREHENSION_LENGTH, 1, id="max-comp-minimum"),
            pytest.param(ConfigOptions.MAX_COMPREHENSION_LENGTH, 1000000, id="max-comp-maximum"),
            pytest.param(ConfigOptions.MAX_PARALLEL_ITERATIONS, 1, id="max-parallel-minimum"),
            pytest.param(ConfigOptions.MAX_PARALLEL_ITERATIONS, 1000000, id="max-parallel-maximum"),
        ],
    )
    def test_valid_config(self, pytester, option, value):
        pytester.makeini(f"[pytest]\n{option} = {value}\n")
        assert pytester.parseconfigure().getini(option) == value

    def test_comprehension_cap_restored_on_unconfigure(self, pytester):
        """The cap is a process-wide simpleeval global: an in-process pytester
        run (or any nested session) must put back what it found, or its value
        leaks into the enclosing process's template engine (M-review)."""
        import simpleeval

        before = simpleeval.MAX_COMPREHENSION_LENGTH
        pytester.makeini(f"[pytest]\n{ConfigOptions.MAX_COMPREHENSION_LENGTH} = 7\n")
        config = pytester.parseconfigure()
        assert simpleeval.MAX_COMPREHENSION_LENGTH == before
        _start_scenario_hooks(config)
        assert simpleeval.MAX_COMPREHENSION_LENGTH == 7

        config._ensure_unconfigure()
        assert simpleeval.MAX_COMPREHENSION_LENGTH == before

    @pytest.mark.parametrize(
        ("option", "value", "match"),
        [
            pytest.param(ConfigOptions.SUFFIX, "test.http", "suffix must contain only alphanumeric", id="suffix-special-chars"),
            pytest.param(ConfigOptions.SUFFIX, "test http", "suffix must contain only alphanumeric", id="suffix-spaces"),
            pytest.param(ConfigOptions.SUFFIX, "a" * 33, "suffix must contain only alphanumeric", id="suffix-too-long"),
            pytest.param(ConfigOptions.SUFFIX, "", "suffix must contain only alphanumeric", id="suffix-empty"),
            pytest.param(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, -1, "must be non-negative", id="ref-depth-negative"),
            pytest.param(ConfigOptions.MAX_COMPREHENSION_LENGTH, 0, "must be a positive integer", id="max-comp-zero"),
            pytest.param(ConfigOptions.MAX_COMPREHENSION_LENGTH, -1, "must be a positive integer", id="max-comp-negative"),
            pytest.param(ConfigOptions.MAX_COMPREHENSION_LENGTH, 1000001, "must not exceed 1,000,000", id="max-comp-too-large"),
            pytest.param(ConfigOptions.MAX_PARALLEL_ITERATIONS, 0, "must be a positive integer", id="max-parallel-zero"),
            pytest.param(ConfigOptions.MAX_PARALLEL_ITERATIONS, -1, "must be a positive integer", id="max-parallel-negative"),
            pytest.param(ConfigOptions.MAX_PARALLEL_ITERATIONS, 1000001, "must not exceed 1,000,000", id="max-parallel-too-large"),
            # A non-integer must surface as a clean UsageError rather than an
            # INTERNALERROR traceback, but the wording depends on who wraps it.
            # Through pytest 9 the coercion is a bare int(value) whose ValueError
            # the plugin catches and re-raises as "<option> must be an integer:
            # <ValueError>"; pytest 10 raises the UsageError itself and the
            # plugin's handler never runs, leaving the bare ValueError text. Both
            # embed int()'s own message, so match on that and let either wrapper
            # win — the type assertion below is what actually pins the behavior.
            pytest.param(ConfigOptions.REF_PARENT_TRAVERSAL_DEPTH, "notanumber", "invalid literal for int", id="ref-depth-non-integer"),
            pytest.param(ConfigOptions.MAX_COMPREHENSION_LENGTH, "notanumber", "invalid literal for int", id="max-comp-non-integer"),
            pytest.param(ConfigOptions.MAX_PARALLEL_ITERATIONS, "notanumber", "invalid literal for int", id="max-parallel-non-integer"),
            # A header entry that can never match would leave that credential in
            # the report without a word.
            pytest.param(ConfigOptions.REDACT_HEADERS, "Authorization:", "'Authorization:' is not a header name", id="redact-headers-not-a-name"),
            pytest.param(ConfigOptions.REDACT_HEADERS, '"Authorization', "No closing quotation", id="redact-headers-unbalanced-quote"),
            pytest.param(ConfigOptions.REDACT_QUERY_PARAMS, "'token", "No closing quotation", id="redact-query-unbalanced-quote"),
            pytest.param(ConfigOptions.REDACT_MESSAGE_KEYS, '"token', "No closing quotation", id="redact-message-keys-unbalanced-quote"),
            # An exception without a name shows nothing: a typo, or a space after it.
            pytest.param(ConfigOptions.REDACT_HEADERS, "!", "httpchain_redact_headers: '!' must be followed by a name", id="redact-headers-bare-exception"),
            pytest.param(ConfigOptions.REDACT_QUERY_PARAMS, "! token", "httpchain_redact_query_params: '!' must be followed by a name", id="redact-query-bare-exception"),
            pytest.param(ConfigOptions.REDACT_MESSAGE_KEYS, "pin, !", "httpchain_redact_message_keys: '!' must be followed by a name", id="redact-message-keys-bare-exception"),
            # The same two wrappers as a non-integer above, around pytest's own
            # "invalid truth value" message.
            pytest.param(ConfigOptions.HAR_REDACT, "maybe", "invalid truth value 'maybe'", id="har-redact-not-a-boolean"),
            pytest.param(ConfigOptions.COMPLETE_CHAINS, "maybe", "httpchain_complete_chains must be a boolean|invalid truth value", id="complete-chains-not-a-boolean"),
        ],
    )
    def test_invalid_config(self, pytester, option, value, match):
        pytester.makeini(f"[pytest]\n{option} = {value}\n")
        with pytest.raises(pytest.UsageError, match=match):
            pytester.parseconfigure()

    @pytest.mark.parametrize(
        ("option", "value", "match"),
        [
            pytest.param(ConfigOptions.REDACT_HEADERS, '["Authorization", 1]', "item at index 1 is int: 1", id="redact-headers-non-string-item"),
            pytest.param(ConfigOptions.REDACT_QUERY_PARAMS, '[["token"]]', r"item at index 0 is list: \['token'\]", id="redact-query-nested-list"),
            pytest.param(ConfigOptions.REDACT_MESSAGE_KEYS, '["token", false]', "item at index 1 is bool: False", id="redact-message-keys-non-string-item"),
        ],
    )
    def test_invalid_toml_list_item(self, pytester, option, value, match):
        """[tool.pytest.ini_options] hands a TOML list over unchecked (the
        native [tool.pytest] table has pytest check its items): a non-string
        item is a UsageError, not an INTERNALERROR from splitting it."""
        pytester.makepyprojecttoml(f"[tool.pytest.ini_options]\n{option} = {value}\n")
        with pytest.raises(pytest.UsageError, match=f"{option}: expects a list of strings, but {match}"):
            pytester.parseconfigure()


_DEFAULT_HEADERS = DEFAULT_REDACTION.headers


_DEFAULT_QUERY_PARAMS = DEFAULT_REDACTION.query_params


@pytest.mark.parametrize(
    ("ini", "headers", "query_params", "har_redacts"),
    [
        pytest.param("", _DEFAULT_HEADERS, _DEFAULT_QUERY_PARAMS, False, id="defaults"),
        # A list replaces the default rather than extending it.
        pytest.param("httpchain_redact_headers = X-Tenant-Secret", {"x-tenant-secret"}, _DEFAULT_QUERY_PARAMS, False, id="replaces-default"),
        pytest.param("httpchain_redact_headers = Authorization, Cookie", {"authorization", "cookie"}, _DEFAULT_QUERY_PARAMS, False, id="comma-separated"),
        pytest.param("httpchain_redact_query_params =\n    sig\n    Session_Id", _DEFAULT_HEADERS, {"sig", "session_id"}, False, id="one-per-line"),
        pytest.param("httpchain_redact_headers =\nhttpchain_redact_query_params =", set(), set(), False, id="empty-disables"),
        pytest.param("httpchain_redact_query_params = !signature", _DEFAULT_HEADERS, _DEFAULT_QUERY_PARAMS, False, id="exceptions-keep-the-default"),
        pytest.param("httpchain_har_redact = true", _DEFAULT_HEADERS, _DEFAULT_QUERY_PARAMS, True, id="har-redact"),
    ],
)
def test_redaction_rules_from_ini(pytester, ini, headers, query_params, har_redacts):
    """The report's rules, and the HAR's, which are the same rules under
    httpchain_har_redact and none otherwise."""
    pytester.makeini(f"[pytest]\n{ini}\n")
    config = pytester.parseconfigure()
    _start_scenario_hooks(config)

    redaction = config.stash[scenario_hooks._REDACTION]
    assert (redaction.headers, redaction.query_params) == (headers, query_params)
    assert config.stash[scenario_hooks._HAR_REDACTION] is (redaction if har_redacts else NO_REDACTION)


@pytest.mark.parametrize(
    ("ini", "message_keys"),
    [
        pytest.param("", DEFAULT_REDACTION.message_keys, id="defaults"),
        # Parsed as the query-parameter names are: a list replaces the
        # default, split at commas and whitespace, lowercased, any name taken.
        pytest.param("httpchain_redact_message_keys = Session-ID, x.secret", {"session-id", "x.secret"}, id="replaces-default"),
        pytest.param("httpchain_redact_message_keys =\n    pin\n    OTP", {"pin", "otp"}, id="one-per-line"),
        pytest.param("httpchain_redact_message_keys =", set(), id="empty-disables"),
        # A list of its own: emptying the header and query lists leaves it.
        pytest.param("httpchain_redact_headers =\nhttpchain_redact_query_params =", DEFAULT_REDACTION.message_keys, id="independent"),
    ],
)
def test_message_key_rules_from_ini(pytester, ini, message_keys):
    pytester.makeini(f"[pytest]\n{ini}\n")
    config = pytester.parseconfigure()
    _start_scenario_hooks(config)
    assert config.stash[scenario_hooks._REDACTION].message_keys == message_keys


def test_httpx_request_log_is_redacted_for_the_session(pytester):
    """httpx logs every request's URL at INFO, which a run capturing INFO
    prints with a failure's report: the session's rules apply to it, and the
    filter leaves with the session (an in-process run must not leave it behind)."""
    config = pytester.parseconfigure()
    httpx_logger = logging.getLogger("httpx")
    log_filter = config.stash[_HTTPX_LOG_FILTER]
    assert log_filter in httpx_logger.filters

    request_line = ("GET", httpx.URL("https://x.test/p?page=1&token=t"), "HTTP/1.1", 200, "OK")
    record = httpx_logger.makeRecord("httpx", logging.INFO, __file__, 1, 'HTTP Request: %s %s "%s %d %s"', request_line, None)
    unrelated = httpx_logger.makeRecord("httpx", logging.INFO, __file__, 1, "load_ssl_context verify=%r", (True,), None)
    assert log_filter.filter(record)
    assert log_filter.filter(unrelated)
    assert record.getMessage() == 'HTTP Request: GET https://x.test/p?page=1&token=[REDACTED] "HTTP/1.1 200 OK"'
    assert unrelated.getMessage() == "load_ssl_context verify=True"

    config._ensure_unconfigure()
    assert log_filter not in httpx_logger.filters


@pytest.mark.parametrize("module", [None, MagicMock()], ids=["dropped", "mock"])
def test_a_url_of_an_httpx_since_replaced_is_redacted(pytester, monkeypatch, module):
    """By a test, under a client that is still sending."""
    log_filter = pytester.parseconfigure().stash[_HTTPX_LOG_FILTER]
    record = logging.makeLogRecord({"msg": "%s", "args": (httpx.URL("https://x.test/?token=t"),)})
    monkeypatch.setitem(sys.modules, "httpx", module)
    assert log_filter.filter(record)
    assert record.getMessage() == "https://x.test/?token=[REDACTED]"


def _collect_parent(suffix: str) -> MagicMock:
    parent = MagicMock()
    parent.config.getini.return_value = suffix
    return parent


@pytest.mark.parametrize(
    ("suffix", "filename", "expected_name"),
    [
        ("http", "test_example.http.json", "example"),
        ("http", "test_my_api_test.http.json", "my_api_test"),
        ("api", "test_endpoint.api.json", "endpoint"),
        # JSON with comments, by the extension editors know it by.
        ("http", "test_example.http.jsonc", "example"),
        ("api", "test_endpoint.api.jsonc", "endpoint"),
        ("my-test", "test_example.my-test.json", "example"),
        # The suffix is matched literally, regex metacharacters included.
        ("v1.2", "test_example.v1.2.json", "example"),
    ],
)
def test_collect_file_matches(suffix, filename, expected_name):
    parent = _collect_parent(suffix)
    file_path = Path("/some/path") / filename
    with patch("pytest_httpchain.plugin.JsonModule") as json_module:
        assert pytest_collect_file(file_path, parent) is json_module.from_parent.return_value
    json_module.from_parent.assert_called_once_with(parent, path=file_path, name=expected_name)


@pytest.mark.parametrize(
    ("suffix", "filename"),
    [
        ("http", "test_example.api.json"),
        ("http", "example.http.json"),
        ("http", "test_example.http.yaml"),
        ("http", "test_example.http.jsonx"),
        ("http", "test_example.http.jsonc.bak"),
        ("http", "test_example.json"),
        ("http", "test_example.jsonc"),
        ("http", "test_example.py"),
        ("http", "test_.http.json"),
        # Unescaped, the '.' in the suffix would match any character.
        ("v1.2", "test_example.v1X2.json"),
    ],
)
def test_collect_file_ignores(suffix, filename):
    assert pytest_collect_file(Path("/some/path") / filename, _collect_parent(suffix)) is None


def test_a_warning_on_a_scenario_s_file_is_in_the_scenario_file(pytester):
    """A module-scoped fixture's ``request.node.warn`` is raised on the
    scenario's file (`JsonModule.warn`). pytest raises it where the node's
    Python object is, and the file's is a stand-in module, in no file, so
    the warnings summary listed it under ``:0``. It is raised in the
    scenario file, by its whole path as for a Python test's module, on no
    line of it; and with a filter that makes it an error, the report ends on
    the line that raised it. What is no warning, pytest still refuses. The
    scenario's class does the same (`scenario_hooks.JsonClass.warn`, pinned
    in test_scenario_hooks.py)."""
    path = pytester.path / "test_orders.http.json"
    path.write_text(json.dumps({"stages": [{"name": "login", "request": {"url": "https://x.test/login"}, "response": [{"verify": {"status": 200}}]}]}))
    items, _ = pytester.inline_genitems()
    node = items[0].getparent(pytest.Module)
    assert node is not None
    with pytest.warns(UserWarning, match="recorded twice") as caught:
        node.warn(UserWarning("recorded twice"))
    assert [(warning.filename, warning.lineno) for warning in caught] == [(str(path), 0)]
    with pytest.raises(ValueError, match="warning must be an instance of Warning"):
        node.warn("recorded twice")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(UserWarning, match="recorded twice") as raised:
            node.warn(UserWarning("recorded twice"))
    assert [entry.name for entry in raised.traceback.filter(raised)] == ["test_a_warning_on_a_scenario_s_file_is_in_the_scenario_file"]
