import json
import logging
import re
import weakref
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

import pytest_httpchain.plugin as plugin_module
from pytest_httpchain.carrier import Carrier
from pytest_httpchain.constants import ConfigOptions
from pytest_httpchain.models import Scenario
from pytest_httpchain.parallel_stats import ParallelStats, parallel_stats
from pytest_httpchain.plugin import (
    _CONNECTION_CLEANUP_INTERRUPT,
    _HAR_REDACTION,
    _HTTPX_LOG_FILTER,
    _LAST_ITEM,
    _REDACTION,
    _earlier_hops,
    _fixture_scopes,
    _format_section,
    _LoggedAborts,
    _marked_parameters,
    _passed_sections_shown,
    _register_connection_finalizers,
    _sections_will_be_shown,
    _shown_exchange_suffix,
    pytest_collect_file,
    pytest_collection_modifyitems,
    pytest_runtest_makereport,
    pytest_runtest_setup,
    pytest_runtest_teardown,
    pytest_sessionfinish,
)
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION


class TestFixtureScopes:
    def test_closest_definition_without_parametrize(self):
        item = SimpleNamespace(_fixtureinfo=SimpleNamespace(name2fixturedefs={"resource": [SimpleNamespace(scope="session"), SimpleNamespace(scope="class")], "missing": []}))
        assert _fixture_scopes(item) == {"resource": "class"}

    def test_parametrize_overrides_only_its_fixtures(self):
        item = SimpleNamespace(
            _fixtureinfo=SimpleNamespace(name2fixturedefs={"resource": [SimpleNamespace(scope="class")], "server": [SimpleNamespace(scope="module")]}),
            callspec=SimpleNamespace(_arg2scope={"resource": SimpleNamespace(value="function")}),
        )
        assert _fixture_scopes(item) == {"resource": "function", "server": "module"}

    def test_missing_fixture_info_is_unknown(self):
        assert _fixture_scopes(SimpleNamespace()) == {}


def test_marked_parameters_are_those_of_marks():
    """Not a param of a fixture's own, which pytest keeps beside them."""
    forms: tuple[Any, ...] = ("a, b", ["c", "d"])
    marks = [*(pytest.mark.parametrize(names, [(1, 2)]).mark for names in forms), pytest.mark.parametrize(argnames="e", argvalues=[1], indirect=True).mark]
    item: Any = SimpleNamespace(iter_markers=lambda name: marks if name == "parametrize" else [], callspec=SimpleNamespace(params={"a": 1, "own": 1}))
    assert _marked_parameters(item) == {"a", "b", "c", "d", "e"}


@pytest.fixture
def connection_finalizers():
    class_callbacks, parent_callbacks, local_callbacks = [], [], []
    parent = MagicMock(cached_result=(object(), None, None))
    parent.addfinalizer.side_effect = parent_callbacks.append
    local = MagicMock(cached_result=(object(), None, None))
    local.addfinalizer.side_effect = local_callbacks.append
    class_node = SimpleNamespace(stash=pytest.Stash(), addfinalizer=class_callbacks.append)
    cls = type(
        "_Scenario",
        (Carrier,),
        {
            "scenario": Scenario(fixtures=["pool", "local"]),
            "connections": MagicMock(),
            "fixture_scopes": {"pool": "class", "local": "function"},
            "begin_chain": MagicMock(),
        },
    )
    item = SimpleNamespace(
        cls=cls,
        nodeid="test_x.http.json::x::test 0 - s",
        stash=pytest.Stash(),
        config=MagicMock(),
        getparent=lambda _: class_node,
        get_closest_marker=lambda _: None,
        iter_markers=lambda _: [],
        _request=SimpleNamespace(_fixture_defs={"pool": parent, "local": local}),
    )
    item.config.stash = pytest.Stash()
    return SimpleNamespace(cls=cls, item=item, parent=parent, class_callbacks=class_callbacks, parent_callbacks=parent_callbacks, local_callbacks=local_callbacks)


