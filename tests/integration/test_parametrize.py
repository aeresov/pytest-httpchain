import re

import pytest

from tests.integration.helpers import named, outcomes, stage, write_scenario


@pytest.mark.parametrize(
    ("scenario", "passed"),
    named(
        ("individual", 3),
        ("combinations", 2),
        ("multiple", 4),  # 2 x 2: several parametrize steps form a cartesian product
        # `combinations` given as one template resolves at collection and is
        # fed back through CombinationsParameter: the model only ever saw the
        # template string, so without that round trip the first combination's
        # keys would name the parameters of all of them. Each case verifies its
        # own expected_name, so a dropped key fails rather than passes.
        ("templated_combinations", 2),
    ),
)
def test_parametrize(run_scenario, scenario, passed):
    run_scenario(f"parametrize/test_parametrize_{scenario}.http.json").assert_outcomes(passed=passed)


def test_parametrize_templated_combinations_ragged_fails_collection(run_scenario):
    """Combinations that disagree on their keys are rejected by name at
    collection — not with a bare KeyError naming neither the index nor the
    problem, and not by silently dropping the extra key."""
    result = run_scenario("parametrize/test_parametrize_templated_combinations_ragged.http.json", args="--collect-only")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*different parameters*"])


SINGLE_KEY_COMBOS = [{"item_id": 1}, {"item_id": 2}]


@pytest.mark.parametrize(
    ("combinations", "substitutions"),
    [
        pytest.param(SINGLE_KEY_COMBOS, [], id="static"),
        pytest.param("{{ combos }}", [{"vars": {"combos": SINGLE_KEY_COMBOS}}], id="templated"),
    ],
)
def test_parametrize_single_key_combinations(run_scenario, combinations, substitutions):
    """A one-key combination hands the stage its bare value, as `individual`
    does. pytest unpacks each argvalue only when there are several argnames, so
    the 1-tuple built for a lone key reached the request as `/item/(1,)` — and a
    stage that did not check the value still passed. The generated test ids
    follow the value too, instead of pytest's `item_id0` for a tuple."""
    response = [{"verify": {"status": 200}}, {"save": {"jmespath": {"got_id": "id"}}}, {"verify": {"expressions": ["{{ got_id == item_id }}"]}}]
    scenario = {
        "substitutions": substitutions,
        "stages": [stage("single_key", "/item/{{ item_id }}", parametrize=[{"combinations": combinations}], response=response)],
    }
    result = run_scenario(scenario, args="-v")
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["*single_key[[]1[]] PASSED*", "*single_key[[]2[]] PASSED*"])


# Each test gets values of its own from a hook: no stage's are another's objects.
REGIONS_BY_A_HOOK = """
def pytest_generate_tests(metafunc):
    if "region" in metafunc.fixturenames:
        metafunc.parametrize("region", [{"name": "eu"}, {"name": "us"}], scope="class")
"""


def _per_region(create_response: list[dict], *, marks: tuple[str, ...] = ("parametrize('region', ['eu', 'us'], scope='class')",), name: str = "region") -> dict:
    """A scenario run once per ``region``, a value given for the class in
    place of a fixture, whose first stage has a ``parametrize`` of its own:
    ``create`` for each size, then ``read``. ``name`` is the expression for
    the region's name."""
    create = stage("create", f"/template/{{{{ {name} }}}}-{{{{ size }}}}", parametrize=[{"individual": {"size": ["s", "l"]}}], response=create_response)
    read = stage("read", response=[{"verify": {"expressions": [f"{{{{ created == {name} + '-l' }}}}"]}}])
    return {"fixtures": ["region"], "marks": list(marks), "stages": [create, read]}


SAVES_ITS_PATH = [{"verify": {"status": 200}}, {"save": {"jmespath": {"created": "value"}}}]


