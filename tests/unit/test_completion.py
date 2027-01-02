from typing import Any

import pytest

from pytest_httpchain import completion
from pytest_httpchain.completion import Completion, complete_chain, left_out_by, rules_out
from pytest_httpchain.models import Scenario


@pytest.mark.parametrize(
    ("expression", "names", "expected"),
    [
        ("read", {"login"}, False),
        ("read and not delete", {"delete"}, True),
        ("read and not delete", {"login"}, False),
        ("not slow", {"slow"}, True),
        ("not slow", set(), False),
        ("smoke or not slow", {"slow"}, False),  # a smoke mark would let it in
        ("(a or b) and not c", {"c"}, True),
        ("not (a and b)", {"a", "b"}, True),
        ("not (a and b)", {"a"}, False),
        ("a and not a", set(), True),
        # A name first asked about under an assumption counts too.
        ("a and (b or c) and not d", {"d"}, True),
        ("a and (b or c) and not d", set(), False),
    ],
)
def test_rules_out(expression, names, expected):
    """An expression keeps out what it can match with no further name or mark,
    not all it does not match: that includes every stage a pick needs."""
    assert rules_out(expression, lambda name, /, **_: name in names) is expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, None),
        ({"markexpr": "smoke"}, None),
        ({"markexpr": "not slow"}, "left out by -m 'not slow'"),
        ({"markexpr": "not slow(level=2)"}, "left out by -m 'not slow(level=2)'"),
        ({"markexpr": "not slow(level=1)"}, None),
        ({"keyword": "read"}, None),
        ({"keyword": "not create"}, "left out by -k 'not create'"),
        ({"keyword": " not CREATE"}, "left out by -k 'not CREATE'"),
        ({"deselect": ["test_left_out_by.py::test_create"]}, "left out by --deselect"),
        ({"deselect": ["test_left_out_by.py"]}, "left out by --deselect"),
        ({"deselect": ["test_left_out_by.py::test_read"]}, None),
    ],
)
def test_left_out_by(pytester, options, expected):
    """Judged by pytest's own matchers, whose names are private: this fails
    when a pytest release drops one."""
    item = pytester.getitem("import pytest\n@pytest.mark.slow(level=2)\ndef test_create(): pass", "test_create")
    assert left_out_by(item, **{"keyword": "", "markexpr": "", "deselect": [], **options}) == expected


@pytest.mark.parametrize(
    ("option", "gone"),
    [
        ("markexpr", "_pytest.mark.MarkMatcher"),
        ("markexpr", "_pytest.mark.MarkMatcher.from_markers"),
        ("keyword", "_pytest.mark.KeywordMatcher"),
        ("keyword", "_pytest.mark.KeywordMatcher.from_item"),
        ("keyword", "_pytest.mark.expression.Expression"),
        ("keyword", "_pytest.mark.expression.Expression.compile"),
    ],
)
def test_left_out_by_without_pytests_matchers(pytester, monkeypatch, option, gone):
    """A pytest that renames one leaves no way to tell what the expression
    excludes. The stage stays out: one the user excluded must not run."""
    item = pytester.getitem("def test_create(): pass", "test_create")
    monkeypatch.delattr(gone)
    options = {"keyword": "", "markexpr": "", "deselect": []}
    flag = "-m" if option == "markexpr" else "-k"
    assert left_out_by(item, **options | {option: "read"}) == f"left out: with pytest {pytest.__version__}, the plugin cannot tell whether {flag} 'read' excludes it"
    # Nothing else asks pytest.
    assert left_out_by(item, **options) is None
    assert left_out_by(item, **options | {"deselect": [item.nodeid]}) == "left out by --deselect"


def _stage(name: str, reads: str = "", saves: str = "", **fields: Any) -> dict[str, Any]:
    request = {"url": "http://x/" + (f"{{{{ {reads} }}}}" if reads else "")}
    response = [{"save": {"jmespath": {saves: "id"}}}] if saves else []
    return {"name": name, "request": request, "response": response, **fields}


ORDERS = {
    "stages": [
        _stage("login", saves="token"),
        _stage("create", reads="token", saves="order_id"),
        _stage("health"),
        _stage("read", reads="order_id"),
        _stage("delete", reads="order_id", always_run=True),
    ]
}


def complete(raw: dict[str, Any], picked: set[int], out: tuple[int, ...] = ()) -> Completion:
    return complete_chain(Scenario.model_validate(raw), raw, picked, lambda stage: "left out by X" if stage in out else None)