class TestAbortFromTheLoggedReport:
    """pytest-retry reports its later attempts without `makereport`, which it
    may wrap: the report it logs is then the first word of their failure."""

    @staticmethod
    def _logged(connection_finalizers, **report):
        state = connection_finalizers
        state.item.config.stash[_LAST_ITEM] = (state.item, MagicMock())
        state.cls.aborted = False
        _LoggedAborts(state.item.config).pytest_runtest_logreport(SimpleNamespace(**{"nodeid": state.item.nodeid, "failed": True, **report}))
        return state.cls.aborted

    def test_a_failed_report_of_the_running_item_aborts_its_chain(self, connection_finalizers):
        assert self._logged(connection_finalizers)

    def test_the_stage_is_known_until_it_is_run_again(self, connection_finalizers):
        cls = connection_finalizers.cls
        start = cls.start_item()
        self._logged(connection_finalizers)
        assert cls.stopped_by == (0, False)
        cls.restart_item(start)
        assert cls.stopped_by is None

    @pytest.mark.parametrize("report", [pytest.param({"failed": False}, id="passed"), pytest.param({"nodeid": "test_y.py::test_other"}, id="another-item")])
    def test_any_other_report_does_not(self, connection_finalizers, report):
        assert not self._logged(connection_finalizers, **report)

    def test_a_run_without_scenarios_has_none_to_abort(self, pytester):
        _LoggedAborts(pytester.parseconfig()).pytest_runtest_logreport(SimpleNamespace(nodeid="t", failed=True))


class TestConnectionFinalizers:
    def test_registers_once_and_captures_each_chain_registry(self, connection_finalizers):
        state = connection_finalizers
        first = state.cls.connections
        _register_connection_finalizers(state.item, state.cls)
        _register_connection_finalizers(state.item, state.cls)
        assert len(state.class_callbacks) == len(state.parent_callbacks) == 1
        assert state.local_callbacks == [], "a function fixture must not close connections between stages"

        second = state.cls.connections = MagicMock()
        _register_connection_finalizers(state.item, state.cls)
        assert len(state.class_callbacks) == len(state.parent_callbacks) == 2
        state.parent_callbacks[0]()
        first.close_all.assert_called_once_with()
        second.close_all.assert_not_called()
        state.class_callbacks[1]()
        second.close_all.assert_called_once_with()

    def test_replaced_parent_is_registered_again_in_the_same_chain(self, connection_finalizers):
        state = connection_finalizers
        _register_connection_finalizers(state.item, state.cls)
        state.parent_callbacks.pop()()  # pytest finishes the old fixture instance
        state.parent.cached_result = (object(), None, None)
        _register_connection_finalizers(state.item, state.cls)
        assert len(state.class_callbacks) == len(state.parent_callbacks) == 1
        state.parent_callbacks[0]()
        assert state.cls.connections.close_all.call_count == 2

    def test_finished_parent_releases_its_cached_fixture_value(self, connection_finalizers):
        state = connection_finalizers

        class Payload:
            pass

        payload = Payload()
        reference = weakref.ref(payload)
        state.parent.cached_result = (payload, None, None)
        _register_connection_finalizers(state.item, state.cls)
        state.parent.reset_mock()  # discard mock call records retaining the callback
        state.parent.cached_result = None
        del payload
        assert reference() is not None
        state.parent_callbacks.pop()()
        assert reference() is None

    def test_setup_registers_only_after_fixtures_succeed(self, connection_finalizers):
        state = connection_finalizers
        with patch("pytest_httpchain.plugin._fixture_scopes", return_value=state.cls.fixture_scopes):
            hook = pytest_runtest_setup(state.item)
            next(hook)
            assert state.class_callbacks == state.parent_callbacks == []
            with pytest.raises(StopIteration):
                next(hook)
        assert len(state.class_callbacks) == len(state.parent_callbacks) == 1

        with patch("pytest_httpchain.plugin._fixture_scopes", return_value=state.cls.fixture_scopes):
            hook = pytest_runtest_setup(state.item)
            next(hook)
            with pytest.raises(RuntimeError, match="fixture setup failed"):
                hook.throw(RuntimeError("fixture setup failed"))
        assert len(state.class_callbacks) == len(state.parent_callbacks) == 1

    def test_cleanup_interrupt_waits_for_the_native_teardown(self, connection_finalizers):
        state = connection_finalizers
        interrupt = KeyboardInterrupt("adapter close")
        state.cls.connections.close_all.side_effect = interrupt
        _register_connection_finalizers(state.item, state.cls)
        hook = pytest_runtest_teardown(state.item)
        next(hook)
        state.class_callbacks[0]()
        state.parent_callbacks[0]()
        assert state.item.config.stash[_CONNECTION_CLEANUP_INTERRUPT] is interrupt
        with pytest.raises(KeyboardInterrupt) as caught:
            next(hook)
        assert caught.value is interrupt
        assert _CONNECTION_CLEANUP_INTERRUPT not in state.item.config.stash

    @pytest.mark.parametrize(
        ("interrupt", "returncode"),
        [(KeyboardInterrupt("close"), 2), (SystemExit(7), 7), (pytest.exit.Exception("close", returncode=0), 0)],
        ids=["keyboard", "system-exit", "pytest-exit-zero"],
    )
    def test_sessionfinish_preserves_an_interrupted_cleanup_exit_code(self, interrupt, returncode):
        config = SimpleNamespace(stash=pytest.Stash())
        hook = pytest_sessionfinish(SimpleNamespace(config=config))
        next(hook)
        config.stash[_CONNECTION_CLEANUP_INTERRUPT] = interrupt
        with pytest.raises(pytest.exit.Exception) as caught:
            next(hook)
        assert caught.value.returncode == returncode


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
    """Read once at configure time: the report's rules, and the HAR's, which
    are the same rules under httpchain_har_redact and none otherwise."""
    pytester.makeini(f"[pytest]\n{ini}\n")
    config = pytester.parseconfigure()

    redaction = config.stash[_REDACTION]
    assert (redaction.headers, redaction.query_params) == (headers, query_params)
    assert config.stash[_HAR_REDACTION] is (redaction if har_redacts else NO_REDACTION)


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
    assert config.stash[_REDACTION].message_keys == message_keys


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


