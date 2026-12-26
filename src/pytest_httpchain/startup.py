"""How the plugin imports what pytest's start does not wait for.

pytest imports the plugin in every run of an environment that has it installed,
and this package with it. The libraries that run a scenario (httpx, pydantic,
graphql-core, jsonschema) take twice as long to import as pytest does, so they
are imported once a run needs them, under `as_at_startup`.
"""

import contextlib
import sys
import warnings
from collections.abc import Generator

_PATH = tuple(sys.path)


@contextlib.contextmanager
def as_at_startup() -> Generator[None]:
    """Import as pytest's start would have.

    The import path begins as it did then: pytest has since put the project's
    test directories on it, where a ``graphql`` package is the project's own
    and not the library. And the libraries' own warnings are nobody's: the
    run's filters, ``error`` among them, are about the project's code.
    """
    path = sys.path[:]
    sys.path[:] = [*_PATH, *(entry for entry in path if entry not in _PATH)]
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            yield
    finally:
        sys.path[:] = path
