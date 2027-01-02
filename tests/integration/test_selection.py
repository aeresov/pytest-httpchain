"""Picking some stages of a scenario runs what they need as well.

The rules themselves are pinned in tests/unit/test_completion.py; here they
meet pytest's selections, totals and reports, on the scenario of
`tests.integration.helpers.orders`.
"""

import json
from typing import Any

import pytest

from tests.integration.helpers import INLINE, LINE_JSON_ADAPTER, connection_stage, line_json_scenario, orders, outcomes, stage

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
    # delete reads what create would have saved.
    assert outcomes(result) == ["login PASSED", "create SKIPPED", "health PASSED", "delete SKIPPED"]


DESELECT_CREATE = """
def pytest_collection_modifyitems(config, items):
    dropped = [item for item in items if item.name.endswith("create")]
    items[:] = [item for item in items if item not in dropped]
    config.hook.pytest_deselected(items=dropped)
"""


@pytest.mark.parametrize("args", [(), ("-k", "health"), (IDS["health"],)], ids=["whole-run", "keyword", "node-id"])
def test_a_stage_a_conftest_deselects_is_put_back(pytester, run_scenario, args):
    """Only pytest's options rule a stage out: what a conftest drops is
    missing like any other stage, in a run that picks nothing too."""
    pytester.syspathinsert()
    pytester.makepyfile(dropper=DESELECT_CREATE)
    result = run_scenario(orders(), args=("-v", "-p", "dropper", *args))
    assert outcomes(result) == (ALL if not args else ["login PASSED", "create PASSED", "health PASSED", "delete PASSED"])


@pytest.mark.parametrize("args", [(IDS["read"],), (IDS["read"], "--sw"), ("-k", "read")], ids=["node-id", "stepwise", "keyword"])
def test_every_item_is_announced_once(pytester, run_scenario, args):
    """A plugin that prepares each item in ``pytest_itemcollected`` gets the
    added ones too, before any hook that selects or sorts."""
    pytester.syspathinsert()
    pytester.makepyfile(announced="def pytest_itemcollected(item):\n    print('announced', item.name)\n")
    result = run_scenario(orders(), args=("-s", "-p", "announced", *args))
    assert sorted(line for line in result.outlines if line.startswith("announced")) == [f"announced test {i} - {name}" for i, name in enumerate(IDS)]


@pytest.mark.parametrize("again", ["test_inline.http.json", INLINE, IDS["read"]], ids=["file", "scenario", "stage"])
def test_a_file_collected_twice_runs_twice(run_scenario, again):
    """Two complete runs, neither with a stage or a save of the other."""
    result = run_scenario(orders(), args=("-v", "--keep-duplicates", "test_inline.http.json", again))
    assert outcomes(result) == ALL + ALL


@pytest.mark.parametrize("option", ["--lf", "--sw"])
def test_a_mended_stage_passes_when_run_again(pytester, run_scenario, monkeypatch, option):
    monkeypatch.setenv("BREAK", "read")
    run_scenario(orders(), args=("-v", option)).assert_outcomes(passed=3 if option == "--sw" else 4, failed=1)
    monkeypatch.delenv("BREAK")
    again = pytester.runpytest("-v", option)
    assert outcomes(again) == ALL
    again.assert_outcomes(passed=5)


@pytest.mark.parametrize(
    ("scenario", "broken", "runs", "ran"),
    [
        # The stages before health passed, so this run picks delete with it.
        pytest.param(orders(), "health", 1, "PPFSP", id="health"),
        # delete fails too, for want of an order, and the next run picks it.
        pytest.param(orders(), "create", 2, "PFSSF", id="create"),
        pytest.param(orders(), "login", 2, "FSSSF", id="login"),
        pytest.param(orders(create={"fixtures": ["missing"]}), "login", 3, "FESSF", id="fixture"),
    ],
)
def test_stepwise_skip_goes_on_past_the_failure(pytester, run_scenario, monkeypatch, scenario, broken, runs, ran):
    """It ignores the failure of the stage --sw goes on from, and those of the
    stages added before that one are no others: each run gets further, in as
    many ``runs`` as when none are added."""
    pytester.makepyfile(test_zebra="def test_after():\n    pass\n")
    monkeypatch.setenv("BREAK", broken)
    run_scenario(scenario, args=("--sw",))
    for _ in range(runs):
        again = pytester.runpytest("-v", "--sw", "--sw-skip")
    words = {"P": "PASSED", "F": "FAILED", "S": "SKIPPED", "E": "ERROR"}
    assert outcomes(again) == [f"{name} {words[letter]}" for name, letter in zip(IDS, ran, strict=True)]
    again.assert_outcomes(passed=ran.count("P") + 1, failed=ran.count("F"), skipped=ran.count("S"), errors=ran.count("E"))


