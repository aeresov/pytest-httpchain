"""Credential redaction in what a run prints and exports.

The rules themselves are pinned in tests/unit/test_redaction.py; this runs
them through the plugin: the ini options reach the report sections, the
failure messages (through the carrier) and, only when asked, the HAR file.
"""

import json
import re

import pytest

from tests.integration.helpers import HAR_ARGS, har_entries, named, stage

# Every secret below is spelled "s3cret-<where>", so one substring search says
# whether any of them got out.
_CREDENTIALED = {
    "params": {"access_token": "s3cret-query", "page": 2},
    "headers": {"Authorization": "Bearer s3cret-header", "Cookie": "sid=s3cret-cookie", "X-Trace": "trace-1"},
}


@pytest.mark.parametrize(
    ("name", "args", "leaks"),
    named(
        ("redacted_by_default", (), False),
        # Empty lists switch redaction off: the values are shown as sent.
        ("disabled", ("-o", "httpchain_redact_headers=", "-o", "httpchain_redact_query_params="), True),
    ),
)
def test_failing_stage_report_hides_credentials(run_scenario, name, args, leaks):
    result = run_scenario({"stages": [stage(name, "/bad", request=_CREDENTIALED)]}, args=("-s", *args))

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert ("s3cret" in output) is leaks
    if not leaks:
        assert "?access_token=[REDACTED]&page=2" in output
        assert "authorization: [REDACTED]" in output
        assert "cookie: sid=[REDACTED]" in output
        # Only the listed headers: the rest of the report is untouched.
        assert "x-trace: trace-1" in output


_LOGIN = {"username": "ann", "password": "s3cret-pass", "access_token": "s3cret-token"}
_LOGIN_MUTATION = {
    "query": "mutation($password: String!) { login(password: $password) { token } }",
    "variables": {"password": "s3cret-pass"},
}
_WRONG_STATUS = [{"verify": {"status": 201}}]
_WRONG_TYPE = {"properties": {"received": {"properties": {"access_token": {"type": "integer"}}}}}
# Failing logins: the secrets are in the bodies alone, and the last three
# checks are about one of them.
_REFUSAL = {
    "user": "ann",
    "message": "User validation failed: password: Path `password` (`s3cret-pass`, length 11) is too short.",
    "errors": [{"field": "password", "rejectedValue": "s3cret-pass", "stringValue": '"s3cret-pass"'}],
}
_LEAKS = named(
    ("json", "/echo/json", {"json": _LOGIN}, _WRONG_STATUS),
    ("form", "/echo/form", {"form": _LOGIN}, _WRONG_STATUS),
    # Two whose secret has no name of its own, but one beside it.
    ("multipart", "/echo/form", {"multipart": {"fields": {"user": "ann", "key": "DB_PASSWORD", "value": "s3cret-pass"}}}, _WRONG_STATUS),
    ("json_patch", "/echo/json", {"json": [{"op": "replace", "path": "/users/ann/password", "value": "s3cret-pass"}]}, _WRONG_STATUS),
    # A server's refusal, which repeats the password by a name of its own and in a sentence.
    ("rejected", "/echo/json", {"json": _REFUSAL}, [{"verify": {"jmespath": {"received.message": "Welcome"}}}]),
    # One in a sentence alone: what it quotes, only the request tells.
    ("refused_field", "/refuse/fields", {"json": _LOGIN}, [{"verify": {"jmespath": {"password[0]": "Welcome"}}}]),
    ("refused_form", "/refuse/errors", {"form": _LOGIN}, [{"verify": {"jmespath": {"errors[0].message": "Welcome"}}}]),
    ("refused_page", "/refuse/page", {"json": _LOGIN}, [{"verify": {"body": {"not_contains": ["s3cret-pass"]}}}]),
    ("graphql", "/graphql", {"graphql": _LOGIN_MUTATION}, _WRONG_STATUS),
    ("jmespath", "/echo/json", {"json": _LOGIN}, [{"verify": {"jmespath": {"received.access_token": "s3cret-expected"}}}]),
    ("not_contains", "/echo/json", {"json": _LOGIN}, [{"verify": {"body": {"not_contains": ["s3cret-token"]}}}]),
    ("schema", "/echo/json", {"json": _LOGIN}, [{"verify": {"body": {"schema": _WRONG_TYPE}}}]),
)
_QUOTED_BY_THE_CHECK = ("rejected", "refused_field", "refused_form", "refused_page", "jmespath", "not_contains", "schema")


