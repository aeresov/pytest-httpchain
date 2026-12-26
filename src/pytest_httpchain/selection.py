"""Puts back what a selection left out of the scenarios' chains.

pytest and its plugins choose what runs: ``-k``, ``-m``, ``--deselect``,
``--lf``, ``--sw``, a node id, a conftest's own hook. Once they have,
`Selection` adds the stages a picked one needs (`completion` says which) as
ordinary items of the run, and corrects pytest's totals. The hooks that call it
are in `scenario_hooks`; without the ``httpchain_complete_chains`` setting there is no
`Selection`, and a cut chain runs as it is, with a warning.
"""

import functools
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, override

import pytest

from pytest_httpchain.carrier import StageEntry
from pytest_httpchain.chains import ChainKey, carrier_class, chain_key, describe_chain, join_xdist_group, scenario_nodeid, stage_index, warn_at_collection_finish
from pytest_httpchain.completion import complete_chain, left_out_by


@dataclass(frozen=True, slots=True, eq=False)
class _Scenario:
    """A collected scenario, before any selection (`Selection.record`): the
    items of each of its chains, by stage."""

    chains: dict[ChainKey, dict[int, list[pytest.Item]]]
    raw: dict[str, Any]
    split_by: frozenset[str]


_SCENARIO: pytest.StashKey[_Scenario] = pytest.StashKey()

ENTRY: pytest.StashKey[StageEntry] = pytest.StashKey()
"""How an item's stage came into the run, on the items `Selection.complete`
has something to say about; any other has the default's (`StageEntry`)."""


@dataclass(frozen=True, slots=True, eq=False)
class _Chain:
    """A chain with a picked stage, and its items: those ``picked``, in the
    order of the run, and all of them by stage."""

    scenario: _Scenario
    key: ChainKey
    picked: list[pytest.Item]
    stages: dict[int, list[pytest.Item]]


@dataclass(frozen=True, slots=True)
class Added:
    """The stages added to one scenario, by name, each instance of a
    parametrized one with its id: ``create[red]``."""

    earlier: tuple[str, ...]
    cleanup: tuple[str, ...]

    @override
    def __str__(self) -> str:
        cleanup = f"; cleanup: {', '.join(self.cleanup)}" if self.cleanup else ""
        return ", ".join(self.earlier) + cleanup


# A run that added more names them only under -v.
_MOST_NAMED = 5


def summary_lines(added: Mapping[str, Added], verbosity: int) -> list[str]:
    """What the run says of the stages it ``added``, by scenario node id."""
    if not added or verbosity < 0:
        return []
    count = sum(len(stages.earlier) + len(stages.cleanup) for stages in added.values())
    if len(added) == 1 and count <= _MOST_NAMED:
        return [f"httpchain: added {stages}" for stages in added.values()]
    total = f"httpchain: added {count} stages to {len(added)} scenario{'s' if len(added) > 1 else ''}"
    if verbosity == 0:
        return [f"{total} (-v lists them)"]
    return [total, *(f"  {scenario}: {stages}" for scenario, stages in added.items())]


