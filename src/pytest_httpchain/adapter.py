"""What the plugin asks of a connection's adapter class, which the user writes.

Needs none of the libraries: the package exports `ProtocolAdapter`, and pytest
imports the package in every run (`plugin`).
"""

from collections.abc import Mapping
from typing import Any, Protocol


class ProtocolAdapter(Protocol):
    """What a connection's adapter class provides, for type checkers.

    The plugin builds it with the connection's rendered ``params`` as keyword
    arguments, calls ``connect`` and ``send`` on the test's thread and
    ``receive`` on the connection's reader thread, at the same time, and
    ``close`` while a ``receive`` may be waiting, which it must make return.
    An optional ``debug_info() -> str`` adds text to failure reports.
    """

    def connect(self, timeout: float) -> dict[str, Any] | None:
        """Open the connection and do any handshake; the result is a stage's message."""
        ...

    def send(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Send one message; a returned dict is the stage's ``sent``."""
        ...

    def receive(self, timeout: float) -> dict[str, Any] | None:
        """The next message, or None when none came within about ``timeout``;
        raise EOFError for a clean end of the connection."""
        ...

    def close(self) -> None:
        """Close the connection, making a ``receive()`` in progress return."""
        ...


# Each method an adapter must have, with the arguments the plugin passes it,
# positionally, in this order: for `validate --deep`, which checks an adapter
# class against them.
ADAPTER_METHODS: Mapping[str, tuple[str, ...]] = {
    "connect": ("timeout",),
    "send": ("message",),
    "receive": ("timeout",),
    "close": (),
}