@pytest.mark.parametrize(("name", "path", "body", "response"), _LEAKS)
def test_failing_login_leaks_nothing(run_scenario, har_dir, pytester, name, path, body, response):
    """No secret of a body in the terminal, the JUnit XML, which holds the
    failure message, or a HAR file written with ``httpchain_har_redact``."""
    login = stage(name, path, request={"method": "POST", "body": body}, response=response)
    result = run_scenario({"stages": [login]}, args=(*HAR_ARGS, "-o", "httpchain_har_redact=true", "--junitxml=report.xml"))

    result.assert_outcomes(failed=1)
    output, report, har = result.stdout.str(), (pytester.path / "report.xml").read_text(), json.dumps(har_entries(har_dir))
    assert [where for where, text in (("output", output), ("report", report), ("har", har)) if "s3cret" in text] == []
    assert "[REDACTED]" in output
    assert "[REDACTED]" in har
    # What names the login is no secret.
    assert name == "graphql" or "ann" in output


@pytest.mark.parametrize(("name", "path", "body", "response"), _LEAKS)
def test_off_command_shows_every_value(run_scenario, pytester, name, path, body, response):
    """The command the docs give to switch redaction off, all three lists
    emptied, does so for bodies and the messages about them."""
    off = ("-o", "httpchain_redact_headers=", "-o", "httpchain_redact_query_params=", "-o", "httpchain_redact_message_keys=")
    login = stage(name, path, request={"method": "POST", "body": body}, response=response)
    result = run_scenario({"stages": [login]}, args=("-s", *off, "--junitxml=report.xml"))

    result.assert_outcomes(failed=1)
    assert "s3cret" in result.stdout.str()
    assert "[REDACTED]" not in result.stdout.str()
    assert ("s3cret" in (pytester.path / "report.xml").read_text()) is (name in _QUOTED_BY_THE_CHECK)


_GIVES_UP = """
import contextlib
import sys
import httpx
import pytest

@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    return (yield)

@pytest.fixture(scope="session")
def token():
    return "s3cret-token"

@pytest.fixture
def refuse(token):
    return lambda: pytest.fail("refused")

def check(response):
    pytest.fail("refused")

def log_in():
    pytest.fail("refused")

def leave():
    sys.exit("refused")

class LogsIn(httpx.Auth):
    def auth_flow(self, request):
        pytest.fail("refused")
        yield request

def signs(request):
    pytest.fail("refused")

def signer():
    return signs

@pytest.fixture
def lease():
    @contextlib.contextmanager
    def leased():
        yield "x"
        sys.exit("refused")
    return leased

def hidden(reason):
    __tracebackhide__ = True
    pytest.fail(reason)

exec("def nameless(reason): pytest.fail(reason)", unnamed := {"pytest": pytest, "__name__": None})
nameless = unnamed["nameless"]
"""

_SECRET_REQUEST = {"method": "POST", "headers": {"X-Api-Key": "s3cret-header"}, "body": {"json": {"password": "s3cret-body"}}}


