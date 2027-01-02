import json
import logging
import re
import warnings
import weakref
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest

import pytest_httpchain.carrier as carrier_module
from pytest_httpchain import scenario_hooks
from pytest_httpchain.carrier import Carrier, GivenParameter
from pytest_httpchain.chains import CHAIN_KEY, call_positions, high_scoped_params
from pytest_httpchain.models import Scenario
from pytest_httpchain.parallel_stats import ParallelStats, parallel_stats
from pytest_httpchain.plugin import _start_scenario_hooks
from pytest_httpchain.scenario_hooks import (
    _CALLERS,
    _CONNECTION_CLEANUP_INTERRUPT,
    _LAST_ITEM,
    _CallPositions,
    _dist_mode,
    _earlier_hops,
    _fixture_scopes,
    _format_section,
    _given_parameters,
    _passed_sections_shown,
    _register_connection_finalizers,
    _sections_will_be_shown,
    _shown_exchange_suffix,
    abort_reported,
    pytest_collection_modifyitems,
    pytest_runtest_makereport,
    pytest_runtest_setup,
    pytest_runtest_teardown,
    pytest_sessionfinish,
)


@pytest.mark.parametrize(
    ("args", "mode"),
    [
        pytest.param((), "no", id="no-xdist-option"),
        # A mode in `addopts`, meant for the runs with -n.
        pytest.param(("--dist", "worksteal"), "no", id="mode-without-workers"),
        pytest.param(("--tx", "popen", "--dist", "worksteal"), "worksteal", id="workers"),
        # xdist starts no worker to list the tests.
        pytest.param(("--tx", "popen", "--dist", "worksteal", "--collect-only"), "no", id="collect-only"),
    ],
)
def test_dist_mode_is_the_one_xdist_distributes_by(pytester, args, mode):
    """``--tx`` is what ``-n`` becomes once pytest's main has run, which
    `parseconfigure` stops short of."""
    assert _dist_mode(pytester.parseconfigure(*args)) == mode


def test_a_stage_reports_its_scenario_file_as_where_it_is(pytester):
    """pytest asks an item where it is (``reportinfo``), for what ends a
    ``-vv`` line, a JUnit testcase's ``file`` and ``line``, and where a skip
    mark skipped it. A stage is in its scenario file, on no line of it that is
    known (0, as pytest's own example of a test that is no Python has it),
    not in the plugin's one function that every stage is a call of. The name
    that heads its failure stays pytest's."""
    stages = [
        {"name": "login", "request": {"url": "https://x.test/login"}, "response": [{"verify": {"status": 200}}]},
        {"name": "read", "parametrize": [{"individual": {"n": [1, 2]}}], "request": {"url": "https://x.test/{{ n }}"}, "response": [{"verify": {"status": 200}}]},
    ]
    path = pytester.path / "test_orders.http.json"
    path.write_text(json.dumps({"stages": stages}))
    items, _ = pytester.inline_genitems()
    names = ["orders.test 0 - login", "orders.test 1 - read[1]", "orders.test 1 - read[2]"]
    assert [item.reportinfo() for item in items] == [(path, 0, name) for name in names]
    assert [item.location for item in items] == [("test_orders.http.json", 0, name) for name in names]


def test_a_warning_on_a_stage_is_on_no_line_of_its_scenario_file(pytester):
    """pytest raises a warning on an item (``Node.warn``: its own
    ``record_property`` under ``--junitxml``, a fixture's
    ``request.node.warn``) on the line after the one the item reports, and its
    warnings summary quotes that line of the file. For a stage that would be
    the scenario's first line, which may be the whole file, with the
    credentials a report hides: the warning is raised in the file, as pytest
    names it, on no line of it. What is no warning, pytest still refuses.

    A filter can make the warning an error (``-W error``), and its report
    ends on the line that raised it on the stage, as a Python test's does: no
    function of the plugin's is the place to look."""
    path = pytester.path / "test_orders.http.json"
    path.write_text(json.dumps({"stages": [{"name": "login", "request": {"url": "https://x.test/login"}, "response": [{"verify": {"status": 200}}]}]}))
    items, _ = pytester.inline_genitems()
    with pytest.warns(UserWarning, match="recorded twice") as caught:
        items[0].warn(UserWarning("recorded twice"))
    assert [(warning.filename, warning.lineno) for warning in caught] == [("test_orders.http.json", 0)]
    with pytest.raises(ValueError, match="warning must be an instance of Warning"):
        items[0].warn("recorded twice")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(UserWarning, match="recorded twice") as raised:
            items[0].warn(UserWarning("recorded twice"))
    assert [entry.name for entry in raised.traceback.filter(raised)] == ["test_a_warning_on_a_stage_is_on_no_line_of_its_scenario_file"]