@pytest.mark.parametrize(
    ("scenario", "plugin"),
    [
        pytest.param(_per_region(SAVES_ITS_PATH), None, id="a-mark"),
        pytest.param(_per_region(SAVES_ITS_PATH, marks=(), name="region['name']"), REGIONS_BY_A_HOOK, id="a-hook"),
    ],
)
def test_a_parametrized_stage_of_a_scenario_run_once_per_value(pytester, run_scenario, scenario, plugin):
    """A ``parametrize`` with ``scope='class'`` runs the whole scenario once
    per value, and a stage's own ``parametrize`` repeats it within each run:
    ``read`` sees what the last ``create`` of its region saved. pytest numbers
    a value given in place of a fixture by its test's calls, so the second
    ``create`` of a region had another number than its ``read``: it ran after
    it, as a chain of its own."""
    if plugin:
        pytester.makepyfile(regions=plugin)
        pytester.syspathinsert()
    result = run_scenario(scenario, args=("-v", *(("-p", "regions") if plugin else ())))
    result.assert_outcomes(passed=6)
    assert re.findall(r"test \d - (\w+)\[", result.stdout.str()) == ["create", "create", "read"] * 2


def test_a_failed_instance_stops_its_own_run_of_the_scenario(run_scenario):
    """The first ``create`` of one region fails: its second is skipped for
    it, and ``read`` for the stage; the other region's run goes on."""
    scenario = _per_region([{"verify": {"expressions": ["{{ region + size != 'eus' }}"]}}, *SAVES_ITS_PATH])
    result = run_scenario(scenario, args="-rs")
    result.assert_outcomes(passed=3, failed=1, skipped=2)
    result.stdout.fnmatch_lines(
        [
            "SKIPPED [[]1[]] test_inline.http.json:1: Flow aborted: an earlier instance of stage 'create' failed",
            "SKIPPED [[]1[]] test_inline.http.json:1: Flow aborted: the earlier stage 'create' failed",
        ]
    )


def test_a_stage_picked_for_one_value_gets_every_instance_before_it(run_scenario):
    """``read`` of one region is picked, and the stages before it in its chain
    are added: both instances of ``create``, of that region alone."""
    result = run_scenario(_per_region(SAVES_ITS_PATH), args=("-v", "-k", "read and eu"))
    result.assert_outcomes(passed=3, deselected=3)
    assert re.findall(r"test \d - (\w+\[[\w-]+\])", result.stdout.str()) == ["create[s-eu]", "create[l-eu]", "read[eu]"]


STAGES = ("login", "create", "read")

# Which of `STAGES` have a ``parametrize`` of their own (a, b), by file name.
PLACEMENTS = {"none": (), "first": (0,), "middle": (1,), "last": (2,), "two": (0, 2)}


def _chain(region: str, repeated: tuple[int, ...] = (1,), *, marks: tuple[str, ...] = (), fixtures: tuple[str, ...] = ("region",), **stage_fields: dict) -> dict:
    """A scenario run once per parameter set, ``region`` being the expression
    for the set's own text, that passes only where each run is a chain of its
    own: every stage requests what the stage before it saved with its own
    name after it, having checked that this is what the run has made so far,
    and the first starts from ``region``. The stages at ``repeated`` have a
    ``parametrize`` of their own, whose second instance follows its first.
    ``stage_fields`` adds stage keys by stage name."""
    stages, so_far = [], ""
    for index, name in enumerate(STAGES):
        own = index in repeated
        trail = f"get('trail', {region})"
        expected = f"{region} + '{so_far}'" + (f" + ('' if p == 'a' else '.{name}-a')" if own else "")
        stages.append(
            {
                "name": name,
                "request": {"url": f"/template/{{{{ {trail} }}}}.{name}" + ("-{{ p }}" if own else "")},
                "response": [{"verify": {"status": 200, "expressions": [f"{{{{ {trail} == {expected} }}}}"]}}, {"save": {"jmespath": {"trail": "value"}}}],
                **({"parametrize": [{"individual": {"p": ["a", "b"]}}]} if own else {}),
                **stage_fields.get(name, {}),
            }
        )
        so_far += f".{name}-a.{name}-b" if own else f".{name}"
    return {"fixtures": list(fixtures), "marks": ["usefixtures('api_root')", *marks], "client": {"base_url": "{{ env('HTTPCHAIN_EXAMPLE_API_ROOT') }}"}, "stages": stages}


