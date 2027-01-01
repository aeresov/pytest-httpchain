import re

import pytest

from tests.integration.helpers import named, stage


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
