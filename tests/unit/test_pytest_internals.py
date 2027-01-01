"""What the plugin reads of pytest that is not public API, each on pytest's own
objects. The modules' tests hand their readers stand-ins, which a pytest that
renames an attribute leaves passing, and most readers then go without it in
silence. Here the rename fails the test that names it, on whichever pytest
runs the suite.

Two more are pinned this way beside their modules' tests: the matchers behind
``-k`` and ``-m`` (`test_completion.test_left_out_by`) and the node id an xdist
worker writes (`test_chains.test_join_xdist_group`).
"""

import types

import pytest

from pytest_httpchain.carrier import GivenParameter
from pytest_httpchain.chains import call_positions, describe_chain, high_scoped_params, number_direct_params, param_scopes
from pytest_httpchain.plugin import JsonModule
from pytest_httpchain.scenario_hooks import _active_fixtures, _fixture_scopes, _fixture_setups, _given_parameters, _visible_fixture

# A test with a param of each kind: a class-scoped fixture's own, one that a
# parametrize hands a fixture, and one that it gives the test itself.
TESTS = """
import pytest


@pytest.fixture(scope="class", params=["a", "b"])
def tenant(request):
    return request.param


@pytest.fixture(scope="module")
def pool():
    return object()


@pytest.fixture
def role(request):
    return request.param


class Test:
    @pytest.mark.parametrize("n", [1])
    @pytest.mark.parametrize("role", ["admin"], indirect=True)
    def test_it(self, tenant, pool, role, n):
        pass
"""


@pytest.fixture
def item(pytester) -> pytest.Item:
    """The first of the two items `TESTS` is collected as: ``tenant`` is "a"."""
    return pytester.getitems(TESTS)[0]


def test_callspec_arg2scope(item):
    """``item.callspec._arg2scope``, beside its ``indices`` and ``params``:
    the fixture params that split a scenario into chains (`chains`)."""
    assert param_scopes(item) == {"tenant": "class", "role": "function", "n": "function"}
    assert high_scoped_params(item) == {"tenant": 0}
    assert describe_chain(item, (("tenant", 0),)) == " for tenant='a'"


def test_metafunc_calls(pytester):
    """``metafunc._calls`` once the ``pytest_generate_tests`` hooks have run
    (`chains.call_positions`): the callspecs the test's items get, each with
    every parameter's position in its ``parametrize`` call for an index. Of a
    value a ``parametrize`` gives the test itself pytest then writes another
    into the same callspec, its call's position among the test's, where
    ``tenant`` above keeps its own among the fixture's params. So the
    positions are copied as the hooks end, and an item finds those of its
    callspec (`chains.number_direct_params`)."""
    recorded: list[tuple[object, dict[str, int]]] = []

    class Recorder:
        @pytest.hookimpl(wrapper=True)
        def pytest_generate_tests(self, metafunc):
            result = yield
            recorded.extend(call_positions(metafunc))
            return result

    pytester.plugins.append(Recorder())
    items = pytester.getitems(
        """
        import pytest


        @pytest.fixture
        def role(request):
            return request.param


        @pytest.mark.parametrize("tenant", [{"name": "t1"}, {"name": "t2"}], scope="class")
        @pytest.mark.parametrize("role", ["admin"], indirect=True)
        class Test:
            @pytest.mark.parametrize("size", ["s", "l"])
            def test_create(self, tenant, role, size):
                pass

            def test_read(self, tenant, role):
                pass
        """
    )
    assert [item.name for item in items] == [f"test_create[{call}]" for call in ("s-admin-tenant0", "s-admin-tenant1", "l-admin-tenant0", "l-admin-tenant1")] + [
        "test_read[admin-tenant0]",
        "test_read[admin-tenant1]",
    ]
    assert len(recorded) == len(items)
    assert all(callspec is item.callspec for (callspec, _), item in zip(recorded, items, strict=True))
    create = [{"size": size, "role": 0, "tenant": tenant} for size in (0, 1) for tenant in (0, 1)]
    assert [positions for _, positions in recorded] == [*create, {"role": 0, "tenant": 0}, {"role": 0, "tenant": 1}]
    assert [item.callspec.indices["tenant"] for item in items] == [0, 1, 2, 3, 0, 1]
    assert [item.callspec.indices["role"] for item in items] == [0] * 6

    number_direct_params(items, recorded)
    assert [high_scoped_params(item) for item in items] == [{"tenant": number} for number in (0, 1, 0, 1, 0, 1)]