def _mark(values: str, names: str = "region", **more: str) -> str:
    return f"parametrize('{names}', {values}, scope='class'" + "".join(f", {key}={value}" for key, value in more.items()) + ")"


# A plugin whose hook gives every test that asks for ``region`` values for the
# class, in place of a fixture.
BY_A_HOOK = """
import pytest
{before}

def pytest_generate_tests(metafunc):
    if "region" in metafunc.fixturenames:
        metafunc.parametrize("region", {values}, scope="class")
"""

HANDED_TO_A_FIXTURE = """
import pytest


@pytest.fixture(scope="class")
def region(request):
    return request.param
"""

ITS_OWN_PARAMS = """
import pytest


@pytest.fixture(scope="class", params=["eu", "us"])
def region(request):
    return request.param
"""

WITH_ID_AND_MARKS = '[pytest.param("eu", id="first"), pytest.param("us", id="skipped", marks=pytest.mark.skip(reason="no")), pytest.param("ap", id="third")]'


def _hook(values: str, before: str = "") -> str:
    return BY_A_HOOK.format(values=values, before=before)


@pytest.mark.parametrize(
    ("region", "marks", "plugin", "runs", "skipped"),
    [
        pytest.param("region", (_mark("['eu', 'us']"),), None, 2, 0, id="a-mark"),
        pytest.param("region + '_' + plan", (_mark("[('eu', 'free'), ('eu', 'pro'), ('us', 'pro')]", "region,plan"),), None, 3, 0, id="two-names-in-one-mark"),
        pytest.param("region + '_' + plan", (_mark("['eu', 'us']"), _mark("['free', 'pro']", "plan")), None, 4, 0, id="two-marks"),
        pytest.param("region", (_mark("['eu', 'us']", ids="['one', 'two']"),), None, 2, 0, id="ids"),
        pytest.param("region", (_mark("['eu', 'us']").replace("'class'", "'module'"),), None, 2, 0, id="module-scope"),
        pytest.param("region", (_mark("['eu', 'us']").replace("'class'", "'session'"),), None, 2, 0, id="session-scope"),
        # The fixture is handed each value, and pytest's own index is its set's.
        pytest.param("region", (_mark("['eu', 'us']", indirect="True"),), HANDED_TO_A_FIXTURE, 2, 0, id="indirect"),
        pytest.param("region", (), ITS_OWN_PARAMS, 2, 0, id="a-fixture-s-own-params"),
        # Every stage of the skipped set is skipped, and the third set runs.
        pytest.param("region", (), _hook(WITH_ID_AND_MARKS), 3, 1, id="a-hook-s-pytest-param-with-id-and-marks"),
        # Unhashable, which pytest's own ordering tells by their index: the
        # same objects for every stage, and new ones for each.
        pytest.param("region['name']", (), _hook("VALUES", 'VALUES = [{"name": "eu"}, {"name": "us"}]'), 2, 0, id="a-hook-s-values-built-once"),
        pytest.param("region['name']", (), _hook('[{"name": "eu"}, {"name": "us"}]'), 2, 0, id="a-hook-s-values-built-for-each-stage"),
        # A value listed twice is two sets, each a run of its own, whatever
        # object it is. Which equal values are one object is the interpreter's:
        # in CPython a one-character text in a mark, and a constant a function
        # writes twice, are; a longer text in a mark, and what a function
        # builds, are two. A set was told by its value's object, and one object
        # listed twice ran as one chain, its second run on what the first saved.
        pytest.param("region", (_mark("['e', 'e']"),), None, 2, 0, id="one-object-twice-by-a-mark"),
        pytest.param("region", (), _hook('["eu", "eu"]'), 2, 0, id="one-object-twice-by-a-hook"),
        pytest.param("region", (_mark("['eu', 'eu']"),), None, 2, 0, id="two-equal-objects-by-a-mark"),
        pytest.param("region['name']", (), _hook('[{"name": "eu"}, {"name": "eu"}]'), 2, 0, id="two-equal-objects-by-a-hook"),
        pytest.param("region + '_' + plan", (_mark("[('eu', 'free'), ('eu', 'free')]", "region,plan"),), None, 2, 0, id="a-set-of-two-names-twice"),
        pytest.param("str(region)", (_mark("[True, False, True]"),), None, 3, 0, id="the-first-value-again-after-another"),
    ],
)
def test_each_parameter_set_is_a_run_of_its_own(pytester, region, marks, plugin, runs, skipped):
    """However a scenario is run once per parameter set, and whichever of its
    stages have a ``parametrize`` of their own (`PLACEMENTS`, a scenario
    each, all in one run): every run is one chain, its stages in order and
    each stage's instances together, from fresh state. `_chain` fails a stage
    that is given anything but what its own run made before it."""
    pytester.copy_example("conftest.py")
    if plugin:
        pytester.makepyfile(regions=plugin)
        pytester.syspathinsert()
    fixtures = ("region", "plan") if "plan" in region else ("region",)
    for name, repeated in PLACEMENTS.items():
        write_scenario(pytester.path, _chain(region, repeated, marks=marks, fixtures=fixtures), f"test_{name}.http.json")
    result = pytester.runpytest("-v", *(("-p", "regions") if plugin else ()))
    one_run = {name: [stage for index, stage in enumerate(STAGES) for _ in range(2 if index in repeated else 1)] for name, repeated in PLACEMENTS.items()}
    ran = {name: re.findall(rf"test_{name}\.http\.json::{name}::test \d - (\w+)", result.stdout.str()) for name in PLACEMENTS}
    assert ran == {name: stages * runs for name, stages in one_run.items()}
    stages_of_a_run = sum(map(len, one_run.values()))
    result.assert_outcomes(passed=stages_of_a_run * (runs - skipped), skipped=stages_of_a_run * skipped)


