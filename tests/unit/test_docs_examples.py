"""The scenario examples of README.md and docs/: each complete one is held to
the validator, as `pytest-httpchain validate` holds a scenario file, so an
example that a change to the models or the checks made invalid fails here.

A fenced ``json`` (or ``jsonc``) block is a complete scenario when it parses
and is an object with a ``stages`` key. Every other block is left alone: a
fragment (a stage, a request, a verify step), or one that does not parse
because it is elided on purpose (``[...]``) or holds several documents.
"""

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from pytest_httpchain.jsonref import loads_jsonc
from pytest_httpchain.validation import DiagnosticCode, validate_scenario

ROOT = Path(__file__).resolve().parents[2]
PAGES = [ROOT / "README.md", *sorted((ROOT / "docs").rglob("*.md"))]

# A fenced block and its info string: the fence may be indented, as under a
# list item, and its lines then carry the indentation too.
_FENCED = re.compile(r"^(?P<indent> *)```(?P<info>[^\n]*)\n(?P<body>.*?)^(?P=indent)```", re.MULTILINE | re.DOTALL)


def _scenarios(markdown: str) -> Iterator[tuple[int, str]]:
    """Each complete scenario among a page's fenced blocks: the line its fence
    opens on, and its text."""
    for block in _FENCED.finditer(markdown):
        if block["info"].split()[:1] not in (["json"], ["jsonc"]):
            continue
        text = "".join(line.removeprefix(block["indent"]) for line in block["body"].splitlines(keepends=True))
        try:
            value = loads_jsonc(text)
        except ValueError:
            continue
        if isinstance(value, dict) and "stages" in value:
            yield markdown.count("\n", 0, block.start()) + 1, text


def _errors(scenario: str, directory: Path) -> list[str]:
    """What fails the scenario, written to a file in ``directory``, less what
    an excerpt cannot help: a ``$ref`` or ``$include`` of a file the page does
    not give. (Nothing past the reference is checked in such an example.)"""
    path = directory / "test_example.http.json"
    path.write_text(scenario, encoding="utf-8")
    found = validate_scenario(path, root_path=directory).diagnostics
    return [
        f"{diagnostic.code} {diagnostic.location}: {diagnostic.message}"
        for diagnostic in found
        if diagnostic.severity == "error" and not (diagnostic.code == DiagnosticCode.REF_ERROR and re.search(r"Reference path '[^']*' not found", diagnostic.message))
    ]


EXAMPLES = [(page.relative_to(ROOT).as_posix(), line, text) for page in PAGES for line, text in _scenarios(page.read_text(encoding="utf-8"))]


@pytest.fixture(autouse=True)
def no_session(monkeypatch):
    """`pytest.mark` as `validate` finds it, outside a session. This run's
    configuration is strict about markers, and held to it an example's own
    marks (``"integration"``) would be HTTPCHAIN019: not registered here."""
    monkeypatch.setattr(pytest.mark, "_config", None)


@pytest.mark.parametrize("scenario", [pytest.param(text, id=f"{page}:{line}") for page, line, text in EXAMPLES])
def test_example_is_a_valid_scenario(scenario, tmp_path):
    assert _errors(scenario, tmp_path) == []


def test_examples_are_found():
    """A floor, not a count to keep current: were the pages to fence their
    examples another way, the test above would have nothing to check and
    pass."""
    assert len(EXAMPLES) >= 40
    assert {"README.md", "docs/getting-started.md"} <= {page for page, _line, _text in EXAMPLES}


PAGE = """\
# A page

```json
{"stages": [{"name": "first", "request": {"url": "http://server/x", "verb": "GET"}}]}
```

A stage alone, and an elided scenario:

```json
{"name": "fragment", "request": {"url": "http://server/x"}}
```

```json
{"stages": [...]}
```

1. In a list:

    ```json title="test_listed.http.json"
    {
        // comments are allowed
        "stages": [{"$ref": "stages.json"}]
    }
    ```

```python
{"stages": []}
```
"""


def test_only_complete_scenarios_are_taken_from_a_page():
    assert [(line, text.splitlines()[0]) for line, text in _scenarios(PAGE)] == [
        (3, '{"stages": [{"name": "first", "request": {"url": "http://server/x", "verb": "GET"}}]}'),
        (19, "{"),
    ]


def test_an_invalid_example_is_reported(tmp_path):
    """The first has a key no request takes; the second's only error is the
    file it refers to, which the page does not give."""
    (_, unknown_key), (_, missing_file) = _scenarios(PAGE)
    [error] = _errors(unknown_key, tmp_path)
    assert error.startswith("HTTPCHAIN000 stages -> 0 -> request -> verb: ")
    assert _errors(missing_file, tmp_path) == []
