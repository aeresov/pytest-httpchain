"""What a failure message may show of a body: `pytest_httpchain.failure_text`."""

import math
from typing import Any

import pytest

from pytest_httpchain.failure_text import Shown, compared
from pytest_httpchain.redaction import REDACTED as R


@pytest.mark.parametrize(
    ("real", "copy", "shown"),
    [
        pytest.param("a", "a", Shown("a", False), id="same"),
        pytest.param("s", R, Shown(R, True), id="hidden"),
        # What a `null`, a boolean or an empty value says is never a secret.
        pytest.param(None, R, Shown(None, False), id="null"),
        pytest.param(True, R, Shown(True, False), id="boolean"),
        pytest.param("", R, Shown("", False), id="empty-string"),
        pytest.param([], [1], Shown([], False), id="empty-list"),
        # Hidden in part: as the copy has it, where its pieces stand in the
        # real value; else whole.
        pytest.param("https://a.test/r?token=t", f"https://a.test/r?token={R}", Shown(f"https://a.test/r?token={R}", True), id="url"),
        pytest.param("s1-x-s2", f"{R}-x-{R}", Shown(f"{R}-x-{R}", True), id="joined"),
        pytest.param("s1-y", f"{R}-x", Shown(R, True), id="other-end"),
        pytest.param("y-s1", f"x-{R}", Shown(R, True), id="other-start"),
        pytest.param("s1-y-s2", f"{R}-x-{R}", Shown(R, True), id="other-middle"),
        pytest.param("ab", f"ab{R}b", Shown(R, True), id="pieces-overlap"),
        pytest.param("terces", "]DETCADER[", Shown(R, True), id="rewritten"),
        pytest.param({"a": 1, "b": "s"}, {"a": 1, "b": R}, Shown({"a": 1, "b": R}, True), id="member"),
        pytest.param([1, ["s"]], [1, [R]], Shown([1, [R]], True), id="item"),
        pytest.param({"a": 1}, {"b": 1}, Shown(R, True), id="other-keys"),
        pytest.param([1, 2], [1], Shown(R, True), id="other-length"),
        pytest.param([1], {"0": 1}, Shown(R, True), id="other-container"),
        pytest.param(1, 1.0, Shown(R, True), id="other-type"),
        pytest.param(b"s", R, Shown(R, True), id="bytes"),
    ],
)
def test_compared(real, copy, shown):
    """A value is shown as it is where the copy has it too, else hidden:
    right or hidden, never wrong."""
    assert compared(real, copy) == shown


def test_compared_nan():
    nan = math.nan
    assert compared(nan, float("nan")) == Shown(nan, False)


def _nested(levels: int, innermost: object) -> object:
    value = innermost
    for _ in range(levels):
        value = [value]
    return value


def test_compared_never_recurses():
    shown = compared(_nested(100_000, "s"), _nested(100_000, R))
    assert shown.hidden
    value = shown.value
    for _ in range(100_000):
        [value] = value
    assert value == R

    real: dict[str, Any] = {"token": "s"}
    copy: dict[str, Any] = {"token": R}
    real["self"], copy["self"] = real, copy
    shown = compared(real, copy)
    assert shown.hidden
    assert shown.value["token"] == R
    assert shown.value["self"] is shown.value


def test_many_hidden_parts_finish():
    """No regular expression's job: one tries every way to split the text."""
    assert compared("ab" * 5_000 + "c", f"{R}b" * 5_000) == Shown(R, True)
    assert compared("ab" * 5_000, f"{R}b" * 5_000) == Shown(f"{R}b" * 5_000, True)
