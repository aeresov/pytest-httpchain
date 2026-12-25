"""A scenario's ``client`` and ``auth`` reading the scenario's fixtures: one
address and one login for all its stages, given once.

What a name in them means is pinned in tests/unit/test_scoping.py; here
the values meet real fixtures: their scopes, params and teardown.
"""

import textwrap
from typing import Any

import pytest

from tests.integration.helpers import HAR_ARGS, har_entries, stage


def at(name: str, path: str = "/ok", *, response: list[Any] | None = None, **fields: Any) -> dict[str, Any]:
    """A stage that gives only its path, on the scenario's ``client``."""
    return stage(name, request={"url": path}, response=response) | {"fixtures": []} | fields


def received(**headers: str) -> list[dict[str, Any]]:
    """Check what ``/headers`` was sent: ``received(X_Tenant="a")``."""
    return [{"verify": {"status": 200, "jmespath": {f'received_headers."{name.replace("_", "-")}"': value for name, value in headers.items()}}}]


@pytest.fixture
def own_fixtures(pytester):
    """Write a test's own fixtures as a pytest plugin; the args that load it."""

    def write(source: str) -> tuple[str, ...]:
        pytester.makepyfile(own_fixtures="import contextlib\nimport pytest\n" + textwrap.dedent(source))
        pytester.syspathinsert()
        return ("-s", "-p", "own_fixtures")

    return write


def test_the_client_reads_a_scenario_fixture(run_scenario):
    result = run_scenario({"fixtures": ["api_root"], "client": {"base_url": "{{ api_root }}"}, "stages": [at("ok"), at("headers", "/headers")]})
    result.assert_outcomes(passed=2)


def test_each_param_gets_its_own_client(pytester, run_scenario):
    """The client is built for each param's run of the scenario. What reads no
    fixture is not: the auth function runs once, as for any scenario."""
    pytester.makepyfile(
        counted="""
        def login(user):
            print(f"login as {user}")
            return (user, "secret")
        """
    )
    checks = received(X_Tenant="{{ tenant }}")
    result = run_scenario(
        {
            "fixtures": ["api_root", "tenant"],
            "client": {"base_url": "{{ api_root }}", "headers": {"X-Tenant": "{{ tenant }}"}},
            "auth": {"name": "counted:login", "kwargs": {"user": "{{ get('user', 'demo') }}"}},
            "stages": [at("one", "/headers", response=checks), at("two", "/headers", response=[*checks, *received(Authorization="Basic ZGVtbzpzZWNyZXQ=")])],
        }
    )
    result.assert_outcomes(passed=4)
    assert result.stdout.str().count("login as demo") == 1


def test_a_failed_client_stops_its_own_chain_only(run_scenario, own_fixtures):
    args = own_fixtures("""
        @pytest.fixture(scope="class", params=[None, "ok"])
        def mode(request):
            return request.param
    """)
    scenario = {
        "fixtures": ["api_root", "mode"],
        "client": {"base_url": "{{ api_root }}", "headers": {"X-Mode": "{{ mode }}"}},
        "stages": [at("one"), at("two"), at("cleanup", always_run=True)],
    }
    result = run_scenario(scenario, args=(*args, "-v"))
    result.assert_outcomes(failed=1, skipped=2, passed=3)
    result.stdout.fnmatch_lines(["*one*None* FAILED*", "*two*None* SKIPPED*", "*cleanup*None* SKIPPED*", "*one*ok* PASSED*", "*two*ok* PASSED*", "*cleanup*ok* PASSED*"])


@pytest.mark.parametrize(
    "client",
    [
        pytest.param({"base_url": "{{ server }}"}, id="read"),
        # Never seen there before the client read fixtures: `x` was sent.
        pytest.param({"headers": {"X-Server": "{{ get('server', 'x') }}"}}, id="read-by-get"),
    ],
)
def test_a_function_scoped_fixture_is_refused(run_scenario, client):
    """Its value would be used after its teardown, by the second stage."""
    result = run_scenario({"fixtures": ["server"], "client": client, "stages": [stage("one"), stage("two")]})
    result.assert_outcomes(failed=1, skipped=1)
    result.stdout.fnmatch_lines(
        [
            "*Failed to initialize scenario: 'client' reads fixture 'server', which is function-scoped: it is resolved once for all the scenario's "
            'stages, so the fixture must last as long. Give it class scope or wider, as in @pytest.fixture(scope="session")*'
        ]
    )


FACTORIES = """
    @pytest.fixture(scope="class")
    def make_url(api_root):
        return lambda: api_root

    @pytest.fixture(scope="class")
    def open_url(api_root):
        @contextlib.contextmanager
        def opened():
            print("opened")
            yield api_root
            print("closed")
        return opened
"""


def test_the_client_calls_a_factory_fixture(run_scenario, own_fixtures):
    result = run_scenario({"fixtures": ["make_url"], "client": {"base_url": "{{ make_url() }}"}, "stages": [at("one"), at("two")]}, args=own_fixtures(FACTORIES))
    result.assert_outcomes(passed=2)


def test_a_context_manager_from_a_factory_fixture_is_refused(run_scenario, own_fixtures):
    """It is exited as the stage ends, and the client would go on with what it
    gave. It is exited here too, once."""
    result = run_scenario({"fixtures": ["open_url"], "client": {"base_url": "{{ open_url() }}"}, "stages": [at("one"), at("two")]}, args=own_fixtures(FACTORIES))
    result.assert_outcomes(failed=1, skipped=1)
    result.stdout.fnmatch_lines(
        [
            "*Failed to initialize scenario: 'client' calls fixture 'open_url', which returned a context manager: that ends with the stage, and 'client' "
            "is kept for the later ones. Yield the value from the fixture itself, with class scope or wider*"
        ]
    )
    assert (result.stdout.str().count("opened\n"), result.stdout.str().count("closed\n")) == (1, 1)


