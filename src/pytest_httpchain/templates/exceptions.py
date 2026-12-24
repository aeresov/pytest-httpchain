from pytest_httpchain.errors import HttpChainError


class TemplatesError(HttpChainError):
    """Exception for templating errors."""


class UndefinedNameError(TemplatesError):
    """An expression reads ``name``, which its context does not have."""

    def __init__(self, message: str, name: str) -> None:
        super().__init__(message)
        self.name = name
