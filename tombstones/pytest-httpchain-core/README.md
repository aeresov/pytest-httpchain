# pytest-httpchain-core (deprecated placeholder)

This distribution was consolidated into the single
[`pytest-httpchain`](https://pypi.org/project/pytest-httpchain/) package in 0.9.0.
There is no `pytest_httpchain.core` module: the package was folded into
`pytest_httpchain` itself, and its shared exception base is in
`pytest_httpchain.errors`.

The original `pytest-httpchain-core` releases were deleted from PyPI; this placeholder
re-registers the name so it cannot be claimed by a third party, and depends on
`pytest-httpchain>=0.9` so installing it yields the real plugin.

Install the real package instead:

```bash
pip install "pytest-httpchain>=0.9"
```
