"""The chains a run's scenario items form, and keeping them together.

A scenario's stages run as one chain, or as one per param of a fixture every
stage requests. This module says which scenario, stage and chain an item
belongs to, puts the items of each chain back together and in order after
whatever sorted them, and warns about a chain whose stages cannot see what they
rely on. The hooks that call it are in `scenario_hooks`.
"""

import sys
import warnings
from collections.abc import Iterable, Mapping

import pytest

from pytest_httpchain.carrier import Carrier
from pytest_httpchain.warnings import ScenarioValidationWarning


def carrier_class(item: pytest.Item) -> type[Carrier] | None:
    """The generated scenario class ``item`` belongs to, or None for any other test."""
    cls = getattr(item, "cls", None)
    return cls if isinstance(cls, type) and issubclass(cls, Carrier) else None


def scenario_nodeid(item: pytest.Item) -> str:
    """How a message names the scenario ``item`` belongs to: its class's node
    id, ``path::name``. The class name alone is the same for a
    ``test_x.http.json`` and a ``test_x.http.jsonc`` side by side, and for
    scenarios of one name in different directories."""
    cls_node = item.getparent(pytest.Class)
    return cls_node.nodeid if cls_node is not None else item.nodeid


def stage_index(item: pytest.Item) -> int:
    """The stage position `factory.create_test_class` stamped on the item's method."""
    return getattr(getattr(item, "function", None), "_httpchain_stage_index", 0)


# Which of its scenario's chains an item runs in: the param index of each fixture
# that splits the scenario into chains (see `chain_args`), by name. Read at setup
# by `Carrier.begin_chain`.
type ChainKey = tuple[tuple[str, int], ...]
CHAIN_KEY: pytest.StashKey[ChainKey] = pytest.StashKey()


def param_scopes(item: pytest.Item) -> dict[str, str]:
    """The scope of each name ``item`` has a param for, a fixture's own
    ``params`` and a ``parametrize`` alike: an indirect parametrize's in place
    of its fixture's. An item without params has none.

    Read the way pytest's own param-major reordering reads them: the
    callspec's ``_arg2scope`` is private, but it is what pytest keys that
    reordering by. Nothing public tells them, and a scenario's chains hang on
    them, so a pytest without it is refused by name.
    """
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return {}
    scopes = getattr(callspec, "_arg2scope", None)
    if scopes is None:
        raise pytest.Collector.CollectError(
            f"With pytest {pytest.__version__}, pytest-httpchain cannot tell the scope of a test's parameters: "
            f"it reads them from the callspec's '_arg2scope', which {type(callspec).__name__} does not have"
        )
    return {name: scope.value for name, scope in scopes.items()}


def call_positions(metafunc: pytest.Metafunc) -> list[tuple[object, dict[str, int]]]:
    """Each call the ``pytest_generate_tests`` hooks have made of
    ``metafunc``'s test, as pytest's callspec, with where each of its
    parameters stands in its ``parametrize`` call: what the callspec has for
    ``indices`` once the hooks have run. Copied, as pytest then writes into
    the same ones (`number_direct_params`).

    The calls are the metafunc's ``_calls``, which is private, and every
    plugin's ``parametrize`` ends up there. Nothing public tells where a
    call's value stands among its parameter sets. A pytest without it has
    none to give, and the items that need theirs are refused
    (`number_direct_params`).
    """
    return [(callspec, dict(callspec.indices)) for callspec in getattr(metafunc, "_calls", ())]


# Where each of an item's parameters stands in its ``parametrize`` call, by
# name (`number_direct_params`).
_PARAM_SETS: pytest.StashKey[Mapping[str, int]] = pytest.StashKey()


