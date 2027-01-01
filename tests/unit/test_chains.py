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
    number_direct_params,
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


def _stage_items(cls: type[Carrier], stage: int, *parametrized: tuple[str, str, list[object], bool]) -> list[Any]:
    """The items pytest makes of a stage with these ``parametrize`` calls, in
    their order: each a name, its scope, its values, and whether they are
    given in place of a fixture. A value given so has its call's position
    among the stage's for an index, as pytest recomputes it
    (`test_pytest_internals.test_callspec_direct_params`); any other, its
    own position among the values."""
    calls: list[dict[str, tuple[object, int]]] = [{}]
    for name, _, values, _ in parametrized:
        calls = [{**call, name: (value, index)} for call in calls for index, value in enumerate(values)]
    direct = {name for name, _, _, given_directly in parametrized if given_directly}
    items = [_ParamItem(cls, stage) for _ in calls]
    for position, (item, call) in enumerate(zip(items, calls, strict=True)):
        item.callspec = SimpleNamespace(
            params={name: value for name, (value, _) in call.items()},
            indices={name: position if name in direct else index for name, (_, index) in call.items()},
            _arg2scope={name: SimpleNamespace(value=scope) for name, scope, _, _ in parametrized},
        )
    return items


class TestDirectParamsNumbered:
    """Which parameter set an item has of a value a ``parametrize`` gives its
    stage in place of a fixture, above function scope: pytest's index counts
    the stage's calls."""

    SIZE = ("size", "function", ["s", "l"], True)

    @staticmethod
    def _numbered(*stages: list[Any], direct: tuple[str, ...] = ("tenant", "size")) -> list[dict[str, int]]:
        """Each item's `high_scoped_params` once the stages' are numbered."""
        items = [item for stage in stages for item in stage]
        number_direct_params(items, chain_args(items)[items[0].cls], lambda item: direct)
        return [high_scoped_params(item) for item in items]

    def test_by_the_order_its_values_first_come_in_its_stage(self):
        """``create`` has the class's two tenants for each of its own two
        sizes, ``read`` once each: pytest's index puts the second size's
        calls in no chain ``read`` is in. Numbered by their values, every
        stage's calls of one tenant are one chain, in stage order, though
        ``read`` has objects of its own for them, as a hook builds them."""

        class _Scenario(Carrier):
            pass

        create = _stage_items(_Scenario, 0, self.SIZE, ("tenant", "class", [{"name": "t1"}, {"name": "t2"}], True))
        read = _stage_items(_Scenario, 1, ("tenant", "class", [{"name": "t1"}, {"name": "t2"}], True))
        assert [item.callspec.indices["tenant"] for item in create + read] == [0, 1, 2, 3, 0, 1]
        assert self._numbered(create, read) == [{"tenant": number} for number in (0, 1, 0, 1, 0, 1)]

        s_t1, s_t2, l_t1, l_t2 = create
        t1, t2 = read
        items = create + read
        regroup_carrier_items(items, {id(item): position for position, item in enumerate(create + read)})
        assert items == [s_t1, l_t1, t1, s_t2, l_t2, t2]

    def test_a_fixture_s_own_index_is_kept(self):
        """A fixture's ``params`` and an indirect ``parametrize`` have the
        number of their set for an index: two sets of one value stay two
        chains, whatever else the stage is parametrized by."""

        class _Scenario(Carrier):
            pass

        same = object()
        create = _stage_items(_Scenario, 0, ("tenant", "class", [same, same], False), self.SIZE)
        read = _stage_items(_Scenario, 1, ("tenant", "class", [same, same], False))
        assert self._numbered(create, read, direct=("size",)) == [{"tenant": number} for number in (0, 0, 1, 1, 0, 1)]

    def test_pytest_s_index_is_kept_where_no_stage_has_another_parameter(self):
        """Every stage's calls are then the parameter sets, in their order:
        the index tells two sets of one value apart, and they stay two
        chains, as a fixture's are."""

        class _Scenario(Carrier):
            pass

        same = object()
        create, read = (_stage_items(_Scenario, stage, ("tenant", "class", [same, same], True)) for stage in (0, 1))
        assert self._numbered(create, read) == [{"tenant": number} for number in (0, 1, 0, 1)]

    def test_one_object_listed_twice_is_one_set_where_a_stage_has_another_parameter(self):
        """Nothing tells its second set from the first one's next call."""

        class _Scenario(Carrier):
            pass

        same = object()
        create = _stage_items(_Scenario, 0, self.SIZE, ("tenant", "class", [same, same], True))
        read = _stage_items(_Scenario, 1, ("tenant", "class", [same, same], True))
        assert self._numbered(create, read) == [{"tenant": 0}] * 6

    def test_two_equal_objects_are_two_sets(self):
        """A value is told by the object, not by what it equals or how it is
        written: two sets whose values are equal are two runs of the
        scenario, as they are where no stage has another parameter. Told by
        equality, or by their text, they were one chain."""

        class _Scenario(Carrier):
            pass

        first, second = {"name": "t"}, {"name": "t"}
        create = _stage_items(_Scenario, 0, self.SIZE, ("tenant", "class", [first, second], True))
        read = _stage_items(_Scenario, 1, ("tenant", "class", [first, second], True))
        assert self._numbered(create, read) == [{"tenant": number} for number in (0, 1, 0, 1, 0, 1)]

    def test_a_stage_with_parameters_of_its_own_alone_is_not_looked_into(self):
        """Most parametrized stages: who gives each name its values is read
        off pytest's records, for nothing here."""

        class _Scenario(Carrier):
            pass

        def given_directly(item: Any) -> set[str]:
            raise AssertionError("asked of an item without a parameter above function scope")

        items = _stage_items(_Scenario, 0, self.SIZE)
        number_direct_params(items, frozenset(), given_directly)
        assert [high_scoped_params(item) for item in items] == [{}, {}]

    def test_a_value_only_some_stages_have_is_numbered_too(self):
        """It splits nothing, and varies in place across the stages that have
        it, which collection warns of (`warn_on_params_varying_across_stages`)
        when it has several values: one value for two sizes is one. A stage
        without parameters has nothing to number."""
        scenario = Scenario.model_validate({"stages": [{"name": name, "request": {"url": "http://x"}} for name in ("login", "create", "read")]})
        cls = type("_Scenario", (Carrier,), {"scenario": scenario})
        login = [_ParamItem(cls, 0)]
        create, read = (_stage_items(cls, stage, self.SIZE, ("tenant", "class", ["t1"], True)) for stage in (1, 2))
        assert [item.callspec.indices["tenant"] for item in create + read] == [0, 1, 0, 1]
        assert self._numbered(login, create, read) == [{}] + [{"tenant": 0}] * 4
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            warn_on_params_varying_across_stages(cls, login + create + read, frozenset(), "test_x.http.json::x")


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
