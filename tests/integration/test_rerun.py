"""A failed stage run again by a rerun plugin: pytest-rerunfailures, a dev
dependency exactly for these tests.

It runs the failed item again at once, on the class as the first attempt left
it, before any other item. The abort that attempt left must not skip the next
one: a rerun plugin takes a skip for the item's final outcome, so a broken
scenario would be reported as skipped, and the run exit 0.
"""

from typing import Any

import pytest

from tests.integration.helpers import LINE_JSON_ADAPTER, connection_stage, line_json_scenario, stage


def assert_outcomes(result: pytest.RunResult, **outcomes: int) -> None:
    """The run's whole summary: pytester's own ``assert_outcomes`` knows no
    ``rerun``, and passes over one."""
    assert result.parseoutcomes() == outcomes


def _polling(polls: int, *after: str) -> dict[str, Any]:
    """A stage starting a job done after ``polls`` polls, one polling it once
    (it has no ``retry``), so each of its runs is one poll, and a stage per
    name of ``after`` reading what the polling stage saved."""
    return {
        "marks": ["usefixtures('api_root')"],
        "client": {"base_url": "{{ env('HTTPCHAIN_EXAMPLE_API_ROOT') }}"},
        "stages": [
            {
                "name": "submit",
                "request": {"method": "POST", "url": "/jobs", "body": {"json": {"polls": polls}}},
                "response": [{"verify": {"status": 202}}, {"save": {"jmespath": {"job_id": "id"}}}],
            },
            {
                "name": "poll",
                "request": {"url": "/jobs/{{ job_id }}"},
                "response": [{"verify": {"jmespath": {"status": "done"}}}, {"save": {"jmespath": {"result": "result"}}}],
            },
            *(
                {
                    "name": name,
                    "request": {"url": "/ok"},
                    "response": [{"verify": {"status": 200, "expressions": ["{{ result == 'report-1' }}"]}}],
                }
                for name in after
            ),
        ],
    }


@pytest.mark.parametrize("after", [pytest.param(("read",), id="middle-stage"), pytest.param((), id="last-stage")])
def test_a_rerun_that_passes_heals_the_chain(run_scenario, after):
    """The rerun runs on the saves of the stages before it, and the stages
    after it run on its own, as if it had passed at first."""
    result = run_scenario(_polling(2, *after), args=("--reruns", "1"))
    assert_outcomes(result, passed=2 + len(after), rerun=1)
    assert result.ret == pytest.ExitCode.OK


def test_a_rerun_of_an_added_stage_heals_the_chain(run_scenario):
    """The pick runs on what the rerun saved."""
    assert_outcomes(run_scenario(_polling(2, "read"), args=("--reruns", "1", "-k", "read")), passed=3, rerun=1)


BROKEN = stage("broken", "/bad")


@pytest.mark.parametrize(
    ("scenario", "outcomes"),
    [
        pytest.param(_polling(9, "read"), {"passed": 1, "failed": 1, "skipped": 1}, id="middle-stage"),
        pytest.param({"stages": [BROKEN]}, {"failed": 1}, id="only-stage"),
        pytest.param({"stages": [{**BROKEN, "marks": ["flaky(reruns=2)"]}, stage("next")]}, {"failed": 1, "skipped": 1}, id="flaky-mark"),
        pytest.param({"stages": [{**stage("s"), "fixtures": ["server", "fixture_setup_error"]}, stage("next")]}, {"errors": 1, "skipped": 1}, id="fixture-setup-error"),
        # The abort is the first stage's, so a rerun of the cleanup leaves it.
        pytest.param({"stages": [BROKEN, stage("cleanup", "/bad", always_run=True), stage("next")]}, {"failed": 2, "skipped": 1}, id="always-run-after-an-abort"),
    ],
)
def test_a_stage_failing_every_rerun_is_reported_failed(run_scenario, scenario, outcomes):
    result = run_scenario(scenario, args=("--reruns", "2"))
    assert_outcomes(result, **outcomes, rerun=2 * (outcomes.get("failed", 0) + outcomes.get("errors", 0)))
    assert result.ret == pytest.ExitCode.TESTS_FAILED


def test_a_rerun_initializes_the_scenario_again(run_scenario):
    """A scenario whose initialization fails for good fails, rather than skip
    on the first attempt's failure."""
    result = run_scenario("lazy_init/test_lazy_auth_failure.http.json", "lazy_init/sentinel.py", args=("--reruns", "1"))
    assert_outcomes(result, failed=1, skipped=1, rerun=1)


def test_a_rerun_can_heal_the_initialization(pytester, run_scenario):
    pytester.makepyfile(
        flaky_auth="""
        calls = []

        def auth():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("token service unreachable")
            return ("user", "pass")
        """
    )
    result = run_scenario({"auth": "flaky_auth:auth", "stages": [stage("first"), stage("second")]}, args=("--reruns", "1"))
    assert_outcomes(result, passed=2, rerun=1)