THE_SECOND_RUN = ["login[e1] PASSED", "create[a-e1] PASSED", "create[b-e1] PASSED", "read[e1] PASSED"]


@pytest.mark.parametrize(
    ("args", "first", "second"),
    [
        pytest.param(("test_inline.http.json::inline::test 2 - read[e1]",), [], THE_SECOND_RUN, id="by-its-node-id"),
        pytest.param(("-k", "read and e1"), [], THE_SECOND_RUN, id="by-k"),
        # The first run is left without its ``login``, and does not go on the second's.
        pytest.param(
            ("--deselect", "test_inline.http.json::inline::test 0 - login[e0]"),
            ["create[a-e0] FAILED", "create[b-e0] SKIPPED", "read[e0] SKIPPED"],
            THE_SECOND_RUN,
            id="the-other-run-s-login-deselected",
        ),
    ],
)
def test_a_stage_picked_for_a_value_listed_twice_gets_its_own_run_alone(run_scenario, args, first, second):
    """``read`` of the second of two equal parameter sets is picked: the
    stages before it in that run are added, and none of the first run's.
    Which of two runs pytest puts first is its own to say."""
    result = run_scenario(_chain("region", marks=(_mark("['e', 'e']"),)), args=("-v", *args))
    assert outcomes(result) in (first + second, second + first)