@pytest.mark.parametrize(("args", "goes_on"), [(("--sw", "--sw-skip"), True), (("--sw",), False)], ids=["sw-skip", "sw"])
def test_stepwise_stops_at_an_added_stage_that_fails(pytester, run_scenario, monkeypatch, args, goes_on):
    """Without --sw-skip, and goes on from there."""
    monkeypatch.setenv("BREAK", "read")
    run_scenario(orders(), args=("--sw",))
    monkeypatch.setenv("BREAK", "login")
    assert len(outcomes(pytester.runpytest("-v", *args))) == (5 if goes_on else 1)


# Divides a run as pytest-split does: from a plugin of that name, registered as
# pytest is configured, last of the hooks that change the items, by their count.
SPLITTER = """
import pytest

def pytest_addoption(parser):
    parser.addoption("--splits", type=int)
    parser.addoption("--group", type=int)

class Splitter:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        size = -(-len(items) // config.option.splits)
        start = size * (config.option.group - 1)
        config.hook.pytest_deselected(items=items[:start] + items[start + size:])
        items[:] = items[start:start + size]

def pytest_configure(config):
    config.pluginmanager.register(Splitter(), "pytestsplitplugin")
"""


@pytest.mark.parametrize("trylast", [False, True], ids=["plain-hook", "trylast-hook"])
@pytest.mark.parametrize(("group", "ran"), [(1, ["login PASSED", "create SKIPPED", "health PASSED", "delete SKIPPED"]), (2, [])], ids=["first-group", "second-group"])
def test_picked_stages_are_split_evenly(pytester, run_scenario, group, ran, trylast):
    """The stages they need, shown to a conftest's hook, which can mark them,
    are no part of what is divided: a group of nothing else would run no test."""
    pytester.syspathinsert()
    marker = CREATE_MARKER.format(mark="skip")
    pytester.makepyfile(splitter=SPLITTER, marker=marker.replace("def ", "@pytest.hookimpl(trylast=True)\ndef ") if trylast else marker)
    pytester.path.joinpath("test_second.http.json").write_text(json.dumps(orders()))
    picked = [IDS["health"], "test_second.http.json::second::test 2 - health"]
    result = run_scenario(orders(), args=("-v", "-p", "splitter", "-p", "marker", "--splits", "2", "--group", str(group), *picked))
    assert outcomes(result) == ran
    result.assert_outcomes(passed=2, skipped=2, deselected=1)


def test_only_the_picked_params_chain_is_completed(run_scenario):
    result = run_scenario(orders() | {"fixtures": ["tenant"]}, args=("-v", "-k", "read and beta"))
    assert outcomes(result) == ["login[beta] PASSED", "create[beta] PASSED", "health[beta] PASSED", "read[beta] PASSED", "delete[beta] PASSED"]
    result.assert_outcomes(passed=5, deselected=5)


# create has one param where the others have two. A chain goes by a param's
# index, so create[gamma] is in alpha's, and beta's has no create.
CREATE_ELSEWHERE = orders(create={"marks": ["parametrize('tenant', ['gamma'], indirect=True)"]}) | {"fixtures": ["tenant"]}


def test_a_stage_with_no_instance_in_a_chain(run_scenario):
    """There is nothing to add, so the chain runs without it, in a run that
    picks nothing too, and the rest of the session with it."""
    result = run_scenario(CREATE_ELSEWHERE, args=("-v",))
    result.assert_outcomes(passed=7, failed=2, warnings=1)
    result.stdout.fnmatch_lines(
        [
            "This stage ran without the earlier stage 'create' (it has no instance for these params)",
            f"*Scenario '{INLINE}': the chain for tenant='beta' runs without the earlier stage(s) 'create' (it has no instance for these params)*",
        ]
    )


