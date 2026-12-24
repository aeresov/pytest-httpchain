"""Puts back what a selection left out of the scenarios' chains.

pytest and its plugins choose what runs: ``-k``, ``-m``, ``--deselect``,
``--lf``, ``--sw``, a node id, a conftest's own hook. Once they have,
`Selection` adds the stages a picked one needs (`completion` says which) as
ordinary items of the run, and corrects pytest's totals. The hooks that call it
are `plugin`'s; without the ``httpchain_complete_chains`` setting there is no
`Selection`, and a cut chain runs as it is, with a warning.
"""

from dataclasses import dataclass
from typing import Any

import pytest

from pytest_httpchain.chains import ChainKey, carrier_class, chain_key, describe_chain, join_xdist_group, scenario_nodeid, stage_index, warn_at_collection_finish
from pytest_httpchain.completion import complete_chain, left_out_by


@dataclass(frozen=True, slots=True, eq=False)
class _Scenario:
    """A collected scenario, before any selection (`Selection.record`)."""

    items: list[pytest.Item]
    raw: dict[str, Any]
    split_by: frozenset[str]


_SCENARIO: pytest.StashKey[_Scenario] = pytest.StashKey()


@dataclass(frozen=True, slots=True, eq=False)
class _Chain:
    """A chain with a picked stage, and its items: those ``picked``, in the
    order of the run, and all of them by stage."""

    scenario: _Scenario
    key: ChainKey
    picked: list[pytest.Item]
    stages: dict[int, list[pytest.Item]]


class Selection:
    """What one run's selection left out, and puts back."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        self._narrowed = False
        self._left_out: list[str] = []
        self.positions: dict[int, int] = {}
        """Every scenario item's place in collection order, by ``id(item)``:
        what orders the instances of a stage once items were added."""
        self.added: list[tuple[pytest.Item, bool]] = []
        """The items added, each with whether it is cleanup."""

    def record(self, items: list[pytest.Item], raw: dict[str, Any], split_by: frozenset[str]) -> None:
        """Remember every item of a scenario as it is collected. ``raw`` is
        its resolved data, ``split_by`` its `chains.chain_args`."""
        scenario = _Scenario(items, raw, split_by)
        for item in items:
            item.stash[_SCENARIO] = scenario
            self.positions[id(item)] = len(self.positions)

    def hide_again(self, items: list[pytest.Item]) -> None:
        """Called once every selection hook has run without refusing its
        options. `complete` is called even when one did."""
        self._narrowed = True

    def complete(self, items: list[pytest.Item]) -> None:
        """Add to ``items``, in place, the stages each cut chain needs back.

        They go last: the caller puts each chain together again, where its
        first picked stage stands.
        """
        if not self._narrowed:
            return
        for chain in self._chains(items):
            self._complete_chain(chain)
        self._count_as_selected()
        items.extend(item for item, _ in self.added)

    def warn_on_left_out(self) -> None:
        """Warn of each chain that runs without an earlier stage, since an
        option rules it out: the later ones may miss what it saved or did."""
        for message in self._left_out:
            warn_at_collection_finish(message)

    def _chains(self, items: list[pytest.Item]) -> list[_Chain]:
        chains: dict[tuple[int, ChainKey], _Chain] = {}
        for item in items:
            # A scenario collected twice (--keep-duplicates) is two, of one
            # node id: they are told apart by their record.
            if (scenario := item.stash.get(_SCENARIO, None)) is None:
                continue
            key = chain_key(item, scenario.split_by)
            if (chain := chains.get((id(scenario), key))) is None:
                stages: dict[int, list[pytest.Item]] = {}
                for sibling in scenario.items:
                    if chain_key(sibling, scenario.split_by) == key:
                        stages.setdefault(stage_index(sibling), []).append(sibling)
                chain = chains[(id(scenario), key)] = _Chain(scenario, key, [], stages)
            chain.picked.append(item)
        return list(chains.values())

    def _complete_chain(self, chain: _Chain) -> None:
        first = chain.picked[0]
        cls = carrier_class(first)
        if cls is None or cls.scenario is None:
            return
        reasons: dict[int, str | None] = {}

        def allowed(stage: int) -> list[pytest.Item]:
            """The instances of ``stage`` no option rules out."""
            for item in chain.stages[stage]:
                if id(item) not in reasons:
                    reasons[id(item)] = self._left_out_by(item)
            return [item for item in chain.stages[stage] if reasons[id(item)] is None]

        def left_out(stage: int) -> str | None:
            return None if allowed(stage) else reasons[id(chain.stages[stage][0])]

        done = complete_chain(cls.scenario, chain.scenario.raw, {stage_index(item) for item in chain.picked}, left_out)
        for stage in (*done.earlier, *done.cleanup):
            for item in allowed(stage):
                join_xdist_group(item, first)
                self.added.append((item, stage in done.cleanup))
        if done.left_out:
            names = ", ".join(f"'{cls.scenario.stages[stage].name}' ({why})" for stage, why in done.left_out.items())
            self._left_out.append(f"Scenario '{scenario_nodeid(first)}': the chain{describe_chain(first, chain.key)} runs without the earlier stage(s) {names}")

    def _left_out_by(self, item: pytest.Item) -> str | None:
        option = self._config.getoption
        return left_out_by(item, keyword=option("keyword", ""), markexpr=option("markexpr", ""), deselect=option("deselect", None) or ())

    def _count_as_selected(self) -> None:
        """Take the added items out of the terminal's deselected ones, where
        the option that dropped them has put them."""
        reporter = self._config.pluginmanager.get_plugin("terminalreporter")
        if reporter is None or "deselected" not in reporter.stats:
            return
        added = {id(item) for item, _ in self.added}
        if deselected := [item for item in reporter.stats["deselected"] if id(item) not in added]:
            reporter.stats["deselected"] = deselected
        else:
            del reporter.stats["deselected"]


SELECTION: pytest.StashKey[Selection] = pytest.StashKey()
"""The run's `Selection`, in its config's stash, while the setting is on."""
