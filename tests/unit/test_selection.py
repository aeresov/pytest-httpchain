import pytest

from pytest_httpchain.selection import Added, summary_lines

ORDERS = "a.http.json::a"
ONE = {ORDERS: Added(("login", "create order"), ("delete order",))}
MANY = {ORDERS: Added(("login", "create"), ("delete",)), "b.http.json::b": Added(("x", "y", "z"), ())}
LONG = {ORDERS: Added(("a", "b", "c", "d", "e", "f"), ())}


@pytest.mark.parametrize(
    ("added", "verbosity", "lines"),
    [
        pytest.param({}, 0, [], id="nothing"),
        pytest.param({}, 1, [], id="nothing-verbose"),
        pytest.param(ONE, 0, ["httpchain: added login, create order; cleanup: delete order"], id="one"),
        pytest.param(ONE, 1, ["httpchain: added login, create order; cleanup: delete order"], id="one-verbose"),
        pytest.param(ONE, -1, [], id="quiet"),
        pytest.param({ORDERS: Added(("login", "create order"), ())}, 0, ["httpchain: added login, create order"], id="no-cleanup"),
        pytest.param(MANY, 0, ["httpchain: added 6 stages to 2 scenarios (-v lists them)"], id="many"),
        pytest.param(
            MANY,
            1,
            ["httpchain: added 6 stages to 2 scenarios", f"  {ORDERS}: login, create; cleanup: delete", "  b.http.json::b: x, y, z"],
            id="many-verbose",
        ),
        pytest.param(LONG, 0, ["httpchain: added 6 stages to 1 scenario (-v lists them)"], id="long"),
        pytest.param(LONG, 1, ["httpchain: added 6 stages to 1 scenario", f"  {ORDERS}: a, b, c, d, e, f"], id="long-verbose"),
    ],
)
def test_summary_lines(added, verbosity, lines):
    assert summary_lines(added, verbosity) == lines