def test_a_pick_in_a_chain_without_an_instance_of_a_stage(run_scenario):
    result = run_scenario(CREATE_ELSEWHERE, args=("-v", "-k", "health and beta"))
    # delete reads what create would have saved.
    assert outcomes(result) == ["login[beta] PASSED", "health[beta] PASSED"]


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


NOT_RUN = "*Not run: the earlier stage 'login', run for this one, failed"
# An initialization that fails while BOOM is set.
BOOM = {"substitutions": [{"vars": {"must": "{{ 1 // (0 if env('BOOM', '') else 1) }}"}}]}
SAVES_PAID = {"response": [{"verify": {"status": 200}}, {"save": {"substitutions": [{"vars": {"paid": "x"}}]}}]}


@pytest.mark.parametrize(
    ("scenario", "broken", "args", "ran", "line"),
    [
        # Skipped, --lf would forget it.
        pytest.param(orders(), "login", ("-k", "read"), "FSSFS", NOT_RUN, id="pick-failed"),
        pytest.param(orders(), "login", ("-k", "read"), "FSSFS", "SKIPPED*Cleanup skipped: order_id was never saved", id="added-cleanup-skipped"),
        pytest.param(orders(), "login", (), "FSSSF", "SKIPPED*Flow aborted: the earlier stage 'login' failed", id="full-run"),
        pytest.param(orders(), "health", ("-k", "delete"), "PPFSP", "SKIPPED*Flow aborted: the earlier stage 'health' failed", id="picked-cleanup-runs"),
        pytest.param(orders(delete={"always_run": "{{ exists('order_id') }}"}), "login", ("-k", "delete"), "FSSSF", NOT_RUN, id="picked-cleanup-its-guard-stops"),
        pytest.param(orders(read={"marks": ["xfail"]}), "login", ("-k", "read"), "FSSXS", "XFAIL*", id="expected-failure"),
        pytest.param(orders() | BOOM, "init", ("-k", "read"), "FSSFS", "*Not run: the scenario's initialization failed: *", id="initialization"),
        pytest.param(orders(read={"marks": ["xfail"]}) | BOOM, "init", ("-k", "read"), "FSSXS", "XFAIL*", id="initialization-expected-failure"),
        # Its guard reads what a stage outside the run would have saved.
        pytest.param(
            orders(read=SAVES_PAID, delete={"always_run": "{{ exists('paid') }}"}),
            "",
            ("-k", "health"),
            "PPP-S",
            "SKIPPED*always_run is false, and stages before this one are not in the run",
            id="guard-after-a-gap",
        ),
        # In a full run its guard is not even read.
        pytest.param(orders(delete={"always_run": "{{ exists('paid') }}"}), "", (), "PPPPP", "*5 passed*", id="guard-in-a-full-run"),
    ],
)
def test_what_a_stage_that_did_not_run_reports(run_scenario, monkeypatch, scenario, broken, args, ran, line):
    """``ran`` has a letter for each of login, create, health, read and
    delete, a dash for one that is not in the run."""
    monkeypatch.setenv("BOOM" if broken == "init" else "BREAK", broken)
    result = run_scenario(scenario, args=("-v", "-rsx", *args))
    words = {"P": "PASSED", "F": "FAILED", "S": "SKIPPED", "X": "XFAIL"}
    assert outcomes(result) == [f"{name} {words[letter]}" for name, letter in zip(IDS, ran, strict=True) if letter != "-"]
    result.stdout.fnmatch_lines([line])
    if not args:
        result.stdout.no_fnmatch_line("*Not run*")


def _by_function(name: str) -> dict[str, Any]:
    """A stage's response whose saves the scenario does not name."""
    return {"response": [{"verify": {"expressions": [f"{{{{ '{name}' not in env('BREAK', '') }}}}"]}}, {"save": {"user_functions": [f"savers:{name}"]}}]}


SAVES_ORDER = {"create": _by_function("create")}
READS_NOTHING = {"request": {"url": "/ok"}}
CHECKS_ORDER = READS_NOTHING | {"response": [{"verify": {"expressions": ["{{ order_id }}"]}}]}
NO_ORDER = "SKIPPED*: order_id was never saved"


