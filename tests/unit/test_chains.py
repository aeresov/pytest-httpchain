import warnings
from types import SimpleNamespace
from typing import Any

import pytest

from pytest_httpchain.carrier import Carrier
from pytest_httpchain.chains import (
    CHAIN_KEY,
    apply_xdist_group_nodeids,
    chain_args,
    high_scoped_params,
    join_xdist_group,
    regroup_carrier_items,
    warn_on_params_varying_across_stages,
)
from pytest_httpchain.models import Scenario


def test_regroup_pulls_each_scenario_together_and_keeps_other_items():
    """Each scenario class is emitted in stage order at its first item's
    position; a non-scenario test keeps its place between them."""

    class _A(Carrier):
        pass

    class _B(Carrier):
        pass

    class _Item:
        def __init__(self, cls: type | None, stage: int = 0):
            self.cls = cls
            self.function = SimpleNamespace(_httpchain_stage_index=stage)
            self.stash = pytest.Stash()

    a0, a1, b0, plain = _Item(_A, 0), _Item(_A, 1), _Item(_B, 0), _Item(None)
    items: list[Any] = [a1, plain, b0, a0]
    regroup_carrier_items(items, {id(it): i for i, it in enumerate(items)})
    assert items == [a0, a1, plain, b0]


class _ParamItem:
    """A scenario item as the regroup reads its params: ``params`` maps each
    parametrized arg to ``(param index, scope)``, as ``item.callspec`` holds them."""

    def __init__(self, cls: type[Carrier], stage: int, **params: tuple[int, str]):
        self.cls = cls
        self.function = SimpleNamespace(_httpchain_stage_index=stage)
        self.stash = pytest.Stash()
        if params:
            self.callspec = SimpleNamespace(
                indices={name: index for name, (index, _) in params.items()},
                _arg2scope={name: SimpleNamespace(value=scope) for name, (_, scope) in params.items()},
            )


def test_a_pytest_without_the_param_scopes_is_refused_by_name():
    """pytest keeps them on the callspec under a private name. One that
    renames it fails a parametrized scenario's collection with what is
    missing, where an AttributeError from inside the plugin said nothing of
    pytest."""

    class CallSpec:
        indices = {"tenant": 0}

    item: Any = SimpleNamespace(callspec=CallSpec())
    with pytest.raises(pytest.Collector.CollectError) as refused:
        high_scoped_params(item)
    assert str(refused.value) == (
        f"With pytest {pytest.__version__}, pytest-httpchain cannot tell the scope of a test's parameters: "
        "it reads them from the callspec's '_arg2scope', which CallSpec does not have"
    )


@pytest.mark.parametrize("scope", ["class", "module", "package", "session"])
def test_regroup_runs_each_high_scoped_param_as_its_own_chain(scope):
    """A fixture parametrized above function scope that every stage requests
    splits the scenario into one chain per param, each in stage order, the
    chains in the order they first appear. Sorting by stage alone ran every
    param's first stage before any second one. A function-scoped param (stage
    `parametrize`) varies in place inside each chain, in collection order."""

    class _Scenario(Carrier):
        pass

    def item(stage: int, tenant: int, v: int | None = None) -> _ParamItem:
        params = {"tenant": (tenant, scope)} | ({"v": (v, "function")} if v is not None else {})
        return _ParamItem(_Scenario, stage, **params)

    a0v0, a0v1, a1, b0v0, b0v1, b1 = item(0, 0, 0), item(0, 0, 1), item(1, 0), item(0, 1, 0), item(0, 1, 1), item(1, 1)
    collected = [a0v0, a0v1, b0v0, b0v1, a1, b1]
    items: list[Any] = [b1, b0v1, b0v0, a1, a0v1, a0v0]  # a sorter put tenant 1 first
    regroup_carrier_items(items, {id(it): i for i, it in enumerate(collected)})
    assert items == [b0v0, b0v1, b1, a0v0, a0v1, a1]
    assert [it.stash[CHAIN_KEY] for it in items] == [(("tenant", 1),)] * 3 + [(("tenant", 0),)] * 3


def test_regroup_varies_a_param_not_every_stage_requests_in_place():
    """Stages without the fixture belong to no single param, so it does not
    split the scenario: its instances stay in stage order, like stage
    `parametrize`, within the one chain."""

    class _Scenario(Carrier):
        pass

    create, per_tenant_a, per_tenant_b, after = (
        _ParamItem(_Scenario, 0),
        _ParamItem(_Scenario, 1, tenant=(0, "class")),
        _ParamItem(_Scenario, 1, tenant=(1, "class")),
        _ParamItem(_Scenario, 2),
    )
    collected = [create, per_tenant_a, per_tenant_b, after]
    items: list[Any] = [per_tenant_b, after, create, per_tenant_a]
    regroup_carrier_items(items, {id(it): i for i, it in enumerate(collected)})
    assert items == collected
    assert [it.stash[CHAIN_KEY] for it in items] == [()] * 4


def test_regroup_chains_do_not_depend_on_selection():
    """Selecting only the stages that request the fixture (``-k per_tenant``,
    or their node id) leaves no stage without it, but the scenario's chains
    are those of all its stages, as the class collector recorded them: the
    survivors still vary in place within one chain, rather than each param
    starting afresh only because of the selection."""

    class _Scenario(Carrier):
        pass

    create, per_tenant_a, per_tenant_b = (
        _ParamItem(_Scenario, 0),
        _ParamItem(_Scenario, 1, tenant=(0, "class")),
        _ParamItem(_Scenario, 1, tenant=(1, "class")),
    )
    collected = [create, per_tenant_a, per_tenant_b]
    scenario_chain_args = chain_args(collected)
    assert scenario_chain_args == {_Scenario: frozenset()}
    items: list[Any] = [per_tenant_b, per_tenant_a]
    regroup_carrier_items(items, {id(it): i for i, it in enumerate(collected)}, scenario_chain_args)
    assert items == [per_tenant_a, per_tenant_b]
    assert [it.stash[CHAIN_KEY] for it in items] == [()] * 2


