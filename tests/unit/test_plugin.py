"""The plugin's start: its settings, what it collects, and what waits for a
scenario (`scenario_hooks`)."""

import inspect
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

import pytest_httpchain
from pytest_httpchain import connections, scenario_hooks
from pytest_httpchain.constants import ConfigOptions
from pytest_httpchain.plugin import _HTTPX_LOG_FILTER, _SCENARIO_HOOKS, _LoggedAborts, _start_scenario_hooks, pytest_collect_file
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION


def test_the_package_offers_what_it_imports_later():
    assert pytest_httpchain.ProtocolAdapter is connections.ProtocolAdapter
    assert {name for name in pytest_httpchain.__all__ if hasattr(pytest_httpchain, name)} == {"ProtocolAdapter", "ScenarioValidationWarning"}
    assert "ProtocolAdapter" in dir(pytest_httpchain)
    with pytest.raises(AttributeError, match="module 'pytest_httpchain' has no attribute 'Adapter'"):
        _ = pytest_httpchain.Adapter


@pytest.mark.parametrize(
    ("hook", "called"),
    [
        *((hook, hook) for hook in ("pytest_collection_modifyitems", "pytest_runtest_setup", "pytest_runtest_teardown", "pytest_runtest_makereport", "pytest_sessionfinish")),
        *((hook, hook) for hook in ("pytest_itemcollected", "pytest_collection_finish", "pytest_report_collectionfinish")),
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
    known = {"config": config, "session": SimpleNamespace(config=config), "item": SimpleNamespace(config=config)}
    ours = [plugin for plugin in config.pluginmanager.get_plugins() if getattr(plugin, "__module__", getattr(plugin, "__name__", "")) == "pytest_httpchain.plugin"]
    others = [plugin for plugin in config.pluginmanager.get_plugins() if plugin not in ours]
    caller = config.pluginmanager.subset_hook_caller(hook, others)
    caller(**{name: known.get(name, MagicMock()) for name in caller.spec.argnames})
    assert calls == [called]


def test_a_failed_report_in_a_run_without_scenarios(pytester):
    _LoggedAborts(pytester.parseconfig()).pytest_runtest_logreport(SimpleNamespace(nodeid="t", failed=True))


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