def test_regroup_tiebreak_survives_xdist_nodeid_rewrite():
    """Up to pytest 9.1 an item hashes its ``_nodeid``, and an xdist loadgroup
    worker rewrites ``_nodeid`` between the hook's pre-yield recording of
    collection order and its post-yield regroup. Positions keyed by the item
    were then found or missed depending on each worker's hash seed, so workers
    ordered a parametrized stage's instances differently and xdist aborted with
    "Different tests were collected"."""

    class _Scenario(Carrier):
        pass

    class _Item:  # pytest <= 9.1: Node.__hash__ is hash(self._nodeid)
        def __init__(self, param: int):
            self.cls = _Scenario
            self.function = SimpleNamespace(_httpchain_stage_index=0)
            self.stash = pytest.Stash()
            self._nodeid = f"f.json::_Scenario::test 0 - s0[{param}]"

        def __hash__(self) -> int:
            return hash(self._nodeid)

    collected = [_Item(p) for p in range(20)]
    items: list[Any] = list(collected)
    hook = pytest_collection_modifyitems(SimpleNamespace(stash=pytest.Stash()), items)
    next(hook)
    items.reverse()  # a sorter (pytest-randomly, --ff, ...)
    for item in items:  # what an xdist loadgroup worker does
        item._nodeid = f"{item._nodeid}@f.json"
    with pytest.raises(StopIteration):
        next(hook)
    assert items == collected


def test_format_section_reports_formatter_failure():
    """Reporting must never break the report: a formatter that raises becomes
    the section's text."""

    def broken(_exchange):
        raise ValueError("boom")

    assert _format_section("request", broken, object()) == "<Error formatting request: boom>"