@pytest.mark.parametrize("args", [(), ("--tb=long", "-l")], ids=["default", "long-with-locals"])
@pytest.mark.parametrize(
    ("name", "scenario", "fields"),
    named(
        ("verify", {}, {"response": [{"verify": {"user_functions": ["gives_up:check"]}}]}),
        ("save", {}, {"response": [{"save": {"user_functions": ["gives_up:check"]}}]}),
        ("parallel", {}, {"response": [{"verify": {"user_functions": ["gives_up:check"]}}], "parallel": {"repeat": 2}}),
        ("request_auth", {}, {"request": {"auth": "gives_up:log_in"}}),
        ("scenario_auth", {"auth": "gives_up:log_in"}, {}),
        ("scenario_auth_of_a_fixture", {"fixtures": ["token", "refuse"], "auth": {"bearer": "{{ token + refuse() }}"}}, {}),
        ("factory_fixture", {}, {"request": {"headers": {"X-Token": "{{ refuse() }}"}}}),
        ("template_function", {"substitutions": [{"functions": {"log_in": "gives_up:log_in"}}]}, {"request": {"headers": {"X-Token": "{{ log_in() }}"}}}),
        ("exit", {}, {"request": {"auth": "gives_up:leave"}}),
        # httpx calls these, with the request's body and headers among its own arguments.
        ("httpx_auth", {}, {"request": {"auth": "gives_up:LogsIn", **_SECRET_REQUEST}}),
        ("callable_auth", {}, {"request": {"auth": "gives_up:signer", **_SECRET_REQUEST}}),
        # The failure before it is printed too, as what it happened during.
        ("exit_after_a_failure", {}, {"request": {"headers": {"X-Lease": "{{ lease() }}"}}, "response": _WRONG_STATUS}),
    ),
)
def test_a_function_that_gives_up_shows_no_fixture(run_scenario, pytester, name, scenario, fields, args):
    """pytest prints the function that called pytest.fail(), and what called
    it with the arguments it had: the plugin's own functions, which hold every
    fixture of the stage, and those of a library between them and the user's.
    The report starts at the user's, not at a hook of theirs around the stage."""
    if "auth" in scenario and "refuse()" in str(scenario["auth"]):
        # A fixture the auth reads is the scenario's, of its scope.
        pytester.makepyfile(gives_up=_GIVES_UP.replace("@pytest.fixture\n", '@pytest.fixture(scope="session")\n'))
    else:
        pytester.makepyfile(gives_up=_GIVES_UP)
    pytester.syspathinsert()
    declared = stage(name, "/ok", request=fields.get("request"), **{key: value for key, value in fields.items() if key != "request"})
    declared["fixtures"] = [*declared["fixtures"], "token", "refuse", "lease"]
    result = run_scenario({"stages": [declared], **scenario}, args=("-p", "gives_up", "--junitxml=report.xml", *args))

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "refused" in output
    assert set(re.findall(r"^(\S+\.py):\d+: ", output, re.MULTILINE)) == {"gives_up.py"}
    assert "return (yield)" not in output
    assert [line for line in (output + (pytester.path / "report.xml").read_text()).splitlines() if "s3cret" in line] == []


@pytest.mark.parametrize("args", [(), ("--tb=long", "-l")], ids=["default", "long-with-locals"])
@pytest.mark.parametrize(
    ("name", "function", "error"),
    named(
        ("pytest_fail", "pytest:fail", "Failed: refused"),
        ("sys_exit", "sys:exit", "SystemExit: refused"),
        ("hidden", "gives_up:hidden", "Failed: refused"),
        ("in_no_module", "gives_up:nameless", "Failed: refused"),
    ),
)
def test_giving_up_with_no_function_to_show_shows_no_fixture(run_scenario, pytester, name, function, error, args):
    """There is none for the report to start at, or pytest is told to hide it:
    it says where that was called."""
    pytester.makepyfile(gives_up=_GIVES_UP)
    pytester.syspathinsert()
    declared = stage(name, "/ok", request={"headers": {"X-Token": "{{ give_up('refused') }}"}})
    declared["fixtures"] = [*declared["fixtures"], "token"]
    result = run_scenario({"substitutions": [{"functions": {"give_up": function}}], "stages": [declared]}, args=("-p", "gives_up", *args))

    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines([f"E *{error}", f"FAILED * - {error}"])
    assert [line for line in result.stdout.lines if "s3cret" in line] == []