class Selection:
    """What one run's selection left out, and puts back."""

    def __init__(self, config: pytest.Config) -> None:
        self._config = config
        self._narrowed = False
        self._counted: set[int] = set()
        self._shown: dict[int, pytest.Item] = {}
        self._left_out: list[str] = []
        self._passed_over: set[str] = set()
        self.positions: dict[int, int] = {}
        """Every scenario item's place in collection order, by ``id(item)``:
        what orders the instances of a stage once items were added."""
        self.added: list[tuple[pytest.Item, bool]] = []
        """The items added, each with whether it is cleanup."""

    def record(self, items: list[pytest.Item], raw: dict[str, Any], split_by: frozenset[str]) -> None:
        """Remember every item of a scenario as it is collected. ``raw`` is
        its resolved data, ``split_by`` its `chains.chain_args`."""
        scenario = _Scenario({}, raw, split_by)
        for item in items:
            scenario.chains.setdefault(chain_key(item, split_by), {}).setdefault(stage_index(item), []).append(item)
            item.stash[_SCENARIO] = scenario
            self.positions[id(item)] = len(self.positions)

    def collected(self, item: pytest.Item) -> None:
        """pytest has collected ``item``, and counts it."""
        self._counted.add(id(item))

    def show_left_out(self, items: list[pytest.Item]) -> None:
        """Put into ``items`` the siblings a picked stage may need that a node
        id left out, for the other plugins' ``pytest_collection_modifyitems``.

        A node id narrows the collection itself, so those hooks would never
        see them: a mark a conftest adds, to skip a stage or for ``-m``, would
        not reach one put back later. Not under ``--sw``, which counts the
        items and works by their position.
        """
        if self._config.getoption("stepwise", False):
            return
        for chain in self._chains(items):
            last = max(stage_index(item) for item in chain.picked)
            if len({stage_index(item) for item in chain.picked}) <= last:
                picked = {id(item) for item in chain.picked}
                self._shown.update((id(item), item) for stage in chain.stages.values() for item in stage if id(item) not in picked)
        for item in self._shown.values():
            self._announce(item)
        items.extend(self._shown.values())

    def hide(self, items: list[pytest.Item]) -> None:
        """Take what `show_left_out` put into ``items`` out again: it is no
        part of the selection."""
        items[:] = [item for item in items if id(item) not in self._shown]

    def narrowed(self, items: list[pytest.Item]) -> None:
        """Every other hook has run on ``items`` without refusing its options;
        `complete` is called even when one did."""
        self.hide(items)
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
        added = [item for item, _ in self.added]
        self._count_as_selected(added)
        items.extend(added)

    def warn_on_left_out(self) -> None:
        """Warn of each chain that runs without an earlier stage, since an
        option rules it out: the later ones may miss what it saved or did."""
        for message in self._left_out:
            warn_at_collection_finish(message)

    def before_stepwise(self, report: pytest.TestReport) -> None:
        """Have ``--sw-skip``, about to see ``report``, ignore the failure of
        the stage ``--sw`` goes on from. It ignores one, and that of a stage
        added before would be it: a run that fails for both would stop at the
        same stage each time."""
        if report.failed and report.nodeid in self._passed_over and (stepwise := self._config.pluginmanager.get_plugin("stepwiseplugin")) is not None:
            stepwise.skip = True

    def summary(self) -> dict[str, Added]:
        """The stages added to each scenario, for `summary_lines`."""
        names: dict[str, tuple[list[str], list[str]]] = {}
        for item, is_cleanup in self.added:
            # An item is named `test <index> - <stage>` (`factory`).
            names.setdefault(scenario_nodeid(item), ([], []))[is_cleanup].append(item.name.partition(" - ")[2])
        return {scenario: Added(tuple(earlier), tuple(cleanup)) for scenario, (earlier, cleanup) in names.items()}

    def _chains(self, items: list[pytest.Item]) -> list[_Chain]:
        chains: dict[tuple[int, ChainKey], _Chain] = {}
        for item in items:
            # A scenario collected twice (--keep-duplicates) is two, of one
            # node id: they are told apart by their record.
            if (scenario := item.stash.get(_SCENARIO, None)) is None:
                continue
            key = chain_key(item, scenario.split_by)
            if (chain := chains.get((id(scenario), key))) is None:
                chain = chains[(id(scenario), key)] = _Chain(scenario, key, [], scenario.chains[key])
            chain.picked.append(item)
        return list(chains.values())

    def _complete_chain(self, chain: _Chain) -> None:
        first = chain.picked[0]
        cls = carrier_class(first)
        if cls is None or cls.scenario is None:
            return
        stages = cls.scenario.stages
        reasons: dict[int, str | None] = {}

        def allowed(stage: int) -> list[pytest.Item]:
            """The instances of ``stage`` no option rules out."""
            for item in chain.stages[stage]:
                if id(item) not in reasons:
                    reasons[id(item)] = self._left_out_by(item)
            return [item for item in chain.stages[stage] if reasons[id(item)] is None]

        def left_out(stage: int) -> str | None:
            # A mark or a hook can give a stage fewer params than the others.
            if stage not in chain.stages:
                return "it has no instance for these params"
            return None if allowed(stage) else reasons[id(chain.stages[stage][0])]

        done = complete_chain(cls.scenario, chain.scenario.raw, {stage_index(item) for item in chain.picked}, left_out)
        for stage in (*done.earlier, *done.cleanup):
            cleanup = stage in done.cleanup
            entry = StageEntry(added=True, after_gap=done.cleanup.get(stage, False), skips_unsaved=cleanup or any(missing < stage for missing in done.left_out))
            for item in allowed(stage):
                item.stash[ENTRY] = entry
                join_xdist_group(item, first)
                self.added.append((item, cleanup))

        def left_out_before(stage: int) -> list[str]:
            return [f"'{stages[earlier].name}' ({why})" for earlier, why in done.left_out.items() if earlier < stage]

        # --sw picks every stage from the last failed one on, and keeps its own
        # record of it. The one failure --sw-skip ignores must not cause another.
        stepwise = bool(self._config.getoption("stepwise", False))
        if done.earlier and self._config.getoption("stepwise_skip", False):
            self._passed_over.update(item.nodeid for stage in done.earlier for item in allowed(stage))
            self._passed_over.add(first.nodeid)
        for item in chain.picked:
            stage = stage_index(item)
            missing = left_out_before(stage)
            without = f"the earlier stage{'s' if len(missing) > 1 else ''} {', '.join(missing)}" if missing else None
            item.stash[ENTRY] = StageEntry(
                fails_if_stopped=not stepwise and (bool(done.earlier) or item.nodeid in self._last_failed),
                without=without,
            )
        if done.left_out:
            names = ", ".join(left_out_before(len(stages)))
            self._left_out.append(f"Scenario '{scenario_nodeid(first)}': the chain{describe_chain(first, chain.key)} runs without the earlier stage(s) {names}")

    @functools.cached_property
    def _last_failed(self) -> Collection[str]:
        """The node ids ``--lf`` picks by; none without it. In a chain it
        picked whole, only they tell which stages it was run for."""
        if not self._config.getoption("lf", False):
            return ()
        failed: Mapping[str, bool] = self._config.cache.get("cache/lastfailed", {})
        return failed

    def _left_out_by(self, item: pytest.Item) -> str | None:
        option = self._config.getoption
        return left_out_by(item, keyword=option("keyword", ""), markexpr=option("markexpr", ""), deselect=option("deselect", None) or ())

    def _announce(self, item: pytest.Item) -> None:
        """Give the plugins an item pytest has not collected, as pytest gives
        them each it does."""
        item.ihook.pytest_itemcollected(item=item)
        self._counted.discard(id(item))

    def _count_as_selected(self, added: list[pytest.Item]) -> None:
        """Have pytest's totals count the ``added`` items as collected and
        selected, and those only shown to the other plugins not at all."""
        uncounted: dict[str, list[pytest.Item]] = {}
        for item in added:
            if id(item) not in self._counted:
                if id(item) not in self._shown:
                    self._announce(item)
                uncounted.setdefault(scenario_nodeid(item), []).append(item)
        for nodeid, items in uncounted.items():
            # What raises the terminal's count of collected items.
            self._config.hook.pytest_collectreport(report=pytest.CollectReport(nodeid, "passed", None, [*items]))

        reporter = self._config.pluginmanager.get_plugin("terminalreporter")
        if reporter is None or "deselected" not in reporter.stats:
            return
        # The option that dropped an item has put it there.
        selected = {id(item) for item in added} | self._shown.keys()
        if deselected := [item for item in reporter.stats["deselected"] if id(item) not in selected]:
            reporter.stats["deselected"] = deselected
        else:
            del reporter.stats["deselected"]


SELECTION: pytest.StashKey[Selection] = pytest.StashKey()
"""The run's `Selection`, in its config's stash, while the setting is on."""
