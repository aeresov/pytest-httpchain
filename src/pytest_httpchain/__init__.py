"""pytest-httpchain: declarative HTTP API integration testing.

Test scenarios are JSON files (``test_<name>.http.json``, or ``.http.jsonc``;
comments and trailing commas allowed in either) with ``$ref`` support,
``{{ expr }}`` templates, and multi-stage request chaining. A connection
stage talks over a protocol adapter instead (`ProtocolAdapter`).
"""

from typing import TYPE_CHECKING

from pytest_httpchain import errors as errors
from pytest_httpchain import startup as startup  # here, to see the start as it is
from pytest_httpchain.warnings import ScenarioValidationWarning

if TYPE_CHECKING:
    from pytest_httpchain.connections import ProtocolAdapter
else:
    # Not for a type checker, which would take any name for one of the package's.
    def __getattr__(name):
        """`ProtocolAdapter`, imported when asked for (`startup`)."""
        if name != "ProtocolAdapter":
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        from pytest_httpchain.plugin import load_scenario_hooks

        load_scenario_hooks()
        from pytest_httpchain.connections import ProtocolAdapter

        return ProtocolAdapter

    def __dir__():
        return sorted({*globals(), *__all__})


__all__ = ["ProtocolAdapter", "ScenarioValidationWarning"]
