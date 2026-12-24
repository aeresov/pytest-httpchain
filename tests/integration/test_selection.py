"""Picking some stages of a scenario runs what they need as well.

The rules themselves are pinned in tests/unit/test_completion.py; here they
meet pytest's selections, totals and reports, on the scenario of
`tests.integration.helpers.orders`.
"""

import pytest

from tests.integration.helpers import INLINE, orders, outcomes

OFF = ("-o", "httpchain_complete_chains=false")
ALL = ["login PASSED", "create PASSED", "health PASSED", "read PASSED", "delete PASSED"]
IDS = {name: f"{INLINE}::test {i} - {name}" for i, name in enumerate(("login", "create", "health", "read", "delete"))}
# create and read carry a mark each, for -m.
MARKED = orders(create={"marks": ["slow"]}, read={"marks": ["smoke"]})


@pytest.fixture(autouse=True)
def _marks(pytester):
    pytester.makeini("[pytest]\nmarkers =\n    slow\n    smoke\n")


@pytest.mark.parametrize(
    ("args", "ran"),
    [
        pytest.param(("-k", "read"), "login create health read delete", id="keyword"),
        pytest.param(("-m", "smoke"), "login create health read delete", id="mark"),
        pytest.param(("-k", "delete"), "login create health read delete", id="cleanup-picked"),
        pytest.param(("-k", "health"), "login create health delete", id="stage-after-the-pick"),
        # Nothing is missing before it, so nothing is added, cleanup included.
        pytest.param(("-k", "login"), "login", id="first-stage-alone"),
        pytest.param(("-k", "read and not delete"), "login create health read", id="keyword-keeps-cleanup-out"),
        # delete reads what create saves, so it stays out with it.
        pytest.param(("-k", "health and not create"), "login health", id="keyword-keeps-a-stage-out"),
        pytest.param(("-k", "health", "-m", "not slow"), "login health", id="mark-keeps-a-stage-out"),
        pytest.param(("-k", "health", "--deselect", IDS["create"]), "login health", id="deselect"),
    ],
)
def test_a_picked_stage_runs_after_those_before_it(run_scenario, args, ran):
    """The totals count an added stage as selected, not as deselected too."""
    result = run_scenario(MARKED, args=("-v", *args))
    names = ran.split()
    assert outcomes(result) == [f"{name} PASSED" for name in names]
    result.assert_outcomes(passed=len(names), deselected=5 - len(names))


@pytest.mark.parametrize(
    ("args", "ran"),
    [
        # How an IDE runs one test.
        pytest.param((IDS["read"],), "login create health read delete", id="one"),
        pytest.param((IDS["login"], IDS["read"]), "login create health read delete", id="two"),
        pytest.param((IDS["read"], IDS["login"]), "login create health read delete", id="two-backwards"),
        pytest.param((IDS["login"],), "login", id="first-stage"),
        pytest.param((IDS["health"], "-m", "not slow"), "login health", id="mark-keeps-a-stage-out"),
        pytest.param((IDS["read"], "--sw"), "login create health read delete", id="stepwise"),
    ],
)
def test_a_node_id_runs_the_stages_before_it(run_scenario, args, ran):
    """It narrows the collection itself, so no selection hook sees the stages
    it leaves out, and pytest has not counted them as collected."""
    result = run_scenario(MARKED, args=("-v", *args))
    names = ran.split()
    assert outcomes(result) == [f"{name} PASSED" for name in names]
    result.assert_outcomes(passed=len(names), deselected=0)
    result.stdout.fnmatch_lines([f"collecting ... collected {len(names)} item{'s' if len(names) > 1 else ''}"])


CREATE_MARKER = """
import pytest

def pytest_collection_modifyitems(items):
    for item in items:
        if item.name.endswith("create"):
            item.add_marker(pytest.mark.{mark})
"""