def _hop(status: int, **headers: str) -> httpx.Response:
    return httpx.Response(status, headers=headers)


@pytest.mark.parametrize(
    ("history", "label"),
    [
        pytest.param([], "", id="none"),
        pytest.param([_hop(302, Location="/b")], " (after 1 redirect)", id="redirect"),
        pytest.param([_hop(301, Location="/b"), _hop(307, Location="/c")], " (after 2 redirects)", id="redirects"),
        # A digest challenge's 401 is in the same history, and is no redirect.
        pytest.param([_hop(401, **{"WWW-Authenticate": "Digest"})], " (after 1 auth exchange)", id="auth-exchange"),
        pytest.param([_hop(302, Location="/b"), _hop(401)], " (after 1 redirect and 1 auth exchange)", id="both"),
    ],
)
def test_earlier_hops_label(history, label):
    """The report shows the last response httpx got, and says what came before it."""
    assert _earlier_hops(history) == label


def _shown(*, iterations: int = 1, failing: bool = False, attempt: tuple[int, int] | None = None, history: list[httpx.Response] | None = None) -> SimpleNamespace:
    """A carrier class's record of the exchange its report sections show; a
    response only where a ``history`` is given."""
    response = None if history is None else httpx.Response(200, history=history)
    return SimpleNamespace(last_iterations_attempted=iterations, last_shown_exchange_is_failed=failing, last_shown_attempt=attempt, last_response=response)


@pytest.mark.parametrize(
    ("carrier_class", "failed", "suffix"),
    [
        pytest.param(_shown(), False, "", id="only-exchange"),
        pytest.param(_shown(), True, "", id="only-exchange-failed"),
        pytest.param(_shown(history=[]), False, "", id="response-first-hop"),
        # A parallel stage shows one exchange of many, and says which.
        pytest.param(_shown(iterations=9), False, " (last of 9 parallel iterations)", id="parallel-passed"),
        pytest.param(_shown(iterations=9, failing=True), True, " (failing of 9 parallel iterations)", id="parallel-failing"),
        # A failure that recorded no request shows the last completed
        # iteration, which is not the failing one.
        pytest.param(_shown(iterations=3), True, " (last completed of 3 parallel iterations)", id="parallel-last-completed"),
        # The failing exchange is named so whatever the outcome: an expected
        # failure's report is not failed.
        pytest.param(_shown(iterations=4, failing=True), False, " (failing of 4 parallel iterations)", id="parallel-failing-xfail"),
        # A retried stage shows its last attempt.
        pytest.param(_shown(attempt=(3, 5)), True, " (attempt 3 of 5)", id="retried"),
        pytest.param(_shown(iterations=2, failing=True, attempt=(3, 3)), True, " (failing of 2 parallel iterations, attempt 3 of 3)", id="parallel-retried"),
        # The response shown is the final hop's.
        pytest.param(_shown(history=[_hop(302, Location="/b")]), False, " (after 1 redirect)", id="redirected"),
        pytest.param(
            _shown(attempt=(2, 2), history=[_hop(302, Location="/b"), _hop(401)]), True, " (attempt 2 of 2) (after 1 redirect and 1 auth exchange)", id="retried-redirected"
        ),
    ],
)
def test_shown_exchange_suffix(carrier_class, failed, suffix):
    """What the report section titles add to say which exchange they show."""
    assert _shown_exchange_suffix(carrier_class, failed) == suffix


