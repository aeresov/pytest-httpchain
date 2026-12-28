"""A scenario's ``client`` and ``auth`` reading the scenario's fixtures, and its
``auth`` what a login stage saved: one address and one login for all its
stages, given once.

What a name in them means is pinned in tests/unit/test_scoping.py; here
the values meet real fixtures: their scopes, params and teardown.
"""

import re
import textwrap
from typing import Any

import pytest

from tests.integration.helpers import HAR_ARGS, har_entries, outcomes, stage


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
            "*Failed to initialize scenario: 'client' reads fixture 'server', which is function-scoped: 'client' is resolved once for all the scenario's "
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
            "'auth' reads fixture 'short', which is function-scoped: 'auth' is resolved once for all the scenario's stages, so the fixture must last as long. "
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


SET_UP_AGAIN = """
    current = {}

    @pytest.fixture(scope="class")
    def org(request):
        current["name"] = getattr(request, "param", "alpha")
        return current

    def log_in(org):
        print(f"login as {org['name']}")
        return ("user", org["name"])
"""


def of_an_org(*stages: dict[str, Any]) -> dict[str, Any]:
    """A scenario whose address stays, while its client and its login are of
    the organization the ``org`` fixture gives, always as the same object."""
    return {
        "fixtures": ["api_root", "org"],
        "client": {"base_url": "{{ api_root }}", "headers": {"X-Org": "{{ org['name'] }}"}},
        "auth": {"name": "own_fixtures:log_in", "kwargs": {"org": "{{ org }}"}},
        "stages": list(stages),
    }


@pytest.mark.parametrize(
    "mark",
    [
        pytest.param("parametrize('org', ['gamma'], indirect=True)", id="by-the-fixture"),
        pytest.param("parametrize('org', [{'name': 'gamma'}], scope='class')", id="in-its-place"),
    ],
)
def test_a_fixture_set_up_again_for_one_stage(run_scenario, own_fixtures, mark):
    """An indirect ``parametrize`` mark has pytest set the fixture up again for
    that stage, and once more for those after it; any other gives the stage the
    value itself. Client and login follow, the cookies stay, and nobody logs in
    twice for one set-up."""

    def sent_as(name: str, authorization: str, **fields: Any) -> dict[str, Any]:
        sent = received(X_Org=name, Authorization=authorization)
        return at(fields.pop("stage"), "/headers", response=[*sent, {"verify": {"body": {"contains": ["session=root"]}}}], **fields)

    alpha, gamma = "Basic dXNlcjphbHBoYQ==", "Basic dXNlcjpnYW1tYQ=="
    result = run_scenario(
        of_an_org(
            at("cookies", "/scoped-cookies"),
            sent_as("alpha", alpha, stage="before"),
            sent_as("gamma", gamma, stage="other", marks=[mark]),
            sent_as("alpha", alpha, stage="after"),
            sent_as("alpha", alpha, stage="last"),
        ),
        args=own_fixtures(SET_UP_AGAIN),
    )
    result.assert_outcomes(passed=5)
    assert re.findall(r"login as (\w+)", result.stdout.str()) == ["alpha", "gamma", "alpha"]


@pytest.mark.parametrize(
    ("mark", "reason"),
    [
        pytest.param("parametrize('org', [['gamma']], indirect=True)", "headers.X-Org\n  Input should be a valid string", id="unusable"),
        # The parameter stands for the fixture, for this stage alone.
        pytest.param("parametrize('org', [{'name': 'own'}])", "'client' reads 'org', which a parametrize mark sets for one stage at a time", id="parameter-of-the-same-name"),
    ],
)
def test_a_client_that_fails_for_one_stage(run_scenario, own_fixtures, mark, reason):
    """The stages after it have the fixture they had before: a cleanup runs."""
    scenario = of_an_org(at("one"), at("other", marks=[mark]), at("cleanup", "/headers", response=received(X_Org="alpha"), always_run=True))
    result = run_scenario(scenario, args=own_fixtures(SET_UP_AGAIN))
    result.assert_outcomes(passed=2, failed=1)
    result.stdout.fnmatch_lines(["FAILED *- other*"])
    assert reason in result.stdout.str()


