"""What a pytest run loads of the plugin, and when: the machinery that runs
scenarios, and the libraries it is built on, with the first scenario it
collects. Each test needs a process that has not loaded them yet."""

import pytest

from tests.integration.helpers import stage, write_scenario

pytestmark = pytest.mark.slow

MACHINERY = ("httpx", "pydantic", "graphql", "jsonschema", "referencing", "pyrate_limiter", "simpleeval", "jmespath", "msgpack", "deepmerge", "pytest_httpchain.carrier")

LOADED = f"import sys; loaded = [name for name in {MACHINERY} if name in sys.modules]"


# Needs no server.
SKIPPED = {"name": "s", "skip_if": "{{ True }}", "request": {"url": "http://x.test"}, "response": [{"verify": {"status": 200}}]}


@pytest.mark.parametrize("args", [(), ("-n", "1")], ids=["one-process", "xdist"])
def test_a_run_without_scenarios_loads_no_machinery(pytester, args):
    """Nor one of a test file beside a scenario, which pytest comes across."""
    write_scenario(pytester.path, {"stages": [SKIPPED]})
    pytester.makepyfile(
        test_a=f"""
        def test_nothing_loaded():
            {LOADED}
            assert loaded == []
            import pytest_httpchain
            assert pytest_httpchain.ScenarioValidationWarning
        """
    )
    pytester.makeconftest(f"def pytest_sessionfinish():\n    {LOADED}\n    assert loaded == []")
    result = pytester.runpytest_subprocess("test_a.py", *args)
    result.assert_outcomes(passed=1)
    assert result.ret == pytest.ExitCode.OK


def test_an_xdist_controller_loads_no_machinery(pytester):
    """It collects nothing: the workers do."""
    write_scenario(pytester.path, {"stages": [SKIPPED]})
    pytester.makeconftest(f"def pytest_sessionfinish(session):\n    {LOADED}\n    assert bool(loaded) == hasattr(session.config, 'workerinput'), loaded")
    result = pytester.runpytest_subprocess("-n", "1")
    result.assert_outcomes(skipped=1)
    assert result.ret == pytest.ExitCode.OK


@pytest.fixture
def project(pytester):
    """Writes the files of a project, by path, and a scenario of two stages
    that need no server: ``tests/test_inline.http.json``."""

    def _write(**files):
        for name, text in files.items():
            path = pytester.path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        (pytester.path / "tests").mkdir(exist_ok=True)
        write_scenario(pytester.path / "tests", {"stages": [SKIPPED, {**SKIPPED, "name": "second"}]})

    return _write


# Where a project has a name of one of the plugin's libraries: on the import
# path, where pytest put tests/ for its conftest; as a module of that name that
# is imported before the first scenario is collected.
@pytest.mark.parametrize(
    ("files", "args"),
    [
        pytest.param({"tests/conftest.py": "", "tests/graphql/__init__.py": ""}, (), id="directory"),
        pytest.param({"conftest.py": "", "graphql/conftest.py": "", "http/test_a.py": ""}, ("--import-mode=importlib",), id="directory-importlib"),
        pytest.param({"conftest.py": "import sys\nfrom unittest.mock import MagicMock\nsys.modules['httpx'] = MagicMock()"}, (), id="stand-in"),
        pytest.param({"tests/conftest.py": "", "tests/jsonpointer/__init__.py": ""}, (), id="optional-library"),
        # The documented import, of a module that names httpx's classes.
        pytest.param({"tests/conftest.py": "from pytest_httpchain.errors import VerificationError", "tests/httpx/__init__.py": ""}, (), id="errors"),
        pytest.param({"tests/conftest.py": "from pytest_httpchain import ProtocolAdapter", "tests/httpx/__init__.py": ""}, (), id="adapter"),
    ],
)
def test_a_name_the_project_shares_with_a_library(pytester, project, files, args):
    """It is the project's to its own code, and the library's to the plugin."""
    project(**files)
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(skipped=2)
    assert result.ret == pytest.ExitCode.OK


def test_an_xdist_controller_that_shares_a_name(pytester, project):
    """It loads the machinery as it ends, to say which stages were added."""
    project(**{"tests/conftest.py": "", "tests/graphql/__init__.py": ""})
    result = pytester.runpytest_subprocess("-n", "1", "--dist", "loadgroup", "tests/test_inline.http.json::inline::test 1 - second")
    result.assert_outcomes(skipped=2)
    result.stdout.fnmatch_lines(["httpchain: added *"])
    assert result.ret == pytest.ExitCode.OK


@pytest.mark.parametrize("where", ["conftest", "test_plugin"])
def test_a_plugin_that_tests_itself_with_pytester(pytester, where):
    """Each in-process run drops the modules it was the first to import: the
    next one's user function would import an ``httpx`` the plugin has not."""
    enable = "pytest_plugins = ['pytester']"
    pytester.makeconftest(enable if where == "conftest" else "")
    pytester.makepyfile(
        test_plugin=f"""
        import json
        import pytest

        {enable if where == "test_plugin" else ""}

        @pytest.mark.parametrize("run", [1, 2])
        def test_auth(pytester, run):
            pytester.makepyfile(login="import httpx\\n\\ndef token():\\n    return httpx.BasicAuth('u', 'p')")
            pytester.syspathinsert()
            stage = {{"name": "s", "request": {{"url": "http://127.0.0.1:9/?token=hidden", "auth": "login:token"}}, "response": [{{"verify": {{"status": 200}}}}]}}
            pytester.path.joinpath("test_x.http.json").write_text(json.dumps({{"stages": [stage]}}))
            result = pytester.runpytest()
            result.stdout.fnmatch_lines(["*onnect*"])
            result.stdout.no_fnmatch_line("*authentication*")
            result.stdout.no_fnmatch_line("*hidden*")
        """
    )
    pytester.runpytest_subprocess().assert_outcomes(passed=2)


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