def test_fixtureinfo_name2fixturedefs(item):
    """``item._fixtureinfo.name2fixturedefs`` and a definition's ``scope``:
    what a connection's params may read (`scenario_hooks._fixture_scopes`)."""
    assert _fixture_scopes(item) == {"tenant": "class", "pool": "module", "role": "function", "n": "function"}


def test_fixturemanager_getfixturedefs(item):
    """``session._fixturemanager.getfixturedefs`` and a definition's
    ``params``: who gives a name its values (`scenario_hooks._given_parameters`)."""
    assert _visible_fixture(item, "tenant").scope == "class"
    assert _visible_fixture(item, "n") is None
    assert _given_parameters(item) == {"n": GivenParameter(by_mark=True), "role": GivenParameter(by_mark=True, indirect=True, fixture_scope="function")}


def test_request_fixture_defs_and_cached_result(pytester):
    """``item._request._fixture_defs``, and a definition's ``cached_result``
    and ``addfinalizer``: which set-up of a fixture an item has, and closing a
    chain's connections ahead of it (`scenario_hooks._fixture_setups`,
    `_register_connection_finalizers`)."""
    pytester.makepyfile(TESTS)
    setups: list[dict[str, object]] = []
    finished: list[str] = []

    class Recorder:
        def pytest_runtest_call(self, item):
            setups.append(_fixture_setups(item))
            tenant = item.callspec.params["tenant"]
            _active_fixtures(item)["tenant"].addfinalizer(lambda: finished.append(tenant))

    pytester.inline_run(plugins=[Recorder()]).assertoutcome(passed=2)
    first, second = setups
    assert sorted(first) == sorted(second) == ["n", "pool", "role", "tenant"]
    assert first["pool"] is second["pool"], "kept for the module"
    assert first["tenant"] is not second["tenant"], "set up again for its next param"
    assert finished == ["a", "b"]


def test_config_inicache(pytester):
    """``config._inicache``, where pytest keeps a setting it has read: what
    `plugin._collects_scenarios` reads ahead of the conftests, it takes back
    out."""
    config = pytester.parseconfig()
    assert "norecursedirs" not in config._inicache
    config.getini("norecursedirs")
    assert "norecursedirs" in config._inicache


def test_config_known_args_namespace(pytester):
    """``config.known_args_namespace``, the options as pytest knows them
    ahead of the conftests (`plugin._paths`, `_is_xdist_controller`)."""
    options = pytester.parseconfig("--collect-only", "--pdb", "tests").known_args_namespace
    assert (options.file_or_dir, options.collectonly, options.usepdb) == (["tests"], True, True)


@pytest.mark.parametrize(
    ("args", "option", "value"),
    [
        (("--collect-only",), "collectonly", True),
        (("--full-trace",), "fulltrace", True),
        (("--xfail-tb",), "xfail_tb", True),
        (("--lf",), "lf", True),
        (("--sw",), "stepwise", True),
        (("--sw-skip",), "stepwise_skip", True),
        (("-k", "read"), "keyword", "read"),
        (("-m", "not slow"), "markexpr", "not slow"),
        (("--deselect", "a.py::test_a"), "deselect", ["a.py::test_a"]),
    ],
)
def test_option_names(pytester, args, option, value):
    """The names pytest stores its own options under, which the plugin asks
    for with a default: another name would read as the option not given."""
    assert pytester.parseconfig(*args).getoption(option) == value