def test_a_warning_on_a_scenario_s_class_is_in_the_scenario_file(pytester):
    """A class-scoped fixture's ``request.node.warn`` is raised on the
    scenario's class. pytest raises it where the node's Python object is:
    for the class the plugin's factory.py, which makes every scenario's. It
    is raised in the scenario file, by its whole path as for a Python test's
    class, on no line of it; and with a filter that makes it an error, the
    report ends on the line that raised it. The file's node does the same
    (`plugin.JsonModule.warn`, pinned in test_plugin.py)."""
    path = pytester.path / "test_orders.http.json"
    path.write_text(json.dumps({"stages": [{"name": "login", "request": {"url": "https://x.test/login"}, "response": [{"verify": {"status": 200}}]}]}))
    items, _ = pytester.inline_genitems()
    node = items[0].getparent(pytest.Class)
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
    assert [entry.name for entry in raised.traceback.filter(raised)] == ["test_a_warning_on_a_scenario_s_class_is_in_the_scenario_file"]


def _regions(values: str) -> dict[str, Any]:
    """A scenario run once per ``region`` of a class-scoped ``parametrize``
    mark, whose middle stage has a ``parametrize`` of its own."""

    def one(name: str, **fields: Any) -> dict[str, Any]:
        return {"name": name, "request": {"url": "https://x.test/{{ region }}"}, "response": [{"verify": {"status": 200}}], **fields}

    stages = [one("login"), one("create", parametrize=[{"individual": {"size": ["s", "l"]}}]), one("read")]
    return {"fixtures": ["region"], "marks": [f"parametrize('region', {values}, scope='class')"], "stages": stages}