def number_direct_params(items: Iterable[pytest.Item], recorded: Iterable[tuple[object, Mapping[str, int]]]) -> None:
    """Give each item of ``items``, a scenario's as collected, the positions
    ``recorded`` has for its call (`call_positions`, of each of the
    scenario's stages), for `high_scoped_params`: which parameter set it has
    of each name.

    pytest's own index of a value that a ``parametrize`` gives a test in place
    of a fixture counts the test's calls, not the parameter sets
    (``Metafunc._recompute_direct_params_indices``): with ``tenant`` over two
    values for the class and a stage ``parametrize`` of two, ``create[b-t1]``
    has 2 where ``read[t1]`` has 0. By that index it was a chain of its own,
    run after ``read[t1]`` and from fresh state. Where the value stands among
    those of its ``parametrize`` call is its parameter set, whatever
    multiplies the stage's calls, and whatever the value is: one listed twice
    is two sets, two runs of the scenario, be the two one object or not. A
    fixture's own ``params`` and an indirect ``parametrize`` have that
    position for an index.

    An item is given those of its callspec, the object the hooks made. Where
    that is not among the recorded, pytest's index is all there is, and an
    item parametrized above function scope is refused, by the name the calls
    are read under, as one is without its scopes (`param_scopes`): a pytest
    that keeps them elsewhere, or a call made after they were read, by a
    wrapper around every ``pytest_generate_tests`` once the others have
    returned. Nothing hangs on where a function-scoped value stands.
    """
    positions = {id(callspec): of_call for callspec, of_call in recorded}
    for item in items:
        if (callspec := getattr(item, "callspec", None)) is None:
            continue
        if (of_call := positions.get(id(callspec))) is not None:
            item.stash[_PARAM_SETS] = of_call
        elif any(scope != "function" for scope in param_scopes(item).values()):
            raise pytest.Collector.CollectError(
                f"With pytest {pytest.__version__}, pytest-httpchain cannot tell which parameter set '{item.name}' has: "
                "its call was not in the metafunc's '_calls' when the pytest_generate_tests hooks had run"
            )


def high_scoped_params(item: pytest.Item) -> dict[str, int]:
    """Which parameter set the item has of each name parametrized above
    function scope in its closure (`param_scopes`): where its value stands in
    its ``parametrize`` call, as `number_direct_params` gave it, or pytest's
    index for an item that was given none, one collected some other way than
    by its scenario's class. Stage ``parametrize`` is function-scoped, so it
    never appears here."""
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return {}
    scopes = param_scopes(item)
    numbers = callspec.indices | item.stash.get(_PARAM_SETS, {})
    return {name: number for name, number in numbers.items() if scopes[name] != "function"}


def chain_args(items: Iterable[pytest.Item]) -> dict[type[Carrier], frozenset[str]]:
    """Per scenario class, the fixtures that split it into chains.

    A class-, module-, package- or session-scoped fixture with params that every
    stage requests (a scenario-level fixture, or one such a fixture depends on)
    runs the whole scenario once per param, so each param combination is a
    chain of its own. One only some stages request cannot: the stages without
    it belong to no single param, so it is left to vary in place, like stage
    ``parametrize``.
    """
    shared: dict[type[Carrier], frozenset[str]] = {}
    for item in items:
        if (cls := carrier_class(item)) is not None:
            names = frozenset(high_scoped_params(item))
            shared[cls] = shared[cls] & names if cls in shared else names
    return shared


def chain_key(item: pytest.Item, names: Iterable[str]) -> ChainKey:
    """The chain ``item`` runs in, ``names`` being the fixtures that split its
    scenario into chains (`chain_args`)."""
    params = high_scoped_params(item)
    return tuple((name, params[name]) for name in sorted(names))


def describe_chain(item: pytest.Item, key: ChainKey) -> str:
    """`` for tenant='alpha'``: the params of a scenario's chain, told apart
    only when a fixture splits it into several; ``item`` is one of the chain's."""
    callspec = getattr(item, "callspec", None)
    if not key or callspec is None:
        return ""
    return " for " + ", ".join(f"{name}={callspec.params[name]!r}" for name, _ in key)


