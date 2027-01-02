"""The architecture tree in the root CLAUDE.md against the package it draws:
it lists each module and package directly under src/pytest_httpchain, and
nothing that is not there."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "src" / "pytest_httpchain"

# The fenced block that opens with the package's path, and a line of it: the
# branch, then the name, a package's ending in a slash.
_TREE = re.compile(r"^```\nsrc/pytest_httpchain/\n(.*?)^```", re.MULTILINE | re.DOTALL)
_ENTRY = re.compile(r"^[├└]── (\S+)", re.MULTILINE)


def _listed(claude_md: str) -> list[str]:
    tree = _TREE.search(claude_md)
    assert tree is not None, "no block opening with src/pytest_httpchain/"
    return _ENTRY.findall(tree[1])


def _present(package: Path) -> set[str]:
    """The package's modules, less its own ``__init__.py``, and its packages,
    written as the tree writes them."""
    modules = {path.name for path in package.glob("*.py")} - {"__init__.py"}
    return modules | {f"{path.parent.name}/" for path in package.glob("*/__init__.py")}


def test_tree_lists_the_modules_and_packages_there_are():
    listed = _listed((ROOT / "CLAUDE.md").read_text(encoding="utf-8"))
    assert sorted(listed) == sorted(set(listed)), "an entry is listed twice"
    assert set(listed) == _present(PACKAGE)