class TestCallsNumberedByPosition:
    """Which parameter set each call of a scenario's stage has: where its
    value stands in its ``parametrize`` call, read as the
    ``pytest_generate_tests`` hooks end, as pytest then numbers a value given
    in place of a fixture by the stage's calls."""

    def test_each_item_gets_the_positions_of_its_call(self, pytester):
        """Through a real collection: the two runs of a value listed twice
        are two chains, each in stage order. What was read of the calls is
        dropped once the class has its items, as pytest keeps the plugin
        that read it."""
        pytester.path.joinpath("test_orders.http.json").write_text(json.dumps(_regions("['e', 'e']")))
        items: list[Any] = []
        readers: list[_CallPositions] = []

        class Collected:
            def pytest_plugin_registered(self, plugin):
                if isinstance(plugin, _CallPositions):
                    readers.append(plugin)

            @pytest.hookimpl(trylast=True)
            def pytest_collection_finish(self, session):
                items.extend(session.items)

        pytester.inline_run("--collect-only", plugins=[Collected()])
        one_run = ["login[{}]", "create[s-{}]", "create[l-{}]", "read[{}]"]
        assert [item.name.partition(" - ")[2] for item in items] == [name.format(region) for region in ("e0", "e1") for name in one_run]
        assert [high_scoped_params(item) for item in items] == [{"region": number} for number in (0, 1) for _ in one_run]
        assert [item.stash[CHAIN_KEY] for item in items] == [(("region", number),) for number in (0, 1) for _ in one_run]
        assert [item.callspec.indices["region"] for item in items if "create" in item.name] == [0, 2, 1, 3], "pytest's own: its number among the stage's calls"
        assert [reader.recorded for reader in readers] == [[]]

    @pytest.mark.parametrize("fails", [False, True], ids=["collected", "a-hook-fails"])
    def test_a_scenario_s_calls_alone_are_read(self, pytester, monkeypatch, fails):
        """The plugin's hook is registered for as long as pytest makes a
        scenario's items, whether it can or another hook fails: a Python
        test's calls, before the scenario or after it, are made without."""
        read = []
        monkeypatch.setattr(scenario_hooks, "call_positions", lambda metafunc: read.append(metafunc.definition.nodeid) or call_positions(metafunc))
        made: dict[str, int] = {}

        class Hooks:
            def pytest_generate_tests(self, metafunc):
                hooks = metafunc.config.hook.pytest_generate_tests.get_hookimpls()
                made[metafunc.definition.nodeid] = sum(isinstance(hook.plugin, _CallPositions) for hook in hooks)
                if fails and "login" in metafunc.definition.name:
                    raise RuntimeError("no values")

        pytester.makepyfile(test_a="def test_before(): pass", test_z="def test_after(): pass")
        pytester.path.joinpath("test_orders.http.json").write_text(json.dumps(_regions("['eu', 'us']")))
        pytester.inline_run("--collect-only", plugins=[Hooks()])
        stages = [f"test_orders.http.json::orders::test {stage}" for stage in ("0 - login", "1 - create", "2 - read")]
        assert made == {"test_a.py::test_before": 0, **dict.fromkeys(stages[:1] if fails else stages, 1), "test_z.py::test_after": 0}
        assert read == ([] if fails else stages)

    def test_the_reader_is_not_in_the_report_of_another_hook_s_error(self, pytester):
        """For a stage, whose calls it reads, pytest prints every function
        between the scenario's class and the hook that failed."""
        pytester.makeconftest("def pytest_generate_tests(metafunc):\n    raise RuntimeError('no values')\n")
        pytester.path.joinpath("test_orders.http.json").write_text(json.dumps(_regions("['eu', 'us']")))
        result = pytester.runpytest("--tb=short")
        result.stdout.fnmatch_lines(["*ERROR collecting test_orders.http.json*", "conftest.py:2: in pytest_generate_tests", "E   RuntimeError: no values"])
        result.stdout.no_fnmatch_line("*scenario_hooks.py:*: in pytest_generate_tests")

    REFUSED = (
        "*ERROR collecting test_orders.http.json*",
        "With pytest * pytest-httpchain cannot tell which parameter set 'test 0 - login?eu?' has: "
        "its call was not in the metafunc's '_calls' when the pytest_generate_tests hooks had run",
    )

    def test_a_pytest_without_the_calls_fails_a_scenario_run_once_per_value(self, pytester, monkeypatch):
        """None is recorded then (`chains.call_positions`), and the
        scenario's collection fails by the name they are read under. One
        whose only parameters are a stage's own needs none, and is
        collected."""
        monkeypatch.setattr(scenario_hooks, "call_positions", lambda metafunc: call_positions(SimpleNamespace()))  # type: ignore[arg-type]
        pytester.path.joinpath("test_orders.http.json").write_text(json.dumps(_regions("['eu', 'us']")))
        pytester.path.joinpath("test_sizes.http.json").write_text(
            json.dumps(_regions("['eu', 'us']") | {"fixtures": [], "marks": [], "substitutions": [{"vars": {"region": "eu"}}]})
        )
        result = pytester.runpytest("--collect-only", "-q")
        result.stdout.fnmatch_lines(["test_sizes.http.json::sizes::test 0 - login", "test_sizes.http.json::sizes::test 1 - create?s?", *self.REFUSED])
        result.assert_outcomes(errors=1)

    @pytest.mark.parametrize(
        "hookimpl", ["wrapper=True", "wrapper=True, tryfirst=True", "hookwrapper=True, tryfirst=True"], ids=["wrapper", "tryfirst-wrapper", "tryfirst-old-style-wrapper"]
    )
    @pytest.mark.parametrize(
        ("scope", "collected"),
        [
            # They split the scenario into runs.
            ("class", ["login[eu]", "create[s-eu]", "create[l-eu]", "read[eu]", "login[us]", "create[s-us]", "create[l-us]", "read[us]"]),
            # They repeat each stage in place, as its own ``parametrize`` does.
            ("function", ["login[eu]", "login[us]", "create[s-eu]", "create[s-us]", "create[l-eu]", "create[l-us]", "read[eu]", "read[us]"]),
        ],
        ids=["for-the-class", "for-the-function"],
    )
    def test_a_call_made_once_the_other_hooks_have_returned(self, pytester, hookimpl, scope, collected):
        """A wrapper of ``pytest_generate_tests`` can parametrize after its
        ``yield``, and the calls of one that is tryfirst come after all those
        of the hooks registered before it. This one's are read all the same,
        though its conftest is loaded once a first scenario is collected: the
        plugin's hook is registered later still."""
        subdirectory = pytester.mkdir("zone")
        subdirectory.joinpath("conftest.py").write_text(
            "import pytest\n\n"
            f"@pytest.hookimpl({hookimpl})\n"
            "def pytest_generate_tests(metafunc):\n"
            "    result = yield\n"
            f"    metafunc.parametrize('region', ['eu', 'us'], scope='{scope}')\n" + ("    return result\n" if "hookwrapper" not in hookimpl else "")
        )
        subdirectory.joinpath("test_orders.http.json").write_text(json.dumps(_regions("") | {"marks": []}))
        pytester.path.joinpath("test_first.http.json").write_text(json.dumps(_regions("['eu', 'us']")))
        result = pytester.runpytest("--collect-only", "-q")
        result.assert_outcomes()
        found = re.findall(r"^(test_first|zone/test_orders)\.http\.json::\w+::test \d - (.+)$", result.stdout.str(), re.MULTILINE)
        assert [file for file, _ in found] == ["test_first"] * 8 + ["zone/test_orders"] * 8
        assert [stage for file, stage in found if file != "test_first"] == collected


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

    def test_a_callspec_without_its_scopes_is_refused(self):
        """Read as the chains' are (`chains.param_scopes`)."""
        item = SimpleNamespace(_fixtureinfo=SimpleNamespace(name2fixturedefs={}), callspec=SimpleNamespace())
        with pytest.raises(pytest.Collector.CollectError, match="'_arg2scope', which SimpleNamespace does not have"):
            _fixture_scopes(item)