def test_module_getobj(pytester):
    """``Module._getobj``, through which pytest reads a module's ``obj``:
    `plugin.JsonModule` overrides it, for pytest not to import a scenario file."""
    path = pytester.path / "test_a.http.json"
    path.write_text("{}")
    module = JsonModule.from_parent(pytester.getpathnode(pytester.path), path=path, name="a")
    with pytest.raises(AttributeError, match="is not collected yet"):
        _ = module.obj


def test_terminal_reporter(pytester):
    """The ``terminalreporter`` plugin's ``hasopt`` and ``stats``: whether a
    passing stage's sections are printed (`scenario_hooks`), and the items
    counted as deselected (`selection`)."""
    pytester.makepyfile("def test_one(): pass\ndef test_two(): pass")
    seen: list[object] = []

    class Recorder:
        def pytest_collection_finish(self, session):
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            seen.extend([reporter.hasopt("P"), reporter.hasopt("f"), [item.name for item in reporter.stats["deselected"]]])

    pytester.inline_run("-rP", "-k", "one", plugins=[Recorder()]).assertoutcome(passed=1)
    assert seen == [True, False, ["test_two"]]


def test_collect_report(item):
    """``pytest.CollectReport``'s arguments: `selection` makes one, for the
    terminal to count the items it adds as collected."""
    report = pytest.CollectReport("test_a.py::Test", "passed", None, [item])
    assert (report.nodeid, report.passed, report.result) == ("test_a.py::Test", True, [item])


def test_report_wasxfail(pytester):
    """``report.wasxfail``, on the ``skipped`` report of an expected failure
    (`scenario_hooks`)."""
    pytester.makepyfile("import pytest\n@pytest.mark.xfail(reason='known bug')\ndef test_a(): assert False")
    (report,) = (report for report in pytester.inline_run().getreports("pytest_runtest_logreport") if report.when == "call")
    assert report.skipped
    assert report.wasxfail == "known bug"


def test_traceback_entries():
    """A traceback entry's ``frame.raw``, ``ishidden`` and ``with_repr_style``,
    and a traceback made of entries: how a stage's report is made to start at
    the user's function (`scenario_hooks._start_at_the_users_function`)."""

    def hidden():
        __tracebackhide__ = True
        raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError) as excinfo:
        hidden()
    here, raised = excinfo.traceback
    assert isinstance(here.frame.raw, types.FrameType)
    assert [entry.ishidden(excinfo) for entry in (here, raised)] == [False, True]
    excinfo.traceback = type(excinfo.traceback)([here.with_repr_style("short")])
    assert [entry.frame.raw for entry in excinfo.traceback] == [here.frame.raw]


def test_stepwise_plugin(pytester):
    """The ``stepwiseplugin`` plugin's ``skip``, which ``--sw-skip`` sets and
    `selection` sets for a stage it added."""
    assert pytester.parseconfigure("--sw").pluginmanager.get_plugin("stepwiseplugin").skip is False
    assert pytester.parseconfigure("--sw-skip").pluginmanager.get_plugin("stepwiseplugin").skip is True


def test_last_failed_cache(pytester):
    """``cache/lastfailed``, where ``--lf`` keeps the node ids that failed
    (`selection`)."""
    pytester.makepyfile("def test_a(): assert False\ndef test_b(): pass")
    pytester.inline_run().assertoutcome(passed=1, failed=1)
    assert pytester.parseconfigure().cache.get("cache/lastfailed", {}) == {"test_last_failed_cache.py::test_a": True}


def test_pytester_plugin_name(request):
    """The module name of pytester, by which the plugin tells the tests of a
    pytest plugin (`plugin.pytest_plugin_registered`)."""
    assert request.config.pluginmanager.get_plugin("pytester").__name__ == "_pytest.pytester"