def test_a_mark_a_conftest_adds_keeps_a_stage_out(pytester, run_scenario):
    """Also one the node id left out, which the hook must see to mark it."""
    pytester.syspathinsert()
    pytester.makepyfile(marker=CREATE_MARKER.format(mark="slow"))
    result = run_scenario(orders(), args=("-v", "-p", "marker", "-m", "not slow", IDS["health"]))
    assert outcomes(result) == ["login PASSED", "health PASSED"]


def test_a_skip_a_conftest_adds_reaches_an_added_stage(pytester, run_scenario):
    pytester.syspathinsert()
    pytester.makepyfile(marker=CREATE_MARKER.format(mark="skip"))
    result = run_scenario(orders(), args=("-v", "-p", "marker", IDS["health"]))
    assert outcomes(result)[:3] == ["login PASSED", "create SKIPPED", "health PASSED"]


@pytest.mark.parametrize("args", [(IDS["read"],), (IDS["read"], "--sw"), ("-k", "read")], ids=["node-id", "stepwise", "keyword"])
def test_every_item_is_announced_once(pytester, run_scenario, args):
    """A plugin that prepares each item in ``pytest_itemcollected`` gets the
    added ones too, before any hook that selects or sorts."""
    pytester.syspathinsert()
    pytester.makepyfile(announced="def pytest_itemcollected(item):\n    print('announced', item.name)\n")
    result = run_scenario(orders(), args=("-s", "-p", "announced", *args))
    assert sorted(line for line in result.outlines if line.startswith("announced")) == [f"announced test {i} - {name}" for i, name in enumerate(IDS)]


def test_a_file_collected_twice_runs_twice(run_scenario):
    """Two complete runs, neither with a stage or a save of the other."""
    result = run_scenario(orders(), args=("-v", "--keep-duplicates", "test_inline.http.json", IDS["read"]))
    assert outcomes(result) == ALL + ALL


@pytest.mark.parametrize("option", ["--lf", "--sw"])
def test_a_mended_stage_passes_when_run_again(pytester, run_scenario, monkeypatch, option):
    monkeypatch.setenv("BREAK", "read")
    run_scenario(orders(), args=("-v", option)).assert_outcomes(passed=3 if option == "--sw" else 4, failed=1)
    monkeypatch.delenv("BREAK")
    again = pytester.runpytest("-v", option)
    assert outcomes(again) == ALL
    again.assert_outcomes(passed=5)


def test_only_the_picked_params_chain_is_completed(run_scenario):
    result = run_scenario(orders() | {"fixtures": ["tenant"]}, args=("-v", "-k", "read and beta"))
    assert outcomes(result) == ["login[beta] PASSED", "create[beta] PASSED", "health[beta] PASSED", "read[beta] PASSED", "delete[beta] PASSED"]
    result.assert_outcomes(passed=5, deselected=5)


@pytest.mark.parametrize(
    ("keyword", "created"),
    [
        pytest.param("read", ["create[red] PASSED", "create[blue] PASSED"], id="none-picked"),
        pytest.param("red or read", ["create[red] PASSED"], id="one-picked"),
        # One ruled out: the other runs, and the stage counts as in the run.
        pytest.param("read and not red", ["create[blue] PASSED"], id="one-ruled-out"),
    ],
)
def test_an_earlier_parametrized_stage(run_scenario, keyword, created):
    scenario = orders(create={"parametrize": [{"individual": {"colour": ["red", "blue"]}}]})
    result = run_scenario(scenario, args=("-v", "-k", keyword))
    assert outcomes(result) == ["login PASSED", *created, "health PASSED", "read PASSED", "delete PASSED"]
    result.assert_outcomes(passed=4 + len(created), deselected=2 - len(created))


WITHOUT_CREATE = f"*Scenario '{INLINE}': the chain runs without the earlier stage(s) 'create' (left out by -k 'health and not create')*"