def test_the_last_failed_of_a_value_listed_twice_get_each_its_own_run(pytester, run_scenario, monkeypatch):
    """``create[a]`` failed in both runs, and ``--lf`` picks the two: each is
    run after the ``login`` of its own run. As one chain, both logins ran
    first and the second ``create`` on what the first had saved."""
    breaks = [{"verify": {"expressions": ["{{ trail == region + '.login' }}", "{{ env('BREAK', '') == '' or p != 'a' }}"]}}, {"save": {"jmespath": {"trail": "value"}}}]
    monkeypatch.setenv("BREAK", "create")
    result = run_scenario(_chain("region", marks=(_mark("['e', 'e']"),), create={"response": breaks}), args="-v")
    one_run = ["login[{}] PASSED", "create[a-{}] FAILED", "create[b-{}] SKIPPED", "read[{}] SKIPPED"]
    assert outcomes(result) == [stage.format(region) for region in ("e0", "e1") for stage in one_run]
    monkeypatch.delenv("BREAK")
    assert outcomes(pytester.runpytest("-v", "--lf")) == ["login[e0] PASSED", "create[a-e0] PASSED", "login[e1] PASSED", "create[a-e1] PASSED"]


def test_a_failure_in_one_run_of_a_value_listed_twice_leaves_the_other_run_alone(run_scenario):
    """Each run's first ``create`` fails: its second is skipped, and its
    ``read``; its cleanup runs, and the next run starts at its own ``login``
    and fails for itself. As one chain, the second run was skipped for the
    first one's failure."""
    fails = {"response": [{"verify": {"expressions": ["{{ p != 'a' }}"]}}]}
    scenario = _chain("region", marks=(_mark("['e', 'e']"),), create=fails)
    scenario["stages"].append({"name": "cleanup", "always_run": True, "request": {"url": "/ok"}, "response": [{"verify": {"status": 200}}]})
    result = run_scenario(scenario, args="-v")
    one_run = ["login[{}] PASSED", "create[a-{}] FAILED", "create[b-{}] SKIPPED", "read[{}] SKIPPED", "cleanup[{}] PASSED"]
    assert outcomes(result) == [stage.format(region) for region in ("e0", "e1") for stage in one_run]


@pytest.mark.slow
@pytest.mark.parametrize("dist", ["loadgroup", "loadscope"])
def test_the_runs_of_a_value_listed_twice_stay_whole_under_xdist(pytester, dist):
    """Each scenario on one worker, and its two runs one after the other
    there. Every worker collects for itself, and tells a parameter set by
    where it stands in its ``parametrize``, which is the same in each."""
    pytester.copy_example("conftest.py")
    scenarios = ("first", "second", "third")
    for name in scenarios:
        write_scenario(pytester.path, _chain("region", marks=(_mark("['e', 'e']"),)), f"test_{name}.http.json")
    result = pytester.runpytest_subprocess("-n", "2", "--dist", dist, "-v")
    result.assert_outcomes(passed=24)
    ran = re.findall(r"^\[(gw\d+)\] \[ *\d+%\] PASSED test_(\w+)\.http\.json::\w+::test \d - (\w+\[[\w-]+\])", result.stdout.str(), re.MULTILINE)
    one_run = ["login[{}]", "create[a-{}]", "create[b-{}]", "read[{}]"]
    for name in scenarios:
        assert len({worker for worker, scenario, _ in ran if scenario == name}) == 1
        assert [stage for _, scenario, stage in ran if scenario == name] == [stage.format(region) for region in ("e0", "e1") for stage in one_run]


def test_a_value_listed_twice_on_some_stages_draws_the_warning(run_scenario):
    """Two parameter sets of one value on two of three stages vary in place
    across them, as any two do, and collection warns of it: while a set was
    told by its value's object the two were taken for one, and nothing was
    said."""
    per_x = {"fixtures": ["server", "x"], "marks": ["parametrize('x', [5, 5], scope='class')"]}
    result = run_scenario({"stages": [stage("login"), stage("create", **per_x), stage("read", **per_x)]}, args="-v")
    result.assert_outcomes(passed=5, warnings=1)
    result.stdout.fnmatch_lines(
        ["*Scenario 'test_inline.http.json::inline': the class-scoped fixture 'x' has params and is requested by stages [[]'create', 'read'[]] but not by every stage*"]
    )