class TestReportSectionsBuiltOnlyWhenShown:
    """Formatting an exchange parses and re-serializes the whole body, and on a
    suite of thousands of passing stages nothing ever prints the result — but
    -rA/-rP do print it, so the guard must not cost those runs their output."""

    @pytest.mark.parametrize(
        ("args", "failed", "expected"),
        [
            pytest.param((), True, True, id="failed"),
            # Default reportchars ('fE') renders no PASSES block at all.
            pytest.param((), False, False, id="passed-default"),
            pytest.param(("-rA",), False, True, id="passed-rA"),
            pytest.param(("-rP",), False, True, id="passed-rP"),
            pytest.param(("-rfEP",), False, True, id="passed-rfEP"),
            # --xfail-tb renders the XFAILURES block, whose reports are 'skipped'.
            pytest.param(("--xfail-tb",), False, True, id="xfail-tb"),
        ],
    )
    def test_sections_will_be_shown(self, pytester, args, failed, expected):
        assert _sections_will_be_shown(pytester.parseconfigure(*args), MagicMock(failed=failed)) is expected

    @pytest.mark.parametrize(("args", "shown"), [((), False), (("-rP",), True), (("-rA",), True), (("--xfail-tb",), True)], ids=["default", "rP", "rA", "xfail-tb"])
    def test_passed_sections_shown(self, pytester, args, shown):
        """What a connection stage that passes goes by for its snapshot
        (`Carrier.snapshot_passed_exchanges`): in full only where pytest
        prints a passing report's sections."""
        assert _passed_sections_shown(pytester.parseconfigure(*args)) is shown

    def test_an_xfail_stage_snapshots_in_full(self, pytester):
        """A stage marked xfail is reported failed when it passes (strict), and
        its sections printed: its connection snapshot is the full one."""
        pytester.makeconftest("")
        pytester.makepyfile(
            adapters="""
            class Adapter:
                def __init__(self): self.sent = []
                def connect(self, timeout): return {"ok": True}
                def send(self, message): self.sent.append(message)
                def receive(self, timeout):
                    import time
                    time.sleep(timeout)
                def close(self): pass
                def debug_info(self): return "ADAPTER-DEBUG"
            """
        )
        scenario = {
            "connections": {"dev": {"adapter": "adapters:Adapter"}},
            "stages": [
                {"name": "known bug", "marks": ["xfail(strict=True)"], "connection": {"name": "dev", "open": True}},
                {"name": "plain", "always_run": True, "connection": {"name": "dev", "send": {"op": "x"}}},
            ],
        }
        pytester.path.joinpath("test_xpass.http.json").write_text(json.dumps(scenario))
        result = pytester.runpytest("-rP")
        result.assert_outcomes(failed=1, passed=1)
        text = result.stdout.str()
        assert text.count("debug_info():\nADAPTER-DEBUG") == 2  # -rP prints the passing stage's too
        result = pytester.runpytest()
        assert result.stdout.str().count("debug_info():\nADAPTER-DEBUG") == 1, "the strict XPASS alone is printed, in full"

    def test_worker_without_terminal_reporter_formats_everything(self, pytester):
        """An xdist worker unregisters the terminal reporter and ships its
        sections to the controller, which does the rendering: the worker cannot
        tell what will be shown, so it must not drop anything."""
        config = pytester.parseconfigure()
        config.pluginmanager.unregister(name="terminalreporter")
        assert _sections_will_be_shown(config, MagicMock(failed=False))

    @staticmethod
    def _run_hook(
        config, *, failed: bool, request: httpx.Request | None = None, history: list[httpx.Response] | None = None, stats: ParallelStats | None = None
    ) -> list[tuple[str, str]]:
        """Drive the report hook over one recorded exchange, and a parallel
        stage's ``stats`` when given, returning the sections it attached."""
        if request is None:
            request = httpx.Request("GET", "https://example.com/")
        response = httpx.Response(200, json={"a": 1}, request=request, history=history)

        class _Scenario(Carrier):
            last_request = request
            last_response = response
            last_exchanges = [(request, response, None)]
            last_parallel_stats = stats

        report = MagicMock(failed=failed, skipped=False, sections=[])
        # `cls` is reserved by Mock's own constructor, so it is set afterwards.
        item = MagicMock(config=config, nodeid="t::s")
        item.cls = _Scenario
        hook = pytest_runtest_makereport(item, MagicMock(when="call"))
        hook.send(None)
        with pytest.raises(StopIteration):
            hook.send(report)
        return report.sections

    @pytest.mark.parametrize(
        ("args", "failed", "expected"),
        [
            pytest.param((), False, [], id="passed"),
            pytest.param((), True, ["HTTP Request", "HTTP Request (curl)", "HTTP Response"], id="failed"),
            pytest.param(("-rA",), False, ["HTTP Request", "HTTP Request (curl)", "HTTP Response"], id="passed-with-rA"),
        ],
    )
    def test_hook_formats_only_when_the_sections_will_be_read(self, pytester, args, failed, expected):
        assert [title for title, _ in self._run_hook(pytester.parseconfigure(*args), failed=failed)] == expected

    @pytest.mark.parametrize(
        ("args", "shown"),
        [
            pytest.param((), "[REDACTED]", id="redacted"),
            pytest.param(("-o", "httpchain_redact_headers="), "Bearer s3cret", id="redaction-off"),
        ],
    )
    def test_curl_section_follows_the_request_section(self, pytester, args, shown):
        """The same request under the same label, through the same redaction."""
        request = httpx.Request("GET", "https://example.com/final", headers={"authorization": "Bearer s3cret"})
        hop = httpx.Response(302, headers={"location": "/final"}, request=httpx.Request("GET", "https://example.com/start"))
        sections = dict(self._run_hook(pytester.parseconfigure(*args), failed=True, request=request, history=[hop]))
        assert list(sections) == ["HTTP Request (after 1 redirect)", "HTTP Request (curl) (after 1 redirect)", "HTTP Response (after 1 redirect)"]
        assert f"authorization: {shown}" in sections["HTTP Request (after 1 redirect)"]
        assert sections["HTTP Request (curl) (after 1 redirect)"].endswith(f"curl -X GET 'https://example.com/final' \\\n  -H 'authorization: {shown}'")

    @pytest.mark.parametrize(
        ("args", "failed", "expected"),
        [
            pytest.param((), False, [], id="passed"),
            pytest.param((), True, ["Parallel Summary", "HTTP Request", "HTTP Request (curl)", "HTTP Response"], id="failed"),
            pytest.param(("-rA",), False, ["Parallel Summary", "HTTP Request", "HTTP Request (curl)", "HTTP Response"], id="passed-with-rA"),
        ],
    )
    def test_parallel_summary_comes_first_when_the_sections_will_be_read(self, pytester, args, failed, expected):
        stats = parallel_stats(["passed", "failed"], [0.01, 0.02], 0.1)
        sections = self._run_hook(pytester.parseconfigure(*args), failed=failed, stats=stats)
        assert [title for title, _ in sections] == expected
        if sections:
            assert sections[0][1] == stats.summary()

    def test_har_write_failure_is_logged_not_raised(self, pytester, tmp_path, caplog):
        not_a_dir = tmp_path / "file"
        not_a_dir.write_text("")
        config = pytester.parseconfigure("--httpchain-output-dir", str(not_a_dir))

        with caplog.at_level(logging.WARNING, logger="pytest_httpchain.plugin"):
            sections = self._run_hook(config, failed=True)

        assert [title for title, _ in sections] == ["HTTP Request", "HTTP Request (curl)", "HTTP Response"]
        assert [record.getMessage().split(": ", 1)[0] for record in caplog.records] == ["Failed to write HAR file for t::s"]


def test_no_dependency_is_taken_for_a_user_function():
    """A timeout can end a stage in any of them, and the report starts at the
    first function that is not the plugin's or theirs, with its arguments."""
    declared = {re.match(r"[\w.-]+", requirement)[0].lower() for requirement in metadata.requires("pytest-httpchain") or [] if "extra ==" not in requirement}
    packages = {package for package, owners in metadata.packages_distributions().items() if declared.intersection(map(str.lower, owners))}
    assert {"httpx", "jsonschema", "simpleeval"} <= packages
    assert packages - plugin_module._CALLERS == set()
