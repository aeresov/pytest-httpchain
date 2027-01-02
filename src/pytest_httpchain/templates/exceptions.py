from collections.abc import Mapping
from typing import Any

from pytest_httpchain.errors import HttpChainError


class TemplatesError(HttpChainError):
    """Exception for templating errors."""


class UndefinedNameError(TemplatesError):
    """An expression reads ``name``, which its context does not have."""

    def __init__(self, message: str, name: str) -> None:
        super().__init__(message)
        self.name = name


class NullNameError(TemplatesError):
    """Text holds the template of ``name`` alone, which is None in its context.

    ``layer`` is the mapping that holds the name there: the context itself,
    or of a ChainMap the first of its layers that has it, a ChainMap among
    them read the same way. A caller that layers its context can tell by it
    what put the None there. None for a name the context does not hold
    (``null``)."""

    def __init__(self, message: str, name: str, layer: Mapping[str, Any] | None) -> None:
        super().__init__(message)
        self.name = name
        self.layer = layer