class TestGivenParameters:
    """Who gives an item a name's values, and what the name is without them."""

    NAMES: tuple[Any, ...] = ("a, b", ["c", "d"], "e")
    MARKS = tuple(pytest.mark.parametrize(argnames=names, argvalues=[]).mark for names in NAMES[:1]) + tuple(pytest.mark.parametrize(names, []).mark for names in NAMES[1:])

    @staticmethod
    def _item(used: dict[str, Any], *, session: Any = None) -> Any:
        """An item with the values of `MARKS`, one from elsewhere for each
        other name ``used`` has a definition for, and ``used`` itself."""
        return SimpleNamespace(
            iter_markers=lambda name: TestGivenParameters.MARKS if name == "parametrize" else (),
            callspec=SimpleNamespace(params=dict.fromkeys([*"abcde", *used], 1)),
            _fixtureinfo=SimpleNamespace(name2fixturedefs={name: [definition] for name, definition in used.items()}),
            session=session,
        )

    def test_a_param_of_a_fixtures_own_is_none(self):
        """pytest keeps those beside the others."""
        item = self._item({"own": SimpleNamespace(params=[1, 2], scope="function"), "hooked": SimpleNamespace(params=None, scope="function")})
        given = _given_parameters(item)
        assert {name: parameter.by_mark for name, parameter in given.items()} == dict.fromkeys("abcde", True) | {"hooked": False}

    def test_the_fixture_a_name_is_without_them(self):
        """``indirect`` hands the value to the fixture. Else the value stands
        in its place, for which pytest makes a definition of its own."""
        real = SimpleNamespace(params=None, scope="function")
        stand_in = SimpleNamespace(params=None, scope="function")
        definitions = {"a": [stand_in, real], "b": [], "c": None, "e": [real]}
        manager = SimpleNamespace(getfixturedefs=lambda name, node: definitions.get(name))
        given = _given_parameters(self._item({"a": stand_in, "e": real}, session=SimpleNamespace(_fixturemanager=manager)))
        assert given["a"] == GivenParameter(by_mark=True, indirect=False, fixture_scope="function")
        assert given["e"] == GivenParameter(by_mark=True, indirect=True, fixture_scope="function")
        assert {given[name] for name in "bcd"} == {GivenParameter(by_mark=True)}

    @pytest.mark.parametrize(
        "session", [None, SimpleNamespace(_fixturemanager=SimpleNamespace()), SimpleNamespace(_fixturemanager=SimpleNamespace(getfixturedefs=lambda name: ()))]
    )
    def test_without_pytests_own_records(self, session):
        """They are not public API: who gives the values is still known."""
        assert _given_parameters(self._item({}, session=session)) == dict.fromkeys("abcde", GivenParameter(by_mark=True))

    def test_an_item_without_any(self):
        assert _given_parameters(SimpleNamespace(iter_markers=lambda name: ())) == {}  # type: ignore[arg-type]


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
        abort_reported(state.item.config, SimpleNamespace(**{"nodeid": state.item.nodeid, "failed": True, **report}))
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

    def test_no_scenario_has_run_yet(self, connection_finalizers):
        abort_reported(SimpleNamespace(stash=pytest.Stash()), SimpleNamespace(nodeid="t", failed=True))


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
        with patch("pytest_httpchain.scenario_hooks._fixture_scopes", return_value=state.cls.fixture_scopes):
            hook = pytest_runtest_setup(state.item)
            next(hook)
            assert state.class_callbacks == state.parent_callbacks == []
            with pytest.raises(StopIteration):
                next(hook)
        assert len(state.class_callbacks) == len(state.parent_callbacks) == 1

        with patch("pytest_httpchain.scenario_hooks._fixture_scopes", return_value=state.cls.fixture_scopes):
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

    @staticmethod
    def _report(outcome: str, *, wasxfail: bool = False) -> pytest.TestReport:
        """A stage's report as pytest's skipping plugin leaves it: an expected
        failure's is ``skipped`` and has the reason."""
        report = pytest.TestReport("t::s", ("t", 0, "s"), {}, outcome, None, "call")
        if wasxfail:
            report.wasxfail = "known bug"
        return report

    @pytest.mark.parametrize(
        ("args", "outcome", "wasxfail", "expected"),
        [
            pytest.param((), "failed", False, True, id="failed"),
            # Default reportchars ('fE') renders no PASSES block at all.
            pytest.param((), "passed", False, False, id="passed-default"),
            pytest.param(("-rA",), "passed", False, True, id="passed-rA"),
            pytest.param(("-rP",), "passed", False, True, id="passed-rP"),
            pytest.param(("-rfEP",), "passed", False, True, id="passed-rfEP"),
            # --xfail-tb renders the XFAILURES block, whose reports are
            # 'skipped', and no other report's sections.
            pytest.param(("--xfail-tb",), "skipped", True, True, id="xfailed-xfail-tb"),
            pytest.param((), "skipped", True, False, id="xfailed-default"),
            pytest.param(("--xfail-tb",), "passed", False, False, id="passed-xfail-tb"),
            pytest.param(("--xfail-tb",), "skipped", False, False, id="skipped-xfail-tb"),
            pytest.param(("--xfail-tb",), "passed", True, False, id="xpassed-xfail-tb"),
        ],
    )
    def test_sections_will_be_shown(self, pytester, args, outcome, wasxfail, expected):
        assert _sections_will_be_shown(pytester.parseconfigure(*args), self._report(outcome, wasxfail=wasxfail)) is expected

    @pytest.mark.parametrize(("args", "shown"), [((), False), (("-rP",), True), (("-rA",), True), (("--xfail-tb",), False)], ids=["default", "rP", "rA", "xfail-tb"])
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
        assert _sections_will_be_shown(config, self._report("passed"))

    @staticmethod
    def _run_hook(
        config, *, failed: bool, xfailed: bool = False, request: httpx.Request | None = None, history: list[httpx.Response] | None = None, stats: ParallelStats | None = None
    ) -> list[tuple[str, str]]:
        """Drive the report hook over one recorded exchange, and a parallel
        stage's ``stats`` when given, returning the sections it attached.
        ``xfailed`` makes the report an expected failure's."""
        if request is None:
            request = httpx.Request("GET", "https://example.com/")
        response = httpx.Response(200, json={"a": 1}, request=request, history=history)

        class _Scenario(Carrier):
            last_request = request
            last_response = response
            last_exchanges = [(request, response, None)]
            last_parallel_stats = stats

        _start_scenario_hooks(config)
        report = MagicMock(failed=failed, skipped=xfailed, sections=[])
        if not xfailed:
            del report.wasxfail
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
            # pytest prints an expected failure's sections then, no passing stage's.
            pytest.param(("--xfail-tb",), False, [], id="passed-with-xfail-tb"),
        ],
    )
    def test_hook_formats_only_when_the_sections_will_be_read(self, pytester, args, failed, expected):
        assert [title for title, _ in self._run_hook(pytester.parseconfigure(*args), failed=failed)] == expected

    @pytest.mark.parametrize(("args", "expected"), [((), []), (("--xfail-tb",), ["HTTP Request", "HTTP Request (curl)", "HTTP Response"])], ids=["default", "xfail-tb"])
    def test_hook_formats_an_expected_failure_under_xfail_tb(self, pytester, args, expected):
        assert [title for title, _ in self._run_hook(pytester.parseconfigure(*args), failed=False, xfailed=True)] == expected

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

        with caplog.at_level(logging.WARNING, logger="pytest_httpchain.scenario_hooks"):
            sections = self._run_hook(config, failed=True)

        assert [title for title, _ in sections] == ["HTTP Request", "HTTP Request (curl)", "HTTP Response"]
        assert [record.getMessage().split(": ", 1)[0] for record in caplog.records] == ["Failed to write HAR file for t::s"]