@pytest.mark.parametrize(
    ("scenario", "broken", "args", "ran", "line"),
    [
        pytest.param(orders(**SAVES_ORDER), "", ("-k", "read"), "PPPPP", "*5 passed*", id="saved"),
        pytest.param(orders(**SAVES_ORDER), "", ("-k", "health and not create"), "P-P-S", "SKIPPED*Cleanup skipped: order_id was never saved", id="cleanup"),
        pytest.param(orders(**SAVES_ORDER), "create", ("-k", "read"), "PFSFS", NO_ORDER, id="save-failed"),
        pytest.param(
            orders(**SAVES_ORDER, delete=READS_NOTHING), "", ("-k", "delete and not create"), "P-PSP", "SKIPPED*Not run: order_id was never saved", id="stage-before-the-pick"
        ),
        # What only a stage skipped for that would have saved.
        pytest.param(
            orders(**SAVES_ORDER, health={"request": {"url": "/{{ order_id and 'ok' }}"}, **SAVES_PAID}, read={"request": {"url": "/{{ paid and 'ok' }}"}}, delete=READS_NOTHING),
            "",
            ("-k", "delete and not create"),
            "P-SSP",
            "SKIPPED*Not run: paid was never saved",
            id="stage-after-one-skipped",
        ),
        # The scenario names neither parameter, and says what to do without a tenant.
        pytest.param(
            orders(
                **SAVES_ORDER,
                delete={
                    "request": {"url": "/ok", "headers": {"X-Reads": "{{ order_id }}{{ sku }}{{ tenant if exists('tenant') else 'none' }}"}},
                    "substitutions": [{"vars": {"rows": [{"sku": "a"}, {"sku": "b"}]}}],
                    "parallel": {"foreach": [{"combinations": "{{ rows }}"}]},
                },
            ),
            "",
            ("-k", "read"),
            "PPPPP",
            "*5 passed*",
            id="names-the-scenario-does-not-tell",
        ),
        pytest.param(
            orders(**SAVES_ORDER, delete={"parallel": {"repeat": 2, "thresholds": {"min_success_ratio": 0.5}}}),
            "create",
            ("-k", "read"),
            "PFSFS",
            NO_ORDER,
            id="parallel-that-runs-on-after-failures",
        ),
        # Nothing is left out before it, so it fails as in a full run.
        pytest.param(orders(create={"request": {"url": "/{{ typo }}"}}), "", ("-k", "read"), "PFSFS", "*Undefined variable*'typo'*", id="undefined"),
        # Every stage before delete ran, so nothing but the scenario explains it.
        pytest.param(orders(delete={"request": {"url": "/{{ ordr_id }}"}}), "", ("-k", "read"), "PPPPF", "*Undefined variable*'ordr_id'*", id="misspelt"),
        pytest.param(
            orders(**SAVES_ORDER, delete={"request": {"url": "/{{ ordr_id }}"}}), "", ("-k", "read"), "PPPPF", "*Undefined variable*'ordr_id'*", id="not-what-the-function-saves"
        ),
        # login, left out, saves a token, and says so.
        pytest.param(
            orders(create={"request": {"url": "/{{ tokn }}"}}), "", ("-k", "health and not login"), "-FF-S", "*Undefined variable*'tokn'*", id="misspelt-after-one-left-out"
        ),
        # What create saves has a name, whatever login's function saves: delete
        # would only fail, and read block a pick.
        pytest.param(orders(login=_by_function("login"), delete=CHECKS_ORDER), "", ("-k", "health and not create"), "P-P--", "*2 passed*", id="named-by-the-one-left-out"),
        # It has sent its request by then: no stage to call skipped.
        pytest.param(
            orders(**SAVES_ORDER, delete=CHECKS_ORDER),
            "",
            ("-k", "health and not create"),
            "P-P-F",
            "*Undefined variable*'order_id'*",
            id="after-its-request",
        ),
    ],
)
def test_an_added_stage_without_a_value_it_reads(pytester, run_scenario, monkeypatch, scenario, broken, args, ran, line):
    """It is skipped, and stops nothing, over a value that an earlier stage may
    save which failed, was skipped or is not in the run. ``ran`` as in the test
    above."""
    pytester.syspathinsert()
    pytester.makepyfile(savers="def login(response):\n    return {'token': 'x'}\n\ndef create(response):\n    return {'order_id': 'x'}\n")
    monkeypatch.setenv("BREAK", broken)
    result = run_scenario(scenario, args=("-v", "-rs", *args))
    words = {"P": "PASSED", "F": "FAILED", "S": "SKIPPED"}
    assert outcomes(result) == [f"{name} {words[letter]}" for name, letter in zip(IDS, ran, strict=True) if letter != "-"]
    result.stdout.fnmatch_lines([line])


