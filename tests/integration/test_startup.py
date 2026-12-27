"""What a pytest run loads of the plugin, and when: the machinery that runs
scenarios, and the libraries it is built on, as a run that has scenarios
starts. Each test needs a process that has not loaded them yet. Which runs have
scenarios is pinned in tests/unit/test_plugin.py."""

import sys
import textwrap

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


def test_a_request_of_a_run_without_scenarios_imports_nothing(pytester):
    """httpx logs it at INFO, and the plugin redacts what is logged: in the
    middle of a test, which may have replaced ``open``."""
    pytester.makeini("[pytest]\nlog_level = INFO")
    pytester.makepyfile(
        """
        import httpx
        from unittest import mock

        def test_download(caplog):
            client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200)))
            with mock.patch("builtins.open", mock.mock_open()) as opened:
                client.get("http://x.test/?token=hidden")
            opened.assert_not_called()
            assert "token=[REDACTED]" in caplog.text
        """
    )
    pytester.runpytest_subprocess().assert_outcomes(passed=1)


def test_the_libraries_are_loaded_ahead_of_other_plugins_start(pytester, monkeypatch):
    """pytest-cov would measure the import, and take longer. Of two plugins
    that want to be first, pytest calls the one registered last."""
    write_scenario(pytester.path, {"stages": [SKIPPED]})
    pytester.makepyfile(
        eager=f"""
        import pytest

        @pytest.hookimpl(tryfirst=True)
        def pytest_load_initial_conftests():
            {LOADED}
            assert len(loaded) == {len(MACHINERY)}
        """
    )
    pytester.syspathinsert()
    monkeypatch.setenv("PYTEST_PLUGINS", "eager")
    pytester.runpytest_subprocess().assert_outcomes(skipped=1)


@pytest.fixture
def in_no_worker(monkeypatch):
    """A controller started by a worker of this suite's own run would take
    itself for that worker."""
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)


@pytest.mark.usefixtures("in_no_worker")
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
            path.write_text(textwrap.dedent(text))
        (pytester.path / "tests").mkdir(exist_ok=True)
        write_scenario(pytester.path / "tests", {"stages": [SKIPPED, {**SKIPPED, "name": "second"}]})

    return _write


# A conftest runs after the plugin's libraries are imported, and what it does to
# importing is about the project's own modules.
@pytest.mark.parametrize(
    ("files", "args"),
    [
        # On the import path, where pytest puts tests/ for its conftest.
        pytest.param({"tests/conftest.py": "", "tests/graphql/__init__.py": ""}, (), id="directory-named-as-a-library"),
        pytest.param({"conftest.py": "", "graphql/conftest.py": "", "http/test_a.py": ""}, ("--import-mode=importlib",), id="directory-importlib"),
        pytest.param({"conftest.py": "import sys\nfrom unittest.mock import MagicMock\nsys.modules['httpx'] = MagicMock()"}, (), id="stand-in"),
        pytest.param({"conftest.py": "import functools, httpx\nhttpx.Client = functools.partial(httpx.Client, verify=False)"}, (), id="patched-library"),
        pytest.param(
            {
                "conftest.py": """
                import sys

                class Blocker:
                    def find_spec(self, name, path, target):
                        if name == "msgpack":
                            raise ImportError("not in these tests")

                sys.meta_path.insert(0, Blocker())
                """
            },
            (),
            id="import-hook",
        ),
        # An option of the conftest's own, which pytest does not know yet: its
        # value looks like the only thing the run is to collect.
        pytest.param(
            {"conftest.py": "def pytest_addoption(parser): parser.addoption('--data-dir')", "graphql/conftest.py": "", "data/a.txt": ""},
            ("--import-mode=importlib", "--data-dir", "data"),
            id="option-with-a-path",
        ),
    ],
)
def test_what_a_conftest_does_to_importing(pytester, project, files, args):
    project(**files)
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(skipped=2)
    assert result.ret == pytest.ExitCode.OK


# What the documentation has a conftest import of the plugin, in a run that
# loads nothing else of it: that needs none of the libraries.
@pytest.mark.parametrize("args", [("-n", "1", "--dist", "loadgroup"), ("tests/test_a.py",)], ids=["xdist-controller", "no-scenarios"])
@pytest.mark.parametrize("line", ["from pytest_httpchain import ProtocolAdapter", "from pytest_httpchain.errors import VerificationError"], ids=["adapter", "errors"])
@pytest.mark.usefixtures("in_no_worker")
def test_what_a_conftest_imports_of_the_plugin(pytester, project, line, args):
    project(**{"tests/conftest.py": line, "tests/httpx/__init__.py": "", "tests/test_a.py": "def test_a(): pass"})
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(passed=1, skipped=0 if "tests/test_a.py" in args else 2)
    assert result.ret == pytest.ExitCode.OK


