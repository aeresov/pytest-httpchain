# pytest-httpchain-mcp (deprecated placeholder)

This distribution held the MCP server, which was removed in 0.3.0: there is no
`pytest_httpchain.mcp` module and no `pytest-httpchain mcp` command. Scenario
validation is the `pytest-httpchain validate` command of the
[`pytest-httpchain`](https://pypi.org/project/pytest-httpchain/) package, and
runs at pytest collection time too.

The original `pytest-httpchain-mcp` releases were deleted from PyPI; this placeholder
re-registers the name so it cannot be claimed by a third party, and depends on
`pytest-httpchain>=0.9` so installing it yields the real plugin.

Install the real package instead:

```bash
pip install "pytest-httpchain>=0.9"
```
