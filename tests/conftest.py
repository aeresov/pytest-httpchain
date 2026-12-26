# Loaded up front, once: an in-process pytester run drops the modules it was the
# first to import, and the next one would import them all again.
import pytest_httpchain.scenario_hooks  # noqa: F401

pytest_plugins = ["pytester"]
