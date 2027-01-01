"""Which stages a chain gets back when a selection picked only some of them.

A stage needs what the ones before it saved, sent and set up, so picking it
(``--lf``, ``--sw``, ``-k``, ``-m``, a node id) picks them too, and the cleanup
after it: all but those the user ruled out. These are the rules alone, on a
scenario and the indices of its stages; `selection` applies them to pytest's
items.
"""

import functools
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import pytest

from pytest_httpchain.dataflow import DataFlow, analyze_dataflow
from pytest_httpchain.models import Scenario
from pytest_httpchain.scoping import connection_lifecycles

# A name a ``-k`` or ``-m`` expression asks about, with a mark's arguments.
type _Name = tuple[str, tuple[tuple[str, Any], ...]]


def rules_out(expression: str, has: Callable[..., bool]) -> bool:
    """Whether a ``-k`` or ``-m`` ``expression`` rules out what ``has`` finds
    names or marks on: no further one could make it true.

    ``not slow`` rules out a stage marked slow. ``smoke`` rules out none: a
    stage without the mark only lacks what was asked for, as every stage that
    a picked one needs does. So each name the expression asks about and
    ``has`` does not find is tried both ways. An evaluation stops at the first
    name that decides it, so an assumption may make it ask about more.
    """
    from _pytest.mark.expression import Expression  # private: see `_excluded_by`

    compiled = Expression.compile(expression)

    def could_match(assumed: Mapping[_Name, bool]) -> bool:
        asked: list[_Name] = []

        def matches(name: str, /, **kwargs: Any) -> bool:
            if has(name, **kwargs):
                return True
            key = (name, tuple(sorted(kwargs.items())))
            if key not in assumed and key not in asked:
                asked.append(key)
            return assumed.get(key, False)

        if compiled.evaluate(matches):
            return True
        # The evaluation above had them all absent: each in turn is the first present.
        return any(could_match({**assumed, **dict.fromkeys(asked[:i], False), name: True}) for i, name in enumerate(asked))

    return not could_match({})


def _excluded_by(item: pytest.Item, *, keyword: str, markexpr: str) -> str | None:
    """Which of the two expressions rules ``item`` out, as the option giving it.

    What an expression matches is asked of pytest's own matchers. They are
    private, as pytest exports no way to ask, and the same in every pytest from
    9.0 on (`test_left_out_by`). They are imported here and in `rules_out`, not
    with this module, so that a release that renames one leaves the plugin
    loading, and `left_out_by` to say what it cannot tell.
    """
    from _pytest.mark import KeywordMatcher, MarkMatcher

    if markexpr and rules_out(markexpr, MarkMatcher.from_markers(item.iter_markers())):
        return f"-m {markexpr!r}"
    if keyword and rules_out(keyword, KeywordMatcher.from_item(item)):
        return f"-k {keyword!r}"
    return None


def left_out_by(item: pytest.Item, *, keyword: str, markexpr: str, deselect: Sequence[str]) -> str | None:
    """Which of pytest's selection options, given their values, rules ``item``
    out, as a message says it (``left out by -m 'not slow'``), or None.

    ``--deselect`` names a stage by a prefix of its node id, as pytest reads
    it. The marks are those the item has now, one a conftest added included.

    If this pytest cannot be asked about an expression, it is taken to rule the
    stage out: one the user excluded must not send its request.
    """
    if deselect and item.nodeid.startswith(tuple(deselect)):
        return "left out by --deselect"
    keyword = keyword.strip()
    if not (markexpr or keyword):
        return None
    try:
        option = _excluded_by(item, keyword=keyword, markexpr=markexpr)
    except (ImportError, AttributeError, TypeError):  # renamed, or called another way
        given = " or ".join(f"{flag} {value!r}" for flag, value in (("-m", markexpr), ("-k", keyword)) if value)
        return f"left out: with pytest {pytest.__version__}, the plugin cannot tell whether {given} excludes it"
    return None if option is None else f"left out by {option}"


@dataclass(frozen=True, slots=True)
class Completion:
    """What one chain gets back, by stage index (`complete_chain`)."""

    earlier: tuple[int, ...] = ()
    cleanup: Mapping[int, bool] = field(default_factory=dict)
    """The ``always_run`` stages after the last picked one, each with whether a
    stage before it is not in the run."""
    left_out: Mapping[int, str] = field(default_factory=dict)
    """The stages before the last picked one that stay out, each with why."""


def complete_chain(scenario: Scenario, raw: dict[str, Any], picked: Collection[int], left_out: Callable[[int], str | None]) -> Completion:
    """The stages to add to a chain of which only the stages ``picked`` run.

    Every missing stage before the last picked one is added, but one the user
    ruled out (``left_out`` says why), or one that reads a value only stages so
    left out save: it would fail, and stop the chain before the pick. A picked
    stage runs whatever is left out.

    Once a stage was added, so is each ``always_run`` stage after the last
    picked one that is not ruled out and can do its work: a stage in the run
    saves each value it reads, and may have opened the connection it uses.
    Each one added counts as in the run for the next. ``raw`` is the resolved
    scenario ``scenario`` was made from.

    The scenario does not name what a user function saves, so a stage that
    reads such a value is added: the run tells whether it is there
    (`carrier.Carrier._never_saved`).
    """
    last = max(picked)
    missing = [stage for stage in range(last) if stage not in picked]
    if not missing:
        return Completion()

    run = set(picked)
    # Only a rule that asks for it pays for the analysis.
    flow: Callable[[], DataFlow] = functools.cache(lambda: analyze_dataflow(scenario, raw))

    def unsaved(stage: int) -> set[str]:
        """The values ``stage`` reads that no stage in the run saves before it,
        nor a scenario's substitution of the same name stands in for."""
        stages = flow().stages
        return set(stages[stage].consumes).difference(flow().scenario_vars, *(stages[earlier].saves for earlier in run if earlier < stage))

    earlier: list[int] = []
    out: dict[int, str] = {}
    for stage in missing:
        if (why := left_out(stage)) is not None:
            out[stage] = why
        elif out and (names := unsaved(stage)):
            out[stage] = f"left out: it reads {', '.join(sorted(names))}, which only left-out stages save"
        else:
            run.add(stage)
            earlier.append(stage)

    cleanup: dict[int, bool] = {}
    if earlier:
        for stage in range(last + 1, len(scenario.stages)):
            if scenario.stages[stage].always_run is False or left_out(stage) is not None or unsaved(stage) or not _finds_connection(scenario, stage, run):
                continue
            cleanup[stage] = any(before not in run for before in range(stage))
            run.add(stage)
    return Completion(tuple(earlier), cleanup, out)


def _finds_connection(scenario: Scenario, stage: int, run: Collection[int]) -> bool:
    """Whether a stage that uses a connection an earlier one opened may find it
    open when only the stages in ``run`` go before it. A stage that never runs
    (`scoping.never_runs`) uses none, and may name one the scenario does not
    declare."""
    step = scenario.stages[stage].connection
    if step is None or step.name not in scenario.connections or not connection_lifecycles(scenario)[step.name].sessions.get(stage):
        return True
    before = [scenario.stages[earlier] for earlier in sorted(run) if earlier < stage]
    cut = scenario.model_copy(update={"stages": [*before, scenario.stages[stage]]})
    return bool(connection_lifecycles(cut)[step.name].sessions.get(len(before)))