@pytest.mark.parametrize(
    ("picked", "out", "earlier", "cleanup", "left_out"),
    [
        pytest.param({3}, (), (0, 1, 2), {4: False}, {}, id="last-but-one"),
        pytest.param({0}, (), (), {}, {}, id="first-stage-alone"),
        pytest.param({0, 1, 2, 3}, (), (), {}, {}, id="nothing-missing"),
        pytest.param({1, 3}, (), (0, 2), {4: False}, {}, id="two-picks"),
        pytest.param({4}, (), (0, 1, 2, 3), {}, {}, id="cleanup-picked"),
        pytest.param({1}, (), (0,), {4: True}, {}, id="cleanup-after-a-gap"),
        pytest.param({3}, (4,), (0, 1, 2), {}, {}, id="cleanup-ruled-out"),
        pytest.param({2}, (1,), (0,), {}, {1: "left out by X"}, id="cleanup-without-its-value"),
        pytest.param({3}, (0,), (2,), {}, {0: "left out by X", 1: "left out: it reads token, which only left-out stages save"}, id="stage-without-its-value"),
        # Nothing was added, so there is nothing to clean up after.
        pytest.param({1}, (0,), (), {}, {0: "left out by X"}, id="all-missing-ruled-out"),
    ],
)
def test_complete_chain(picked, out, earlier, cleanup, left_out):
    done = complete(ORDERS, picked, out)
    assert (done.earlier, dict(done.cleanup), dict(done.left_out)) == (earlier, cleanup, left_out)


def test_a_value_the_scenario_also_declares_is_there():
    """``token`` falls back to the scenario's own without ``login``, so the
    stages reading it need not stay out."""
    raw = {**ORDERS, "substitutions": [{"vars": {"token": "guest"}}]}
    done = complete(raw, {3}, (0,))
    assert (done.earlier, dict(done.left_out)) == ((1, 2), {0: "left out by X"})


@pytest.mark.parametrize(("out", "cleanup"), [((), {4, 5, 6}), ((5,), {4})])
def test_a_cleanup_counts_for_the_next(out, cleanup):
    """``close`` reads what ``refund`` saves, itself a cleanup stage."""
    raw = {"stages": [*ORDERS["stages"], _stage("refund", reads="order_id", saves="refund_id", always_run=True), _stage("close", reads="refund_id", always_run=True)]}
    assert set(complete(raw, {3}, out).cleanup) == cleanup


@pytest.mark.parametrize(("picked", "cleanup"), [({1}, set()), ({2}, {3})])
def test_a_cleanup_needs_its_connection_opened(picked, cleanup):
    """``bye`` says farewell on the connection ``hello`` opens. Without
    ``hello`` in the run it would connect for nothing."""
    connection = {"name": "device", "send": {"op": "bye"}}
    raw = {
        "connections": {"device": {"adapter": "line_json:LineJsonAdapter"}},
        "stages": [
            _stage("one"),
            _stage("two"),
            {"name": "hello", "connection": {**connection, "open": True}},
            {"name": "bye", "always_run": True, "connection": {**connection, "close": True}},
        ],
    }
    assert set(complete(raw, picked).cleanup) == cleanup


@pytest.mark.parametrize("never_runs", [pytest.param({"skip_if": True}, id="skip_if-true"), pytest.param({"marks": ["skip"]}, id="skip-mark")])
def test_a_cleanup_that_never_runs_may_name_an_undeclared_connection(never_runs):
    """A stage that a mark or a true ``skip_if`` always skips is not held to
    the scenario's connections (no HTTPCHAIN042), so ``bye`` is collected. It
    uses no connection: it is added, and skipped, as in a run of the whole
    scenario."""
    bye = {"name": "bye", "always_run": True, "connection": {"name": "device", "send": {"op": "bye"}}, **never_runs}
    raw = {"stages": [_stage("one"), _stage("two"), bye]}
    assert set(complete(raw, {1}).cleanup) == {2}


def test_a_whole_chain_is_not_analysed(monkeypatch):
    """A run that picks whole scenarios pays nothing for it."""
    monkeypatch.setattr(completion, "analyze_dataflow", None)
    assert complete(ORDERS, {0, 1, 2, 3}) == Completion()


def test_a_stage_that_sends_the_scenarios_auth_reads_what_it_does():
    """Without the login, it would fail and stop the chain before the pick."""
    login = _stage("login", saves="token")
    login["request"] = {**login["request"], "auth": False}
    raw = {"auth": {"bearer": "{{ token }}"}, "stages": [login, _stage("seed"), _stage("read")]}
    assert complete(raw, {2}, out=(0,)).left_out == {0: "left out by X", 1: "left out: it reads token, which only left-out stages save"}