@pytest.mark.parametrize("args", [(), ("-n", "1", "--dist", "loadgroup")], ids=["one-process", "xdist"])
@pytest.mark.usefixtures("in_no_worker")
def test_one_httpx_for_the_project_and_the_plugin(pytester, args):
    """The one the plugin has, where a conftest puts another on the import path
    for the project's code: an ``httpx.Auth`` of that one would be refused,
    before there is no server to connect to."""
    pytester.mkpydir("vendored")
    pytester.path.joinpath("vendored", "httpx.py").write_text("class BasicAuth:\n    def __init__(self, *args): pass")
    pytester.makeconftest(f"import sys\nsys.path.insert(0, {str(pytester.path / 'vendored')!r})\nimport login")
    pytester.makepyfile(login="import httpx\n\ndef token():\n    return httpx.BasicAuth('u', 'p')")
    write_scenario(pytester.path, {"stages": [{"name": "s", "request": {"url": "http://127.0.0.1:9/", "auth": "login:token"}, "response": [{"verify": {"status": 200}}]}]})
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*HTTP connection error*"])


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink takes a privilege a Windows runner may not have")
def test_a_scenario_the_start_did_not_see(pytester, project):
    """Loaded as it is collected: pytest enters a directory that is a link."""
    project()
    (pytester.path / "run").mkdir()
    (pytester.path / "run" / "linked").symlink_to(pytester.path / "tests", target_is_directory=True)
    pytester.makeconftest(f"{LOADED}\nassert not loaded")
    result = pytester.runpytest_subprocess("run")
    result.assert_outcomes(skipped=2)


@pytest.mark.usefixtures("in_no_worker")
@pytest.mark.parametrize(("args", "lines"), [((), ["httpchain: added s"]), (("-v",), ["httpchain: added s"]), (("-q",), [])], ids=["", "verbose", "quiet"])
def test_an_xdist_controller_says_what_the_workers_added(pytester, project, args, lines):
    """It loads nothing for it."""
    project()
    pytester.makeconftest(f"def pytest_unconfigure(config):\n    {LOADED}\n    assert bool(loaded) == hasattr(config, 'workerinput'), loaded")
    result = pytester.runpytest_subprocess("-n", "1", "--dist", "loadgroup", *args, "tests/test_inline.http.json::inline::test 1 - second")
    result.assert_outcomes(skipped=2)
    result.stdout.fnmatch_lines(lines)
    assert result.stdout.str().count("httpchain: added") == len(lines)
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


def test_pytester_where_the_libraries_cannot_be_imported(pytester):
    """The tests of a plugin that has nothing to do with this one."""
    for name, text in {"conftest.py": "pytest_plugins = ['pytester']", "graphql/__init__.py": "", "test_a.py": "def test_a(pytester): pass"}.items():
        path = pytester.path / "tests" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    pytester.runpytest_subprocess().assert_outcomes(passed=1)


@pytest.mark.parametrize("args", [(), ("-n", "1")], ids=["one-process", "xdist"])
@pytest.mark.usefixtures("in_no_worker")
def test_a_scenario_where_a_library_cannot_be_imported(pytester, project, args):
    """An error of the file, which every report of the run has: were it one of
    the start, xdist would replace its workers until none is left to say why."""
    project(**{"jmespath.py": "raise ImportError('not to be had')"})
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["ERROR tests/test_inline.http.json - ImportError: not to be had"])


def test_a_library_that_warns_as_it_is_imported(pytester, run_scenario):
    """``-W error`` is about the project's own code, and no reason to stop at
    what the plugin imports."""
    pytester.makepyfile(
        warner="""
        import sys, warnings

        class Warner:
            def find_spec(self, name, path=None, target=None):
                if name == "graphql":
                    warnings.warn("graphql is deprecated", DeprecationWarning)

        sys.meta_path.insert(0, Warner())
        """,
    )
    pytester.syspathinsert()
    result = run_scenario({"stages": [stage("s", "/headers")]}, args=("-W", "error", "-p", "warner"), subprocess=True)
    result.assert_outcomes(passed=1)