@pytest.mark.parametrize(
    "scenario",
    [
        orders(delete={"request": {"url": "/{{ ordr_id }}"}}),
        orders(create={"skip_if": True}, read=READS_NOTHING),
    ],
    ids=["misspelt", "never-saved"],
)
def test_stepwise_fails_the_same_cleanup_again(pytester, run_scenario, scenario):
    """It was run to see whether that cleanup is fixed. No stage before it
    failed, so the run does not explain the missing value."""
    run_scenario(scenario, args=("--sw",))
    again = pytester.runpytest("-v", "--sw")
    assert outcomes(again)[-1] == "delete FAILED"
    again.stdout.fnmatch_lines(["httpchain: added login, create, health, read"])


def test_lf_keeps_a_stage_that_did_not_run(pytester, run_scenario, monkeypatch):
    """Until it passes itself, even when a stage before it breaks meanwhile."""
    stopped = ["login FAILED", "create SKIPPED", "health SKIPPED", "read FAILED", "delete SKIPPED"]
    monkeypatch.setenv("BREAK", "read")
    run_scenario(orders())
    monkeypatch.setenv("BREAK", "login read")
    assert [outcomes(pytester.runpytest("-v", "--lf")) for _ in range(2)] == [stopped, stopped]
    monkeypatch.setenv("BREAK", "read")
    assert outcomes(pytester.runpytest("-v", "--lf")) == ["login PASSED", "create PASSED", "health PASSED", "read FAILED", "delete PASSED"]
    monkeypatch.delenv("BREAK")
    assert outcomes(pytester.runpytest("-v", "--lf")) == ALL


def test_lf_in_a_two_stage_scenario(pytester, run_scenario, monkeypatch):
    """The added stage is remembered as failed too, so from then on nothing is
    missing, and only --lf still tells that the second was wanted."""
    scenario = orders()
    scenario["stages"] = scenario["stages"][:2]
    monkeypatch.setenv("BREAK", "login")
    assert outcomes(run_scenario(scenario, args=("-v", "-k", "create"))) == ["login FAILED", "create FAILED"]
    for _ in range(2):
        again = pytester.runpytest("-v", "--lf")
        assert outcomes(again) == ["login FAILED", "create FAILED"]
        again.stdout.fnmatch_lines(["*Not run: the earlier stage 'login' failed"])
    monkeypatch.delenv("BREAK")
    assert outcomes(pytester.runpytest("-v", "--lf")) == ["login PASSED", "create PASSED"]


@pytest.mark.parametrize("how", ["check", "user-function"])
def test_a_failure_after_a_gap_names_the_stage_left_out(pytester, run_scenario, monkeypatch, how):
    """The missing stage may be why, and the warning is far from the failure."""
    if how == "check":
        monkeypatch.setenv("BREAK", "health")
        scenario = orders()
    else:
        pytester.syspathinsert()
        pytester.makepyfile(gives_up="import pytest\n\ndef check(response):\n    pytest.fail('no order')\n")
        scenario = orders(health={"response": [{"verify": {"user_functions": ["gives_up:check"]}}]})
    result = run_scenario(scenario, args=("-v", "-k", "health and not create"))
    assert outcomes(result) == ["login PASSED", "health FAILED"]
    result.stdout.fnmatch_lines(["*This stage ran without the earlier stage 'create' (left out by -k 'health and not create')"])


def test_a_picked_cleanup_whose_connection_never_opened_is_failed(run_scenario):
    """A farewell never connects, so the failure stops it, always_run or not."""
    scenario = line_json_scenario(
        stage("broken", "/bad"),
        connection_stage("hello", open=True, send={"op": "echo"}),
        connection_stage("bye", send={"op": "bye"}, close=True, stage={"always_run": True}),
    )
    result = run_scenario(scenario, LINE_JSON_ADAPTER, args=("-v", "-k", "bye"))
    assert outcomes(result) == ["broken FAILED", "hello SKIPPED", "bye FAILED"]
    result.stdout.fnmatch_lines(["Not run: the earlier stage 'broken', run for this one, failed, and connection 'device' is not open"])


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


