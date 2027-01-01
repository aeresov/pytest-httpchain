"""The examples' own server fixtures (tests/integration/examples/conftest.py),
which nearly every test here runs its scenarios against."""

from tests.integration.helpers import stage

# werkzeug's `serve_forever` polls for a shutdown request every half second
# unless told otherwise.
WERKZEUG_POLL = 0.5


def test_server_teardown_does_not_wait_out_werkzeugs_poll(run_scenario):
    """A stage's ``server`` stops as the stage ends, and ``shutdown()`` returns
    only when the serving loop next polls for it. At werkzeug's own interval
    every stage of every scenario here idled half a second, which was more
    than half of this suite's wall time. The fastest of three teardowns, as
    pytest timed them, is held to half that interval, so a busy machine
    slowing one of them down fails nothing."""
    result = run_scenario({"stages": [stage("a"), stage("b"), stage("c")]}, args=("--durations=0", "-vv"))
    result.assert_outcomes(passed=3)
    teardowns = [float(line.split("s ")[0]) for line in result.outlines if " teardown " in line]
    assert len(teardowns) == 3
    assert min(teardowns) < WERKZEUG_POLL / 2
