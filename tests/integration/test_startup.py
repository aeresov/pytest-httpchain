"""What a pytest run loads of the plugin, and when: the machinery that runs
scenarios, and the libraries it is built on, with the first scenario file. Each
test needs a process that has not loaded them yet."""

import pytest

from tests.integration.helpers import stage, write_scenario

pytestmark = pytest.mark.slow

MACHINERY = ("httpx", "pydantic", "graphql", "jsonschema", "referencing", "pyrate_limiter", "simpleeval", "jmespath", "msgpack", "deepmerge", "pytest_httpchain.carrier")

LOADED = f"import sys; loaded = [name for name in {MACHINERY} if name in sys.modules]"


@pytest.mark.parametrize("args", [(), ("-n", "1")], ids=["one-process", "xdist"])
def test_a_run_without_scenarios_loads_no_machinery(pytester, args):
    pytester.makefile(".json", data="{}")
    pytester.makepyfile(f"def test_nothing_loaded():\n    {LOADED}\n    assert loaded == []\n    import pytest_httpchain\n    assert pytest_httpchain.ScenarioValidationWarning")
    pytester.makeconftest(f"def pytest_sessionfinish():\n    {LOADED}\n    assert loaded == []")
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(passed=1)
    assert result.ret == pytest.ExitCode.OK


def test_an_xdist_controller_loads_no_machinery(pytester):
    """It collects nothing: the workers do."""
    write_scenario(pytester.path, {"stages": [{"name": "s", "skip_if": "{{ True }}", "request": {"url": "http://x.test"}, "response": [{"verify": {"status": 200}}]}]})
    pytester.makeconftest(f"def pytest_sessionfinish(session):\n    {LOADED}\n    assert bool(loaded) == hasattr(session.config, 'workerinput'), loaded")
    result = pytester.runpytest_subprocess("-n", "1")
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.OK


def test_a_directory_named_like_a_library(pytester):
    """pytest puts ``tests/`` on the import path for its conftest, and there
    ``graphql`` is the project's. The plugin's is still the library."""
    package = pytester.path / "tests" / "graphql"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    write_scenario(package, {"stages": [stage("s", "/headers")]})
    pytester.copy_example("conftest.py").rename(pytester.path / "tests" / "conftest.py")
    pytester.runpytest_subprocess().assert_outcomes(passed=1)


@pytest.mark.parametrize("imported_by", ["first-scenario", "conftest"])
def test_a_library_that_warns_as_it_is_imported(pytester, run_scenario, imported_by):
    """``-W error`` is about the project's own code, and no reason to fail the
    file that has the plugin import the library."""
    pytester.makepyfile(
        warner="""
        import sys, warnings

        class Warner:
            def find_spec(self, name, path=None, target=None):
                if name == "graphql":
                    warnings.warn("graphql is deprecated", DeprecationWarning)

        sys.meta_path.insert(0, Warner())
        """,
        adapters="from pytest_httpchain import ProtocolAdapter" if imported_by == "conftest" else "",
    )
    pytester.syspathinsert()
    result = run_scenario({"stages": [stage("s", "/headers")]}, args=("-W", "error", "-p", "warner", "-p", "adapters"), subprocess=True)
    result.assert_outcomes(passed=1)