# Takes away what the plugin asks once pytest itself has selected by it.
NO_MATCHER = """
import _pytest.mark
import pytest

@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_finish():
    matcher = _pytest.mark.KeywordMatcher
    del _pytest.mark.KeywordMatcher
    try:
        return (yield)
    finally:
        _pytest.mark.KeywordMatcher = matcher
"""


def test_only_the_picked_stages_run_if_pytest_renames_its_matcher(pytester, run_scenario):
    """Any other might be one the expression excludes. What needs no matcher
    works as ever."""
    pytester.syspathinsert()
    pytester.makepyfile(renamed=NO_MATCHER)
    result = run_scenario(orders(), args=("-v", "-p", "renamed", "-k", "health"))
    assert outcomes(result) == ["health PASSED"]
    result.stdout.fnmatch_lines(
        [f"*Scenario '{INLINE}': the chain runs without the earlier stage(s) 'login' (left out: with pytest *, the plugin cannot tell whether -k 'health' excludes it), *"]
    )
    by_id = pytester.runpytest("-v", "-p", "renamed", IDS["health"])
    assert outcomes(by_id) == ["login PASSED", "create PASSED", "health PASSED", "delete PASSED"]


@pytest.mark.slow
def test_the_plugin_loads_if_pytest_renames_its_matchers(pytester):
    result = pytester.runpython_c(
        "import _pytest.mark as m, _pytest.mark.expression as e; del m.KeywordMatcher, m.MarkMatcher, e.Expression; import pytest_httpchain.scenario_hooks"
    )
    assert result.ret == 0, str(result.stderr)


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


ADDED = "httpchain: added login, create, health; cleanup: delete"


def test_the_run_says_which_stages_it_added(pytester, run_scenario, monkeypatch):
    """Below what pytest says itself of the selection."""
    run_scenario(orders(), args=("-k", "read")).stdout.fnmatch_lines(["collected 5 items", ADDED], consecutive=True)
    # --sw goes on from the failed stage, so it picks the cleanup itself.
    for option, said, added in (("--lf", "run-last-failure: *", ADDED), ("--sw", "stepwise: *", "httpchain: added login, create, health")):
        monkeypatch.setenv("BREAK", "read")
        pytester.runpytest(option)
        monkeypatch.delenv("BREAK")
        pytester.runpytest(option).stdout.fnmatch_lines(["collected 5 items", said, added], consecutive=True)


@pytest.mark.parametrize("args", [("-q", "-k", "read"), (), ("-k", "login")], ids=["quiet", "whole-scenario", "nothing-added"])
def test_the_run_does_not_mention_added_stages(run_scenario, args):
    run_scenario(orders(), args=args).stdout.no_fnmatch_line("*httpchain: added*")


def test_a_parametrized_stage_is_named_by_instance(run_scenario):
    scenario = orders(create={"parametrize": [{"individual": {"colour": ["red", "blue"]}}]})
    run_scenario(scenario, args=("-k", "health")).stdout.fnmatch_lines(["httpchain: added login, create[[]red], create[[]blue]; cleanup: delete"])


def test_collect_only_lists_the_added_stages(run_scenario):
    result = run_scenario(orders(), args=("--collect-only", "-k", "read"))
    result.stdout.fnmatch_lines([ADDED, *(f"*test {i} - {name}>" for i, name in enumerate(IDS))])


def test_the_setting_off(run_scenario):
    result = run_scenario(orders(), args=("-v", *OFF, "-k", "read"))
    assert outcomes(result) == ["read FAILED"]
    result.assert_outcomes(failed=1, deselected=4)
    result.stdout.fnmatch_lines(["*earlier stage(s) [[]'login', 'create', 'health'[]] were deselected*"])


@pytest.mark.slow
@pytest.mark.parametrize("dist", ["loadgroup", "loadscope"])
@pytest.mark.parametrize("args", [("-k", "read"), (IDS["read"],)], ids=["keyword", "node-id"])
def test_workers_run_the_completed_chain(run_scenario, dist, args):
    """Every worker completes it the same way, it stays on one of them, and
    the run says it once."""
    result = run_scenario(orders(), args=("-n", "2", "--dist", dist, *args), subprocess=True)
    result.assert_outcomes(passed=5)
    assert [line for line in result.outlines if "httpchain:" in line] == [ADDED]