PAGE = {"substitutions": [{"vars": {"page": 1}}]}
NEXT_PAGE = {
    **stage("next", response=[{"verify": {"expressions": ["{{ page == 1 }}"]}}, {"save": {"substitutions": [{"vars": {"page": "{{ page + 1 }}"}}]}}]),
    "fixtures": ["server", "fixture_teardown_error_once"],
}


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param({**PAGE, "stages": [NEXT_PAGE]}, id="only-stage"),
        pytest.param({"stages": [stage("start", response=[{"save": PAGE}]), NEXT_PAGE]}, id="last-stage"),
        pytest.param(
            {"stages": [stage("start", response=[{"save": PAGE}]), NEXT_PAGE, stage("after", response=[{"verify": {"expressions": ["{{ page == 2 }}"]}}])]}, id="middle-stage"
        ),
    ],
)
def test_a_rerun_after_a_failed_teardown_starts_from_the_same_saves(run_scenario, scenario):
    """A stage whose fixture fails on teardown has passed and saved by then,
    and pytest-rerunfailures, which holds the class teardown back only for a
    failure it has seen, has let the class be torn down after the last stage:
    the rerun skipped on the abort, or ran on the stage's own saves. It runs on
    those of the stages before it. (Each attempt's call is reported passed, and
    saving over a variable warns.)"""
    result = run_scenario(scenario, args=("--reruns", "1", "-W", "ignore::pytest_httpchain.ScenarioValidationWarning"))
    assert_outcomes(result, passed=len(scenario["stages"]) + 1, rerun=1)


def test_a_rerun_sends_the_cookies_earlier_stages_were_given(run_scenario):
    """They are the chain's as its saves are. The class is torn down before
    this rerun, and the client that held them with it."""
    reads = {**stage("read", "/headers", response=[{"verify": {"body": {"contains": ["session=root"]}}}]), "fixtures": ["server", "fixture_teardown_error_once"]}
    result = run_scenario({"stages": [stage("login", "/scoped-cookies"), reads]}, args=("--reruns", "1"))
    assert_outcomes(result, passed=3, rerun=1)


def test_a_cleanup_whose_first_attempt_closed_its_connection_is_reported_failed(run_scenario):
    """After an abort, an `always_run` stage whose connection is not open
    skips. Its rerun does not: it was open as the stage first ran, and a skip
    would be the outcome in place of the failure."""
    counts = {"send": {"op": "count"}, "expect": {"timeout": 5}}
    scenario = line_json_scenario(
        connection_stage("hello", **counts),
        stage("broken", "/bad"),
        connection_stage("bye", **counts, close=True, response=[{"verify": {"jmespath": {"n": 99}}}], stage={"always_run": True}),
        connection_stage("never opened", "other", **counts, stage={"always_run": True}),
        connections=("device", "other"),
    )
    result = run_scenario(scenario, LINE_JSON_ADAPTER, args=("--reruns", "1"))
    assert_outcomes(result, passed=1, failed=2, skipped=1, rerun=2)


def test_a_rerun_opens_the_connection_its_first_attempt_opened(pytester, run_scenario):
    """The connection is the stage's to open, as at first: the failed attempt
    has closed it, which a stage could not reopen without `open: true`. The
    server counts one message on it again."""
    pytester.makepyfile(
        flaky_count="""
        calls = []

        def expected():
            calls.append(1)
            return 99 if len(calls) == 1 else 1
        """
    )
    asks = connection_stage("ask", send={"op": "count"}, expect={"timeout": 5}, close=True, response=[{"verify": {"jmespath": {"n": "{{ expected() }}"}}}])
    asks["substitutions"] = [{"functions": {"expected": "flaky_count:expected"}}]
    result = run_scenario(line_json_scenario(asks), LINE_JSON_ADAPTER, args=("--reruns", "1"))
    assert_outcomes(result, passed=1, rerun=1)


def test_a_connection_an_earlier_stage_opened_stays_open_for_a_rerun(run_scenario):
    """Its session is that stage's work, which no rerun repeats: the server
    has counted the failed attempt's message."""
    counts = {"send": {"op": "count"}, "expect": {"timeout": 5}}
    scenario = line_json_scenario(
        connection_stage("one", **counts, response=[{"verify": {"jmespath": {"n": 1}}}]),
        connection_stage("three", **counts, response=[{"verify": {"jmespath": {"n": 3}}}]),
    )
    result = run_scenario(scenario, LINE_JSON_ADAPTER, args=("--reruns", "1"))
    assert_outcomes(result, passed=2, rerun=1)


def test_each_chain_of_a_parametrized_fixture_reruns_on_its_own(run_scenario):
    """The job of each chain needs a second poll, so each has a failed stage
    a rerun heals, the first chain's leaving the next one to start afresh."""
    result = run_scenario({**_polling(2), "fixtures": ["tenant"]}, args=("--reruns", "1"))
    assert_outcomes(result, passed=4, rerun=2)


def test_an_item_of_the_same_id_is_no_rerun(run_scenario):
    """pytest does not make ids unique across parametrize steps: the second
    and third items are both `[eu-west-1]`. The third is not the second set
    up again, so the abort of the second stands."""
    ambiguous = stage("p", response=[{"verify": {"expressions": ["{{ (region, zone) != ('eu', 'west-1') }}"]}}])
    ambiguous["parametrize"] = [{"individual": {"region": ["eu", "eu-west"]}}, {"individual": {"zone": ["1", "west-1"]}}]
    result = run_scenario({"stages": [ambiguous, stage("after")]}, args="-v")
    result.stdout.fnmatch_lines(["*p[[]eu-west-1] FAILED*", "*p[[]eu-west-1] SKIPPED*"])
    assert_outcomes(result, passed=1, failed=1, skipped=3)