def test_a_hook_that_fails_a_stage_is_shown(run_scenario, pytester):
    """No function a stage called: one of the user's own around it."""
    pytester.makepyfile(
        watches="""
        import pytest

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_call(item):
            yield
            pytest.fail("left something behind")
        """
    )
    pytester.syspathinsert()
    result = run_scenario({"stages": [stage("tidy")]}, args=("-p", "watches"))
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*pytest.fail(*", "E *left something behind", "watches.py:*"])


def test_a_hook_that_fails_instead_of_a_stage_shows_no_fixture(run_scenario, pytester):
    """pytest prints the stage's own failure before the hook's."""
    around = "def pytest_runtest_call(item):\n    try:\n        return (yield)\n    except BaseException:\n        pytest.fail('gave up')\n"
    pytester.makepyfile(gives_up=_GIVES_UP.replace("def pytest_runtest_call(item):\n    return (yield)\n", around))
    pytester.syspathinsert()
    declared = stage("check", "/ok", response=[{"verify": {"user_functions": ["gives_up:check"]}}])
    declared["fixtures"] = [*declared["fixtures"], "token"]
    result = run_scenario({"stages": [declared]}, args=("-p", "gives_up"))
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["E *refused", "*During handling*", "E *gave up"])
    assert "s3cret" not in result.stdout.str()


def test_a_failed_check_is_not_placed_in_pytest(run_scenario):
    result = run_scenario({"stages": [stage("teapot", response=[{"verify": {"status": 418}}])]}, args="--tb=line")
    result.assert_outcomes(failed=1)
    [place] = [line for line in result.stdout.lines if ": Failed: " in line]
    assert "_pytest" not in place


@pytest.mark.parametrize(
    ("name", "error", "args"),
    named(
        ("mistake_in_the_plugin", "RuntimeError('broken')", ()),
        ("full_trace", "pytest.fail.Exception('broken')", ("--full-trace",)),
    ),
)
def test_the_plugins_functions_are_shown_where_they_matter(run_scenario, pytester, name, error, args):
    pytester.makepyfile(
        breaks=f"""
        import pytest
        from pytest_httpchain.carrier import Carrier

        @pytest.fixture(autouse=True)
        def broken(monkeypatch):
            def settle(*args):
                raise {error}
            monkeypatch.setattr(Carrier, "_settle_iterations", settle)
        """
    )
    pytester.syspathinsert()
    result = run_scenario({"stages": [stage(name)]}, args=("-p", "breaks", *args))
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*carrier.py:*", "*breaks.py:*"])


@pytest.mark.slow
def test_rejected_header_value_is_redacted_in_the_failure_message(run_scenario):
    """h11 refuses a header value ending in a newline (a token read from a
    file) and quotes it in its error, which heads the failure above the
    redacted request section: the quoted value is redacted the same way."""
    request = {"headers": {"Authorization": "Bearer s3cret-newline\n"}}
    # Subprocess: in-process pytester can leave httpx's exception mapping
    # undone (see test_har_output), and the unmapped error carries no request.
    result = run_scenario({"stages": [stage("token_from_file", request=request)]}, subprocess=True)

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "s3cret" not in output
    assert "HTTP request failed: Illegal header value b'[REDACTED]'" in output
    assert "authorization: [REDACTED]" in output


def test_relative_url_failure_message_is_redacted(run_scenario):
    """A URL a template renders relative, without a client.base_url, fails
    before anything is sent, so no report section follows the message: the
    message itself hides the credential, by the configured list."""
    scenario = {
        "substitutions": [{"vars": {"path": "/ok?sig=s3cret-sig&page=2"}}],
        "stages": [{"name": "relative", "request": {"url": "{{ path }}"}}],
    }
    result = run_scenario(scenario, args=("-s", "-o", "httpchain_redact_query_params=sig"))

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "s3cret" not in output
    assert "Request URL '/ok?sig=[REDACTED]&page=2' is relative" in output