def regroup_carrier_items(
    items: list[pytest.Item],
    original_position: dict[int, int],
    scenario_chain_args: dict[type[Carrier], frozenset[str]] | None = None,
) -> None:
    """Re-sort collected items so each scenario class's stages run contiguously,
    in stage order — per chain, when a parametrized fixture splits the class
    into several (`chain_args`).

    Leaving a class finalizes its scope, and ``Carrier.teardown_class`` resets
    the chain — so any sorter that interleaves two scenarios breaks both
    (a user-installed pytest-order acting on user-authored ``order(...)`` marks,
    pytest-randomly's shuffle, core's ``--ff``). Each class is pulled together
    at its first item (preserving inter-class order), and within it each chain
    at its first item: pytest has already ordered a high-scoped fixture's params
    so each is set up once, and sorting by stage alone would run every param's
    first stage before any second one. ``original_position`` (keyed by
    ``id(item)``) breaks ties so parametrized instances of a stage keep
    collection order. ``scenario_chain_args`` is `chain_args` over each
    class's every stage, as `JsonClass` recorded it, so the chains do not
    depend on the selection. Each item's chain is stashed for
    ``Carrier.begin_chain``.
    """
    buckets: dict[type[Carrier], list[pytest.Item]] = {}
    for item in items:
        if (cls := carrier_class(item)) is not None:
            buckets.setdefault(cls, []).append(item)
    if not buckets:
        return

    # A class's own record covers all its stages; the selected items stand in
    # only for a class collected some other way.
    split_by = chain_args(items) | (scenario_chain_args or {})
    for cls, bucket in buckets.items():
        chain_rank: dict[ChainKey, int] = {}
        sort_keys: dict[int, tuple[int, int, int]] = {}
        for item in bucket:
            item.stash[CHAIN_KEY] = key = chain_key(item, split_by[cls])
            rank = chain_rank.setdefault(key, len(chain_rank))
            sort_keys[id(item)] = (rank, stage_index(item), original_position.get(id(item), sys.maxsize))
        bucket.sort(key=lambda item: sort_keys[id(item)])

    regrouped: list[pytest.Item] = []
    emitted: set[type[Carrier]] = set()
    for item in items:
        cls = carrier_class(item)
        if cls is None:
            regrouped.append(item)
        elif cls not in emitted:
            emitted.add(cls)
            regrouped.extend(buckets[cls])
    items[:] = regrouped


def apply_xdist_group_nodeids(items: list[pytest.Item]) -> None:
    """Make the ``@<group>`` suffix xdist writes into a scenario item's nodeid
    actually reach the nodeid, so ``--dist loadgroup`` keeps a chain on one worker.

    An xdist worker encodes each item's ``xdist_group`` by assigning the private
    ``item._nodeid``, and the controller's loadgroup scheduler groups by the
    text after ``@``. Up to pytest 9.1 ``_nodeid`` backs ``nodeid``. From pytest
    9.2 (pytest-dev/pytest#14758) ``nodeid`` is derived from a structured
    ``item._id`` instead, so the assignment only adds an unused attribute: the
    suffix is lost, every stage becomes its own work unit, and a scenario's stages
    scatter across workers. This carries the id xdist wrote over to ``_id``.
    Where ``_nodeid`` still backs ``nodeid``, or xdist wrote nothing (another dist
    mode, no group), there is no mismatch and nothing changes.
    """
    for item in items:
        if carrier_class(item) is None:
            continue
        # From 9.2 `_nodeid` is not a slot, so xdist's write lands in __dict__.
        written = item.__dict__.get("_nodeid")
        node_id = getattr(item, "_id", None)
        if written is None or node_id is None or written == item.nodeid:
            continue
        # parse() caches the exact string, so nodeid reads back verbatim. setattr
        # because `_id` exists only from 9.2: a plain assignment fails the type
        # check on older pytest, and a `ty: ignore` goes unused on newer.
        setattr(item, "_id", type(node_id).parse(written))  # noqa: B010


def join_xdist_group(item: pytest.Item, sibling: pytest.Item) -> None:
    """Give ``item`` the ``@<group>`` suffix ``sibling``, of the same scenario,
    has: under ``--dist loadgroup`` a stage without it runs on any worker.

    pytest-xdist 3.8 writes it as the items are selected, into those it sees
    then, so an item put back later may lack it. From 3.9 on it reads the
    groups once the items are final and writes nothing.
    """

    def collected_id(node: pytest.Item) -> str:
        assert node.parent is not None, "a stage's item belongs to its scenario's class"
        return f"{node.parent.nodeid}::{node.name}"

    group = sibling.nodeid.removeprefix(collected_id(sibling))
    if group.startswith("@") and item.nodeid == collected_id(item):
        # setattr as in `apply_xdist_group_nodeids`, which carries it over.
        setattr(item, "_nodeid", item.nodeid + group)  # noqa: B010
        apply_xdist_group_nodeids([item])


