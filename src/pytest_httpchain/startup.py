"""How the plugin imports what pytest's start does not wait for.

pytest imports the plugin in every run of an environment that has it installed,
and this package with it. The libraries that run a scenario (httpx, pydantic,
graphql-core, jsonschema) take twice as long to import as pytest does, so they
are imported once a run needs them (`plugin.load_scenario_hooks`): among the
project's own modules, which `as_at_startup` keeps out of the way.
"""

import contextlib
import sys
import warnings
from collections.abc import Generator
from types import ModuleType

_PATH = tuple(sys.path)
_MODULES = frozenset(name.partition(".")[0] for name in sys.modules)


@contextlib.contextmanager
def as_at_startup() -> Generator[None]:
    """Import as pytest's start would have.

    From the import path of that moment. pytest has since put the project's
    test directories on it, and a ``graphql`` package there, or a ``brotli``
    one for a library that would use it if it were installed, is the project's.

    Without what the project has imported from elsewhere (`_from_elsewhere`),
    which is back in place afterwards.

    And without a word of the libraries' own warnings: the run's filters,
    ``error`` among them, are about the project's code.
    """
    path = sys.path[:]
    sys.path[:] = _PATH
    projects = _from_elsewhere()
    for name in projects:
        del sys.modules[name]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        sys.modules.update(projects)
        sys.path[:] = path


def _from_elsewhere() -> dict[str, ModuleType]:
    """What was imported since pytest's start, and an import would now not find,
    or find another of the name: the project's modules, a ``graphql/`` directory
    of tests that ``--import-mode=importlib`` named so, a stand-in for a library
    that a test module put in its place. A library the project has imported as
    the plugin would is not among them: there must be one ``httpx.Auth``."""
    names = {name.partition(".")[0] for name in [*sys.modules]} - _MODULES
    elsewhere = {name for name in names if (origin := _origin(name)) is None or origin != getattr(getattr(sys.modules.get(name), "__spec__", None), "origin", None)}
    return {name: module for name, module in sys.modules.items() if name.partition(".")[0] in elsewhere}


def _origin(name: str) -> str | None:
    """Where an import would find the top-level module ``name``, or None."""
    for finder in sys.meta_path:
        find_spec = getattr(finder, "find_spec", None)
        if find_spec is not None and (spec := find_spec(name, None)) is not None:
            return spec.origin
    return None