def test_configured_list_replaces_the_default(run_scenario):
    """A list replaces the default names: Cookie, which only the default list
    hides, is shown once the list leaves it out."""
    request = {"headers": {"Cookie": "sid=visible", "X-Tenant-Secret": "s3cret-tenant"}}
    result = run_scenario({"stages": [stage("custom_list", "/bad", request=request)]}, args=("-s", "-o", "httpchain_redact_headers=X-Tenant-Secret"))

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "x-tenant-secret: [REDACTED]" in output
    assert "cookie: sid=visible" in output


def test_exception_shows_one_header(run_scenario):
    """A ``!`` entry shows the one header it names, a webhook's signature a
    test is about, and leaves the default names in force."""
    request = {"headers": {"X-Hub-Signature": "visible", "Authorization": "Bearer s3cret"}}
    result = run_scenario({"stages": [stage("one_shown", "/bad", request=request)]}, args=("-s", "-o", "httpchain_redact_headers=!X-Hub-Signature"))

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "x-hub-signature: visible" in output
    assert "authorization: [REDACTED]" in output


def test_redirect_location_query_is_redacted(run_scenario):
    """A redirect the stage does not follow shows its Location, which is how
    OAuth hands a token over: the URL's credentials go, the rest stays."""
    request = {"method": "POST", "allow_redirects": False, "params": {"to": "/ok?state=keep&access_token=s3cret-location"}}
    result = run_scenario({"stages": [stage("oauth_callback", "/redirect-post/302", request=request)]})

    result.assert_outcomes(failed=1)
    # Only the header line: the request's own `to` parameter, which is not a
    # listed name, and the server's HTML redirect body still carry the URL.
    [location] = [line for line in result.stdout.lines if line.startswith("location: ")]
    assert location.endswith("/ok?state=keep&access_token=[REDACTED]")


def test_set_cookie_mismatch_message_hides_the_values(run_scenario):
    """The failure message echoes the header it compared: both sides keep the
    cookie's name and attributes and lose the value, as the report does."""
    response = [{"verify": {"headers": {"Set-Cookie": "session=s3cret-guess; Path=/"}}}]
    result = run_scenario({"stages": [stage("cookie_mismatch", "/scoped-cookies", response=response)]})

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "expected session=[REDACTED]; Path=/, got session=[REDACTED]; Path=/, session=[REDACTED]; Path=/admin" in output
    assert "set-cookie: session=[REDACTED]; Path=/admin" in output
    for value in ("s3cret-guess", "session=root", "session=admin"):
        assert value not in output


@pytest.mark.parametrize(
    ("name", "args", "redacted"),
    named(
        # HAR is typically replayed, which needs the real values.
        ("har_unredacted_by_default", (), False),
        ("har_redact_on", ("-o", "httpchain_har_redact=true"), True),
    ),
)
def test_har_is_redacted_only_when_enabled(run_scenario, har_dir, name, args, redacted):
    result = run_scenario({"stages": [stage(name, "/scoped-cookies", request=_CREDENTIALED)]}, args=(*HAR_ARGS, "-rA", *args))

    result.assert_outcomes(passed=1)
    # The report is redacted either way.
    assert "s3cret" not in result.stdout.str()
    [entry] = har_entries(har_dir)
    har_text = json.dumps(entry)
    har_request, har_response = entry["request"], entry["response"]
    headers = {h["name"]: h["value"] for h in har_request["headers"]}
    if redacted:
        assert "s3cret" not in har_text
        assert har_request["url"].endswith("/scoped-cookies?access_token=[REDACTED]&page=2")
        assert har_request["queryString"] == [{"name": "access_token", "value": "[REDACTED]"}, {"name": "page", "value": "2"}]
        assert (headers["authorization"], headers["cookie"]) == ("[REDACTED]", "sid=[REDACTED]")
        assert har_request["cookies"] == [{"name": "sid", "value": "[REDACTED]"}]
        assert [(c["name"], c["value"]) for c in har_response["cookies"]] == [("session", "[REDACTED]")] * 2
    else:
        assert "[REDACTED]" not in har_text
        assert headers["authorization"] == "Bearer s3cret-header"
        assert har_request["url"].endswith("/scoped-cookies?access_token=s3cret-query&page=2")
        assert [c["value"] for c in har_response["cookies"]] == ["root", "admin"]