class TestSkipIsReportedWhereTheStageIs:
    """pytest reports a skip at the line that raised it, which ``-rs`` folds
    the skipped tests by: for a stage the plugin skips, a line of the plugin,
    the same for every scenario. It is the stage that is skipped, so the
    report says where that is, as pytest says of a test its skip mark skipped."""

    SCENARIO = Path("/project/tests/test_orders.http.json")

    @classmethod
    def _reported(cls, pytester, longrepr: Any) -> Any:
        """What the report hook leaves as the ``longrepr`` of a skipped
        stage's report."""
        config = pytester.parseconfigure()
        _start_scenario_hooks(config)
        report = pytest.TestReport("t::s", ("t", 0, "s"), {}, "skipped", longrepr, "call")
        item = MagicMock(config=config, nodeid="t::s", reportinfo=lambda: (cls.SCENARIO, 0, "orders.test 1 - create"))
        # `cls` is reserved by Mock's own constructor, so it is set afterwards.
        item.cls = type("_Scenario", (Carrier,), {})
        hook = pytest_runtest_makereport(item, MagicMock(when="call"))
        hook.send(None)
        with pytest.raises(StopIteration):
            hook.send(report)
        return report.longrepr

    def test_a_skip_the_plugin_raised(self, pytester):
        """On the line after the item's, which counts from 0, as pytest has
        it for a skip mark."""
        assert self._reported(pytester, (carrier_module.__file__, 1098, "Skipped: Flow aborted")) == (str(self.SCENARIO), 1, "Skipped: Flow aborted")

    def test_a_skip_user_code_raised_stays_on_its_line(self, pytester):
        """``pytest.skip()`` in a user function: the line that called it says
        more than the stage does."""
        raised = ("/project/tests/helpers.py", 12, "Skipped: no sandbox")
        assert self._reported(pytester, raised) == raised


def test_no_dependency_is_taken_for_a_user_function():
    """A timeout can end a stage in any of them, and the report starts at the
    first function that is not the plugin's or theirs, with its arguments."""
    declared = {re.match(r"[\w.-]+", requirement)[0].lower() for requirement in metadata.requires("pytest-httpchain") or [] if "extra ==" not in requirement}
    packages = {package for package, owners in metadata.packages_distributions().items() if declared.intersection(map(str.lower, owners))}
    assert {"httpx", "jsonschema", "simpleeval"} <= packages
    assert packages - _CALLERS == set()