def a_key_as_the_login(*marks: str) -> dict[str, Any]:
    """A scenario whose ``auth`` sends what the name ``key`` stands for."""
    checks = received(Authorization="Bearer {{ key }}")
    stages = [at("one", "/headers", response=checks, fixtures=["key"]), at("two", "/headers", response=checks, fixtures=["key"])]
    return {"marks": list(marks), "fixtures": ["api_root", "key"], "client": {"base_url": "{{ api_root }}"}, "auth": {"bearer": "{{ key }}"}, "stages": stages}


def test_a_login_with_the_values_of_a_mark(run_scenario):
    """There may be no fixture of that name, so none to widen, nor to take its
    place: the message says what the mark needs, and that does it."""
    result = run_scenario(a_key_as_the_login("parametrize('key', ['a', 'b'])"))
    assert (
        "'auth' reads 'key', which a parametrize mark sets for one stage at a time, while 'auth' is resolved once for all the scenario's stages. "
        "Give the mark scope='class' to use its values there"
    ) in result.stdout.str()
    assert "function-scoped" not in result.stdout.str()
    assert "another name" not in result.stdout.str()

    run_scenario(a_key_as_the_login("parametrize('key', ['a', 'b'], scope='class')")).assert_outcomes(passed=4)


def test_a_login_with_the_values_of_a_hook(run_scenario, own_fixtures):
    """No mark to change: the hook's own call takes the scope."""
    hook = """
        def pytest_generate_tests(metafunc):
            if "key" in metafunc.fixturenames:
                metafunc.parametrize("key", ["a", "b"]{scope})
        """
    result = run_scenario(a_key_as_the_login(), args=own_fixtures(hook.format(scope="")))
    assert (
        "'auth' reads 'key', which a pytest_generate_tests hook sets for one stage at a time, while 'auth' is resolved once for all the scenario's stages. "
        "Give its metafunc.parametrize() call scope='class' to use its values there"
    ) in result.stdout.str()
    assert "another name" not in result.stdout.str()

    run_scenario(a_key_as_the_login(), args=own_fixtures(hook.format(scope=", scope='class'"))).assert_outcomes(passed=4)


def test_a_mark_in_place_of_a_fixture_too_narrow(run_scenario, own_fixtures):
    """The message says what both need. One about the mark alone sent its
    reader to the next, about the fixture."""
    key = """
        @pytest.fixture{scope}
        def key():
            return "fixture's"
        """
    result = run_scenario(a_key_as_the_login("parametrize('key', ['a', 'b'])"), args=own_fixtures(key.format(scope="")))
    assert (
        "or give its parameter another name and list that in the stage's fixtures. "
        "The fixture 'key' is function-scoped too: to use its own value there, where a stage has no such parameter, give it class scope or wider"
    ) in result.stdout.str()

    both = a_key_as_the_login("parametrize('letter', ['a', 'b'])")
    for each in both["stages"]:
        each["fixtures"].append("letter")
    run_scenario(both, args=own_fixtures(key.format(scope="(scope='session')"))).assert_outcomes(passed=4)


@pytest.mark.parametrize("indirect", [False, True])
def test_a_mark_on_one_stage_in_place_of_a_fixture_too_narrow(run_scenario, own_fixtures, indirect):
    """The other stages have the fixture itself, whatever the mark's scope."""
    key = """
        @pytest.fixture{scope}
        def key(request):
            return getattr(request, "param", "fixture's")
        """
    scenario = a_key_as_the_login()
    scenario["stages"][0]["marks"] = [f"parametrize('key', ['a', 'b'], indirect={indirect})"]
    result = run_scenario(scenario, args=own_fixtures(key.format(scope="")))
    assert "The fixture 'key' is function-scoped too: to use its own value there, where a stage has no such parameter, give it class scope or wider" in result.stdout.str()

    scenario["stages"][0]["marks"] = [f"parametrize('key', ['a', 'b'], indirect={indirect}, scope='class')"]
    run_scenario(scenario, args=own_fixtures(key.format(scope="(scope='class')"))).assert_outcomes(passed=3)