def warn_on_params_varying_across_stages(cls: type[Carrier], items: list[pytest.Item], split_by: frozenset[str], scenario_id: str) -> None:
    """Warn when a fixture parametrized above function scope that not every
    stage requests is requested by two or more, and so varies in place across
    them. ``split_by`` is its `chain_args`. ``scenario_id`` is the class's node id, which names
    the scenario in the message.

    Stage order then runs each of those stages for every param before the next
    one: with ``tenant`` over [a, b] on ``create`` and ``read`` only,
    create[a], create[b], read[a], read[b]. read[a] sees what create[b] saved,
    and the fixture is set up again each time the param changes, once per
    stage and param rather than once per param. Running those stages param by
    param instead would need the stages without the fixture to run once per
    param too, which they have no param for, so this warns rather than
    reorders: most likely every stage was meant to request the fixture.
    """
    stages: dict[str, set[int]] = {}
    params: dict[str, set[int]] = {}
    scopes: dict[str, str] = {}
    for item in items:
        item_scopes = param_scopes(item)
        for name, index in high_scoped_params(item).items():
            if name not in split_by:
                stages.setdefault(name, set()).add(stage_index(item))
                params.setdefault(name, set()).add(index)
                scopes[name] = item_scopes[name]
    scenario = cls.scenario
    for name, indices in stages.items():
        if scenario is None or len(indices) < 2 or len(params[name]) < 2:
            continue
        names = [scenario.stages[j].name for j in sorted(indices) if j < len(scenario.stages)]
        warnings.warn(
            ScenarioValidationWarning(
                f"Scenario '{scenario_id}': the {scopes[name]}-scoped fixture '{name}' has params and is requested by stages {names} "
                f"but not by every stage, so the scenario does not run once per param: each of those stages runs for every param "
                f"before the next one does, '{names[1]}' for the first param sees what '{names[0]}' saved for the last, and '{name}' "
                f"is set up again each time its param changes. Request '{name}' from every stage (e.g. in the scenario's fixtures) "
                f"to run the whole chain once per param"
            ),
            stacklevel=2,
        )


def warn_at_collection_finish(message: str) -> None:
    """Warn from `pytest_collection_finish`. Unlike every other warning site in
    the plugin, that hook has no warning-to-error recovery: promoted by
    filterwarnings=error and escaping raw, the warning would end the session in
    an INTERNALERROR traceback. A UsageError keeps the user's "warnings are
    errors" policy while failing cleanly."""
    try:
        warnings.warn(ScenarioValidationWarning(message), stacklevel=3)
    except ScenarioValidationWarning as promoted:
        raise pytest.UsageError(str(promoted)) from None


def warn_on_split_chains(items: list[pytest.Item]) -> None:
    """Warn when selection (``--lf``, ``-k``, ``--deselect``, ``--sw``) dropped
    earlier stages of a chain while later ones remain, and nothing puts them
    back (`selection`, unless its setting is off).

    Reordering and dist-mode scattering are prevented outright, but pytest's
    selection mechanisms silently orphan a chain's tail: the surviving stages
    run without the deselected stages' saved context and fail with misleading
    undefined-variable errors (or worse, run against un-set-up server state).
    Checked per chain, not per scenario: with one chain per param, ``--lf`` can
    keep the head of one param's chain and the tail of another's.
    """
    selected_indices: dict[tuple[type[Carrier], ChainKey], set[int]] = {}
    first_items: dict[tuple[type[Carrier], ChainKey], pytest.Item] = {}
    for item in items:
        if (cls := carrier_class(item)) is not None:
            chain = (cls, item.stash.get(CHAIN_KEY, ()))
            selected_indices.setdefault(chain, set()).add(stage_index(item))
            first_items.setdefault(chain, item)

    for (cls, key), indices in selected_indices.items():
        scenario = cls.scenario
        if scenario is None or len(scenario.stages) <= 1:
            continue
        missing = set(range(max(indices))) - indices
        if missing:
            names = [scenario.stages[j].name for j in sorted(missing) if j < len(scenario.stages)]
            first = first_items[(cls, key)]
            chain = describe_chain(first, key)
            warn_at_collection_finish(
                f"Scenario '{scenario_nodeid(first)}': earlier stage(s) {names} were deselected (e.g. by --lf, -k, or --deselect) "
                f"while later stages of the chain{chain} remain selected; the surviving stages will run without their saved context"
            )