def test_a_rerun_uses_the_new_server(run_scenario):
    """The class is torn down before this rerun, and the server with it: the
    next one is on another port. The rerun goes there, with the cookies earlier
    stages were given and with the login, which no fixture gave."""
    checks = [{"verify": {"body": {"contains": ["session=root"]}}}, *received(Authorization="Basic ZGVtbzpzZWNyZXQ=")]
    result = run_scenario(
        {
            "fixtures": ["api_root"],
            "client": {"base_url": "{{ api_root }}"},
            "auth": {"basic": {"username": "demo", "password": "secret"}},
            "stages": [at("cookies", "/scoped-cookies"), at("read", "/headers", response=checks, fixtures=["fixture_teardown_error_once"])],
        },
        args=("--reruns", "1"),
    )
    assert result.parseoutcomes() == {"passed": 3, "rerun": 1}


ME = [{"verify": {"status": 200, "jmespath": {"user": "user"}}}]


def test_the_auth_reads_a_scenario_fixture(run_scenario):
    result = run_scenario(
        {
            "fixtures": ["api_root", "login_token"],
            "client": {"base_url": "{{ api_root }}"},
            "auth": {"bearer": "{{ login_token }}"},
            "stages": [
                at("me", "/me", response=ME),
                stage("public", request={"url": "/headers", "auth": False}, response=received(Authorization=None)) | {"fixtures": []},
                at("me again", "/me", response=ME),
            ],
        }
    )
    result.assert_outcomes(passed=3)


def test_each_param_gets_its_own_login(run_scenario):
    checks = received(Authorization="Bearer {{ tenant }}")
    result = run_scenario(
        {
            "fixtures": ["api_root", "tenant"],
            "client": {"base_url": "{{ api_root }}"},
            "auth": {"bearer": "{{ tenant }}"},
            "stages": [at("one", "/headers", response=checks), at("two", "/headers", response=checks)],
        }
    )
    result.assert_outcomes(passed=4)


def test_a_whole_auth_from_a_fixture(run_scenario, own_fixtures):
    args = own_fixtures("""
        @pytest.fixture(scope="session")
        def creds():
            return {"basic": {"username": "user", "password": "pass"}}
    """)
    result = run_scenario({"fixtures": ["api_root", "creds"], "client": {"base_url": "{{ api_root }}"}, "auth": "{{ creds }}", "stages": [at("answer", "/answer")]}, args=args)
    result.assert_outcomes(passed=1)


UNUSABLE = """
    @pytest.fixture
    def short():
        return "s3cret"

    @pytest.fixture(scope="class")
    def nothing():
        return None

    @pytest.fixture(scope="class")
    def open_session():
        @contextlib.contextmanager
        def opened():
            print("opened")
            yield "s3cret"
            print("closed")
        return opened

    def login(session):
        return ("user", session())
"""
RETURNED_A_CONTEXT_MANAGER = (
    "'auth' calls fixture 'open_session', which returned a context manager: that ends with the stage, and 'auth' is kept for the later ones. "
    "Yield the value from the fixture itself, with class scope or wider"
)


@pytest.mark.parametrize(
    ("fixture", "auth", "reason"),
    [
        pytest.param(
            "short",
            {"bearer": "{{ short }}"},
            "'auth' reads fixture 'short', which is function-scoped: it is resolved once for all the scenario's stages, so the fixture must last as long. "
            'Give it class scope or wider, as in @pytest.fixture(scope="session")',
            id="function-scoped",
        ),
        pytest.param("open_session", {"bearer": "{{ open_session() }}"}, RETURNED_A_CONTEXT_MANAGER, id="context-manager"),
        pytest.param(
            "open_session", {"name": "own_fixtures:login", "kwargs": {"session": "{{ open_session }}"}}, RETURNED_A_CONTEXT_MANAGER, id="context-manager-opened-by-a-function"
        ),
        pytest.param("nothing", {"bearer": "{{ nothing }}"}, "'auth.bearer' was declared as '{{ nothing }}' but rendered to None", id="none"),
    ],
)
def test_an_auth_fixture_that_cannot_be_used(run_scenario, own_fixtures, fixture, auth, reason, har_dir):
    """It fails the first stage that sends it, before anything is sent."""
    public = at("public") | {"request": {"url": "/ok", "auth": False}}
    scenario = {"fixtures": ["api_root", fixture], "client": {"base_url": "{{ api_root }}"}, "auth": auth, "stages": [public, at("me", "/me"), at("after")]}
    result = run_scenario(scenario, args=(*own_fixtures(UNUSABLE), *HAR_ARGS))
    result.assert_outcomes(passed=1, failed=1, skipped=1)
    assert f"Stage 'me': the scenario's auth could not be built: {reason}" in result.stdout.str()
    assert "s3cret" not in result.stdout.str()
    assert result.stdout.str().count("opened\n") == result.stdout.str().count("closed\n") == (fixture == "open_session")
    assert [entry["request"]["url"].rpartition("/")[2] for entry in har_entries(har_dir)] == ["ok"]


def test_a_rerun_logs_in_again(run_scenario):
    """The new server knows no token of the old one's."""
    result = run_scenario(
        {
            "fixtures": ["api_root", "login_token"],
            "client": {"base_url": "{{ api_root }}"},
            "auth": {"bearer": "{{ login_token }}"},
            "stages": [at("me", "/me", response=ME), at("me again", "/me", response=ME, fixtures=["fixture_teardown_error_once"])],
        },
        args=("--reruns", "1"),
    )
    assert result.parseoutcomes() == {"passed": 3, "rerun": 1}