@pytest.mark.parametrize(
    ("requesting", "params", "warns"),
    [
        # create[a], create[b], read[a], read[b]: read[a] sees create[b]'s save,
        # and a class-scoped fixture is set up four times instead of twice.
        pytest.param({1, 2}, 2, True, id="several-stages"),
        # Its instances run back to back, each param set up once: nothing crosses.
        pytest.param({1}, 2, False, id="one-stage"),
        # Every stage requests it, so it splits the scenario into chains instead.
        pytest.param({0, 1, 2}, 2, False, id="every-stage"),
        # A single param has nothing to cross into.
        pytest.param({1, 2}, 1, False, id="one-param"),
    ],
)
def test_warns_when_fixture_params_vary_across_stages(requesting, params, warns):
    """A fixture parametrized above function scope that several stages, but
    not all, request varies in place across them, so each of those stages runs
    for every param before the next one does. Collection warns, naming the fix:
    request it from every stage."""
    scenario = Scenario.model_validate({"stages": [{"name": name, "request": {"url": "http://x"}} for name in ("login", "create", "read")]})
    cls = type("_Scenario", (Carrier,), {"scenario": scenario})
    items: list[Any] = [
        _ParamItem(cls, stage, tenant=(param, "class")) if stage in requesting else _ParamItem(cls, stage)
        for stage in range(3)
        for param in (range(params) if stage in requesting else [0])
    ]
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        warn_on_params_varying_across_stages(cls, items, chain_args(items)[cls], "test_x.http.json::x")
    messages = [str(w.message) for w in caught]
    if not warns:
        assert messages == []
        return
    assert len(messages) == 1
    assert messages[0].startswith("Scenario 'test_x.http.json::x': the class-scoped fixture 'tenant' has params")
    assert "is requested by stages ['create', 'read'] but not by every stage" in messages[0]
    assert "'read' for the first param sees what 'create' saved for the last" in messages[0]
    assert "Request 'tenant' from every stage" in messages[0]


def test_xdist_group_nodeid_carried_to_structured_id():
    """From pytest 9.2 ``nodeid`` is derived from a structured ``_id``, so the
    ``@<group>`` suffix an xdist loadgroup worker writes to ``_nodeid`` is carried
    over — for scenario items only, and only where xdist wrote one. Up to 9.1
    ``_nodeid`` is the slot ``nodeid`` reads, and nothing changes."""

    class _Scenario(Carrier):
        pass

    class _NodeId(str):
        @classmethod
        def parse(cls, nodeid: str) -> "_NodeId":
            return cls(nodeid)

    class _Item:  # pytest >= 9.2: nodeid reads _id, _nodeid is a plain attribute
        def __init__(self, cls: type | None, grouped: bool):
            self.cls = cls
            self._id = _NodeId(f"f.json::{cls.__name__ if cls else 'plain'}::t")
            if grouped:  # what an xdist loadgroup worker does
                self._nodeid = f"{self.nodeid}@f.json"

        @property
        def nodeid(self) -> str:
            return str(self._id)

    class _LegacyItem:  # pytest <= 9.1: _nodeid is a slot, there is no _id
        __slots__ = ("__dict__", "_nodeid", "cls")

        def __init__(self):
            self.cls = _Scenario
            self._nodeid = "f.json::_Scenario::t@f.json"

        @property
        def nodeid(self) -> str:
            return self._nodeid

    grouped, ungrouped, plain, legacy = _Item(_Scenario, True), _Item(_Scenario, False), _Item(None, True), _LegacyItem()
    items: list[Any] = [grouped, ungrouped, plain, legacy]
    apply_xdist_group_nodeids(items)
    assert grouped.nodeid == "f.json::_Scenario::t@f.json"
    assert ungrouped.nodeid == "f.json::_Scenario::t"
    assert plain.nodeid == "f.json::plain::t"  # not a scenario: not the plugin's to touch
    assert legacy.nodeid == "f.json::_Scenario::t@f.json"
    assert not hasattr(legacy, "_id")


@pytest.mark.parametrize(
    ("sibling_suffix", "item_suffix", "joined"),
    [
        pytest.param("@f.json", "", "@f.json", id="put-back"),
        # xdist wrote it before the selection dropped the item.
        pytest.param("@f.json", "@f.json", "@f.json", id="already-grouped"),
        pytest.param("", "", "", id="no-group"),
    ],
)
def test_join_xdist_group(pytester, sibling_suffix, item_suffix, joined):
    """An item put back after xdist 3.8 has written its groups into the node
    ids gets its scenario's, on real items: which attribute backs ``nodeid``
    depends on pytest's version."""

    items = pytester.getitems("class Test:\n    def test_a(self): pass\n    def test_b(self): pass")
    items[0].parent.obj = type("Test", (Carrier,), {})  # a scenario's class, for `carrier_class`
    for item, suffix in zip(items, (sibling_suffix, item_suffix), strict=True):
        if suffix:  # what an xdist loadgroup worker does
            item._nodeid = item.nodeid + suffix
    apply_xdist_group_nodeids(items)
    sibling, item = items
    collected = f"{item.parent.nodeid}::test_b"
    join_xdist_group(item, sibling)
    assert item.nodeid == collected + joined