def test_a_stage_left_out_is_warned_about(run_scenario):
    result = run_scenario(orders(), args=("-k", "health and not create"))
    result.stdout.fnmatch_lines([WITHOUT_CREATE])
    result.stdout.no_fnmatch_line("*were deselected*")


def test_the_warning_names_the_chain(run_scenario):
    result = run_scenario(orders() | {"fixtures": ["tenant"]}, args=("-k", "health and not (create and alpha)"))
    result.stdout.fnmatch_lines([f"*Scenario '{INLINE}': the chain for tenant='alpha' runs without the earlier stage(s) 'create' (left out by -k *"])
    result.stdout.no_fnmatch_line("*tenant='beta'*")


def test_warnings_as_errors(run_scenario):
    """The run ends cleanly, not in an INTERNALERROR traceback."""
    result = run_scenario(orders(), args=("-W", "error", "-k", "health and not create"))
    result.stderr.fnmatch_lines([WITHOUT_CREATE])
    assert result.ret == pytest.ExitCode.USAGE_ERROR


def test_a_cleanup_left_out_is_not_warned_about(run_scenario):
    """Nor is a stage put back."""
    run_scenario(orders(), args=("-W", "error", "-k", "read and not delete")).assert_outcomes(passed=4, deselected=1)


@pytest.mark.parametrize("args", [("-p", "no:cacheprovider"), ("-p", "no:terminal")], ids=["cache", "terminal"])
def test_without_the_cache_or_terminal_plugin(run_scenario, args):
    """The pick passes only on what the stages before it saved."""
    assert run_scenario(orders(), args=(*args, "-k", "read")).ret == pytest.ExitCode.OK


def test_other_tests_keep_their_place(pytester, run_scenario):
    """A scenario is completed where its picked stage stands."""
    pytester.makepyfile(test_a="def test_read(): pass", test_z="def test_read(): pass")
    result = run_scenario(orders(), args=("-v", "-k", "read"))
    result.assert_outcomes(passed=7)
    result.stdout.fnmatch_lines(["test_a.py::*", *(f"{INLINE}::*{name}*" for name in ("login", "create", "health", "read", "delete")), "test_z.py::*"])


@pytest.mark.parametrize(
    ("args", "ret", "line"),
    [
        (("-k", "nothing"), pytest.ExitCode.NO_TESTS_COLLECTED, "*5 deselected*"),
        (("-m", "a b"), pytest.ExitCode.USAGE_ERROR, "*Wrong expression passed to '-m'*"),
        (("--deselect", INLINE), pytest.ExitCode.NO_TESTS_COLLECTED, "*5 deselected*"),
    ],
)
def test_a_run_that_picks_nothing_says_what_it_did(run_scenario, args, ret, line):
    result = run_scenario(orders(), args=args)
    assert result.ret == ret
    text = result.stdout if ret == pytest.ExitCode.NO_TESTS_COLLECTED else result.stderr
    text.fnmatch_lines([line])
    result.stdout.no_fnmatch_line("*INTERNALERROR*")
    result.stderr.no_fnmatch_line("*INTERNALERROR*")


def test_the_setting_off(run_scenario):
    result = run_scenario(orders(), args=("-v", *OFF, "-k", "read"))
    assert outcomes(result) == ["read FAILED"]
    result.assert_outcomes(failed=1, deselected=4)
    result.stdout.fnmatch_lines(["*earlier stage(s) [[]'login', 'create', 'health'[]] were deselected*"])


@pytest.mark.slow
@pytest.mark.parametrize("dist", ["loadgroup", "loadscope"])
@pytest.mark.parametrize("args", [("-k", "read"), (IDS["read"],)], ids=["keyword", "node-id"])
def test_workers_run_the_completed_chain(run_scenario, dist, args):
    """Every worker completes it the same way, and it stays on one of them."""
    result = run_scenario(orders(), args=("-n", "2", "--dist", dist, *args), subprocess=True)
    result.assert_outcomes(passed=5)