def test_the_values_of_a_mark_for_a_fixture(run_scenario, own_fixtures):
    """An indirect mark's parameter is the fixture's own: another name is none
    of its remedies."""
    key = """
        @pytest.fixture
        def key(request):
            return request.param
        """
    result = run_scenario(a_key_as_the_login("parametrize('key', ['a', 'b'], indirect=True)"), args=own_fixtures(key))
    assert "Give the mark scope='class' to use its values there" in result.stdout.str()
    assert "another name" not in result.stdout.str()

    run_scenario(a_key_as_the_login("parametrize('key', ['a', 'b'], indirect=True, scope='class')"), args=own_fixtures(key)).assert_outcomes(passed=4)


def test_a_login_stage_in_a_shared_file(run_scenario):
    """Each file that shares it logs in once."""
    result = run_scenario("shared_login/test_profile.http.json", "shared_login/login.json", "shared_login/test_public.http.json", args="-v")
    result.assert_outcomes(passed=7)
    assert result.stdout.str().count("- login PASSED") == 2


def sharing_a_login(*stages: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """A scenario of ``stages`` whose ``auth`` is the ``token`` one saves."""
    return {"fixtures": ["api_root"], "client": {"base_url": "{{ api_root }}"}, "auth": {"bearer": "{{ token }}"}, "stages": list(stages), **fields}


def saving(name: str, token: str, **fields: Any) -> dict[str, Any]:
    """A stage that logs in without a round trip: it saves ``token``."""
    return at(name, response=[{"verify": {"status": 200}}, {"save": {"substitutions": [{"vars": {"token": token}}]}}]) | {"request": {"url": "/ok", "auth": False}} | fields


def sends(name: str, authorization: str, **fields: Any) -> dict[str, Any]:
    """A stage that checks the login it sent."""
    return at(name, "/headers", response=received(Authorization=authorization), **fields)


def test_the_auth_follows_the_newest_save(run_scenario):
    again = saving("again", "{{ t }}", parametrize=[{"individual": {"t": ["two", "three"]}}])
    result = run_scenario(sharing_a_login(saving("login", "one"), sends("first", "Bearer one"), again, sends("then", "Bearer three")))
    result.assert_outcomes(passed=5)


@pytest.mark.parametrize("saved", ["token", "other"])
def test_the_auth_keeps_a_variable_of_the_scenario(pytester, run_scenario, saved):
    """The stages' own templates read the newer save, so the login they send is
    easily taken for that. What a function saves, only the run knows."""
    pytester.makepyfile(sessions=f"def log_in(response):\n    return {{'{saved}': 'new'}}")
    login = saving("login", "") | {"response": [{"verify": {"status": 200}}, {"save": {"user_functions": ["sessions:log_in"]}}]}
    result = run_scenario(sharing_a_login(login, sends("first", "Bearer old"), substitutions=[{"vars": {"token": "old"}}]))
    result.assert_outcomes(passed=2, warnings=1 if saved == "token" else 0)
    warned = (
        "Stage 'login' saved 'token', which the scenario's auth reads and the scenario's substitutions define: "
        "the stages after it send the scenario's own, not the saved value (HTTPCHAIN047)"
    )
    assert (warned in result.stdout.str()) == (saved == "token")


def test_the_auth_keeps_two_variables_of_the_scenario(pytester, run_scenario):
    """Both are named: one renamed alone mixes the two logins."""
    pytester.makepyfile(sessions="def log_in(response):\n    return {'user': 'new', 'password': 'new', 'token': 'new'}")
    login = saving("login", "") | {"response": [{"verify": {"status": 200}}, {"save": {"user_functions": ["sessions:log_in"]}}]}
    scenario = sharing_a_login(login, at("then"), substitutions=[{"vars": {"user": "ann", "password": "old"}}])
    scenario["auth"] = {"basic": {"username": "{{ user }}", "password": "{{ password }}"}}
    result = run_scenario(scenario)
    result.assert_outcomes(passed=2, warnings=1)
    result.stdout.fnmatch_lines(["*Stage 'login' saved 'password', 'user', which the scenario's auth reads*(HTTPCHAIN047)"])


def test_the_auth_keeps_a_variable_nobody_sends(pytester, run_scenario):
    """No login goes out once the value is saved: nothing to warn of."""
    pytester.makepyfile(sessions="def log_in(response):\n    return {'token': 'new'}")
    last = at("last", "/headers", response=[*received(Authorization="Bearer old"), {"save": {"user_functions": ["sessions:log_in"]}}])
    public = at("public", request={"url": "/ok", "auth": False})
    run_scenario(sharing_a_login(last, public, substitutions=[{"vars": {"token": "old"}}])).assert_outcomes(passed=2, warnings=0)
    # Nor by a stage that never runs.
    never = [sends("marked", "", marks=["skip(reason='later')"]), sends("switched-off", "", skip_if=True)]
    run_scenario(sharing_a_login(last, *never, public, substitutions=[{"vars": {"token": "old"}}])).assert_outcomes(passed=2, skipped=2, warnings=0)


def test_a_variable_the_auth_keeps_under_an_error_filter(pytester, run_scenario):
    """The warning is the stage's failure then, and its values are not saved."""
    pytester.makepyfile(sessions="def log_in(response):\n    return {'token': 'new'}")
    login = saving("login", "") | {"response": [{"verify": {"status": 200}}, {"save": {"user_functions": ["sessions:log_in"]}}]}
    scenario = sharing_a_login(login, sends("first", "Bearer old"), substitutions=[{"vars": {"token": "old"}}])
    result = run_scenario(scenario, args=("-W", "error::pytest_httpchain.ScenarioValidationWarning"))
    result.assert_outcomes(failed=1, skipped=1)
    result.stdout.fnmatch_lines(["Stage 'login' saved 'token'*(HTTPCHAIN047)"])


def test_the_auth_follows_an_object_saved_again(pytester, run_scenario):
    """The same object, with new contents: no comparison of values tells."""
    pytester.makepyfile(
        sessions="""
        session = {"token": ""}

        def log_in(response):
            session["token"] += "x"
            return {"session": session}
        """
    )

    def login(name: str) -> dict[str, Any]:
        return saving(name, "") | {"response": [{"verify": {"status": 200}}, {"save": {"user_functions": ["sessions:log_in"]}}]}

    stages = [login("login"), sends("first", "Bearer x"), login("again"), sends("then", "Bearer xx")]
    result = run_scenario(sharing_a_login(*stages, auth={"bearer": "{{ session['token'] }}"}))
    result.assert_outcomes(passed=4)


def test_the_auth_follows_a_rerun_of_the_login(pytester, run_scenario):
    """Its first attempt had saved a token, and failed after that."""
    pytester.makepyfile(
        tokens="""
        issued = []

        def issue():
            issued.append(1)
            return f"t{len(issued)}"
        """
    )
    login = saving("login", "{{ issue() }}", substitutions=[{"functions": {"issue": "tokens:issue"}}], fixtures=["fixture_teardown_error_once"])
    result = run_scenario(sharing_a_login(login, sends("me", "Bearer t2")), args=("--reruns", "1"))
    assert result.parseoutcomes() == {"passed": 3, "rerun": 1}


def test_a_saved_login_outlives_the_client(run_scenario, own_fixtures):
    """Only the client reads the fixture that one stage has set up again."""
    client = {"base_url": "{{ api_root }}", "headers": {"X-Org": "{{ org['name'] }}"}}
    marks = ["parametrize('org', ['gamma'], indirect=True)"]
    stages = [saving("login", "one"), sends("before", "Bearer one"), sends("other", "Bearer one", marks=marks), sends("after", "Bearer one")]
    result = run_scenario(sharing_a_login(*stages, fixtures=["api_root", "org"], client=client), args=own_fixtures(SET_UP_AGAIN))
    result.assert_outcomes(passed=4)


def test_a_variable_keeps_its_value(run_scenario):
    """A stage saving the name has never changed the scenario's auth."""
    scenario = sharing_a_login(sends("before", "Bearer fixed"), saving("login", "saved"), sends("after", "Bearer fixed"), substitutions=[{"vars": {"token": "fixed"}}])
    run_scenario(scenario).assert_outcomes(passed=3)


def test_a_stages_own_names_do_not_change_the_login(run_scenario, own_fixtures):
    """They are the stage's. Nor do they count as fixtures the auth reads,
    which must outlive the stage: a parameter's scope is a function's."""
    args = own_fixtures("""
        @pytest.fixture
        def token():
            return "own"
    """)
    result = run_scenario(
        sharing_a_login(
            saving("login", "saved"),
            sends("substitution", "Bearer saved", substitutions=[{"vars": {"token": "own"}}]),
            sends("parameter", "Bearer saved", parametrize=[{"individual": {"token": ["own"]}}]),
            sends("fixture", "Bearer saved", fixtures=["token"]),
            at("again", "/headers", response=received(Authorization="Bearer own"), substitutions=[{"vars": {"token": "own"}}])
            | {"request": {"url": "/headers", "auth": {"bearer": "{{ token }}"}}},
        ),
        args=args,
    )
    result.assert_outcomes(passed=5)


@pytest.mark.parametrize("own", ["parametrize", "fixtures"])
def test_the_first_stage_to_send_the_login_has_a_name_of_its_own(run_scenario, own_fixtures, own):
    """It builds the login, which the stages after it send too."""
    args = own_fixtures("""
        @pytest.fixture
        def token():
            return "own"
    """)
    name = {"parametrize": [{"individual": {"token": ["own"]}}]} if own == "parametrize" else {"fixtures": ["token"]}
    result = run_scenario(sharing_a_login(saving("login", "saved"), sends("first", "Bearer saved", **name), sends("then", "Bearer saved")), args=args)
    result.assert_outcomes(passed=3)


def test_a_default_until_the_login(run_scenario):
    stages = [sends("before", "Bearer anon"), saving("login", "saved"), sends("after", "Bearer saved")]
    run_scenario(sharing_a_login(*stages, auth={"bearer": "{{ get('token', 'anon') }}"})).assert_outcomes(passed=3)


NOT_SAVED = (
    "Stage '{}': the scenario's auth reads 'token', which no stage has saved yet, so nothing was sent. A stage that needs no login, such as the one that logs in, "
    'sets "auth": false in its request'
)


def test_a_login_that_sends_the_auth_itself(run_scenario, har_dir):
    login = at("login", response=[{"verify": {"status": 200}}, {"save": {"jmespath": {"token": "token"}}}], request={"url": "/login", "method": "POST"})
    result = run_scenario(sharing_a_login(login, at("me", "/me")), args=HAR_ARGS)
    result.assert_outcomes(failed=1, skipped=1)
    assert NOT_SAVED.format("login") in result.stdout.str()
    assert not list(har_dir.glob("*.har"))


def test_a_failed_login(run_scenario):
    """Its failure is the one to read: what comes after sends no request
    without the login."""
    login = {"url": "/login", "method": "POST", "auth": False, "body": {"json": {"username": "user", "password": "wrong"}}}
    result = run_scenario(
        sharing_a_login(
            at("login", response=[{"verify": {"status": 200}}, {"save": {"jmespath": {"token": "token"}}}], request=login),
            at("me", "/me"),
            at("public_cleanup", request={"url": "/ok", "auth": False}, always_run=True),
            at("cleanup", always_run=True),
        ),
        args="-v",
    )
    assert outcomes(result) == ["login FAILED", "me SKIPPED", "public_cleanup PASSED", "cleanup FAILED"]
    assert NOT_SAVED.format("cleanup") in result.stdout.str()


def test_picking_a_stage_runs_its_login(run_scenario):
    result = run_scenario(sharing_a_login(saving("login", "one"), sends("me", "Bearer one"), at("other")), args=("-v", "-k", "me"))
    assert outcomes(result) == ["login PASSED", "me PASSED"]


def test_a_cleanup_brought_back_without_its_login_skips(run_scenario):
    """An added stage that lacks a value skips, as for one its own templates
    read: the login failed, and is what the run reports."""
    login = saving("login", "x", response=[{"verify": {"status": 500}}, {"save": {"substitutions": [{"vars": {"token": "x"}}]}}])
    result = run_scenario(sharing_a_login(login, at("me"), at("cleanup", always_run=True)), args=("-v", "-rs", "-k", "me"))
    assert outcomes(result) == ["login FAILED", "me FAILED", "cleanup SKIPPED"]
    result.stdout.fnmatch_lines(["*Cleanup skipped: token was never saved*"])