def test_followed_redirect_is_redacted_in_report_and_har(run_scenario, har_dir):
    """The report shows the final hop's request, and the HAR every hop, each
    Location in its redirectURL: the credential is redacted in all of them."""
    request = {"method": "POST", "params": {"to": "/ok?token=s3cret-hop"}}
    args = (*HAR_ARGS, "-rA", "-o", "httpchain_har_redact=true")
    result = run_scenario({"stages": [stage("followed", "/redirect-post/302", request=request)]}, args=args)

    result.assert_outcomes(passed=1)
    result.stdout.fnmatch_lines(["*HTTP Request (after 1 redirect)*", "GET http://*/ok?token=[[]REDACTED]"])
    hop, follow_up = har_entries(har_dir)
    assert hop["response"]["redirectURL"] == "/ok?token=[REDACTED]"
    assert follow_up["request"]["url"].endswith("/ok?token=[REDACTED]")


_LOGS_IN = stage("login", "/login", request={"method": "POST", "body": {"json": {"username": "user", "password": "pass"}}}, response=[{"save": {"jmespath": {"token": "token"}}}])


@pytest.mark.parametrize(
    ("name", "fields", "declared"),
    named(
        ("save", {"response": [{"save": {"jmespath": {"x": "items[?k=={{ token }}]"}}}]}, "'save.jmespath.x' was declared as 'items[?k=={{ token }}]'"),
        ("verify", {"response": [{"verify": {"jmespath": {"token": {"matches": "({{ token }}"}}}}]}, "'verify.jmespath.token.matches' was declared as '({{ token }}'"),
        # Refused by a validator whose own message quotes what it refuses.
        ("status", {"response": [{"verify": {"status": "{{ token }}"}}]}, "'verify.status' was declared as '{{ token }}'"),
        ("parallel", {"parallel": {"repeat": "{{ token }}"}}, "'parallel.repeat' was declared as '{{ token }}'"),
        ("retry", {"retry": {"attempts": "{{ token }}"}}, "'retry.attempts' was declared as '{{ token }}'"),
    ),
)
def test_a_saved_token_rendered_into_a_value_that_is_refused_is_not_shown(run_scenario, pytester, name, fields, declared):
    """A stage's template rendered the token the stage before saved, and what
    it rendered does not validate: the failure names the template as the
    scenario declares it, and neither pydantic's report nor a validator's
    message in it shows the token, beside a response body written without
    it."""
    use = stage(name, "/login", request={"method": "POST", "body": {"json": {"username": "user", "password": "pass"}}}, **fields)
    # -rA: a stage whose settings are refused sends nothing, so the response is the login's.
    result = run_scenario({"stages": [_LOGS_IN, use]}, args=("-rA", "--junitxml=report.xml", "-W", "ignore::pytest_httpchain.ScenarioValidationWarning"))

    result.assert_outcomes(passed=1, failed=1)
    output, report = result.stdout.str(), (pytester.path / "report.xml").read_text()
    assert [where for where, text in (("output", output), ("report", report)) if "s3cret" in text or "input_value" in text] == []
    assert f"{declared} but rendered to a value that is not valid there (str):" in output
    assert '"token": "[REDACTED]"' in output
