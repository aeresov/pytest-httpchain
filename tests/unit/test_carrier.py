"""carrier.py: chain state, running a stage's iterations, threading and
reporting.

What a single request or response step means lives in request_builder and
response_steps (test_request_builder.py, test_response_steps.py), and what a
stage's parallel and retry settings resolve to in stage_settings
(test_stage_settings.py); the HTTP round trip itself is the integration
suite's. What the guard every declared model is rendered through refuses is
pinned in test_rendering.py; where the carrier applies it, at each render
site of a stage, is pinned here.
"""

import contextvars
import fnmatch
import gc
import json
import logging
import math
import re
import ssl
import sys
import threading
import time
import types
import warnings
import weakref
from collections import ChainMap
from collections.abc import Callable, Generator
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import trustme
from pydantic import ValidationError
from pyrate_limiter import Duration, Limiter, Rate

import pytest_httpchain.carrier as carrier_module
import pytest_httpchain.rendering as rendering_module
import pytest_httpchain.templates.substitution as substitution_module
from pytest_httpchain.carrier import (
    Carrier,
    GivenParameter,
    IterationResult,
    StageEntry,
    _context_dump,
    _merged_saves,
    _null_paths,
    _StagePlan,
    fresh_chain_state,
    fresh_scenario_state,
    fresh_stage_state,
)
from pytest_httpchain.connections import Connections
from pytest_httpchain.errors import RequestError, SaveError, StageExecutionError, VerificationError
from pytest_httpchain.factory import create_test_class
from pytest_httpchain.models import (
    ClientConfig,
    CombinationsParameter,
    IndividualParameter,
    ParallelForeachConfig,
    ParallelRepeatConfig,
    Scenario,
    SSLConfig,
    Stage,
    VarsSubstitution,
    Verify,
)
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, Redaction
from pytest_httpchain.request_builder import build_client_kwargs
from pytest_httpchain.scoping import base_global_context
from pytest_httpchain.stage_settings import NO_RETRY, rate_settings
from pytest_httpchain.templates import TemplatesError, walk
from pytest_httpchain.utils import process_substitutions
from pytest_httpchain.warnings import ScenarioValidationWarning
from tests.unit import response_steps_test_helpers
from tests.unit.connections_test_helpers import peer, readers
from tests.unit.models.helpers import make_stage


def _make_carrier_subclass(**attrs) -> type[Carrier]:
    """Fresh Carrier subclass with its own mutable state, so a test never mutates
    the shared base-class defaults. `client` is None: teardown_class tolerates it.
    `_initialized` is True: the subclass is hand-built (no `scenario` model), so
    the lazy scenario initialization in execute_stage must not run."""
    defaults = {
        **fresh_scenario_state(),
        "global_context": ChainMap(),
        "_initialized": True,
    }
    defaults.update(attrs)
    return type("UnitCarrier", (Carrier,), defaults)


@contextmanager
def _answered(
    respond: Callable[[httpx.Request], httpx.Response] = lambda request: httpx.Response(200),
    *,
    carrier: type[Carrier] | None = None,
    client_kwargs: dict[str, Any] | None = None,
    **attrs,
) -> Generator[type[Carrier]]:
    """``carrier`` (a fresh `_make_carrier_subclass` of ``attrs`` by default)
    on a client built with ``client_kwargs`` whose every request ``respond``
    answers, a 200 by default. Only that client is closed on exit: the class
    is not torn down, since a test reads its ``global_context`` and
    ``last_*`` afterwards."""
    cls = carrier if carrier is not None else _make_carrier_subclass(**attrs)
    client = httpx.Client(transport=httpx.MockTransport(respond), **(client_kwargs or {}))
    cls.client = client
    try:
        yield cls
    finally:
        client.close()


class TestSSLClientWiring:
    """SSLConfig -> httpx.Client kwargs, the ssl branches of _ensure_initialized.

    httpx 0.28 deprecates ``verify=<str>`` and ``cert=...``: bool verify passes
    through untouched and everything else must arrive as a ready
    ``ssl.SSLContext``. trustme issues real throwaway PEMs so context
    construction actually parses certificates; httpx.Client is captured so the
    tests assert exactly what the engine hands it. The real-client test at the
    end is the deprecation regression: ``filterwarnings = error`` escalates any
    DeprecationWarning from a genuine httpx.Client construction."""

    def _client_kwargs_for(self, monkeypatch, ssl_config: SSLConfig) -> dict:
        captured: dict = {}

        class FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

        monkeypatch.setattr("pytest_httpchain.carrier.httpx.Client", FakeClient)
        cls = _make_carrier_subclass(
            _initialized=False,
            _context_resolved_at_collection=True,
            scenario=Scenario(ssl=ssl_config),
        )
        cls._ensure_initialized()
        return captured

    @pytest.fixture
    def pems(self, tmp_path):
        """Throwaway PEMs from one CA: its bundle, a client cert/key pair and
        the single-file key+chain form of the same client cert."""
        ca = trustme.CA()
        client = ca.issue_cert("client@example.com")
        pems = SimpleNamespace(dir=tmp_path, ca=tmp_path / "ca.pem", pair=(tmp_path / "client.pem", tmp_path / "client.key"), bundle=tmp_path / "bundle.pem")
        ca.cert_pem.write_to_path(pems.ca)
        client.cert_chain_pems[0].write_to_path(pems.pair[0])
        client.private_key_pem.write_to_path(pems.pair[1])
        client.private_key_and_cert_chain_pem.write_to_path(pems.bundle)
        return pems

    @pytest.mark.parametrize("verify", [True, False])
    def test_bool_verify_passed_through(self, monkeypatch, verify):
        assert self._client_kwargs_for(monkeypatch, SSLConfig(verify=verify))["verify"] is verify

    @pytest.mark.parametrize(
        "config",
        [
            pytest.param(lambda p: SSLConfig(verify=p.ca), id="ca-bundle-file"),
            pytest.param(lambda p: SSLConfig(verify=p.dir), id="ca-directory"),
            pytest.param(lambda p: SSLConfig(cert=p.pair), id="cert-pair"),
            pytest.param(lambda p: SSLConfig(cert=p.bundle), id="single-cert-file"),
        ],
    )
    def test_paths_arrive_as_ssl_context(self, monkeypatch, pems, config):
        kwargs = self._client_kwargs_for(monkeypatch, config(pems))
        assert isinstance(kwargs["verify"], ssl.SSLContext)
        assert "cert" not in kwargs

    def test_verify_false_with_cert_keeps_verification_off(self, monkeypatch, pems):
        ctx = self._client_kwargs_for(monkeypatch, SSLConfig(verify=False, cert=pems.bundle))["verify"]
        assert (ctx.verify_mode, ctx.check_hostname) == (ssl.CERT_NONE, False)

    def test_real_client_construction_emits_no_deprecation(self, pems):
        """Regression for httpx 0.28: a genuine httpx.Client built from a CA
        path plus client cert pair must construct without warnings."""
        cls = _make_carrier_subclass(
            _initialized=False,
            _context_resolved_at_collection=True,
            scenario=Scenario(ssl=SSLConfig(verify=pems.ca, cert=pems.pair)),
        )
        cls._ensure_initialized()
        try:
            assert isinstance(cls.client, httpx.Client)
        finally:
            cls.client.close()


class TestClientWiring:
    """The scenario's ``client`` block -> the shared client, and the requests
    sent on it. The fields a rendered request declares are pinned in
    test_rendering.py."""

    def test_templates_resolve_against_scenario_substitutions(self, monkeypatch):
        """Once per scenario, like ``ssl`` and ``auth``; the resolved block is
        kept for what each request applies itself (params, the base_url check)."""
        captured: dict = {}
        monkeypatch.setattr("pytest_httpchain.carrier.httpx.Client", lambda **kwargs: captured.update(kwargs))
        scenario = Scenario.model_validate(
            {
                "substitutions": [{"vars": {"api": "https://api.test/v1", "conns": 50, "key": "k"}}],
                "client": {"base_url": "{{ api }}", "max_connections": "{{ conns }}", "params": {"api_key": "{{ key }}"}},
            }
        )
        cls = _make_carrier_subclass(scenario=scenario, _initialized=False)
        cls._ensure_initialized()
        assert (captured["base_url"], captured["limits"].max_connections) == ("https://api.test/v1", 50)
        assert cls._client_config.params == {"api_key": "k"}

    def test_initialization_failure_does_not_quote_the_proxy(self):
        """A proxy's credentials usually come from the environment. One that
        renders malformed fails initialization without them, in the message
        every later stage repeats as its skip reason too (the model's own
        messages are pinned in tests/unit/models/test_client_config.py)."""
        scenario = Scenario.model_validate(
            {"substitutions": [{"vars": {"proxy": "http://user:pa/s3cret@proxy.internal:3128"}}], "client": {"proxy": "{{ proxy }}"}},
        )
        cls = _make_carrier_subclass(scenario=scenario, _initialized=False)
        for _ in range(2):
            with pytest.raises(StageExecutionError, match=r"(?s)^Failed to initialize scenario: .*\nproxy\..*Invalid URL") as excinfo:
                cls._ensure_initialized()
            assert "s3cret" not in str(excinfo.value)
            assert "'pa'" not in str(excinfo.value)

    @pytest.mark.parametrize(
        ("redaction", "found"), [(DEFAULT_REDACTION, "a character outside ASCII (not shown"), (NO_REDACTION, "'é' at position 9")], ids=["redacted", "disabled"]
    )
    def test_header_httpx_cannot_send_fails_initialization_by_name(self, redaction, found):
        """httpx refused it as the client was built, with the ASCII codec's
        error alone. The refusal is the builder's (test_request_builder.py),
        its value shown as the scenario's redaction shows it."""
        scenario = Scenario.model_validate({"substitutions": [{"vars": {"key": "clé"}}], "client": {"headers": {"Authorization": "Bearer {{ key }}"}}})
        cls = _make_carrier_subclass(scenario=scenario, _initialized=False, redaction=redaction)
        with pytest.raises(StageExecutionError, match="^Failed to initialize scenario: Header 'Authorization' in client.headers cannot be sent: its value holds ") as excinfo:
            cls._ensure_initialized()
        assert found in str(excinfo.value)

    def test_request_header_httpx_cannot_send_fails_the_stage_by_name(self):
        """It failed inside the client, as "Unexpected error during HTTP
        request: 'ascii' codec can't encode character ...": nothing is sent."""
        sent = []
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/", "headers": {"X-User-Name": "{{ name }}"}}})
        with _answered(lambda request: sent.append(request) or httpx.Response(200)) as cls, pytest.raises(RequestError) as excinfo:
            cls._execute_single_iteration(stage, ChainMap({"name": "Zoë"}), {})
        assert str(excinfo.value).startswith("Header 'X-User-Name' in request.headers cannot be sent: its value holds 'ë' at position 2")
        assert sent == []

    @pytest.mark.parametrize(("declared", "timeout"), [({}, 5), ({"timeout": "{{ t }}"}, 60)], ids=["client-default", "stage-declared"])
    def test_templated_request_takes_the_clients_defaults(self, declared, timeout):
        client_config = ClientConfig(base_url="http://mock/v1", timeout=5, follow_redirects=False)
        sent = []
        client_kwargs = build_client_kwargs(client_config, SSLConfig(), None, None)
        stage = Stage.model_validate({"name": "s", "request": {"url": "{{ path }}", **declared}})
        with _answered(
            lambda request: sent.append(request) or httpx.Response(302, headers={"Location": "/elsewhere"}), client_kwargs=client_kwargs, _client_config=client_config
        ) as cls:
            result = cls._execute_single_iteration(stage, ChainMap({"path": "/users/1", "t": 60}), {})
        # Joined to the base URL, with the client's redirect setting: not followed.
        assert [str(request.url) for request in sent] == ["http://mock/v1/users/1"]
        assert result.response.status_code == 302
        assert sent[0].extensions["timeout"]["read"] == timeout


def test_exhausted_rate_limit_blocks_for_the_delay_then_fails():
    """The limiter really blocks, and times out into a stage failure (M2).
    Its window is a minute, so the slot taken cannot free up while the test
    runs, however slowly: a one-second window did after a one-second stall."""
    limiter = Limiter(Rate(1, Duration.MINUTE))
    try:
        assert limiter.try_acquire("api", blocking=True, timeout=2)  # consume the only slot
        start = time.monotonic()
        with pytest.raises(RequestError, match="Rate limit exceeded"):
            # The limiter check precedes the HTTP request, so no client is needed.
            Carrier._execute_single_iteration(make_stage(), ChainMap(), {}, limiter=limiter, max_rate_limit_delay=0.3)
        assert time.monotonic() - start >= 0.25
    finally:
        limiter.close()


class TestResolvedParallelSettings:
    """The numeric `parallel` settings are `PositiveInt | NumberOrTemplate`.
    walk() re-validates the resolved config, but NumberOrTemplate accepts any
    complete template, so a template resolving to another template arrives as
    text. Whatever gets through, a value that cannot make a working limiter or
    pool must fail loudly — never quietly turn rate limiting off. The coercion
    itself is pinned in test_stage_settings.py; these run it through a stage."""

    def test_residual_template_fails_the_stage_cleanly(self):
        # A substitution holding '{{ 2 }}' resolves to that text, which satisfies
        # NumberOrTemplate on walk()'s re-validation; int() of it raised a bare
        # ValueError, which no stage-failure path catches.
        carrier = _make_carrier_subclass(global_context=ChainMap({"rate": "{{ 2 }}"}))
        stage = make_stage(parallel=ParallelRepeatConfig.model_validate({"repeat": 2, "max_concurrency": 2, "calls_per_sec": "{{ rate }}"}))
        with pytest.raises(pytest.fail.Exception, match="calls_per_sec"):
            carrier.execute_stage(stage, {})

    @pytest.mark.parametrize(
        ("step", "field"),
        [
            # Iterated as text, the residual template ran one iteration per character.
            (IndividualParameter(individual={"v": "{{ vals }}"}), "individual 'v'"),
            # Iterated as text, it escaped as a bare TypeError ('str' is not a mapping).
            (CombinationsParameter(combinations="{{ vals }}"), "combinations"),
        ],
        ids=["individual", "combinations"],
    )
    def test_residual_template_foreach_fails_the_stage_cleanly(self, step, field):
        # Both foreach step kinds also accept a template, so a substitution holding
        # '{{ x }}' resolves to text that passes walk()'s re-validation.
        carrier = _make_carrier_subclass(global_context=ChainMap({"vals": "{{ x }}"}))
        stage = make_stage(parallel=ParallelForeachConfig(foreach=[step]))
        with pytest.raises(pytest.fail.Exception, match=f"^parallel.foreach {field} must resolve to a list, got str$"):
            carrier.execute_stage(stage, {})

    @pytest.mark.parametrize("template", ["{{ combos }}", "{{ tuple(combos) }}"])
    def test_foreach_combinations_template_over_vars(self, template):
        """``vars`` turns each object into a SimpleNamespace, and walk()'s
        re-validation of the rendered config refused them as not dicts: the
        stage failed with pydantic's report, while the same template worked in
        stage ``parametrize``. A nested object keeps its attribute access, and
        a tuple of them is taken like a list."""
        requests: list[httpx.Request] = []
        substitution = VarsSubstitution(vars={"combos": [{"id": 1, "owner": {"name": "a"}}, {"id": 2, "owner": {"name": "b"}}]})
        stage = Stage.model_validate({"name": "s", "parallel": {"foreach": [{"combinations": template}]}, "request": {"url": "http://mock/item/{{ id }}/{{ owner.name }}"}})
        with _answered(lambda request: requests.append(request) or httpx.Response(200), global_context=ChainMap(substitution.vars)) as cls:
            cls.execute_stage(stage, {})
        assert sorted(str(request.url) for request in requests) == ["http://mock/item/1/a", "http://mock/item/2/b"]


class TestRenderedAwayFields:
    """A field the scenario declared, whose template rendered to None, fails the
    stage. walk() re-validates the rendered model, but an optional field accepts
    None, so it arrived looking undeclared: the assertion went unchecked, the
    setting unapplied, and the stage was green. Only ``status`` and
    ``body.schema`` used to be guarded; the guard now covers every model the
    carrier renders. Where validation rejects the None as well, the same message
    replaces pydantic's report for it. What the guard refuses is pinned in
    test_rendering.py; these pin the render sites that apply it, a stage's and
    the scenario's initialization."""

    RENDERS_NONE = ChainMap({"x": None})

    @pytest.mark.parametrize(
        ("save", "context", "message"),
        [
            pytest.param({"regex": {"v": "{{ p }}"}}, {"p": "("}, "Invalid regular expression", id="regex-pattern"),
            # Its own message quotes the pattern, or the group a template rendered.
            pytest.param({"regex": {"v": {"pattern": "{{ p }}", "group": 2}}}, {"p": "(a)"}, r"\nregex\.v\.capture\n  Not valid \(", id="regex-group"),
            pytest.param({"regex": {"v": {"pattern": "(a)", "group": "{{ g }}"}}}, {"g": "b"}, r"\nregex\.v\.capture\n  Not valid \(", id="regex-group-name"),
            # The same for every save kind: it failed as a bare stage error.
            pytest.param({"jmespath": {"v": "{{ p }}"}}, {"p": "[bad"}, "Invalid JMESPath expression", id="jmespath-expression"),
        ],
    )
    def test_rendered_save_that_does_not_validate_is_a_save_error(self, save, context, message):
        """A value a save step's template rendered that validation refuses is
        the step's SaveError, as a verify step's is its VerificationError,
        with pydantic's report on it as the message."""
        with _answered() as cls, pytest.raises(StageExecutionError) as excinfo:
            cls._execute_single_iteration(Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"save": save}]}), ChainMap(context), {})
        assert type(excinfo.value) is SaveError
        assert re.search(message, str(excinfo.value))
        assert isinstance(excinfo.value.__cause__, ValidationError)
        # Carried for the report and the HAR entry, as every step's failure is.
        assert excinfo.value.response is not None

    @pytest.mark.parametrize(
        ("pattern", "saved"),
        [
            # Escaped, the braces are regex: the page's own placeholder.
            pytest.param(r"\{\{\s*(\w+)\s*\}\}", "name", id="escaped-braces"),
            # A repeat count from a template, its braces inside the expression.
            pytest.param(r"\d{{ '{' + str(n) + '}' }}", "123", id="templated-count"),
            # Spaced out of the template, the braces are the text `{ 3 }`.
            pytest.param(r"\d{ {{ n }} }", "4{ 3 }", id="spaced-count-is-text"),
        ],
    )
    def test_braces_in_a_regex_pattern(self, pattern, saved):
        """A `{{` in a pattern always opens a template (responses.md, Regex
        Extraction): the forms the docs give for literal braces and for a
        templated repeat count save what they say."""
        with _answered(lambda request: httpx.Response(200, text="<p>Hi {{ name }}: 12345, 4{ 3 }</p>")) as cls:
            result = cls._execute_single_iteration(
                Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"save": {"regex": {"v": pattern}}}]}), ChainMap({"n": 3}), {}
            )
        assert result.saved_context == {"v": saved}

    @pytest.mark.parametrize(
        ("stage", "path", "sent"),
        [
            pytest.param({"parallel": {"repeat": 2, "calls_per_sec": "{{ x }}"}}, "parallel.calls_per_sec", 0, id="parallel"),
            pytest.param({"request": {"url": "http://mock/ok", "auth": "{{ x }}"}}, "request.auth", 0, id="request"),
            pytest.param(
                {"response": [{"verify": {"headers": {"Location": {"contains": "{{ x }}", "not_contains": "error"}}}}]}, "verify.headers.Location.contains", 1, id="verify"
            ),
        ],
    )
    def test_stage_fails_instead_of_passing_green(self, stage, path, sent):
        """Each of a stage's render sites is guarded: against a server
        answering 200, every one of these stages used to pass. A bad setting
        fails the stage before anything goes on the wire."""
        requests = []
        with (
            _answered(lambda request: requests.append(request) or httpx.Response(200, headers={"Location": "/items/1"}), global_context=self.RENDERS_NONE) as cls,
            pytest.raises(pytest.fail.Exception, match=re.escape(f"'{path}' was declared as")),
        ):
            cls.execute_stage(Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, **stage}), {})
        assert len(requests) == sent

    @pytest.mark.parametrize(
        ("stage", "error", "message"),
        [
            pytest.param(
                {"request": {"url": "http://mock/ok", "auth": "{{ x }}"}},
                RequestError,
                "'request.auth' was declared as '{{ x }}' but rendered to None, which would silently disable it",
                id="request",
            ),
            # Nothing to disable (a function name cannot be None), but the
            # failure is still the named SaveError, not pydantic's report.
            pytest.param(
                {"response": [{"save": {"user_functions": ["{{ x }}"]}}]}, SaveError, "'save.user_functions[0]' was declared as '{{ x }}' but rendered to None", id="save"
            ),
            pytest.param(
                {"response": [{"verify": {"status": "{{ x }}"}}]},
                VerificationError,
                "'verify.status' was declared as '{{ x }}' but rendered to None, which would silently disable it",
                id="verify",
            ),
        ],
    )
    def test_each_step_refuses_with_its_own_error(self, stage, error, message):
        """Every render site of an iteration goes through the guard, and the
        refusal is that step's failure type."""
        with _answered() as cls, pytest.raises(StageExecutionError) as excinfo:
            cls._execute_single_iteration(Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, **stage}), self.RENDERS_NONE, {})
        assert type(excinfo.value) is error
        assert str(excinfo.value) == message

    @pytest.mark.parametrize(
        ("declared", "message"),
        [
            pytest.param({"ssl": {"cert": "{{ x }}"}}, "'ssl.cert' was declared as '{{ x }}' but rendered to None, which would silently disable it", id="ssl"),
            pytest.param({"auth": "{{ x }}"}, "'auth' was declared as '{{ x }}' but rendered to None", id="auth"),
            pytest.param({"auth": {"bearer": "{{ x }}"}}, "'auth.bearer' was declared as '{{ x }}' but rendered to None", id="auth-bearer"),
            # Every stage's relative URL would have lost its base, or the
            # connection limit (null is "no limit") and the proxy gone quiet.
            *(
                pytest.param(
                    {"client": {field: "{{ x }}"}},
                    f"'client.{field}' was declared as " + "'{{ x }}' but rendered to None, which would silently disable it",
                    id=f"client-{field}",
                )
                for field in ("base_url", "proxy", "max_connections", "max_keepalive_connections")
            ),
        ],
    )
    def test_scenario_initialization_fails(self, declared, message):
        """The scenario-level render sites: ``ssl``, ``client`` and ``auth``
        resolve once, at initialization."""
        scenario = Scenario.model_validate({"substitutions": [{"vars": {"x": None}}], **declared})
        cls = _make_carrier_subclass(scenario=scenario, _initialized=False)
        with pytest.raises(StageExecutionError, match=f"^{re.escape(f'Failed to initialize scenario: {message}')}$"):
            cls._ensure_initialized()


class TestScenarioAuthRenderedWhole:
    """A scenario's auth written as one template is a user function's name
    until it renders, and it was validated again as one, on its own: a built-in
    scheme it rendered failed initialization, with pydantic's report quoting
    the credentials, where ``validate`` passed the file. It is validated
    against the union now, as a request's auth is within its request."""

    SUBSTITUTIONS = [
        {
            "vars": {
                "login": {"basic": {"username": "u", "password": "p"}},
                "token": "tok",
                "leaked": {"bearer": ["s3cret"]},
                "api_token": "s3cret-token",
                "creds": "json:s3cret_pass",
            }
        }
    ]

    @staticmethod
    def _authorization(cls: type[Carrier]) -> str:
        """The Authorization header the scenario's client auth sets."""
        assert cls.client is not None
        request = cls.client.build_request("GET", "http://t/")
        return next(cls.client.auth.sync_auth_flow(request)).headers["authorization"]

    @pytest.mark.parametrize(
        ("auth", "authorization"),
        [
            pytest.param("{{ login }}", "Basic dTpw", id="vars-object"),
            pytest.param("{{ {'bearer': token} }}", "Bearer tok", id="built-by-the-expression"),
        ],
    )
    def test_renders_a_builtin(self, auth, authorization):
        cls = _make_carrier_subclass(scenario=Scenario.model_validate({"substitutions": self.SUBSTITUTIONS, "auth": auth}), _initialized=False)
        cls._ensure_initialized()
        try:
            assert self._authorization(cls) == authorization
        finally:
            cls.teardown_class()

    @pytest.mark.parametrize(
        ("auth", "message"),
        [
            # The location ends at the template: past it are the keys of what it rendered.
            pytest.param("{{ leaked }}", "1 validation error for auth\n  Input should be a valid string [type=string_type]", id="refused-credential"),
            # As when declared: the message says where false belongs.
            pytest.param("{{ False }}", "1 validation error for auth\n  Value error, false turns the scenario's auth off for one stage", id="false"),
            # A token for {"bearer": ...} written as the whole auth: a string,
            # so a user function's name, whose messages quoted it.
            pytest.param("{{ api_token }}", "1 validation error for auth\n  Value error, Not a user function's 'module:function' name (not shown", id="token-string"),
            # Basic credentials written as a string have a name's shape, and
            # fail to import as one: the module found, the function (the
            # password) not, which the failure named.
            pytest.param(
                "{{ creds }}",
                "auth's template rendered a user function name (not shown, as auth can carry a credential) that does not import: its module has no function of that name",
                id="credentials-string",
            ),
        ],
    )
    def test_refused_once_rendered_without_quoting_it(self, auth, message):
        cls = _make_carrier_subclass(scenario=Scenario.model_validate({"substitutions": self.SUBSTITUTIONS, "auth": auth}), _initialized=False)
        with pytest.raises(StageExecutionError) as excinfo:
            cls._ensure_initialized()
        assert str(excinfo.value).startswith(f"Failed to initialize scenario: {message}")
        assert "s3cret" not in str(excinfo.value)


class _Locked(SystemExit):
    def __init__(self):
        super().__init__("wrong password")


class _Refused(pytest.fail.Exception):  # ty: ignore[unsupported-base]
    def __init__(self, user, why):
        super().__init__(why)


class TestRenderedSettingsAreNotShown:
    """A value a template of a stage's ``parallel`` or ``retry``, or of the
    scenario's ``ssl``, rendered that does not validate: the failure printed it
    as pydantic's input, and text in a validator's message too, beside a
    report that hides it in the response it was saved from. It names the
    template and the type of what it rendered, as a response step's does.
    Every place of the three is in test_rendering.py
    (TestNothingRenderedIsShown)."""

    TOKEN = "CANARY-9f8e7d"

    @classmethod
    def _check(cls, message: str, declared: str, kind: str, errors: str) -> None:
        assert message.split("\n")[:2] == [f"{declared} but rendered to a value that is not valid there ({kind}):", errors]
        assert [word for word in ("CANARY", "input_value", "input_type") if word in message] == []

    @pytest.mark.parametrize(
        ("settings", "declared", "kind", "errors"),
        [
            pytest.param(
                {"parallel": {"repeat": "{{ token }}"}}, "'parallel.repeat' was declared as '{{ token }}'", "str", "2 validation errors for ParallelRepeatConfig", id="repeat"
            ),
            pytest.param(
                {"parallel": {"foreach": [{"individual": {"item": "{{ {'k': token} }}"}}]}},
                """'parallel.foreach[0].individual.item' was declared as "{{ {'k': token} }}\"""",
                "dict",
                "2 validation errors for ParallelForeachConfig",
                id="foreach-individual",
            ),
            pytest.param(
                {"parallel": {"foreach": [{"combinations": "{{ [token] }}"}]}},
                "'parallel.foreach[0].combinations' was declared as '{{ [token] }}'",
                "list",
                "2 validation errors for ParallelForeachConfig",
                id="foreach-combinations",
            ),
            # The tag pydantic puts before `ids` is the name of a field too.
            pytest.param(
                {"parallel": {"foreach": [{"individual": {"item": [1]}, "ids": ["{{ [token] }}"]}]}},
                "'parallel.foreach[0].ids[0]' was declared as '{{ [token] }}'",
                "list",
                "1 validation error for ParallelForeachConfig",
                id="foreach-ids",
            ),
            pytest.param(
                {"parallel": {"repeat": 1, "thresholds": {"max_mean_ms": "{{ [token] }}"}}},
                "'parallel.thresholds.max_mean_ms' was declared as '{{ [token] }}'",
                "list",
                "2 validation errors for ParallelRepeatConfig",
                id="threshold",
            ),
            pytest.param({"retry": {"attempts": "{{ token }}"}}, "'retry.attempts' was declared as '{{ token }}'", "str", "2 validation errors for RetryConfig", id="attempts"),
            pytest.param(
                {"retry": {"attempts": 2, "delay": "{{ {'s': token} }}"}},
                """'retry.delay' was declared as "{{ {'s': token} }}\"""",
                "dict",
                "2 validation errors for RetryConfig",
                id="delay",
            ),
        ],
    )
    def test_of_a_stage(self, settings, declared, kind, errors):
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, **settings})
        with _answered(global_context=ChainMap({"token": self.TOKEN})) as carrier, pytest.raises(pytest.fail.Exception) as failed:
            carrier.execute_stage(stage, {})
        self._check(failed.value.msg or "", declared, kind, errors)

    @pytest.mark.parametrize(
        ("ssl_config", "declared", "kind", "errors"),
        [
            pytest.param(
                {"cert": "{{ ['c.pem', 'k.pem', token] }}"},
                """'ssl.cert' was declared as "{{ ['c.pem', 'k.pem', token] }}\"""",
                "list",
                "3 validation errors for SSLConfig",
                id="cert",
            ),
            pytest.param({"verify": "{{ {token: 1} }}"}, "'ssl.verify' was declared as '{{ {token: 1} }}'", "dict", "3 validation errors for SSLConfig", id="verify"),
        ],
    )
    def test_of_the_scenario_s_ssl(self, ssl_config, declared, kind, errors):
        cls = _make_carrier_subclass(scenario=Scenario.model_validate({"substitutions": [{"vars": {"token": self.TOKEN}}], "ssl": ssl_config}), _initialized=False)
        with pytest.raises(StageExecutionError) as excinfo:
            cls._ensure_initialized()
        prefix = "Failed to initialize scenario: "
        assert str(excinfo.value).startswith(prefix)
        self._check(str(excinfo.value).removeprefix(prefix), declared, kind, errors)


class TestScenarioAuthReadingFixtures:
    """A scenario's ``auth`` that reads its fixtures is built by the first
    stage that sends it, and kept for its chain's later ones: a user function
    logs in once, and a refused login is not tried again by each cleanup."""

    LOGIN = {"name": "login_functions:login", "kwargs": {"url": "{{ url }}"}}
    NO_AUTH = {"url": "http://t/", "auth": False}

    @staticmethod
    def _digest_server(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization", "").startswith("Digest"):
            return httpx.Response(200)
        return httpx.Response(401, headers={"WWW-Authenticate": 'Digest realm="r", nonce="n1", qop="auth", opaque="o"'})

    @pytest.fixture
    def scenario_class(self, monkeypatch):
        """Build the class of a scenario whose stages (``name: fields``) GET
        one URL, that ``respond`` answers, and the requests it sent.
        ``function`` is `LOGIN`'s."""
        classes = []

        def build(auth, stages, *, fixtures=("url",), respond=lambda request: httpx.Response(200), function=None, **top) -> tuple[type[Carrier], list[httpx.Request]]:
            sent: list[httpx.Request] = []
            transport = httpx.MockTransport(lambda request: sent.append(request) or respond(request))
            monkeypatch.setattr("pytest_httpchain.carrier.build_client_kwargs", lambda *args, **kwargs: {"transport": transport})
            module = types.ModuleType("login_functions")
            module.login = function
            monkeypatch.setitem(sys.modules, "login_functions", module)
            requests = {"request": {"url": "http://t/"}, "response": [{"verify": {"status": 200}}]}
            declared = {name: fields if "connection" in fields else requests | fields for name, fields in stages.items()}
            cls = create_test_class(Scenario.model_validate({"fixtures": list(fixtures), "auth": auth, "stages": declared, **top}), "Shared")
            classes.append(cls)
            return cls, sent

        yield build
        for cls in classes:
            cls.teardown_class()

    @staticmethod
    def _run(cls: type[Carrier], **fixtures) -> dict[str, Any]:
        """Run every stage, and how each failed or skipped, or None. As the
        plugin does, a failure aborts the chain."""
        outcomes: dict[str, Any] = {}
        assert cls.scenario is not None
        for index, stage in enumerate(cls.scenario.stages):
            try:
                cls.execute_stage(stage, fixtures)
            except pytest.fail.Exception as e:
                outcomes[stage.name] = e.msg
                cls.abort(index)
            except SystemExit as e:
                outcomes[stage.name] = f"exited: {e}"
                cls.abort(index)
            except pytest.skip.Exception as e:
                outcomes[stage.name] = f"skipped: {e.msg}"
            else:
                outcomes[stage.name] = None
        return outcomes

    def test_digest_from_a_fixture_answers_one_challenge(self, scenario_class):
        """A parallel stage's iterations and the stages after it send one
        login object, which counts the uses of the server's nonce."""
        auth = {"digest": {"username": "u", "password": "{{ pw }}"}}
        cls, sent = scenario_class(auth, {"all": {"parallel": {"repeat": 3}}, "one": {}, "two": {}}, fixtures=["pw"], respond=self._digest_server)
        assert self._run(cls, pw="secret") == {"all": None, "one": None, "two": None}
        answers = [request.headers["authorization"] for request in sent if "authorization" in request.headers]
        assert sorted(int(re.search(r"nc=(\d+)", answer)[1]) for answer in answers) == [1, 2, 3, 4, 5]

    @pytest.mark.parametrize("auth", [LOGIN, {"bearer": "{{ url() }}"}], ids=["user-function", "factory-fixture"])
    def test_the_login_function_runs_once(self, scenario_class, auth):
        """A factory fixture reaches each stage in a new wrapper, which is no
        reason to call it again."""
        calls = []

        def login(url="http://t/"):
            calls.append(url)
            return "token" if auth is not self.LOGIN else ("u", "p")

        cls, sent = scenario_class(auth, {"one": {}, "two": {}, "three": {}}, function=login)
        assert set(self._run(cls, url=login if auth is not self.LOGIN else "http://t/").values()) == {None}
        assert calls == ["http://t/"]
        assert len({request.headers["authorization"] for request in sent}) == 1

    @pytest.mark.parametrize(
        ("auth", "refuse", "message"),
        [
            pytest.param(LOGIN, RuntimeError("wrong password"), "Stage '{stage}': the scenario's auth could not be built: ", id="user-function"),
            pytest.param({"bearer": "{{ url() }}"}, RuntimeError("wrong password"), "Stage '{stage}': the scenario's auth could not be built: ", id="factory-fixture"),
            # The function's own report goes on as it is.
            pytest.param(LOGIN, pytest.fail.Exception("wrong password"), "wrong password\nThis stage ran without 'seed'", id="pytest-fail"),
            pytest.param(LOGIN, SystemExit("wrong password"), "exited: wrong password", id="sys-exit"),
            pytest.param(LOGIN, _Locked(), "exited: wrong password", id="own-exit"),
            pytest.param(LOGIN, _Refused("ann", "wrong password"), "wrong password\nThis stage ran without 'seed'", id="own-fail"),
        ],
    )
    def test_a_refused_login_is_tried_once(self, scenario_class, auth, refuse, message):
        """Whatever stages follow: each try may count towards a lockout. A
        rerun plugin's next attempt at the stage does try again."""
        calls = []

        def login(url="http://t/"):
            calls.append(url)
            raise refuse

        stages = {"me": {}, "logout": {"always_run": True}, "public": {"always_run": True, "request": self.NO_AUTH}, "cleanup": {"always_run": True}}
        cls, sent = scenario_class(auth, stages, function=login)
        # As the plugin does for a run that left stages out: the note goes on
        # the message, and must not pile up from stage to stage.
        cls.entry = StageEntry(without="'seed'")
        fixtures = {"url": login if auth is not self.LOGIN else "http://t/"}
        start = cls.start_item()
        outcomes = self._run(cls, **fixtures)
        assert outcomes["public"] is None
        assert (len(calls), len(sent)) == (1, 1)
        for stage in ("me", "logout", "cleanup"):
            assert "wrong password" in outcomes[stage]
            assert outcomes[stage].startswith(message.format(stage=stage))
            assert outcomes[stage].count("This stage ran without") <= 1
        cls.restart_item(start)
        self._run(cls, **fixtures)
        assert len(calls) == 2

    def test_every_stage_reports_what_the_login_failed_of(self, scenario_class):
        def login(url):
            try:
                raise ConnectionError("no route")
            except ConnectionError:
                pytest.fail("no login")

        cls, _ = scenario_class(self.LOGIN, {"me": {}, "logout": {"always_run": True}}, function=login)
        for stage in cls.scenario.stages:
            with pytest.raises(pytest.fail.Exception, match="no login") as excinfo:
                cls.execute_stage(stage, {"url": "http://t/"})
            assert isinstance(excinfo.value.__context__, ConnectionError)
            assert [entry.name for entry in excinfo.traceback].count("login") == 1

    @pytest.mark.parametrize(
        ("refuse", "first", "why"),
        [
            pytest.param(pytest.fail.Exception("wrong password"), "wrong password", "wrong password", id="pytest-fail"),
            pytest.param(SystemExit("wrong password"), "exited: wrong password", "SystemExit: wrong password", id="sys-exit"),
        ],
    )
    @pytest.mark.parametrize("field", ["auth", "client", "substitutions"])
    def test_a_refusal_as_the_scenario_starts_is_reported_once(self, scenario_class, field, refuse, first, why):
        """By pytest.fail() or sys.exit(), which no ``except Exception`` sees:
        the scenario failed to start, and its other stages say so without
        trying again."""
        calls = []

        def login():
            calls.append(1)
            raise refuse

        stages = {"me": {}, "logout": {"always_run": True}, "public": {"always_run": True, "request": self.NO_AUTH}}
        read = {
            "auth": {"auth": "login_functions:login"},
            "client": {"auth": None, "client": {"base_url": "{{ url() }}"}},
            "substitutions": {"auth": None, "substitutions": [{"functions": {"log_in": "login_functions:login"}}, {"vars": {"token": "{{ log_in() }}"}}]},
        }[field]
        cls, sent = scenario_class(read.pop("auth"), stages, function=login, **read)
        start = cls.start_item()
        stopped = f"skipped: Scenario initialization failed: {why}"
        assert self._run(cls, url=login) == {"me": first, "logout": stopped, "public": stopped}
        assert (len(calls), sent) == (1, [])
        cls.restart_item(start)
        self._run(cls, url=login)
        assert len(calls) == 2

    @pytest.mark.parametrize(("outcome", "reported"), [(pytest.skip.Exception, "skipped: no password here"), (pytest.xfail.Exception, "no password here")])
    def test_a_login_that_is_not_there_ends_every_stage_alike(self, scenario_class, outcome, reported):
        """By pytest.skip() or pytest.xfail() in the function: the scenario has
        not failed to start, and no stage says so."""

        def login():
            raise outcome("no password here")

        cls, sent = scenario_class("login_functions:login", {"me": {}, "logout": {"always_run": True}}, function=login)
        assert self._run(cls, url="http://t/") == {"me": reported, "logout": reported}
        assert sent == []

    def test_a_replaced_client_is_closed(self, scenario_class):
        """The fixture it reads was set up again, for the second stage."""
        cls, sent = scenario_class(None, {"one": {}, "two": {}}, client={"base_url": "{{ url }}"})
        clients = []
        for stage in cls.scenario.stages:
            cls.fixture_setups = {"url": object()}
            cls.execute_stage(stage, {"url": "http://t/"})
            clients.append(cls.client)
        assert [client.is_closed for client in clients] == [True, False]
        assert len(sent) == 2

    def test_a_function_returning_the_token_is_refused_without_printing_it(self, scenario_class):
        cls, sent = scenario_class(self.LOGIN, {"me": {}}, function=lambda url: "s3cret-token")
        assert self._run(cls, url="http://t/") == {
            "me": "Stage 'me': the scenario's auth could not be built: the auth function returned a str; it must return a (username, password) tuple, an httpx.Auth or a callable"
        }
        assert sent == []

    def test_a_request_function_cannot_stand_in_for_it(self, scenario_class):
        """httpx.USE_CLIENT_DEFAULT is the client's auth, which this stage, one
        with an auth of its own, has not built."""
        own = {"url": "http://t/", "auth": {"name": "login_functions:login", "kwargs": {"url": "x"}}}
        cls, sent = scenario_class({"bearer": "{{ url }}"}, {"own": {"request": own}}, function=lambda url: httpx.USE_CLIENT_DEFAULT)
        failure = self._run(cls, url="s3cret")["own"]
        assert "the auth function returned httpx.USE_CLIENT_DEFAULT" in failure
        assert "leave `auth` out of the request" in failure
        assert sent == []

    def test_stages_with_their_own_auth_do_not_build_it(self, scenario_class):
        def login(url):
            raise AssertionError("built for a stage that does not send it")

        peer("beside-auth")
        own = {"url": "http://t/", "auth": {"bearer": "own"}}
        cls, sent = scenario_class(
            self.LOGIN,
            {"public": {"request": self.NO_AUTH}, "own": {"request": own}, "device": {"connection": {"name": "dev", "open": True}}},
            function=login,
            connections={"dev": {"adapter": "tests.unit.connections_test_helpers:FakeAdapter", "params": {"peer": "beside-auth"}}},
        )
        assert self._run(cls, url="http://t/") == {"public": None, "own": None, "device": None}
        assert [request.headers.get("authorization") for request in sent] == [None, "Bearer own"]


class TestVerifyObjectsFromVars:
    """``vars`` turns each object into a SimpleNamespace, and walk()'s
    re-validation of a rendered verify step refused one where the step takes an
    object: a ``body.schema`` or a header matcher written as one template over
    ``vars`` failed the stage with pydantic's report, while the same template
    over a saved value worked. Each is now the object it was declared as. A
    key one sets to None is the guard's, pinned in test_rendering.py."""

    @staticmethod
    def _context(**values):
        return ChainMap(VarsSubstitution(vars=values).vars)

    @pytest.mark.parametrize(
        ("verify", "failure"),
        [
            pytest.param({"body": {"schema": "{{ schema }}"}}, "Body schema validation failed: '1' is not of type 'integer'", id="schema"),
            pytest.param({"headers": {"Content-Type": "{{ ct }}"}}, "Header 'Content-Type' (value: 'text/plain; charset=utf-8')", id="matcher"),
        ],
    )
    def test_checks_the_response(self, verify, failure):
        context = self._context(schema={"type": "object", "properties": {"id": {"type": "integer"}}}, ct={"contains": "json"})
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"verify": verify}]})
        responses = iter([httpx.Response(200, json={"id": 1}), httpx.Response(200, text='{"id": "1"}')])
        with _answered(lambda request: next(responses)) as cls:
            cls._execute_single_iteration(stage, context, {})
            with pytest.raises(VerificationError, match=f"^{re.escape(failure)}"):
                cls._execute_single_iteration(stage, context, {})


class TestVerifyRenderedValueByValue:
    """A verify step's templates render one value at a time, all before the
    first check runs, and each value that fails is one failure in its check's
    place: rendered whole, the first that failed (an expression raising
    KeyError on a missing header, an operand rendered to None) was the stage's
    one failure, and hid every other, the status's too. How a list item's
    report is moved back to its place is pinned in test_rendering.py."""

    BODY = {"id": 1, "tags": ["a"]}

    @classmethod
    def _run(cls, verify: dict, context: dict) -> None:
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"verify": verify}]})
        with _answered(lambda request: httpx.Response(200, json=cls.BODY)) as carrier:
            carrier._execute_single_iteration(stage, ChainMap(context), {})

    @classmethod
    def _failure(cls, verify: dict, context: dict) -> StageExecutionError:
        with pytest.raises(StageExecutionError) as excinfo:
            cls._run(verify, context)
        assert type(excinfo.value) is VerificationError
        return excinfo.value

    def test_template_error_is_one_failure_among_the_others(self):
        verify = {
            "status": 201,
            "jmespath": {"id": 2},
            "expressions": ["{{ response.headers['x-missing'] == 'a' }}", "{{ 1 == 2 }}"],
            "body": {"contains": ["nope"]},
        }
        assert str(self._failure(verify, {})).split("\n") == [
            "5 verification checks failed:",
            "  1. Status code doesn't match: expected 201, got 200",
            "  2. JMESPath 'id' doesn't match: expected 2, got 1",
            "  3. Key error in expression '{{ response.headers['x-missing'] == 'a' }}': Key 'x-missing' does not exist in expression 'response.headers['x-missing'] == 'a''",
            "  4. Expression 1 failed: '{{ 1 == 2 }}' evaluated to False",
            "  5. Body doesn't contain 'nope'",
        ]

    @pytest.mark.parametrize(
        ("verify", "message"),
        [
            # An item keeps its index: validated alone, where its messages say it
            # sits is where the step has it.
            pytest.param(
                {"body": {"contains": ["a", "{{ gone }}"]}},
                "'verify.body.contains[1]' was declared as '{{ gone }}' but rendered to a value that is not valid there (None):\n"
                "1 validation error for Verify\nbody.contains.1\n  Input should be a valid string [type=string_type]",
                id="body-operand",
            ),
            pytest.param(
                {"user_functions": ["tests.unit.response_steps_test_helpers:returns_true", "{{ gone }}"]},
                "'verify.user_functions[1]' was declared as '{{ gone }}' but rendered to None",
                id="function-name",
            ),
            pytest.param(
                {"headers": {"Location": {"contains": "{{ gone }}", "not_contains": "e"}}},
                "'verify.headers.Location.contains' was declared as '{{ gone }}' but rendered to None, which would silently disable it",
                id="header-matcher-field",
            ),
            pytest.param(
                {"jmespath": {"id": {"gt": "{{ gone }}"}}},
                "'verify.jmespath.id.gt' was declared as '{{ gone }}' but rendered to None",
                id="jmespath-matcher-key",
            ),
            pytest.param(
                {"body": {"schema": "{{ gone }}"}},
                "'verify.body.schema' was declared as '{{ gone }}' but rendered to None, which would silently disable it",
                id="schema",
            ),
        ],
    )
    def test_value_rendered_to_none_is_one_failure_in_its_place(self, verify, message):
        """The rendered-away guard's refusal, or pydantic's report, as it read
        when it ended the step, now listed between the checks around it: the
        status first, the body's not_matches last."""
        verify = {"status": 201, **verify, "body": {**verify.get("body", {}), "not_matches": ["id"]}}
        first, status, failure, *rest = str(self._failure(verify, {"gone": None})).split("\n")
        assert (first, status) == ("3 verification checks failed:", "  1. Status code doesn't match: expected 201, got 200")
        rendered_away, *report = message.split("\n")
        assert failure == f"  2. {rendered_away}"
        assert rest[: len(report)] == [f"     {line}" for line in report]
        assert rest[-1] == "  3. Body matches 'id' while it shouldn't"

    def test_lone_template_error_reads_as_before(self):
        """Its message, as the stage's failure had it; a VerificationError now,
        caused by the template error."""
        error = self._failure({"expressions": ["{{ missing }}"]}, {})
        assert str(error) == "Undefined variable in expression '{{ missing }}': 'missing' is not defined for expression 'missing'"
        assert isinstance(error.__cause__, TemplatesError)

    @pytest.mark.parametrize(
        ("outcome", "listed"),
        [
            pytest.param(pytest.skip, [], id="skip"),
            pytest.param(pytest.xfail, [], id="xfail"),
            pytest.param(pytest.fail, ["The template at 'verify.expressions[0]' called pytest.fail(): no"], id="fail"),
        ],
    )
    def test_outcome_a_template_raises_cannot_override_an_earlier_failure(self, outcome, listed):
        """As a user function's: rendered after a check failed, a function the
        template calls must not turn the failed stage into a skipped one."""
        error = self._failure({"status": 201, "expressions": ["{{ end() }}"], "body": {"contains": ["nope"]}}, {"end": lambda: outcome("no")})
        status_failure = "Status code doesn't match: expected 201, got 200"
        expected = [status_failure] if not listed else ["2 verification checks failed:", f"  1. {status_failure}", f"  2. {listed[0]}"]
        assert str(error).split("\n") == expected

    def test_outcome_a_template_raises_ends_a_step_that_has_not_failed(self):
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"verify": {"expressions": ["{{ end() }}"]}}]})
        with _answered() as carrier, pytest.raises(pytest.skip.Exception, match="^not here$"):
            carrier._execute_single_iteration(stage, ChainMap({"end": lambda: pytest.skip("not here")}), {})

    def test_template_fail_after_a_function_skip_fails_the_stage(self):
        """As when the step rendered whole before any check, and the fail() was
        raised before the function ran: the skip must not hide it."""
        verify = {"user_functions": ["tests.unit.response_steps_test_helpers:skips"], "body": {"contains": ["{{ end() }}"]}}
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            self._run(verify, {"end": lambda: pytest.fail("template failed")})
        assert (excinfo.type, str(excinfo.value)) == (pytest.fail.Exception, "template failed")

    def test_outcome_a_template_raises_ends_the_rendering_there(self):
        """Nothing after it is rendered, as nothing after it was when the step
        rendered whole."""
        calls = []
        verify = {"expressions": ["{{ end() }}", "{{ count() }}"], "body": {"contains": ["{{ count() }}"]}}
        with pytest.raises(pytest.skip.Exception, match="^not here$"):
            self._run(verify, {"end": lambda: pytest.skip("not here"), "count": lambda: calls.append(1)})
        assert calls == []

    def test_one_evaluator_renders_the_step(self, monkeypatch):
        """Built from the whole context, which gains a layer per stage and per
        save step: once per value, that cost the step its context's size again
        for every templated value."""
        built = []
        real = substitution_module._build_evaluator
        monkeypatch.setattr(substitution_module, "_build_evaluator", lambda context: built.append(1) or real(context))
        verify = {
            "status": "{{ 200 }}",
            "headers": {"Content-Type": {"contains": "{{ 'json' }}"}},
            "jmespath": {"id": "{{ 1 }}"},
            "expressions": ["{{ missing }}", "{{ 1 == 2 }}"],
            "body": {"contains": ["{{ 'tags' }}", "{{ gone }}"]},
        }
        lines = str(self._failure(verify, {"gone": None})).split("\n")
        assert lines[0] == "3 verification checks failed:"
        assert built == [1]

    def test_each_template_renders_once(self):
        """A list item renders alone: none is rendered again for another's
        check, nor for its own failure's message."""
        calls = []
        count = lambda: calls.append(1) or len(calls)  # noqa: E731
        verify = {
            "expressions": ["{{ count() == 0 }}", "{{ count() == 0 }}", "{{ count() == 0 }}"],
            "body": {"contains": ["{{ 'x' * count() }}", "{{ [count()][5] }}", "{{ gone(count()) }}"]},
        }
        lines = str(self._failure(verify, {"count": count, "gone": lambda _: None})).split("\n")
        assert len(calls) == 6
        assert lines[4] == "  4. Body doesn't contain 'xxxx'"
        assert lines[5].startswith("  5. IndexError in expression ")
        assert lines[6:9] == [
            "  6. 'verify.body.contains[2]' was declared as '{{ gone(count()) }}' but rendered to a value that is not valid there (None):",
            "     1 validation error for Verify",
            "     body.contains.2",
        ]

    def test_step_that_renders_valid_is_validated_once(self, monkeypatch):
        """Whole, as when the step rendered whole: validating each value on its
        own is what a failure pays for."""
        validated = self._spy_validation(monkeypatch)
        self._run({"status": "{{ 200 }}", "expressions": ["{{ true }}"] * 3, "body": {"contains": ["{{ 'id' }}", "{{ 'tags' }}"]}}, {})
        assert validated == [{"status": 200, "expressions": [True] * 3, "body": {"contains": ["id", "tags"]}}]

    def test_list_item_is_validated_alone(self, monkeypatch):
        """Once the step fails validation whole. Validated with its list whole,
        every item of a list of n templated ones cost the list: n² for the
        step. So did an item that fails, validated again with its list for its
        index in the message, when many did: its index is put there instead."""
        validated = self._spy_validation(monkeypatch)
        lines = str(self._failure({"expressions": ["{{ true }}"] * 3, "body": {"contains": ["{{ 'id' }}", "{{ 'tags' }}", "{{ gone }}"]}}, {"gone": None})).split("\n")
        assert lines[:3] == [
            "'verify.body.contains[2]' was declared as '{{ gone }}' but rendered to a value that is not valid there (None):",
            "1 validation error for Verify",
            "body.contains.2",
        ]
        assert validated == [
            {"expressions": [True] * 3, "body": {"contains": ["id", "tags", None]}},
            *[{"expressions": [True]}] * 3,
            {"body": {"contains": ["id"]}},
            {"body": {"contains": ["tags"]}},
            {"body": {"contains": [None]}},
        ]

    def test_failing_list_items_each_keep_their_index(self):
        """As their list whole gave it: pydantic's report, each error of its
        type and message (its link left out here: it names pydantic's
        version), the template each is of, and the guard's refusal, at the
        index each item has in the step."""
        verify = {
            "user_functions": ["{{ gone }}", "tests.unit.response_steps_test_helpers:returns_true", {"name": "{{ gone }}"}],
            "body": {"matches": ["{{ paren }}", "a", "{{ gone }}"]},
        }
        error = self._failure(verify, {"gone": None, "paren": "("})
        assert [line for line in str(error).split("\n") if "For further information visit" not in line] == [
            "4 verification checks failed:",
            "  1. 'verify.user_functions[0]' was declared as '{{ gone }}' but rendered to None",
            "  2. 'verify.user_functions[2].name' was declared as '{{ gone }}' but rendered to None",
            "  3. 'verify.body.matches[0]' was declared as '{{ paren }}' but rendered to a value that is not valid there (str):",
            "     1 validation error for Verify",
            "     body.matches.0",
            "       Value error, Invalid regular expression [type=value_error]",
            "  4. 'verify.body.matches[2]' was declared as '{{ gone }}' but rendered to a value that is not valid there (None):",
            "     1 validation error for Verify",
            "     body.matches.2",
            "       Input should be a valid string [type=string_type]",
        ]

    @pytest.mark.parametrize(
        ("verify", "declared", "kind", "errors"),
        [
            # Two errors: a header takes a string, or a matcher.
            pytest.param(
                {"headers": {"content-type": {"matches": "({{ token }}"}}},
                """'verify.headers.content-type.matches' was declared as '({{ token }}'""",
                "str",
                "2 validation errors for Verify",
                id="header-matcher",
            ),
            pytest.param(
                {"headers": {"content-type": "{{ {'matches': '(' + token} }}"}},
                """'verify.headers.content-type' was declared as "{{ {'matches': '(' + token} }}\"""",
                "dict",
                "2 validation errors for Verify",
                id="header-matcher-rendered-whole",
            ),
            pytest.param(
                {"jmespath": {"id": {"matches": "({{ token }}"}}},
                """'verify.jmespath.id.matches' was declared as '({{ token }}'""",
                "str",
                "1 validation error for Verify",
                id="jmespath-matcher",
            ),
            # A list item, validated alone: named by its index in the step.
            pytest.param(
                {"body": {"matches": ["id", "{{ pattern }}"]}},
                """'verify.body.matches[1]' was declared as '{{ pattern }}'""",
                "str",
                "1 validation error for Verify",
                id="body-pattern",
            ),
            # Each refused by a validator whose own message quotes it.
            pytest.param({"status": "{{ token }}"}, """'verify.status' was declared as '{{ token }}'""", "str", "5 validation errors for Verify", id="status"),
            pytest.param(
                {"jmespath": {"id": {"gt": "{{ token }}"}}}, """'verify.jmespath.id.gt' was declared as '{{ token }}'""", "str", "3 validation errors for Verify", id="number"
            ),
            pytest.param(
                {"user_functions": ["{{ token }}"]}, """'verify.user_functions[0]' was declared as '{{ token }}'""", "str", "2 validation errors for Verify", id="function-name"
            ),
            pytest.param(
                {"user_functions": ["{{ token[:6] }}"]},
                """'verify.user_functions[0]' was declared as '{{ token[:6] }}'""",
                "str",
                "2 validation errors for Verify",
                id="function-name-without-a-module",
            ),
            pytest.param(
                {"body": {"schema": "https://127.0.0.1/s.json?access_token={{ token }}"}},
                """'verify.body.schema' was declared as 'https://127.0.0.1/s.json?access_token={{ token }}'""",
                "str",
                "2 validation errors for Verify",
                id="schema-reference",
            ),
            pytest.param(
                {"body": {"schema": "user.json#{{ token }}"}},
                """'verify.body.schema' was declared as 'user.json#{{ token }}'""",
                "str",
                "2 validation errors for Verify",
                id="schema-pointer",
            ),
            pytest.param(
                {"body": {"schema": "{{ {'type': token} }}"}},
                """'verify.body.schema' was declared as "{{ {'type': token} }}\"""",
                "dict",
                "2 validation errors for Verify",
                id="inline-schema",
            ),
            pytest.param(
                {"headers": {"content-type": "{{ {token: 1} }}"}},
                """'verify.headers.content-type' was declared as '{{ {token: 1} }}'""",
                "dict",
                "2 validation errors for Verify",
                id="key-of-a-header-matcher-rendered-whole",
            ),
        ],
    )
    def test_a_value_that_does_not_validate_is_not_shown(self, verify, declared, kind, errors):
        """A template of a verify step renders what the chain saved, a token
        as readily as a count, and a value that does not validate was printed
        as pydantic's input beside a report that hides it in the response:
        the failure names the template and the type of what it rendered.
        Nor is it in a validator's own message, whose place a sentence takes
        where it can quote the value, or in the report's location, which held
        the keys of an object a template rendered."""
        message = str(self._failure(verify, {"token": "CANARY-9f8e7d", "pattern": "(CANARY-9f8e7d"}))
        assert message.split("\n")[:2] == [f"{declared} but rendered to a value that is not valid there ({kind}):", errors]
        assert [word for word in ("CANARY", "input_value", "input_type") if word in message] == []

    def test_each_template_has_its_line_where_one_rendered_to_none(self):
        """Two operands of one header's matcher, one rendered to None and one
        to no regular expression: the line of the second was missing, over a
        report that says only where the value is."""
        message = str(self._failure({"headers": {"content-type": {"contains": "{{ gone }}", "matches": "({{ token }}"}}}, {"gone": None, "token": "CANARY-9f8e7d"}))
        assert message.split("\n")[:3] == [
            "'verify.headers.content-type.contains' was declared as '{{ gone }}' but rendered to None",
            "'verify.headers.content-type.matches' was declared as '({{ token }}' but rendered to a value that is not valid there (str):",
            "2 validation errors for Verify",
        ]
        assert "CANARY" not in message

    @staticmethod
    def _spy_validation(monkeypatch) -> list:
        """What the renderer validates, each time it does, from now on."""
        validated = []
        real = rendering_module.validate_rendered_verify

        def spy(declared, value):
            validated.append(value)
            return real(declared, value)

        monkeypatch.setattr(rendering_module, "validate_rendered_verify", spy)
        return validated

    @pytest.mark.parametrize(
        ("function", "verify", "message"),
        [
            pytest.param(
                "skips",
                {"body": {"contains": ["{{ response.headers['x-missing'] }}"]}},
                "Key error in expression '{{ response.headers['x-missing'] }}': Key 'x-missing' does not exist in expression 'response.headers['x-missing']'",
                id="skip-before-template-error",
            ),
            pytest.param(
                "xfails",
                {"body": {"schema": "{{ gone }}"}},
                "'verify.body.schema' was declared as '{{ gone }}' but rendered to None, which would silently disable it",
                id="xfail-before-rendered-away-schema",
            ),
        ],
    )
    def test_function_outcome_cannot_hide_a_template_failure_after_it(self, function, verify, message):
        """Every value renders before the first check runs: a template that
        fails fails the stage wherever it is, as when the step rendered whole,
        and a function's skip or xfail ending the step before its check does
        not turn that into a skipped or xfailed stage."""
        verify = {"status": 200, "user_functions": [f"tests.unit.response_steps_test_helpers:{function}"], **verify}
        assert str(self._failure(verify, {"gone": None})) == message


class TestEscapedBraces:
    """A declared model holding an escaped `\\{{` and no template is rendered
    all the same, since only rendering removes the escape: handed back as it
    was, it sent the backslash. What a template renders is final. What
    rendering makes of an escape in each declared model is pinned in
    test_rendering.py."""

    def test_response_steps_with_only_an_escape_are_rendered(self):
        """A verify operand and a regex pattern with nothing but an escape are
        what the response is checked against and searched with, unescaped."""
        sent: list[httpx.Request] = []
        stage = Stage.model_validate(
            {
                "name": "s",
                "request": {"url": r"http://mock/ok?q=\{{name}}"},
                "response": [
                    {"verify": {"status": 200, "body": {"contains": [r"Hello \{{name}}"], "matches": [r"^Hello \{{name}}$"]}}},
                    {"save": {"regex": {"placeholder": r"\{{(\w+)}}"}}},
                ],
            }
        )
        with _answered(lambda request: sent.append(request) or httpx.Response(200, text="Hello {{name}}")) as carrier:
            result = carrier._execute_single_iteration(stage, ChainMap({}), {})
        assert sent[0].url.params["q"] == "{{name}}"
        assert result.saved_context == {"placeholder": "name"}


class TestVerifyStatusRendered:
    """``verify.status`` written as one template renders to any of its forms (a
    code, a class, a list of them), and a list entry written as one to a code
    or a class: the rendered value is checked as if it had been written so. The
    whole field rendering to None is the rendered-away guard's
    (`TestRenderedAwayFields`)."""

    @staticmethod
    def _run(status, context, *codes: int) -> None:
        """Run a stage verifying ``status`` once per answer in ``codes``."""
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"verify": {"status": status}}]})
        responses = iter(httpx.Response(code) for code in codes)
        with _answered(lambda request: next(responses)) as cls:
            for _ in codes:
                cls._execute_single_iteration(stage, context, {})

    @pytest.mark.parametrize(
        ("status", "value", "passes", "message"),
        [
            pytest.param("{{ s }}", 201, 201, "expected 201, got 500", id="code"),
            # Text, as a value saved from a header is.
            pytest.param("{{ s }}", "201", 201, "expected 201, got 500", id="stringified-code"),
            pytest.param("{{ s }}", "2XX", 204, "expected 2xx, got 500", id="class"),
            pytest.param("{{ s }}", [200, 201], 201, "expected one of [200, 201], got 500", id="list"),
            pytest.param("{{ s }}", ["2xx", 304], 304, "expected one of [2xx, 304], got 500", id="list-mixed"),
            pytest.param(["{{ s }}", 304], 201, 201, "expected one of [201, 304], got 500", id="entry-code"),
            pytest.param(["{{ s }}", 304], "2xx", 299, "expected one of [2xx, 304], got 500", id="entry-class"),
        ],
    )
    @pytest.mark.parametrize("source", ["saved", "vars"])
    def test_rendered_form_is_checked(self, status, value, passes, message, source):
        context = ChainMap(VarsSubstitution(vars={"s": value}).vars) if source == "vars" else ChainMap({"s": value})
        with pytest.raises(VerificationError) as excinfo:
            self._run(status, context, passes, 500)
        assert str(excinfo.value) == f"Status code doesn't match: {message}"

    @pytest.mark.parametrize(
        ("status", "value", "rendered"),
        [
            # A list entry is a value in the list, as an exact header string is
            # one in the `headers` map: its None fails re-validation, which is
            # pydantic's to report. Dropping it would have passed the 304.
            pytest.param(["{{ s }}", 304], None, "'verify.status[0]' was declared as '{{ s }}' but rendered to a value that is not valid there (None):", id="entry-none"),
            pytest.param("{{ s }}", [None, 304], "'verify.status' was declared as '{{ s }}' but rendered to a value that is not valid there (list):", id="list-with-none"),
            # Would match nothing, or anything.
            pytest.param("{{ s }}", [], "'verify.status' was declared as '{{ s }}' but rendered to a value that is not valid there (list):", id="empty-list"),
            pytest.param("{{ s }}", "6xx", "'verify.status' was declared as '{{ s }}' but rendered to a value that is not valid there (str):", id="not-a-class"),
        ],
    )
    def test_invalid_rendered_value_fails_the_stage(self, status, value, rendered):
        """Under the template it was declared as, and the type of what that
        rendered: the report is without its input."""
        with pytest.raises(StageExecutionError) as excinfo:
            self._run(status, ChainMap({"s": value}), 304)
        assert isinstance(excinfo.value.__cause__, ValidationError)
        first, report = str(excinfo.value).split("\n", 1)
        assert first == rendered
        assert re.match(r"\d+ validation errors? for Verify\nstatus", report)
        assert "input_value" not in report
        assert excinfo.value.response is not None


class TestVerifyJmespathRendered:
    """``verify.jmespath`` values are rendered with the response step's context,
    as every verify field is, and then checked as if written so, each as the
    kind it was declared as: a value stays a value, whatever it renders. The
    None rule splits on where the template sits: a value is compared with null,
    a matcher key is a declared field the rendered-away guard refuses."""

    BODY = {"data": {"id": 42, "owner": 42, "meta": {"page": 1}}, "deleted_at": None, "code": 200}

    @classmethod
    def _run(cls, response: list, context: ChainMap, body: object = BODY) -> None:
        """Run one stage against a 200 whose JSON body is ``body``."""
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": response})
        with _answered(lambda request: httpx.Response(200, json=body)) as carrier:
            carrier._execute_single_iteration(stage, context, {})

    @pytest.mark.parametrize(
        "response",
        [
            pytest.param([{"verify": {"jmespath": {"data.id": "{{ uid }}", "data.meta": {"eq": "{{ meta }}"}}}}], id="context"),
            # The response namespace and a prior step's save are in scope, as
            # for any response step.
            pytest.param([{"verify": {"jmespath": {"code": "{{ response.status }}"}}}], id="response-namespace"),
            pytest.param([{"save": {"jmespath": {"owner": "data.owner"}}}, {"verify": {"jmespath": {"data.id": "{{ owner }}"}}}], id="prior-save"),
            pytest.param([{"verify": {"jmespath": {"data.id": {"gt": "{{ uid - 1 }}", "type": "{{ kind }}"}, "data.meta": {"length": "{{ one }}"}}}}], id="matcher-keys"),
        ],
    )
    @pytest.mark.parametrize("source", ["saved", "vars"])
    def test_rendered_value_is_checked(self, response, source):
        values = {"uid": 42, "meta": {"page": 1}, "kind": "integer", "one": 1}
        self._run(response, ChainMap(VarsSubstitution(vars=values).vars) if source == "vars" else ChainMap(values))

    def test_rendered_value_mismatch_fails(self):
        with pytest.raises(VerificationError, match=r"^JMESPath 'data.id' doesn't match: expected 41, got 42$"):
            self._run([{"verify": {"jmespath": {"data.id": "{{ uid }}"}}}], ChainMap({"uid": 41}))

    def test_value_rendered_to_none_is_compared_with_null(self):
        """A value is not a field: its template rendering to None stands for
        null, which the path must then hold."""
        response = [{"verify": {"jmespath": {"deleted_at": "{{ gone }}"}}}]
        self._run(response, ChainMap({"gone": None}))
        with pytest.raises(VerificationError, match=r"^JMESPath 'deleted_at' doesn't match: expected null, got 1$"):
            self._run(response, ChainMap({"gone": None}), {"deleted_at": 1})

    @pytest.mark.parametrize("key", ["eq", "ne", "contains", "not_contains"])
    def test_operand_rendered_to_none_is_refused(self, key):
        """null is an operand here, so the None validates and would disable
        nothing, but it would compare with null in place of the value the
        template was written for (a save of a missing key): refused, saying how
        to compare with null. Quoted, since the expression is not a plain name."""
        with pytest.raises(VerificationError) as excinfo:
            self._run([{"verify": {"jmespath": {"data.id": {key: "{{ x }}"}}}}], ChainMap({"x": None}))
        assert str(excinfo.value) == f"'verify.jmespath[\"data.id\"].{key}' was declared as " + "'{{ x }}' but rendered to None; to compare with null, write null"

    @pytest.mark.parametrize(
        "matcher",
        [
            pytest.param({"gt": "{{ x }}"}, id="only-key"),
            # Beside a static key the matcher would still validate without it.
            pytest.param({"gt": "{{ x }}", "lt": 100}, id="beside-a-static-key"),
        ],
    )
    def test_key_rendered_to_none_is_refused(self, matcher):
        """null is no operand of gt: validation refuses it, and the guard names
        the template instead."""
        with pytest.raises(VerificationError) as excinfo:
            self._run([{"verify": {"jmespath": {"code": matcher}}}], ChainMap({"x": None}))
        assert str(excinfo.value) == "'verify.jmespath.code.gt' was declared as '{{ x }}' but rendered to None"

    @pytest.mark.parametrize(
        ("rendered", "actual"),
        [
            pytest.param({"page": 1}, "data.meta", id="object"),
            # Keys a matcher also has make it no matcher: a saved JSON Schema
            # fragment, compared as one, passed against any object.
            pytest.param({"type": "object"}, "shape", id="matcher-keys"),
            pytest.param({"length": 1}, "sized", id="length-key"),
            pytest.param({"eq": None, "gt": 0}, "operands", id="null-operand"),
        ],
    )
    @pytest.mark.parametrize("source", ["saved", "vars"])
    def test_object_rendered_at_a_value_is_compared_as_one(self, rendered, actual, source):
        """What was declared decides, not what rendered: a template where a
        value is written renders a value, an object included, compared by JSON
        equality. Only an object the scenario writes is a matcher, so one whose
        keys happen to be a matcher's is never checked as that matcher, and an
        explicit null member is an operand of nothing."""
        body = {"data": {"meta": {"page": 1}}, "shape": {"type": "object"}, "sized": {"length": 1}, "operands": {"eq": None, "gt": 0}}
        context = ChainMap(VarsSubstitution(vars={"expected": rendered}).vars) if source == "vars" else ChainMap({"expected": rendered})
        self._run([{"verify": {"jmespath": {actual: "{{ expected }}"}}}], context, body)
        with pytest.raises(VerificationError) as excinfo:
            self._run([{"verify": {"jmespath": {"code": "{{ expected }}"}}}], context, {"code": {"type": "array"}})
        assert str(excinfo.value).startswith(f"JMESPath 'code' doesn't match: expected {json.dumps(rendered)}, got " + '{"type": "array"}; first difference at ')

    def test_rendered_object_in_an_array_is_compared(self):
        response = [{"verify": {"jmespath": {"items": ["{{ first }}", 2]}}}]
        self._run(response, ChainMap(VarsSubstitution(vars={"first": {"length": 1}}).vars), {"items": [{"length": 1}, 2.0]})


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx.ReadTimeout("slow"), r"HTTP request timed out waiting for the response \(timeout 3 s\): slow"),
        (httpx.ConnectError("refused"), "HTTP connection error: refused"),
        (httpx.RemoteProtocolError("garbled"), "HTTP request failed: garbled"),
        # User auth flows run inside request() and may raise anything.
        (RuntimeError("auth bug"), "Unexpected error during HTTP request: auth bug"),
    ],
    ids=["timeout", "connect", "other-httpx", "non-httpx"],
)
def test_transport_errors_become_request_errors(error, message):
    """Pinned here, not by the connection-refused/DNS integration tests: under
    in-process pytester a stale httpcore module can leave httpx's exception
    mapping undone, so those runs land in the catch-all whatever the cause."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    # The timeout is the test's own: httpx's default is httpx's to change.
    with _answered(handler, client_kwargs={"timeout": 3}) as cls, pytest.raises(RequestError, match=f"^{message}$"):
        cls._execute_http_request({"method": "GET", "url": "http://t/"})


_POOL_IN_USE = "every connection the scenario's client.max_connections allows stayed in use"


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (httpx.ConnectTimeout("handshake"), "HTTP request timed out connecting (timeout 0.4 s): handshake"),
        (httpx.WriteTimeout("stalled"), "HTTP request timed out sending the request (timeout 0.4 s): stalled"),
        (httpx.ReadTimeout("slow"), "HTTP request timed out waiting for the response (timeout 0.4 s): slow"),
        # The scenario's own limit, not a slow server, and httpx gives it no
        # text: the message ended at the colon.
        (httpx.PoolTimeout(""), f"HTTP request timed out waiting for a free connection (timeout 0.4 s): {_POOL_IN_USE}"),
        # None of httpx's four waits: as it was.
        (httpx.TimeoutException("late"), "HTTP request timed out: late"),
    ],
    ids=["connect", "write", "read", "pool", "other"],
)
def test_timeout_says_which_wait_expired(error, message):
    """``timeout`` bounds each wait on its own, and httpx says which one
    expired by the exception's class alone: "timed out: timed out" told a
    server that cannot be reached from one that is slow to answer by nothing.
    The seconds are the request's, which httpx files under each wait."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    with _answered(handler, client_kwargs={"timeout": 0.4}) as cls, pytest.raises(RequestError, match=f"^{re.escape(message)}$") as excinfo:
        cls._execute_http_request({"method": "GET", "url": "http://t/"})
    assert excinfo.value.retryable


@pytest.mark.parametrize(
    ("timeout", "written"),
    [
        pytest.param(30, "30", id="whole"),
        # What the models make of a whole number.
        pytest.param(30.0, "30", id="whole-float"),
        pytest.param(0.25, "0.25", id="fraction"),
        # Six digits were all ``:g`` wrote: 1e+06, and 100000.
        pytest.param(1000000.0, "1000000", id="a-million"),
        pytest.param(100000.5, "100000.5", id="seven-digits"),
    ],
)
def test_timeout_seconds_are_written_as_the_scenario_writes_them(timeout, written):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with _answered(handler, client_kwargs={"timeout": timeout}) as cls, pytest.raises(RequestError) as excinfo:
        cls._execute_http_request({"method": "GET", "url": "http://t/"})
    assert str(excinfo.value) == f"HTTP request timed out waiting for the response (timeout {written} s): slow"


def test_timeout_without_a_request_names_the_wait_alone():
    """httpx attaches the request to what the transport raises; a timeout an
    auth flow raises has none, so no seconds to quote."""

    def auth(request: httpx.Request) -> httpx.Request:
        raise httpx.ReadTimeout("token endpoint")

    with _answered() as cls, pytest.raises(RequestError, match="^HTTP request timed out waiting for the response: token endpoint$"):
        cls._execute_http_request({"method": "GET", "url": "http://t/", "auth": auth})


def test_auth_flow_calling_pytest_exit_stops_the_run():
    """pytest.exit()'s Exit is an Exception: one a user auth flow raised,
    which httpx runs inside request(), was taken by the catch-all for an
    "Unexpected error during HTTP request", failing one stage where the run
    was to stop."""
    with _answered() as cls, pytest.raises(pytest.exit.Exception, match="^stop$"):
        cls._execute_http_request({"method": "GET", "url": "http://t/", "auth": lambda request: pytest.exit("stop")})


@pytest.mark.parametrize(
    ("redaction", "quoted"),
    [(DEFAULT_REDACTION, "b'[REDACTED]'"), (NO_REDACTION, "b'Bearer tok\\n'")],
    ids=["redacted", "disabled"],
)
def test_request_error_quoting_a_header_value_is_redacted(redaction, quoted):
    """h11 refuses a value ending in a newline (a token read from a file) as
    ``Illegal header value b'...'``, the real message pinned in
    tests/integration/test_redaction.py. The failure message prints above the
    request's report section and hides the value as that section does."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError(f"Illegal header value {request.headers.raw[-1][1]!r}")

    with _answered(handler, redaction=redaction) as cls, pytest.raises(RequestError) as excinfo:
        cls._execute_http_request({"method": "GET", "url": "http://t/", "headers": {"Authorization": "Bearer tok\n"}})
    assert str(excinfo.value) == f"HTTP request failed: Illegal header value {quoted}"
    assert excinfo.value.request is not None


def test_cancelled_iteration_sends_nothing():
    """Once another iteration has failed, a queued one must not add traffic."""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(RequestError, match="Iteration cancelled"):
        # client is None: reaching the send would fail differently.
        _make_carrier_subclass()._execute_single_iteration(make_stage(), ChainMap(), {}, cancel=cancel)


def test_initialization_failure_is_sticky(monkeypatch):
    """Initialization runs at most once: after a failure, later stages get the
    same error without substitutions (or auth) being re-invoked."""
    calls = []

    def failing_substitutions(substitutions):
        calls.append(substitutions)
        raise RuntimeError("token service unreachable")

    monkeypatch.setattr(carrier_module, "process_substitutions", failing_substitutions)
    cls = _make_carrier_subclass(scenario=Scenario(), _initialized=False)
    for _ in range(2):
        with pytest.raises(StageExecutionError, match="Failed to initialize scenario: token service unreachable"):
            cls._ensure_initialized()
    assert len(calls) == 1


def test_initialization_calling_pytest_exit_stops_the_run():
    """pytest.exit()'s Exit is an Exception: one a scenario substitution's
    function raised was taken for a failure to initialize, which every stage
    of the scenario then failed with, where the run was to stop. Nothing is
    left sticky either."""
    scenario = Scenario.model_validate({"substitutions": [{"functions": {"stop": "pytest:exit"}}, {"vars": {"x": "{{ stop('stop') }}"}}]})
    cls = _make_carrier_subclass(scenario=scenario, _initialized=False)
    with pytest.raises(pytest.exit.Exception, match="^stop$"):
        cls._ensure_initialized()
    assert (cls._init_failed, cls._initialized) == (None, False)


class TestSkipIf:
    """``skip_if`` decides once, when the stage is about to run: after the abort
    gate and the stage's own substitutions, before the parallel config and any
    request. A skip sends nothing and commits no saves; that it leaves the
    chain healthy is the report hook's, pinned by the integration suite."""

    @staticmethod
    def _run(stage_fields: dict, fixtures: dict | None = None, carrier: type[Carrier] | None = None) -> tuple[type[Carrier], list[httpx.Request]]:
        """Run one stage saving ``v`` from a mock server answering 200, on
        ``carrier`` (a fresh one by default); what it sent comes back too."""
        sent: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(200, json={"v": 1})

        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/"}, "response": [{"save": {"jmespath": {"v": "v"}}}], **stage_fields})
        with _answered(respond, carrier=carrier) as cls:
            cls.execute_stage(stage, fixtures or {})
        return cls, sent

    @pytest.mark.parametrize(
        ("stage_fields", "fixtures", "global_context"),
        [
            # pytest hands a stage its fixtures and parametrize parameters alike.
            pytest.param({}, {"flag": True}, {}, id="fixture-or-parameter"),
            pytest.param({}, {}, {"flag": True}, id="scenario-substitution-or-earlier-save"),
            # Evaluated after the stage's substitutions, which shadow a save.
            pytest.param({"substitutions": [{"vars": {"flag": True}}]}, {}, {"flag": False}, id="stage-substitution"),
        ],
    )
    def test_skips_when_it_holds(self, stage_fields, fixtures, global_context):
        cls = _make_carrier_subclass(global_context=ChainMap(global_context))
        with pytest.raises(pytest.skip.Exception, match=r"^skip_if: \{\{ flag \}\}$"):
            self._run({"skip_if": " {{ flag }} ", **stage_fields}, fixtures, carrier=cls)
        assert "v" not in cls.global_context
        assert (cls.aborted, cls.last_request, cls.last_exchanges) == (False, None, [])

    def test_runs_when_it_does_not_hold(self):
        cls, sent = self._run({"skip_if": "{{ flag }}"}, {"flag": False})
        assert len(sent) == 1
        assert cls.global_context["v"] == 1

    def test_literal_true_skips_before_anything_runs(self, monkeypatch):
        """A literal reads no context, so neither the scenario's initialization
        nor the stage's substitutions run for a stage that skips anyway."""

        def not_called(*args, **kwargs):
            raise AssertionError("resolved for a stage that skips")

        monkeypatch.setattr(carrier_module, "process_substitutions", not_called)
        cls = _make_carrier_subclass(scenario=Scenario(), _initialized=False)
        with pytest.raises(pytest.skip.Exception, match=r"^skip_if: true$"):
            self._run({"skip_if": True, "substitutions": [{"vars": {"x": 1}}]}, carrier=cls)
        assert not cls._initialized

    @pytest.mark.parametrize(
        ("value", "got"),
        [
            # Truthy as a string: by truthiness, the stage would skip.
            pytest.param("false", "str", id="string"),
            # A credential, as `{{ token }}` for "skip when there is a token"
            # renders: the message names its type, never the value.
            pytest.param("s3cret-token", "str", id="credential"),
            pytest.param(1, "int", id="number"),
            # A JMESPath save of a missing key: read as false, the stage would run.
            pytest.param(None, "None", id="none"),
        ],
    )
    def test_value_that_is_no_bool_fails_the_stage(self, value, got):
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run({"skip_if": "{{ answer }}"}, {"answer": value}, carrier=cls)
        assert str(excinfo.value) == f"skip_if must evaluate to bool, got {got} from '{{{{ answer }}}}'"
        assert "v" not in cls.global_context

    @pytest.mark.parametrize(
        ("stage_fields", "name"),
        [
            # One decision per stage, before any iteration exists.
            pytest.param({"skip_if": "{{ item == 1 }}", "parallel": {"foreach": [{"individual": {"item": [1, 2]}}]}}, "item", id="foreach-parameter"),
            pytest.param({"skip_if": "{{ response.status == 500 }}"}, "response", id="response"),
        ],
    )
    def test_out_of_scope_name_fails_the_stage(self, stage_fields, name):
        with pytest.raises(pytest.fail.Exception, match=rf"^Failed to evaluate skip_if template: Undefined variable in expression .*'{name}' is not defined"):
            self._run(stage_fields)

    @pytest.mark.parametrize(
        ("always_run", "skip_if", "outcome", "reason"),
        [
            # The abort gate comes first: this skip_if is never evaluated.
            pytest.param(False, "{{ undefined_name }}", pytest.skip.Exception, "Flow aborted", id="aborted"),
            # always_run lets the stage past the gate, and skip_if still counts.
            pytest.param(True, "{{ true }}", pytest.skip.Exception, "skip_if: {{ true }}", id="always-run-skips"),
            pytest.param(True, "{{ false }}", None, None, id="always-run-runs"),
        ],
    )
    def test_after_an_abort(self, always_run, skip_if, outcome, reason):
        cls = _make_carrier_subclass(aborted=True)
        if outcome is None:
            _, sent = self._run({"always_run": always_run, "skip_if": skip_if}, carrier=cls)
            assert len(sent) == 1
        else:
            with pytest.raises(outcome) as excinfo:
                self._run({"always_run": always_run, "skip_if": skip_if}, carrier=cls)
            assert str(excinfo.value) == reason


class TestParallelIterationCap:
    """Exceeding max_parallel_iterations is rejected before any request runs."""

    def test_exceeding_cap_fails(self):
        carrier = _make_carrier_subclass(max_parallel_iterations=2)
        stage = make_stage(parallel=ParallelRepeatConfig(repeat=5))

        # execute_stage turns the StageExecutionError into a clean pytest failure.
        with pytest.raises(pytest.fail.Exception, match=r"exceeds maximum \(2\)"):
            carrier.execute_stage(stage, {})

    def test_within_cap_does_not_trip_guard(self):
        # repeat == cap is allowed (the guard is strict '>'); this run reaches the
        # HTTP layer and fails there (client is None) — proving the cap did NOT
        # short-circuit it. The failure is a clean stage failure: the request
        # path's terminal catch-all deliberately converts ANY exception (user
        # auth flows raise arbitrary types) into RequestError so the
        # chain-abort machinery engages.
        carrier = _make_carrier_subclass(max_parallel_iterations=3)
        stage = make_stage(parallel=ParallelRepeatConfig(repeat=3))

        with pytest.raises(pytest.fail.Exception) as excinfo:
            carrier.execute_stage(stage, {})
        assert "exceeds maximum" not in str(excinfo.value)


class TestRenderedSaveValueIsNotShown:
    """What a save step's template rendered that does not validate fails the
    stage without being shown: the failure `render_save` words
    (test_rendering.py) is the stage's as it is, and no attempt retries it."""

    def test_the_stage_fails_by_the_template_as_declared(self):
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"save": {"jmespath": {"x": "items[?k=={{ token }}]"}}}]})
        with _answered(lambda request: httpx.Response(200, json={"items": []})) as carrier, pytest.raises(StageExecutionError) as excinfo:
            carrier._execute_single_iteration(stage, ChainMap({"token": "CANARY-9f8e7d"}), {})
        assert (type(excinfo.value), excinfo.value.retryable) == (SaveError, False)
        assert str(excinfo.value).split("\n")[:4] == [
            "'save.jmespath.x' was declared as 'items[?k=={{ token }}]' but rendered to a value that is not valid there (str):",
            "1 validation error for JMESPathSave",
            "jmespath.x.function-after[validate_jmespath_expression(), str]",
            "  Value error, Invalid JMESPath expression [type=value_error]",
        ]
        assert "CANARY" not in str(excinfo.value)


class TestCollectSaves:
    """What a parallel stage commits: its iterations' saves in iteration order,
    merged (the highest index wins a name) or, with ``collect_saves``, each
    name a list of one entry per iteration. Only a stage whose iterations all
    succeeded commits anything."""

    @pytest.mark.parametrize(
        ("saved", "collect", "merged"),
        [
            pytest.param([{"a": 1, "b": 1}, {"a": 2}, {"b": 3}], False, {"a": 2, "b": 3}, id="merged-highest-index-wins"),
            # A name an iteration did not save is None in its place, whichever
            # iteration saved it first.
            pytest.param([{"a": 1, "b": 1}, {"a": 2}, {"c": 3}], True, {"a": [1, 2, None], "b": [1, None, None], "c": [None, None, 3]}, id="collected-missing-names"),
            # Indistinguishable from not saving it, as documented.
            pytest.param([{"a": None}, {}], True, {"a": [None, None]}, id="collected-saved-none"),
            pytest.param([{"a": 1}], True, {"a": [1]}, id="collected-one-iteration"),
            pytest.param([{}, {}], True, {}, id="collected-nothing-saved"),
        ],
    )
    def test_merge(self, saved, collect, merged):
        assert _merged_saves(saved, collect) == merged

    @pytest.mark.parametrize(
        ("saved", "collect", "merged"),
        [
            # No iteration passed (a min_success_ratio of 0): every name the
            # stage's steps save as written is committed all the same.
            pytest.param([{}, {}, {}], False, {"a": None}, id="merged-none-passed"),
            pytest.param([{}, {}, {}], True, {"a": [None, None, None]}, id="collected-none-passed"),
            # One that passed saved it: nothing changes.
            pytest.param([{}, {"a": 2}, {}], False, {"a": 2}, id="merged-one-passed"),
            pytest.param([{}, {"a": 2}, {}], True, {"a": [None, 2, None]}, id="collected-one-passed"),
            # Beside a name only a user function's save returned.
            pytest.param([{"u": 1}, {}], True, {"u": [1, None], "a": [None, None]}, id="collected-beside-a-returned-name"),
        ],
    )
    def test_declared_names_are_committed_when_none_saved_them(self, saved, collect, merged):
        assert _merged_saves(saved, collect, ["a"]) == merged

    # Each iteration saves the id the server gave it, and its own foreach parameter.
    _SAVES = ({"save": {"jmespath": {"ids": "id"}}}, {"save": {"substitutions": [{"vars": {"ns": "{{ n }}"}}]}})

    @staticmethod
    def _item(request: httpx.Request) -> httpx.Response:
        """The mock server's answer to ``/item/<n>``: ``{"id": "id-<n>"}``."""
        return httpx.Response(200, json={"id": f"id-{request.url.path.rsplit('/', 1)[-1]}"})

    @classmethod
    def _run(
        cls, parallel: dict, response: tuple | list = _SAVES, carrier: type[Carrier] | None = None, respond: Callable[[httpx.Request], httpx.Response] | None = None
    ) -> type[Carrier]:
        """Run a stage fetching ``/item/{{ n }}`` in parallel from ``respond``
        (`_item` by default), on ``carrier`` (a fresh one by default)."""
        stage = Stage.model_validate({"name": "s", "parallel": parallel, "request": {"url": "http://mock/item/{{ n }}"}, "response": list(response)})
        with _answered(respond or cls._item, carrier=carrier) as carrier:
            carrier.execute_stage(stage, {})
        return carrier

    @pytest.mark.parametrize(
        ("collect", "ids", "ns"),
        [
            # Iteration 0 completes last, yet the last writer is iteration 2.
            pytest.param(False, "id-2", 2, id="merged"),
            pytest.param(True, ["id-0", "id-1", "id-2"], [0, 1, 2], id="collected"),
        ],
    )
    def test_iteration_order_not_completion_order(self, collect, ids, ns):
        """The server answers iteration 0 only once it has answered the
        others, so it completes last."""
        answered: list[str] = []
        lock = threading.Lock()

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/item/0":
                _wait_until(lambda: len(answered) == 2)
            with lock:
                answered.append(request.url.path)
            return self._item(request)

        cls = self._run({"foreach": [{"individual": {"n": [0, 1, 2]}}], "max_concurrency": 3, "collect_saves": collect}, respond=respond)
        assert answered[-1] == "/item/0"
        assert (cls.global_context["ids"], cls.global_context["ns"]) == (ids, ns)

    def test_foreach_steps_in_iteration_order(self):
        """Entry i is the iteration with the foreach parameters of index i: the
        first step's values go fastest."""
        cls = self._run(
            {"foreach": [{"individual": {"n": [1, 2]}}, {"individual": {"tag": ["x", "y"]}}], "collect_saves": True},
            response=[{"save": {"substitutions": [{"vars": {"pair": "{{ [n, tag] }}"}}]}}],
        )
        assert cls.global_context["pair"] == [[1, "x"], [2, "x"], [1, "y"], [2, "y"]]

    def test_repeat(self):
        cls = self._run({"repeat": 3, "collect_saves": True}, carrier=_make_carrier_subclass(global_context=ChainMap({"n": 7})))
        assert cls.global_context["ids"] == ["id-7", "id-7", "id-7"]

    def test_an_iteration_sees_its_own_value(self):
        """The lists are what the stage commits: inside it, an iteration's
        later steps read the value it saved itself."""
        cls = self._run(
            {"foreach": [{"individual": {"n": [0, 1]}}], "collect_saves": True},
            response=[{"save": {"jmespath": {"ids": "id"}}}, {"verify": {"expressions": ["{{ ids == 'id-' + str(n) }}"]}}],
        )
        assert cls.global_context["ids"] == ["id-0", "id-1"]

    def test_a_failed_iteration_commits_nothing(self):
        def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(500) if request.url.path == "/item/1" else self._item(request)

        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception, match=r"^Parallel execution failed at iteration 1: Status code doesn't match: expected 200, got 500$"):
            self._run(
                {"foreach": [{"individual": {"n": [0, 1, 2]}}], "collect_saves": True},
                response=[{"verify": {"status": 200}}, *self._SAVES],
                carrier=cls,
                respond=respond,
            )
        assert "ids" not in cls.global_context

    @pytest.mark.parametrize(
        ("value", "ids"),
        [
            pytest.param(True, ["id-0", "id-1"], id="true"),
            pytest.param(False, "id-1", id="false"),
            # The numbers 1 and 0 are true and false, as in every bool
            # setting the model re-validates once rendered (client.http2).
            pytest.param(1, ["id-0", "id-1"], id="one"),
            pytest.param(0, "id-1", id="zero"),
        ],
    )
    def test_templated(self, value, ids):
        """Rendered with the rest of the parallel config, against the stage-local context."""
        carrier = _make_carrier_subclass(global_context=ChainMap({"keep_all": value}))
        cls = self._run({"foreach": [{"individual": {"n": [0, 1]}}], "collect_saves": "{{ keep_all }}"}, carrier=carrier)
        assert cls.global_context["ids"] == ids

    _NOT_A_BOOL = (
        r"^'parallel\.collect_saves' was declared as '\{{\{{ flag \}}\}}' but rendered to a value that is not valid there \({}\):\n"
        r"\d+ validation errors for ParallelRepeatConfig\ncollect_saves\.literal\[True,False\]\n  Input should be True or False"
    )

    @pytest.mark.parametrize(
        ("value", "message"),
        [
            # Truthy as text: read as it is, it would collect.
            pytest.param("{{ x }}", r"^parallel\.collect_saves must resolve to true or false, got str$", id="template-text"),
            # Invalid for the field, as any value but a bool is: refused
            # with the template named, not pydantic's literal error.
            pytest.param(None, r"^'parallel\.collect_saves' was declared as '\{\{ flag \}\}' but rendered to None$", id="none"),
            # Text is no bool, even the text of one.
            pytest.param("true", _NOT_A_BOOL.format("str"), id="text"),
            # Only 1 and 0 of the numbers count as a bool.
            pytest.param(2, _NOT_A_BOOL.format("int"), id="other-number"),
        ],
    )
    def test_unusable_value_fails_before_any_request(self, value, message):
        sent: list[httpx.Request] = []

        def respond(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return self._item(request)

        with pytest.raises(pytest.fail.Exception, match=message):
            self._run({"repeat": 2, "collect_saves": "{{ flag }}"}, carrier=_make_carrier_subclass(global_context=ChainMap({"flag": value})), respond=respond)
        assert sent == []

    def test_foreach_parameter_is_out_of_scope(self):
        """One list shape for the whole stage, decided before its iterations
        exist, as the validator's HTTPCHAIN003 at ``stages[i].parallel`` says."""
        with pytest.raises(pytest.fail.Exception, match=r"Undefined variable in expression .*'n' is not defined"):
            self._run({"foreach": [{"individual": {"n": [0, 1]}}], "collect_saves": "{{ n == 0 }}"})


class TestParallelStats:
    """A parallel stage's stats as the carrier measures them, the thresholds
    it holds them to, the failures a ``min_success_ratio`` below 1 lets it run
    on after, and what it saves under ``stats_as``. The computation itself is
    pinned in test_parallel_stats.py."""

    # Each iteration saves the id the server gave it.
    _SAVES = ({"verify": {"status": 200}}, {"save": {"jmespath": {"ids": "id"}}})

    @staticmethod
    def _failing(*failing: int, sent: list[str] | None = None) -> Callable[[httpx.Request], httpx.Response]:
        """The mock server's answer to ``/item/<n>``: 500 for each n in
        ``failing``, else ``{"id": "id-<n>"}``, each request's path noted on ``sent``."""

        def respond(request: httpx.Request) -> httpx.Response:
            if sent is not None:
                sent.append(request.url.path)
            n = int(request.url.path.rsplit("/", 1)[-1])
            return httpx.Response(500) if n in failing else httpx.Response(200, json={"id": f"id-{n}"})

        return respond

    @classmethod
    def _run(
        cls,
        parallel: dict,
        respond: Callable[[httpx.Request], httpx.Response] | None = None,
        response: tuple | list = _SAVES,
        carrier: type[Carrier] | None = None,
        fixtures: dict | None = None,
        **stage_fields,
    ) -> type[Carrier]:
        """Run a stage fetching ``/item/{{ n }}`` in parallel from ``respond``
        (every item answering by default), on ``carrier`` (a fresh one by default)."""
        stage = Stage.model_validate({"name": "s", "parallel": parallel, "request": {"url": "http://mock/item/{{ n }}"}, "response": list(response), **stage_fields})
        with _answered(respond or cls._failing(), carrier=carrier, client_kwargs={"follow_redirects": True}) as carrier:
            carrier.execute_stage(stage, fixtures or {})
        return carrier

    @staticmethod
    def _foreach(count: int, **settings) -> dict:
        return {"foreach": [{"individual": {"n": list(range(count))}}], **settings}

    def test_recorded_for_a_parallel_stage(self):
        stats = self._run(self._foreach(3)).last_parallel_stats
        assert stats is not None
        assert (stats.iterations, stats.passed, stats.failed, stats.cancelled, stats.skipped, stats.checks) == (3, 3, 0, 0, 0, ())
        assert stats.latency is not None
        assert stats.wall_ms > 0

    def test_none_for_a_stage_without_parallel(self):
        """Nothing new for a stage without ``parallel``, and nothing left of
        the stage before it."""
        cls = self._run(self._foreach(2))
        assert cls.last_parallel_stats is not None
        with _answered(self._failing(), carrier=cls):
            cls.execute_stage(Stage.model_validate({"name": "plain", "request": {"url": "http://mock/item/1"}}), {})
        assert cls.last_parallel_stats is None

    def test_duration_is_the_time_in_the_http_client(self, monkeypatch):
        """On a clock that moves only when something happens: an exchange (a
        hop) takes 10 ms, a rate-limit slot 5 s, the wait to retry 7 s. Each
        iteration's first attempt fails, and its second is redirected once:
        its duration is its three hops, 30 ms, neither wait; the wall time
        has everything."""
        clock = [0.0]

        def advance(seconds: float) -> bool:
            clock[0] += seconds
            return True

        attempts: dict[str, int] = {}

        def respond(request: httpx.Request) -> httpx.Response:
            advance(0.010)
            path = request.url.path
            if path.endswith("/done"):
                return httpx.Response(200, json={"id": path})
            attempts[path] = attempts.get(path, 0) + 1
            return httpx.Response(500) if attempts[path] == 1 else httpx.Response(302, headers={"location": f"{path}/done"})

        monkeypatch.setattr(carrier_module, "time", SimpleNamespace(perf_counter=lambda: clock[0], monotonic=time.monotonic, sleep=time.sleep))
        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: advance(7))
        cls = _make_carrier_subclass(_acquire_rate_slot=staticmethod(lambda limiter, timeout, cancel: advance(5)))
        # One at a time: the one clock is every iteration's.
        stats = self._run(self._foreach(2, max_concurrency=1, calls_per_sec=1000), respond, carrier=cls, retry={"attempts": 2, "delay": 0}).last_parallel_stats

        assert stats is not None
        assert stats.latency is not None
        assert (stats.latency.min_ms, stats.latency.max_ms) == pytest.approx((30.0, 30.0))
        assert stats.wall_ms == pytest.approx(2 * (5 + 0.010 + 7 + 5 + 0.020) * 1000)
        assert stats.rps == pytest.approx(2 / (2 * (5 + 0.010 + 7 + 5 + 0.020)))

    @pytest.mark.parametrize(
        ("collect", "ids"),
        [
            # Of the passed iterations, the highest index wins.
            pytest.param(False, "id-3", id="merged"),
            # None where an iteration failed: entry i stays iteration i's.
            pytest.param(True, ["id-0", None, "id-2", "id-3", None], id="collected"),
        ],
    )
    def test_failures_within_the_ratio_run_on(self, collect, ids):
        """One worker, so the stage's own thread reads each iteration's end
        before the next starts: with the first cancelling, only 0 and 1
        would have been sent. The stage passes, and saves what the passed
        iterations saved."""
        sent: list[str] = []
        cls = self._run(self._foreach(5, max_concurrency=1, collect_saves=collect, thresholds={"min_success_ratio": 0.6}), self._failing(1, 4, sent=sent))
        assert sorted(sent) == [f"/item/{n}" for n in range(5)]
        assert cls.global_context["ids"] == ids
        stats = cls.last_parallel_stats
        assert stats is not None
        assert (stats.passed, stats.failed, stats.cancelled) == (3, 2, 0)
        assert [check.status() for check in stats.checks] == ["min_success_ratio 0.6: met, 0.6 (3 of 5 iterations passed)"]

    def test_too_few_passed_fails_the_stage_listing_the_failures(self):
        """Lowest index first, whichever failed first. The report shows the
        first failure, and nothing is committed: the stats neither."""
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run(self._foreach(10, max_concurrency=4, thresholds={"min_success_ratio": 0.8}, stats_as="load"), self._failing(7, 2, 5), carrier=cls)
        assert str(excinfo.value) == (
            "Parallel threshold not met: min_success_ratio: 0.7 (7 of 10 iterations passed), below the limit 0.8\n"
            "3 failed iterations:\n"
            "  iteration 2: Status code doesn't match: expected 200, got 500\n"
            "  iteration 5: Status code doesn't match: expected 200, got 500\n"
            "  iteration 7: Status code doesn't match: expected 200, got 500"
        )
        assert "ids" not in cls.global_context
        assert "load" not in cls.global_context
        assert cls.last_shown_exchange_is_failed
        assert cls.last_request is not None
        assert cls.last_request.url.path == "/item/2"

    def test_latency_violated_with_failures_within_the_ratio(self, monkeypatch):
        """Every violated threshold listed, the tolerated failures after them.
        The ratio holds, so the report shows the last completed iteration."""
        clock = [0.0]

        def respond(request: httpx.Request) -> httpx.Response:
            clock[0] += 0.020
            return self._failing(1)(request)

        monkeypatch.setattr(carrier_module, "time", SimpleNamespace(perf_counter=lambda: clock[0], monotonic=time.monotonic, sleep=time.sleep))
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run(self._foreach(4, max_concurrency=1, thresholds={"min_success_ratio": 0.5, "max_p95_ms": 15, "min_rps": 100}), respond, carrier=cls)
        assert str(excinfo.value) == (
            "2 parallel thresholds not met:\n"
            "  1. max_p95_ms: 20 ms, above the limit 15 ms\n"
            "  2. min_rps: 37.5 passed iterations/s, below the limit 100\n"
            "Failed iteration:\n"
            "  iteration 1: Status code doesn't match: expected 200, got 500"
        )
        assert not cls.last_shown_exchange_is_failed

    def test_a_ratio_of_one_is_as_without_one(self):
        """The first failure cancels the rest and fails the stage: one worker,
        so iteration 1's failure is read before 2 starts."""
        sent: list[str] = []
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception, match=r"^Parallel execution failed at iteration 1: Status code doesn't match: expected 200, got 500$"):
            self._run(self._foreach(5, max_concurrency=1, thresholds={"min_success_ratio": 1}), self._failing(1, sent=sent), carrier=cls)
        assert sent == ["/item/0", "/item/1"]
        stats = cls.last_parallel_stats
        assert stats is not None
        # Ended at an iteration: no threshold is checked.
        assert (stats.passed, stats.failed, stats.cancelled, stats.checks) == (1, 1, 3, ())

    @pytest.mark.parametrize(
        ("collect", "ids"),
        [
            # What validate says the stage saves is there for a later stage to
            # read: null, as no iteration saved it...
            pytest.param(False, None, id="merged"),
            # ...or null in each iteration's place.
            pytest.param(True, [None, None, None], id="collected"),
        ],
    )
    def test_a_ratio_of_zero_passes_whatever_fails(self, collect, ids):
        cls = self._run(self._foreach(3, collect_saves=collect, thresholds={"min_success_ratio": 0}, stats_as="load"), self._failing(0, 1, 2))
        assert cls.global_context["ids"] == ids
        load = cls.global_context["load"]
        assert load == {
            "iterations": 3,
            "passed": 0,
            "failed": 3,
            "success_ratio": 0.0,
            "wall_ms": pytest.approx(load["wall_ms"]),
            "rps": 0.0,
            # The failed iterations completed: only a cancelled one did not.
            "completed_rps": pytest.approx(3000 / load["wall_ms"]),
            **dict.fromkeys(("min_ms", "mean_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms")),
        }

    @pytest.mark.parametrize(
        ("count", "thresholds", "fails"),
        [
            # Nothing passed, and the stage passes: its report still shows an exchange.
            pytest.param(3, {"min_success_ratio": 0}, None, id="none-passed-stage-passes"),
            # The ratio is met, a latency is not, and nothing passed to show.
            pytest.param(
                3,
                {"min_success_ratio": 0, "max_p95_ms": 500},
                r"^Parallel threshold not met: max_p95_ms: not measured, no iteration passed \(limit 500 ms\)\n",
                id="none-passed-latency-not-met",
            ),
            # Too few passed: a failure is shown, not the passed iteration 3.
            pytest.param(
                4,
                {"min_success_ratio": 0.9},
                r"^Parallel threshold not met: min_success_ratio: 0\.25 \(1 of 4 iterations passed\), below the limit 0\.9\n",
                id="too-few-passed",
            ),
        ],
    )
    def test_the_report_shows_the_first_failure_that_sent_a_request(self, count, thresholds, fails):
        """Iteration n fetches ``/item/<10 // n>``: iteration 0's URL does not
        render, so it sent nothing to show, and iteration 1's ``/item/10`` is
        the first failure that did; 2's ``/item/5`` fails too, 3's passes."""
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception, match=fails) if fails is not None else nullcontext():
            self._run(self._foreach(count, thresholds=thresholds), self._failing(10, 5), carrier=cls, request={"url": "http://mock/item/{{ 10 // n }}"})
        assert cls.last_shown_exchange_is_failed
        assert cls.last_request is not None
        assert cls.last_request.url.path == "/item/10"

    def test_one_iteration_runs_inline_and_counts_as_one(self):
        """A repeat of 1 runs inline, and its failure is run on after too."""
        cls = self._run({"repeat": 1, "thresholds": {"min_success_ratio": 0}}, self._failing(0), carrier=_make_carrier_subclass(global_context=ChainMap({"n": 0})))
        stats = cls.last_parallel_stats
        assert stats is not None
        assert (stats.iterations, stats.passed, stats.failed) == (1, 0, 1)

    def test_one_iteration_that_failed_is_too_few(self):
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run({"repeat": 1, "thresholds": {"min_success_ratio": 0.5}}, self._failing(0), carrier=_make_carrier_subclass(global_context=ChainMap({"n": 0})))
        assert str(excinfo.value) == (
            "Parallel threshold not met: min_success_ratio: 0 (0 of 1 iterations passed), below the limit 0.5\n"
            "Failed iteration:\n"
            "  iteration 0: Status code doesn't match: expected 200, got 500"
        )

    def test_a_user_functions_skip_still_ends_the_stage(self):
        """A pytest outcome is no failure to run on after: it ends the stage
        at once, as without thresholds, and the summary counts it."""

        def maybe_skip(n):
            if n == 1:
                pytest.skip("not this one")
            return n

        cls = _make_carrier_subclass()
        with pytest.raises(pytest.skip.Exception, match="^not this one$"):
            self._run(
                self._foreach(3, max_concurrency=1, thresholds={"min_success_ratio": 0.1}),
                request={"url": "http://mock/item/{{ maybe_skip(n) }}"},
                carrier=cls,
                fixtures={"maybe_skip": maybe_skip},
            )
        stats = cls.last_parallel_stats
        assert stats is not None
        assert (stats.passed, stats.skipped, stats.cancelled) == (1, 1, 1)

    def test_an_error_on_exit_is_never_tolerated(self):
        """What an iteration's exits did must be heard of: it fails the stage
        at that iteration, cancelling the rest, whatever the ratio. The
        failures tolerated before are listed after it: the summary counts
        them, and nothing else would say what they were."""

        @contextmanager
        def rollback(n):
            yield n
            if n == 2:
                raise RuntimeError("rollback failed")

        sent: list[str] = []
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run(
                self._foreach(5, max_concurrency=1, thresholds={"min_success_ratio": 0}),
                self._failing(0, 1, sent=sent),
                request={"url": "http://mock/item/{{ rollback(n) }}"},
                fixtures={"rollback": rollback},
            )
        assert str(excinfo.value) == (
            "Parallel execution failed at iteration 2: Exiting the context manager from fixture 'rollback' failed: RuntimeError: rollback failed\n"
            "2 failed iterations tolerated by min_success_ratio:\n"
            "  iteration 0: Status code doesn't match: expected 200, got 500\n"
            "  iteration 1: Status code doesn't match: expected 200, got 500"
        )
        assert sent == ["/item/0", "/item/1", "/item/2"]

    def test_a_failure_read_after_the_stage_ended_is_tolerated_too(self, monkeypatch):
        """Iteration 0's answer is held until iteration 1's error on exit has
        ended the stage and its thread has shut the pool down: iteration 0's
        own failure is taken in once the loop is left, and it is listed and
        recorded as tolerated all the same, not dropped as a straggler's. What
        an iteration's own failure counts as does not depend on when the
        stage's thread reads it. Released by the shutdown, never by a clock."""
        shut_down = threading.Event()

        class Executor(carrier_module.ThreadPoolExecutor):
            def shutdown(self, wait=True, *, cancel_futures=False):
                shut_down.set()
                super().shutdown(wait=wait, cancel_futures=cancel_futures)

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/item/0":
                assert shut_down.wait(timeout=5)
                return httpx.Response(500)
            return httpx.Response(200, json={"id": "id-1"})

        @contextmanager
        def rollback(n):
            yield n
            if n == 1:
                raise RuntimeError("rollback failed")

        monkeypatch.setattr(carrier_module, "ThreadPoolExecutor", Executor)
        cls = _make_carrier_subclass(record_all_exchanges=True)
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run(
                self._foreach(2, max_concurrency=2, thresholds={"min_success_ratio": 0}),
                respond,
                request={"url": "http://mock/item/{{ rollback(n) }}"},
                carrier=cls,
                fixtures={"rollback": rollback},
            )
        assert str(excinfo.value) == (
            "Parallel execution failed at iteration 1: Exiting the context manager from fixture 'rollback' failed: RuntimeError: rollback failed\n"
            "Failed iteration tolerated by min_success_ratio:\n"
            "  iteration 0: Status code doesn't match: expected 200, got 500"
        )
        assert sorted(request.url.path for request, _response, _started in cls.last_exchanges) == ["/item/0", "/item/1"]

    @pytest.mark.parametrize("ending", ["exit-error", "skip"])
    def test_tolerated_failures_reach_the_har_however_the_stage_ends(self, ending):
        """Iteration 0 fails and is tolerated, then iteration 1 ends the stage
        at once: its context manager raising on exit, or a user function
        skipping it. Iteration 0's request went on the wire all the same, so
        the HAR file records it, as it does where the stage runs to its end
        (`test_every_exchange_is_recorded_for_the_har`)."""

        @contextmanager
        def rollback(n):
            yield n
            if n == 1:
                raise RuntimeError("rollback failed")

        def maybe_skip(n):
            if n == 1:
                pytest.skip("not this one")
            return n

        cls = _make_carrier_subclass(record_all_exchanges=True)
        with pytest.raises(pytest.fail.Exception if ending == "exit-error" else pytest.skip.Exception):
            self._run(
                self._foreach(4, max_concurrency=1, thresholds={"min_success_ratio": 0}),
                self._failing(0),
                request={"url": "http://mock/item/{{ end(n) }}"},
                carrier=cls,
                fixtures={"end": rollback if ending == "exit-error" else maybe_skip},
            )
        # A skip in the request's template sends nothing for iteration 1.
        assert sorted(request.url.path for request, _response, _started in cls.last_exchanges) == (["/item/0", "/item/1"] if ending == "exit-error" else ["/item/0"])
        stats = cls.last_parallel_stats
        assert stats is not None
        assert (stats.failed, stats.skipped) == ((2, 0) if ending == "exit-error" else (1, 1))

    @pytest.mark.parametrize("ratio", [pytest.param(0.5, id="passes"), pytest.param(0.9, id="fails")])
    def test_every_exchange_is_recorded_for_the_har(self, ratio):
        cls = _make_carrier_subclass(record_all_exchanges=True)
        try:
            self._run(self._foreach(4, thresholds={"min_success_ratio": ratio}), self._failing(1, 2), carrier=cls)
        except pytest.fail.Exception:
            assert ratio == 0.9
        assert sorted(request.url.path for request, _response, _started in cls.last_exchanges) == [f"/item/{n}" for n in range(4)]

    def test_thresholds_render_in_the_stage_scope(self):
        """Against the stage's substitutions and the context, as the rest of
        the parallel config is."""
        cls = _make_carrier_subclass(global_context=ChainMap({"ratio": 0.5}))
        cls = self._run(
            self._foreach(4, thresholds={"min_success_ratio": "{{ ratio }}", "max_p99_ms": "{{ budget * 1000 }}"}),
            self._failing(0, 3),
            carrier=cls,
            substitutions=[{"vars": {"budget": 60}}],
        )
        stats = cls.last_parallel_stats
        assert stats is not None
        assert [(check.name, check.limit, check.met) for check in stats.checks] == [("min_success_ratio", 0.5, True), ("max_p99_ms", 60000, True)]

    @pytest.mark.parametrize(
        ("thresholds", "value", "message"),
        [
            pytest.param(
                {"max_p95_ms": "{{ limit }}"},
                None,
                r"^'parallel\.thresholds\.max_p95_ms' was declared as '\{\{ limit \}\}' but rendered to None, which would silently disable it$",
                id="none",
            ),
            pytest.param({"max_p95_ms": "{{ limit }}"}, "{{ x }}", r"^parallel\.thresholds\.max_p95_ms must be a positive number, got str$", id="template-text"),
            pytest.param(
                {"min_success_ratio": "{{ limit }}"},
                "{{ x }}",
                r"^parallel\.thresholds\.min_success_ratio must be a number from 0 to 1, got str$",
                id="ratio-template-text",
            ),
            pytest.param(
                {"min_success_ratio": "{{ limit }}"},
                1.5,
                r"(?s)validation errors? for ParallelForeachConfig\nthresholds\.min_success_ratio\.constrained-float\n  Input should be less than or equal to 1",
                id="ratio-above-one",
            ),
            pytest.param(
                {"min_rps": "{{ limit }}"},
                True,
                r"validation error for ParallelForeachConfig\nthresholds\.min_rps\n  Value error, A threshold is a number or a template, got true",
                id="bool",
            ),
        ],
    )
    def test_unusable_threshold_fails_before_any_request(self, thresholds, value, message):
        sent: list[str] = []
        cls = _make_carrier_subclass(global_context=ChainMap({"limit": value}))
        with pytest.raises(pytest.fail.Exception, match=message):
            self._run(self._foreach(2, thresholds=thresholds), self._failing(sent=sent), carrier=cls)
        assert sent == []
        assert cls.last_parallel_stats is None

    def test_foreach_parameter_is_out_of_scope(self):
        """Every iteration is held to one limit, resolved before any exists,
        as the validator's HTTPCHAIN003 at ``stages[i].parallel`` says."""
        with pytest.raises(pytest.fail.Exception, match=r"Undefined variable in expression .*'n' is not defined"):
            self._run(self._foreach(2, thresholds={"max_p95_ms": "{{ n + 100 }}"}))

    def test_stats_saved_for_the_stages_after(self):
        cls = self._run(self._foreach(3, stats_as="load"))
        load = cls.global_context["load"]
        stats = cls.last_parallel_stats
        assert stats is not None
        assert load == stats.saved()
        assert (load["iterations"], load["passed"], load["failed"], load["success_ratio"]) == (3, 3, 0, 1.0)
        assert walk("{{ load.p95_ms == load['p95_ms'] }}", cls.global_context) is True

    # A save only a user function makes: no step declares its name.
    _FUNCTION_SAVES = ({"verify": {"status": 200}}, {"save": {"user_functions": ["tests.unit.response_steps_test_helpers:saves_item_id"]}})

    def test_stats_replace_a_name_only_a_user_function_saved(self):
        """Saved after the response steps' saves, they replace one of the
        same name: the validator's HTTPCHAIN040 warns where a step declares
        it, and the stage where it cannot see it, a name only a user
        function's save returned. Once, whichever iterations returned it."""
        replaced = r"^parallel\.stats_as 'item_id' is also a name the stage's response saves: the stats replace what it saved \(HTTPCHAIN040\)$"
        with pytest.warns(ScenarioValidationWarning, match=replaced) as caught:
            cls = self._run(self._foreach(2, stats_as="item_id"), response=self._FUNCTION_SAVES)
        assert len([warning for warning in caught if "HTTPCHAIN040" in str(warning.message)]) == 1
        assert cls.global_context["item_id"]["passed"] == 2

    def test_stats_replacing_a_declared_save_warn_only_at_collection(self):
        """The jmespath save declares ``ids``, which HTTPCHAIN040 reports at
        collection: warned at runtime too, one collision would warn twice."""
        with warnings.catch_warnings():
            warnings.simplefilter("error", ScenarioValidationWarning)
            cls = self._run(self._foreach(2, stats_as="ids"))
        assert cls.global_context["ids"]["passed"] == 2

    def test_stats_replacing_a_save_fails_the_stage_when_promoted(self):
        cls = _make_carrier_subclass()
        with warnings.catch_warnings():
            warnings.simplefilter("error", ScenarioValidationWarning)
            with pytest.raises(pytest.fail.Exception, match=r"HTTPCHAIN040"):
                self._run(self._foreach(2, stats_as="item_id"), response=self._FUNCTION_SAVES, carrier=cls)
        assert "item_id" not in cls.global_context


# A response of the mock job the retry tests poll: pending until its
# `done_at`-th request, done from then on.
def _job(done_at: int) -> Callable[[int, httpx.Request], httpx.Response]:
    def respond(n: int, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "done" if n >= done_at else "pending", "n": n})

    return respond


# What waits for a job to be done: a check that the attempt starts from a
# context without the saves of the attempts before it, the save of the
# response's number, the check that fails while the job is pending.
_POLL = [
    {"verify": {"expressions": ["{{ not exists('n') }}"]}},
    {"save": {"jmespath": {"n": "n"}}},
    {"verify": {"jmespath": {"status": "done"}}},
]


class TestRetry:
    """A stage's ``retry``: after an attempt that fails in a way its ``on``
    names and another attempt may change, a wait of the backoff schedule and
    another attempt, which renders the request anew and runs every response
    step in a fresh context, until one passes or none is left. The waits are
    recorded, not waited (`_waits`), but where cancellation is the subject.
    The schedule itself is pinned in test_stage_settings.py (TestRetryPolicy)."""

    @staticmethod
    def _waits(monkeypatch) -> list[float]:
        """The waits before each retry, recorded instead of waited."""
        waited: list[float] = []

        def wait(seconds: float, cancel: threading.Event | None) -> bool:
            waited.append(seconds)
            return True

        monkeypatch.setattr(carrier_module, "_wait_to_retry", wait)
        return waited

    @staticmethod
    def _run(
        stage_fields: dict, respond: Callable[[int, httpx.Request], httpx.Response], carrier: type[Carrier] | None = None, fixtures: dict | None = None
    ) -> tuple[type[Carrier], list[httpx.Request]]:
        """Run a stage GETting ``http://mock/job`` unless ``stage_fields`` say
        otherwise, answered by ``respond(n, request)`` for the n-th request,
        on ``carrier`` (a fresh one by default). The requests sent come back
        with the carrier, whether the stage passed or not: read them in a
        ``finally``, or from a stage that passed."""
        sent: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return respond(len(sent), request)

        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/job"}, **stage_fields})
        with _answered(handler, carrier=carrier) as carrier:
            carrier.execute_stage(stage, fixtures or {})
        return carrier, sent

    def test_polls_with_a_slice(self, monkeypatch):
        """The message of a check that fails is written at each attempt."""
        self._waits(monkeypatch)
        response = [{"verify": {"jmespath": {"jobs[:1].state": ["done"]}}}]
        _cls, sent = self._run({"retry": {"attempts": 3}, "response": response}, lambda n, request: httpx.Response(200, json={"jobs": [{"state": "done" if n == 3 else "queued"}]}))
        assert len(sent) == 3

    def test_polls_until_the_response_steps_pass(self, monkeypatch):
        """Each attempt renders its request anew, a uuid4() included, and runs
        every response step in a fresh context: the failed attempts' saves are
        gone, and the stage commits the one that passed."""
        waited = self._waits(monkeypatch)
        cls, sent = self._run(
            {"retry": {"attempts": 5, "delay": 0.5, "backoff": 2}, "request": {"url": "http://mock/job?attempt={{ uuid4() }}"}, "response": _POLL},
            _job(done_at=3),
        )
        assert len(sent) == 3
        assert len({request.url.params["attempt"] for request in sent}) == 3
        assert waited == [0.5, 1.0]
        assert cls.global_context["n"] == 3
        # The report shows the attempt that passed, and says which it is.
        assert (cls.last_response.json(), cls.last_shown_attempt) == ({"status": "done", "n": 3}, (3, 5))

    def test_first_attempt_passing_waits_for_nothing(self, monkeypatch):
        waited = self._waits(monkeypatch)
        cls, sent = self._run({"retry": {"attempts": 5}, "response": _POLL}, _job(done_at=1))
        assert (len(sent), waited, cls.last_shown_attempt) == (1, [], None)

    def test_last_attempt_failing_fails_the_stage(self, monkeypatch):
        """With its failure, counting the attempts, and committing nothing."""
        self._waits(monkeypatch)
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception, match=r"""^JMESPath 'status' doesn't match: expected "done", got "pending" \(after 3 attempts\)$"""):
            self._run({"retry": {"attempts": 3}, "response": _POLL}, _job(done_at=4), carrier=cls)
        assert "n" not in cls.global_context
        assert (cls.last_response.json()["n"], cls.last_shown_attempt, cls.last_shown_exchange_is_failed) == (3, (3, 3), True)

    @staticmethod
    def _raise(error: Exception) -> Callable[[int, httpx.Request], httpx.Response]:
        """Raise ``error`` for the first request, and answer the next with a done job."""

        def respond(n: int, request: httpx.Request) -> httpx.Response:
            if n == 1:
                raise error
            return _job(done_at=1)(n, request)

        return respond

    @staticmethod
    def _answer(first: httpx.Response) -> Callable[[int, httpx.Request], httpx.Response]:
        """Answer the first request with ``first``, and the next with a done job."""
        return lambda n, request: first if n == 1 else _job(done_at=1)(n, request)

    # The response steps each row fails on its first attempt.
    _STATUS = [{"verify": {"status": 200}}]
    _SAVE = [{"save": {"jmespath": {"status": "status"}}}]
    _TEXT = httpx.Response(200, text="<html>Queued</html>")
    _PENDING = httpx.Response(200, json={"status": "pending"})
    _HELPERS = "tests.unit.response_steps_test_helpers"

    @pytest.mark.parametrize(
        ("on", "respond", "response"),
        [
            pytest.param("verify", _answer(httpx.Response(503)), _STATUS, id="verify"),
            pytest.param(["save"], _answer(_TEXT), _SAVE, id="save-body-not-json"),
            # One kind of several.
            pytest.param(["verify", "save"], _answer(_TEXT), _SAVE, id="save-of-several"),
            pytest.param("request", _raise(httpx.ConnectError("refused")), _STATUS, id="connection-refused"),
            pytest.param("request", _raise(httpx.ReadTimeout("slow")), _STATUS, id="timeout"),
            pytest.param("request", _raise(httpx.ReadError("reset")), _STATUS, id="connection-broken-off"),
            pytest.param("request", _raise(httpx.RemoteProtocolError("Server disconnected without sending a response.")), _STATUS, id="server-disconnected"),
            # A function saying "not yet" with the step's own failure.
            pytest.param("verify", _answer(_PENDING), [{"verify": {"user_functions": [f"{_HELPERS}:done_or_not_yet"]}}], id="verify-function-raised-verification-error"),
            pytest.param("save", _answer(_PENDING), [{"save": {"user_functions": [f"{_HELPERS}:result_or_not_yet"]}}], id="save-function-raised-save-error"),
        ],
    )
    def test_retried(self, monkeypatch, on, respond, response):
        """A failure of a kind ``on`` names: the second attempt passes."""
        self._waits(monkeypatch)
        _cls, sent = self._run({"retry": {"attempts": 3, "on": on}, "response": response}, respond)
        assert len(sent) == 2

    @pytest.mark.parametrize(
        ("on", "respond", "response", "message"),
        [
            # A kind `on` does not name.
            pytest.param("save", _answer(httpx.Response(503)), _STATUS, r"^Status code doesn't match: expected 200, got 503$", id="verify-not-named"),
            pytest.param("verify", _answer(_TEXT), _SAVE, r"^Cannot extract variables, response is not valid JSON", id="save-not-named"),
            pytest.param(["verify", "save"], _raise(httpx.ConnectError("refused")), _STATUS, r"^HTTP connection error: refused$", id="request-not-named"),
            # A request error the next attempt would repeat, `on: request` or not.
            pytest.param(
                "request", _raise(httpx.LocalProtocolError("Illegal header value")), _STATUS, r"^HTTP request failed: Illegal header value$", id="request-refused-by-httpx"
            ),
            pytest.param("request", _raise(httpx.TooManyRedirects("Exceeded maximum allowed redirects.")), _STATUS, r"^HTTP request failed: Exceeded", id="too-many-redirects"),
            # What auth code raised, httpx running it inside the request.
            pytest.param("request", _raise(RuntimeError("token service down")), _STATUS, r"^Unexpected error during HTTP request: token service down$", id="auth-code-raised"),
        ],
    )
    def test_not_retried(self, monkeypatch, on, respond, response, message):
        waited = self._waits(monkeypatch)
        sent: list[httpx.Request] = []

        def counted(n: int, request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return respond(n, request)

        with pytest.raises(pytest.fail.Exception, match=message):
            self._run({"retry": {"attempts": 3, "on": on}, "response": response}, counted)
        assert (len(sent), waited) == (1, [])

    @pytest.mark.parametrize(
        ("stage_fields", "requests", "message"),
        [
            # The scenario's own templates fail every attempt alike.
            pytest.param({"request": {"url": "http://mock/{{ missing }}"}}, 0, "'missing' is not defined", id="request-template"),
            pytest.param({"request": {"url": "http://mock/job", "timeout": "{{ gone }}"}}, 0, r"^'request\.timeout' was declared as", id="request-rendered-to-none"),
            pytest.param(
                {"response": [{"verify": {"status": 200, "expressions": ["{{ missing > 1 }}"]}}]},
                1,
                r"^2 verification checks failed:\n  1\. Status code doesn't match: expected 200, got 503\n  2\. .*'missing' is not defined",
                id="verify-value-among-check-failures",
            ),
            pytest.param({"response": [{"verify": {"status": "{{ gone }}"}}]}, 1, r"^'verify\.status' was declared as", id="verify-rendered-to-none"),
            pytest.param(
                {"response": [{"save": {"jmespath": {"x": "{{ gone }}"}}}]},
                1,
                r"^'save\.jmespath\.x' was declared as '{{ gone }}' but rendered to a value that is not valid there \(None\):\n2 validation errors for JMESPathSave\njmespath\.x",
                id="save-rendered-invalid",
            ),
            pytest.param(
                {"response": [{"save": {"regex": {"x": {"pattern": "(a)", "group": "{{ gone }}"}}}}]}, 1, r"^'save\.regex\.x\.group' was declared as", id="save-rendered-to-none"
            ),
            pytest.param({"response": [{"save": {"jmespath": {"x": "{{ missing }}"}}}]}, 1, "'missing' is not defined", id="save-template"),
            pytest.param(
                {"response": [{"save": {"substitutions": [{"vars": {"x": "{{ missing }}"}}]}}]},
                1,
                "^Error processing substitutions: .*'missing' is not defined",
                id="save-substitution",
            ),
            # Rendered to template text, which its check cannot take.
            pytest.param({"response": [{"verify": {"status": "{{ template_text }}"}}]}, 1, r"^verify\.status must resolve to a status code", id="verify-rendered-template-text"),
            pytest.param(
                {"response": [{"save": {"regex": {"x": "{{ template_text }}"}}}]},
                1,
                r"^Error saving variable x: pattern must resolve to a regular expression",
                id="save-rendered-template-text",
            ),
            # A user function that crashed, or cannot be called, fails every
            # attempt alike: `validate --deep` reports the latter (HTTPCHAIN022).
            pytest.param({"response": [{"verify": {"user_functions": [f"{_HELPERS}:raises"]}}]}, 1, r"^Error calling user function .*: boom$", id="verify-function-crashed"),
            pytest.param({"response": [{"save": {"user_functions": [f"{_HELPERS}:raises"]}}]}, 1, r"^Error calling user function .*: boom$", id="save-function-crashed"),
            pytest.param(
                {"response": [{"verify": {"user_functions": [f"{_HELPERS}:is_done_typo"]}}]},
                1,
                r"^Error calling user function .*: Function 'is_done_typo' not found",
                id="verify-function-not-found",
            ),
            pytest.param(
                {"response": [{"save": {"user_functions": ["no_such_module_xyz:extract"]}}]},
                1,
                r"^Error calling user function .*: Failed to import module 'no_such_module_xyz'",
                id="save-module-not-importable",
            ),
            # The body schema cannot be read: `validate --deep` reports it (HTTPCHAIN020).
            pytest.param(
                {"response": [{"verify": {"body": {"schema": "no_such_schema.json"}}}]}, 1, r"^Error reading body schema file '.*no_such_schema\.json'", id="schema-file-missing"
            ),
            # A pytest outcome ends the stage wherever it is raised.
            pytest.param({"response": [{"verify": {"user_functions": [f"{_HELPERS}:fails"]}}]}, 1, "^custom check failed$", id="function-called-fail"),
        ],
    )
    def test_never_retried(self, monkeypatch, stage_fields, requests, message):
        waited = self._waits(monkeypatch)
        sent: list[httpx.Request] = []

        def respond(n: int, request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(503, json={})

        carrier = _make_carrier_subclass(global_context=ChainMap({"gone": None, "template_text": "{{ ( }}"}))
        with pytest.raises(pytest.fail.Exception, match=message) as excinfo:
            self._run({"retry": {"attempts": 3}, **stage_fields}, respond, carrier=carrier)
        assert "attempts)" not in str(excinfo.value)
        assert (len(sent), waited) == (requests, [])

    def test_skip_is_never_retried(self, monkeypatch):
        waited = self._waits(monkeypatch)
        with pytest.raises(pytest.skip.Exception):
            self._run({"retry": {"attempts": 3}, "response": [{"verify": {"user_functions": ["tests.unit.response_steps_test_helpers:skips"]}}]}, _job(done_at=1))
        assert waited == []

    def test_rate_limit_exhausted_is_not_retryable(self):
        """Another attempt would wait as long again for a slot. A minute's
        window: the slot taken stays taken, however slowly the test runs."""
        limiter = Limiter(Rate(1, Duration.MINUTE))
        try:
            assert limiter.try_acquire("api", blocking=False)
            with pytest.raises(RequestError, match="Rate limit exceeded") as excinfo:
                Carrier._execute_single_iteration(make_stage(), ChainMap(), {}, limiter=limiter, max_rate_limit_delay=0.05)
            assert excinfo.value.retryable is False
        finally:
            limiter.close()

    @pytest.mark.parametrize(
        ("function", "outcome", "message"),
        [
            pytest.param("fails_once_done", pytest.fail.Exception, r"^job vanished \(after 2 attempts\)$", id="fail"),
            # No failure: the reason is the function's, as it wrote it.
            pytest.param("skips_once_done", pytest.skip.Exception, r"^job moved elsewhere$", id="skip"),
            pytest.param("xfails_once_done", pytest.xfail.Exception, r"^known bug$", id="xfail"),
        ],
    )
    @pytest.mark.parametrize(("record_all", "recorded"), [pytest.param(True, [1, 2], id="har"), pytest.param(False, [2], id="no-har")])
    def test_user_function_ending_a_later_attempt(self, monkeypatch, function, outcome, message, record_all, recorded):
        """A function's pytest.fail(), skip() or xfail() on a later attempt
        ends the stage there, never retried, as on the first attempt. Every
        attempt's request went on the wire, and the HAR has them all: they
        were dropped, with the stage's only exchanges on the outcome's way out."""
        waited = self._waits(monkeypatch)
        cls = _make_carrier_subclass(record_all_exchanges=record_all)
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception), match=message) as excinfo:
            self._run({"retry": {"attempts": 5}, "response": [{"verify": {"user_functions": [f"{self._HELPERS}:{function}"]}}]}, _job(done_at=2), carrier=cls)
        assert excinfo.type is outcome
        assert len(waited) == 1
        assert [response.json()["n"] for _request, response, _started in cls.last_exchanges] == recorded

    def test_user_function_ending_a_later_attempt_then_an_exit_error(self, monkeypatch):
        """What the iteration's attempts entered raising on exit fails it
        after the outcome, which keeps its attempts' exchanges and count."""
        self._waits(monkeypatch)

        @contextmanager
        def lease():
            yield "l"
            raise RuntimeError("release failed")

        cls = _make_carrier_subclass(record_all_exchanges=True)
        exit_error = "Exiting the context manager from fixture 'lease' failed: RuntimeError: release failed"
        with pytest.raises(pytest.fail.Exception, match=rf"^job vanished \(after 2 attempts\)\n{re.escape(exit_error)}\n{re.escape(exit_error)}$"):
            self._run(
                {
                    "retry": {"attempts": 5},
                    "request": {"url": "http://mock/job?lease={{ lease() }}"},
                    "response": [{"verify": {"user_functions": [f"{self._HELPERS}:fails_once_done"]}}],
                },
                _job(done_at=2),
                carrier=cls,
                fixtures={"lease": lease},
            )
        assert [response.json()["n"] for _request, response, _started in cls.last_exchanges] == [1, 2]

    def test_user_function_ending_the_only_attempt_is_recorded(self):
        """Without retry too: the request the outcome answered is in the HAR."""
        cls = _make_carrier_subclass(record_all_exchanges=True)
        with pytest.raises(pytest.skip.Exception, match="^not on this server$"):
            self._run({"response": [{"verify": {"user_functions": [f"{self._HELPERS}:skips"]}}]}, _job(done_at=1), carrier=cls)
        assert [response.json()["n"] for _request, response, _started in cls.last_exchanges] == [1]

    def test_later_attempt_failing_otherwise_ends_the_iteration(self, monkeypatch):
        """A template failing on the second attempt ends the iteration there,
        a stage failure that counts the attempts made."""
        self._waits(monkeypatch)
        calls: list[int] = []

        def token() -> str:
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError("token expired")
            return "t"

        with pytest.raises(pytest.fail.Exception, match=r"token expired.* \(after 2 attempts\)$"):
            self._run(
                {"retry": {"attempts": 5}, "request": {"url": "http://mock/job?token={{ token() }}"}, "response": self._STATUS},
                lambda n, request: httpx.Response(503),
                fixtures={"token": token},
            )
        assert len(calls) == 2

    @pytest.mark.parametrize(
        ("message", "noted"),
        [
            pytest.param("Status code doesn't match: expected 200, got 503", "Status code doesn't match: expected 200, got 503 (after 3 attempts)", id="one-line"),
            # Before the colon of a count of failures, on the line a parallel stage's failure quotes.
            pytest.param("2 verification checks failed:\n  1. a\n  2. b", "2 verification checks failed (after 3 attempts):\n  1. a\n  2. b", id="several-failures"),
            pytest.param(
                "Body does not match schema: 'id' is required\n\nFailed validating",
                "Body does not match schema: 'id' is required (after 3 attempts)\n\nFailed validating",
                id="multi-line",
            ),
        ],
    )
    def test_after_attempts_message(self, message, noted):
        error = VerificationError(message)
        earlier = ((httpx.Request("GET", "http://mock/job"), None, None),)
        assert carrier_module._after_attempts(error, 3, earlier) is error
        assert (str(error), error.attempt, error.earlier_exchanges) == (noted, 3, earlier)

    def test_after_attempts_of_a_template_error(self):
        """Only a stage failure carries the attempt and the earlier exchanges."""
        cause = TemplatesError("'token' is not defined")
        error = carrier_module._after_attempts(cause, 2, ())
        assert (type(error), str(error), error.__cause__, error.attempt) == (StageExecutionError, "'token' is not defined (after 2 attempts)", cause, 2)

    def test_parallel_iterations_retry_each_on_its_own(self, monkeypatch):
        """Iteration i's job is done at its i-th attempt; a job never done
        fails its iteration once its attempts are spent, and the stage."""
        self._waits(monkeypatch)
        attempts: dict[str, int] = {}
        lock = threading.Lock()

        def respond(n: int, request: httpx.Request) -> httpx.Response:
            job = request.url.path.rsplit("/", 1)[-1]
            with lock:
                attempts[job] = attempts.get(job, 0) + 1
                done = job != "never" and attempts[job] >= int(job)
            return httpx.Response(200, json={"status": "done" if done else "pending"})

        stage_fields = {"retry": {"attempts": 3}, "request": {"url": "http://mock/job/{{ job }}"}, "response": [{"verify": {"jmespath": {"status": "done"}}}]}
        self._run({**stage_fields, "parallel": {"foreach": [{"individual": {"job": ["1", "2", "3"]}}], "max_concurrency": 3}}, respond)
        assert attempts == {"1": 1, "2": 2, "3": 3}

        attempts.clear()
        cls = _make_carrier_subclass()
        failed = r"""^Parallel execution failed at iteration 1: JMESPath 'status' doesn't match: expected "done", got "pending" \(after 3 attempts\)$"""
        with pytest.raises(pytest.fail.Exception, match=failed):
            self._run({**stage_fields, "parallel": {"foreach": [{"individual": {"job": ["1", "never"]}}], "max_concurrency": 2}}, respond, carrier=cls)
        assert attempts == {"1": 1, "never": 3}
        assert cls.last_shown_attempt == (3, 3)

    def test_wait_ends_when_cancelled(self):
        cancel = threading.Event()
        threading.Timer(0.05, cancel.set).start()
        start = time.monotonic()
        assert carrier_module._wait_to_retry(30, cancel) is False
        assert time.monotonic() - start < 5
        # Not cancelled: the wait runs its course.
        assert carrier_module._wait_to_retry(0.01, threading.Event()) is True
        assert carrier_module._wait_to_retry(0.01, None) is True

    @pytest.mark.parametrize(
        ("record_all", "har_paths"),
        [
            # Iteration 1's attempt went on the wire before it was cancelled,
            # so the HAR has it, ahead of the one that failed the stage.
            pytest.param(True, ["/job/1", "/job/0"], id="har"),
            pytest.param(False, ["/job/0"], id="no-har"),
        ],
    )
    def test_another_iteration_failing_interrupts_the_wait(self, monkeypatch, record_all, har_paths):
        """Iteration 1 waits 30 seconds to retry; iteration 0, answered only
        once that wait began, fails the stage, which cancels the wait: the
        stage fails at once with iteration 0's failure, not 30 seconds later.
        What iteration 1 sent before it was cancelled was dropped from the
        HAR with its failure."""
        waiting = threading.Event()
        interrupted: list[bool] = []
        wait = carrier_module._wait_to_retry

        def recorded(seconds: float, cancel: threading.Event | None) -> bool:
            waiting.set()
            done = wait(seconds, cancel)
            interrupted.append(not done)
            return done

        monkeypatch.setattr(carrier_module, "_wait_to_retry", recorded)

        def respond(n: int, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/job/0":
                assert waiting.wait(timeout=5)
                return httpx.Response(500, json={})
            return httpx.Response(200, text="<html>Queued</html>")

        cls = _make_carrier_subclass(record_all_exchanges=record_all)
        start = time.monotonic()
        with pytest.raises(pytest.fail.Exception, match=r"^Parallel execution failed at iteration 0: Status code doesn't match: expected 200, got 500$"):
            self._run(
                {
                    "parallel": {"foreach": [{"individual": {"n": [0, 1]}}], "max_concurrency": 2},
                    # A 500 is not retried, a body that is no JSON is.
                    "retry": {"attempts": 3, "delay": 30, "on": "save"},
                    "request": {"url": "http://mock/job/{{ n }}"},
                    "response": [{"verify": {"status": 200}}, {"save": {"jmespath": {"status": "status"}}}],
                },
                respond,
                carrier=cls,
            )
        assert time.monotonic() - start < 5
        assert interrupted == [True]
        assert [request.url.path for request, _response, _started in cls.last_exchanges] == har_paths

    @pytest.mark.parametrize(
        ("parallel", "retry", "slots"),
        [
            # A single iteration's only attempt needs no limiter...
            pytest.param({"repeat": 1, "calls_per_sec": 100}, None, 0, id="one-attempt"),
            # ...but when retried, each attempt takes a slot, the first too.
            pytest.param({"repeat": 1, "calls_per_sec": 100}, {"attempts": 3}, 3, id="one-iteration-retried"),
            pytest.param({"foreach": [{"individual": {"n": [0, 1]}}], "calls_per_sec": 100}, {"attempts": 3}, 6, id="each-iteration-retried"),
        ],
    )
    def test_each_attempt_takes_a_rate_limit_slot(self, monkeypatch, parallel, retry, slots):
        """Each iteration's job is done at its third attempt."""
        self._waits(monkeypatch)
        taken: list[int] = []
        attempts: dict[str, int] = {}
        lock = threading.Lock()

        def acquire(limiter: Limiter, timeout: float, cancel: threading.Event | None) -> bool:
            taken.append(1)
            return True

        def respond(n: int, request: httpx.Request) -> httpx.Response:
            with lock:
                attempts[request.url.path] = attempts.get(request.url.path, 0) + 1
                return httpx.Response(200 if attempts[request.url.path] == 3 else 503)

        cls = _make_carrier_subclass(_acquire_rate_slot=staticmethod(acquire))
        stage_fields = {"parallel": parallel, "request": {"url": "http://mock/job/{{ get('n', 0) }}"}, "response": self._STATUS}
        if retry is None:
            with pytest.raises(pytest.fail.Exception):
                self._run(stage_fields, respond, carrier=cls)
        else:
            self._run({**stage_fields, "retry": retry}, respond, carrier=cls)
        assert len(taken) == slots

    def test_context_managers_are_exited_when_the_iteration_ends(self, monkeypatch):
        """Each attempt that calls a factory fixture enters what it returns;
        all are exited once the last attempt is done, last entered first, not
        attempt by attempt."""
        self._waits(monkeypatch)
        events: list[str] = []

        @contextmanager
        def lease(n):
            events.append(f"enter {n}")
            yield n
            events.append(f"exit {n}")

        def respond(n: int, request: httpx.Request) -> httpx.Response:
            events.append(f"send {n}")
            return httpx.Response(200 if n == 3 else 503)

        leases = iter(range(1, 10))
        self._run(
            {"retry": {"attempts": 3}, "request": {"url": "http://mock/job?lease={{ lease(next_lease()) }}"}, "response": self._STATUS},
            respond,
            fixtures={"lease": lease, "next_lease": lambda: next(leases)},
        )
        assert events == ["enter 1", "send 1", "enter 2", "send 2", "enter 3", "send 3", "exit 3", "exit 2", "exit 1"]

    @pytest.mark.parametrize(("record_all", "recorded"), [(True, [1, 2, 3]), (False, [3])])
    def test_every_attempt_is_recorded_for_the_har(self, monkeypatch, record_all, recorded):
        """Real traffic, each attempt's: kept only when the HAR records every
        exchange, the last attempt's alone otherwise, as for any stage."""
        self._waits(monkeypatch)
        cls, _sent = self._run({"retry": {"attempts": 5}, "response": _POLL}, _job(done_at=3), carrier=_make_carrier_subclass(record_all_exchanges=record_all))
        assert [response.json()["n"] for _request, response, _started in cls.last_exchanges] == recorded

    @pytest.mark.parametrize(("record_all", "recorded"), [(True, [1, 2]), (False, [2])])
    def test_every_attempt_of_a_failed_stage_is_recorded(self, monkeypatch, record_all, recorded):
        self._waits(monkeypatch)
        cls = _make_carrier_subclass(record_all_exchanges=record_all)
        with pytest.raises(pytest.fail.Exception):
            self._run({"retry": {"attempts": 2}, "response": _POLL}, _job(done_at=3), carrier=cls)
        assert [response.json()["n"] for _request, response, _started in cls.last_exchanges] == recorded

    def test_settings_render_in_the_stage_scope(self, monkeypatch):
        """Against the stage's own substitutions, as the parallel config is."""
        waited = self._waits(monkeypatch)
        with pytest.raises(pytest.fail.Exception, match=r"\(after 3 attempts\)$"):
            self._run(
                {"substitutions": [{"vars": {"tries": 3, "pause": 0.25}}], "retry": {"attempts": "{{ tries }}", "delay": "{{ pause }}"}, "response": self._STATUS},
                lambda n, request: httpx.Response(503),
            )
        assert waited == [0.25, 0.25]

    @pytest.mark.parametrize(
        ("retry", "message"),
        [
            # Template text, which the template branch takes as it is.
            pytest.param({"attempts": "{{ value }}"}, r"^retry\.attempts must be a positive number, got str$", id="attempts-template-text"),
            pytest.param({"attempts": 2, "delay": "{{ value }}"}, r"^retry\.delay must be a number of seconds, 0 or more, got str$", id="delay-template-text"),
            pytest.param({"attempts": 2, "backoff": "{{ value }}"}, r"^retry\.backoff must be a number, 1 or more, got str$", id="backoff-template-text"),
            pytest.param({"attempts": 2, "max_delay": "{{ value }}"}, r"^retry\.max_delay must be a number of seconds, 0 or more, got str$", id="max-delay-template-text"),
        ],
    )
    def test_unusable_setting_fails_before_any_request(self, retry, message):
        sent: list[httpx.Request] = []
        carrier = _make_carrier_subclass(global_context=ChainMap({"value": "{{ x }}"}))
        with pytest.raises(pytest.fail.Exception, match=message):
            self._run({"retry": retry}, lambda n, request: sent.append(request) or httpx.Response(200), carrier=carrier)
        assert sent == []

    @pytest.mark.parametrize(
        ("retry", "value", "message"),
        [
            # An optional setting read as never declared: no cap at all.
            pytest.param(
                {"attempts": 2, "max_delay": "{{ value }}"},
                None,
                r"^'retry\.max_delay' was declared as '\{\{ value \}\}' but rendered to None, which would silently disable it$",
                id="max-delay-none",
            ),
            # Invalid there anyway: refused with the template named.
            pytest.param({"attempts": "{{ value }}"}, None, r"^'retry\.attempts' was declared as '\{\{ value \}\}' but rendered to None$", id="attempts-none"),
            pytest.param({"attempts": "{{ value }}"}, 0, r"validation errors? for RetryConfig\nattempts", id="attempts-zero"),
            # A flag where a number belongs: read as 1, it would attempt once
            # and fail on the first failure as if retry were not there.
            pytest.param(
                {"attempts": "{{ value }}"},
                True,
                r"validation error for RetryConfig\nattempts\n  Value error, A retry setting is a number or a template, got true",
                id="attempts-bool",
            ),
            pytest.param(
                {"attempts": 2, "delay": "{{ value }}"},
                False,
                r"validation error for RetryConfig\ndelay\n  Value error, A retry setting is a number or a template, got false",
                id="delay-bool",
            ),
            pytest.param({"attempts": 2, "backoff": "{{ value }}"}, 0.5, r"validation errors? for RetryConfig\nbackoff", id="backoff-below-one"),
            pytest.param(
                {"attempts": 2, "max_delay": "{{ value }}"},
                math.inf,
                r"validation errors? for RetryConfig\nmax_delay\.constrained-float\n  Input should be a finite number",
                id="max-delay-infinite",
            ),
        ],
    )
    def test_rendered_setting_the_stage_cannot_use(self, retry, value, message):
        sent: list[httpx.Request] = []
        with pytest.raises(pytest.fail.Exception, match=message):
            self._run({"retry": retry}, lambda n, request: sent.append(request) or httpx.Response(200), carrier=_make_carrier_subclass(global_context=ChainMap({"value": value})))
        assert sent == []

    def test_foreach_parameter_is_out_of_scope(self):
        """One schedule for the whole stage, decided before its iterations
        exist, as the validator's HTTPCHAIN003 at ``stages[i].retry`` says."""
        with pytest.raises(pytest.fail.Exception, match=r"'n' is not defined"):
            self._run({"parallel": {"foreach": [{"individual": {"n": [1, 2]}}]}, "retry": {"attempts": "{{ n }}"}}, lambda n, request: httpx.Response(200))


# What iteration 1's context manager raises on exit in the parallel stages of
# `TestContextManagerFixtureCleanup` (a straggler's, or a cancelled one's), as the stage reports it.
_ITERATION_1_EXIT_ERROR = "Iteration 1: Exiting the context manager from fixture 'a' failed: RuntimeError: commit of 1 rejected"

# How the parallel stages of `TestContextManagerFixtureCleanup` fail when iteration 0 gets a 500.
_ITERATION_0_FAILED = "Parallel execution failed at iteration 0: Status code doesn't match: expected 200, got 500"

# Both orders the stage's thread can read a straggler's outcome in: after that
# of the iteration that ended the stage, or before it, while that one's exits
# still run (`TestContextManagerFixtureCleanup._run_with_a_straggler`).
_EITHER_READ_ORDER = pytest.mark.parametrize("straggler_read_first", [False, True], ids=["straggler-read-last", "straggler-read-first"])


class _UnprintableError(Exception):
    """An exception whose ``__str__`` raises in turn."""

    def __str__(self):
        raise RuntimeError("cannot describe this error")


def _wait_until(condition: Callable[[], bool], timeout: float = 5) -> None:
    """Poll ``condition`` until it holds, giving up after ``timeout`` seconds
    so that a broken ordering fails its test's assertions instead of hanging."""
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)


class TestContextManagerFixtureCleanup:
    """A factory fixture's context manager is entered on use and exited when
    the iteration that entered it ends, in the thread that ran it (one entered
    outside an iteration, when the stage ends), however it ends, and before the
    stage commits its saves: pytest tears the stage's fixtures down right after
    the stage, and such a context manager is typically built on them. They were
    exited only at class teardown, after pytest had already torn those fixtures
    down, and an error on exit was only logged (the stage and the run stayed
    green)."""

    @staticmethod
    def _resource(events: list[str], tag: str, exit_error: BaseException | None = None):
        """A factory fixture returning a context manager that records its
        enter and exit, raising ``exit_error`` on exit."""

        @contextmanager
        def resource():
            events.append(f"enter {tag}")
            yield tag
            events.append(f"exit {tag}")
            if exit_error is not None:
                raise exit_error

        return resource

    @staticmethod
    def _run(fixtures: dict, status: int = 200, carrier: type[Carrier] | None = None, **stage_fields) -> type[Carrier]:
        """Run one stage requesting ``/{{ a() }}/{{ b() }}`` from a mock server
        answering ``status``, on ``carrier`` (a fresh one by default); the stage verifies a 200."""
        fields = {"name": "s", "request": {"url": "http://mock/{{ a() }}/{{ b() }}"}, "response": [{"verify": {"status": 200}}], **stage_fields}
        with _answered(lambda request: httpx.Response(status), carrier=carrier) as cls:
            cls.execute_stage(Stage.model_validate(fields), fixtures)
        return cls

    def test_exited_last_first_when_the_stage_passes(self):
        events: list[str] = []
        cls = self._run({"a": self._resource(events, "a"), "b": self._resource(events, "b")})
        assert events == ["enter a", "enter b", "exit b", "exit a"]
        assert cls.active_context_managers == []

    def test_exited_when_the_stage_fails(self):
        events: list[str] = []
        with pytest.raises(pytest.fail.Exception, match=r"^Status code doesn't match: expected 200, got 500$"):
            self._run({"a": self._resource(events, "a"), "b": self._resource(events, "b")}, status=500)
        assert events == ["enter a", "enter b", "exit b", "exit a"]

    @pytest.mark.parametrize(
        ("status", "exit_error", "message"),
        [
            pytest.param(200, RuntimeError("rollback failed"), "Exiting the context manager from fixture 'b' failed: RuntimeError: rollback failed", id="stage-passed"),
            # The stage's own failure stays the primary error.
            pytest.param(
                500,
                RuntimeError("rollback failed"),
                "Status code doesn't match: expected 200, got 500\nExiting the context manager from fixture 'b' failed: RuntimeError: rollback failed",
                id="stage-failed",
            ),
            # An exit's pytest.fail() is a BaseException, which the class
            # teardown's cleanup did not catch: it escaped as a teardown error
            # of its own, and ``a``, entered first, was never exited.
            pytest.param(
                500,
                pytest.fail.Exception("b exit says no"),
                "Status code doesn't match: expected 200, got 500\nExiting the context manager from fixture 'b' failed: Failed: b exit says no",
                id="pytest-fail-on-exit",
            ),
            # Formatting the error raised too, and escaped the loop of exits:
            # ``a`` was never exited, and the stage ended in that raw error.
            pytest.param(
                200,
                _UnprintableError(),
                "Exiting the context manager from fixture 'b' failed: _UnprintableError: <exception str() failed>",
                id="unprintable-error-on-exit",
            ),
        ],
    )
    def test_error_on_exit_fails_the_stage(self, status, exit_error, message):
        """``b`` raises on exit, and ``a``, entered first, is exited after it
        all the same. The request went on the wire whatever the exit did, so
        the stage's failure still shows its exchange, in the report and the HAR."""
        events: list[str] = []
        cls = _make_carrier_subclass(record_all_exchanges=True)
        with pytest.raises(pytest.fail.Exception) as excinfo:
            self._run({"a": self._resource(events, "a"), "b": self._resource(events, "b", exit_error)}, status=status, carrier=cls)
        assert str(excinfo.value) == message
        assert events == ["enter a", "enter b", "exit b", "exit a"]
        assert [(str(request.url), response.status_code) for request, response, _ in cls.last_exchanges] == [("http://mock/a/b", status)]
        assert cls.last_shown_exchange_is_failed

    @pytest.mark.parametrize(
        "stage_fields",
        [
            pytest.param({"request": {"url": "http://mock/{{ a() }}"}}, id="entered-by-the-iteration"),
            pytest.param({"substitutions": [{"vars": {"t": "{{ a() }}"}}], "request": {"url": "http://mock/{{ t }}"}}, id="entered-by-the-stage"),
        ],
    )
    def test_a_stage_failed_on_exit_commits_no_saves(self, stage_fields):
        """Like any failed stage: a cleanup stage guarded by ``exists()`` must
        not find an id whose transaction was never committed. The exit came at
        class teardown, once every stage, the cleanup included, had run with
        the save committed, and its error failed nothing."""
        events: list[str] = []
        stage = Stage.model_validate({"name": "s", "response": [{"save": {"substitutions": [{"vars": {"resource_id": 42}}]}}], **stage_fields})
        with _answered() as cls, pytest.raises(pytest.fail.Exception, match=r"^Exiting the context manager from fixture 'a' failed: RuntimeError: commit rejected$"):
            cls.execute_stage(stage, {"a": self._resource(events, "a", RuntimeError("commit rejected"))})
        assert events == ["enter a", "exit a"]
        assert "resource_id" not in cls.global_context

    def test_an_iteration_exits_before_the_stage(self):
        """What the request entered is exited with its iteration, before what
        the stage's substitutions entered."""
        events: list[str] = []
        self._run(
            {"a": self._resource(events, "a"), "b": self._resource(events, "b")}, substitutions=[{"vars": {"t": "{{ a() }}"}}], request={"url": "http://mock/{{ t }}/{{ b() }}"}
        )
        assert events == ["enter a", "enter b", "exit b", "exit a"]

    def test_each_parallel_iteration_exits_its_own_when_it_ends(self):
        """Not once the whole pool is done, let alone at class teardown, where
        they were exited: holding a transaction or a pooled connection open
        that long blocks the iterations still running."""
        events: list[str] = []
        self._run({"a": self._resource(events, "a"), "b": lambda: "b"}, parallel={"repeat": 3, "max_concurrency": 1})
        assert events == ["enter a", "exit a"] * 3

    def test_a_parallel_iteration_exits_in_its_own_thread(self):
        """A thread-bound context manager (``sqlite3``'s connection) cannot be
        exited from another thread. The pool's iterations were exited at class
        teardown, on pytest's thread, where such an exit raises: the error was
        only logged."""
        threads: list[tuple[int, int]] = []

        class ThreadBound:
            def __enter__(self):
                self.owner = threading.get_ident()
                return "t"

            def __exit__(self, *exc_info):
                threads.append((self.owner, threading.get_ident()))
                if threading.get_ident() != self.owner:
                    raise RuntimeError("exited from another thread")

        self._run({"a": lambda: ThreadBound(), "b": lambda: "b"}, parallel={"repeat": 4, "max_concurrency": 4})
        assert len(threads) == 4
        assert all(owner == exited != threading.get_ident() for owner, exited in threads)

    def _run_with_a_straggler(
        self,
        cls: type[Carrier],
        events: list[str],
        status: int = 200,
        end=None,
        straggler_status: int = 200,
        straggler_end=None,
        straggler_commit_fails: bool = True,
        straggler_read_first: bool = False,
        stage_exit_error: BaseException | None = None,
    ) -> None:
        """Run a parallel stage of two iterations, both in flight at once.
        Iteration 0 gets ``status``, then ends with ``end`` in its response
        steps while iteration 1, the straggler, still waits for its response.
        The straggler then gets ``straggler_status`` and ends with
        ``straggler_end``, and its ``a`` raises on exit if
        ``straggler_commit_fails``. Given ``stage_exit_error``, the stage's
        substitutions enter a context manager raising it on exit.

        The straggler is answered once iteration 0 has ended and begun its
        exits. The stage's thread then reads iteration 0's outcome first, or,
        with ``straggler_read_first``, the straggler's: iteration 0's exits
        wait for it to end, as a slow one (a rollback) would."""
        both_sent = threading.Barrier(2)

        def answer(request):
            both_sent.wait(timeout=5)
            if request.url.path == "/0":
                return httpx.Response(status)
            _wait_until(lambda: "exit 0" in events)
            if not straggler_read_first:
                # Long enough for the stage's thread to take iteration 0's outcome first.
                time.sleep(0.2)
            return httpx.Response(straggler_status)

        @contextmanager
        def a(i):
            events.append(f"enter {i}")
            yield i
            events.append(f"exit {i}")
            if i == 0 and straggler_read_first:
                # Until the straggler has ended, and then long enough for the
                # stage's thread to take its outcome first.
                _wait_until(lambda: "exit 1" in events)
                time.sleep(0.1)
            if i == 1 and straggler_commit_fails:
                raise RuntimeError(f"commit of {i} rejected")

        def b(i):
            ending = end if i == 0 else straggler_end
            if ending is not None:
                ending("given up")
            return True

        fixtures = {"a": a, "b": b}
        stage_fields: dict = {}
        if stage_exit_error is not None:
            fixtures["s"] = self._resource(events, "s", stage_exit_error)
            stage_fields["substitutions"] = [{"vars": {"t": "{{ s() }}"}}]
        stage = Stage.model_validate(
            {
                "name": "s",
                "parallel": {"foreach": [{"individual": {"i": [0, 1]}}], "max_concurrency": 2},
                "request": {"url": "http://mock/{{ i }}?t={{ a(i) }}"},
                "response": [{"verify": {"status": 200}}, {"verify": {"expressions": ["{{ b(i) }}"]}}],
                **stage_fields,
            }
        )
        with _answered(answer, carrier=cls):
            cls.execute_stage(stage, fixtures)

    @pytest.mark.parametrize(
        ("status", "end", "straggler_end", "message"),
        [
            pytest.param(
                500,
                None,
                None,
                f"Parallel execution failed at iteration 0: Status code doesn't match: expected 200, got 500\n{_ITERATION_1_EXIT_ERROR}",
                id="stage-failed",
            ),
            # The straggler's own skip, xfail or pytest.fail() is secondary to
            # the stage's failure, like any failure of its own. Re-raised, it
            # turned the failed stage into a skipped or xfailed one, or
            # replaced its failure.
            *(
                pytest.param(
                    500,
                    None,
                    straggler_end,
                    f"Parallel execution failed at iteration 0: Status code doesn't match: expected 200, got 500\n{_ITERATION_1_EXIT_ERROR}",
                    id=f"stage-failed-straggler-{name}",
                )
                for straggler_end, name in ((pytest.skip, "skipped"), (pytest.xfail, "xfailed"), (pytest.fail, "failed"))
            ),
            # A skip is no failure, so the straggler's error on exit fails the
            # stage, as it does a skipped stage's own.
            pytest.param(200, pytest.skip, None, _ITERATION_1_EXIT_ERROR, id="stage-skipped"),
        ],
    )
    @_EITHER_READ_ORDER
    def test_error_on_exit_of_a_straggler_is_reported(self, status, end, straggler_end, message, straggler_read_first):
        """An iteration still running when another one ends the stage exits its
        own when it ends, and what its exit raises is listed after the stage's
        own failure, labelled with the iteration: a commit that failed is a
        side effect to hear of. Both iterations are exited, the straggler last.

        Read before the stage's failure, while that iteration's exits still
        ran, the straggler failed on exit was taken for the stage's failure,
        and the failure that ended the stage was dropped.

        Both requests went on the wire, so the HAR has both, however the
        straggler ended and whether a failure or a skip ended the stage: the
        straggler's first, the one of the iteration that ended the stage
        last, for the report to show. A straggler that failed, or any
        iteration but the one a skip ended the stage with, was left out."""
        events: list[str] = []
        cls = _make_carrier_subclass(record_all_exchanges=True)
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            self._run_with_a_straggler(cls, events, status=status, end=end, straggler_end=straggler_end, straggler_read_first=straggler_read_first)
        assert excinfo.type is pytest.fail.Exception
        assert str(excinfo.value) == message
        assert sorted(events[:2]) == ["enter 0", "enter 1"]
        assert events[2:] == ["exit 0", "exit 1"]
        assert [str(request.url).removeprefix("http://mock") for request, _, _ in cls.last_exchanges] == ["/1?t=1", "/0?t=0"]

    @pytest.mark.parametrize(
        ("straggler_status", "straggler_end"),
        [
            pytest.param(200, pytest.skip, id="skipped"),
            pytest.param(200, pytest.xfail, id="xfailed"),
            pytest.param(200, pytest.fail, id="failed"),
            pytest.param(404, None, id="failed-verification"),
        ],
    )
    @_EITHER_READ_ORDER
    def test_a_stragglers_own_outcome_is_secondary(self, straggler_status, straggler_end, straggler_read_first):
        """A straggler exiting cleanly, then failing its verification, or
        skipping, xfailing or failing from a user function, leaves the stage's
        failure as it is. Reading it re-raised a skip, an xfail or a
        pytest.fail(), which turned the failed stage into a skipped or xfailed
        one, or replaced its failure message. And read before the stage's
        failure, while the exits of the iteration that failed it still ran
        (a rollback), any such outcome was taken for the stage's, the
        straggler's failed verification included. Its request went on the
        wire, so the HAR has it, where it was left out with the failure."""
        events: list[str] = []
        cls = _make_carrier_subclass(record_all_exchanges=True)
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            self._run_with_a_straggler(
                cls,
                events,
                status=500,
                straggler_status=straggler_status,
                straggler_end=straggler_end,
                straggler_commit_fails=False,
                straggler_read_first=straggler_read_first,
            )
        assert excinfo.type is pytest.fail.Exception
        assert str(excinfo.value) == _ITERATION_0_FAILED
        assert events[2:] == ["exit 0", "exit 1"]
        assert [str(request.url).removeprefix("http://mock") for request, _, _ in cls.last_exchanges] == ["/1?t=1", "/0?t=0"]

    @pytest.mark.parametrize(
        ("status", "exit_error", "end", "raised", "cancelled_on_exit"),
        [
            pytest.param(200, None, None, None, False, id="passed"),
            pytest.param(500, None, None, VerificationError, True, id="failed"),
            pytest.param(200, None, pytest.skip, pytest.skip.Exception, True, id="skipped"),
            pytest.param(200, None, KeyboardInterrupt, KeyboardInterrupt, True, id="interrupted"),
            # Failed by its exit, which is only known once the exits are done.
            pytest.param(200, RuntimeError("commit rejected"), None, StageExecutionError, False, id="error-on-exit"),
        ],
    )
    def test_an_iteration_that_does_not_succeed_cancels_the_pool_itself(self, status, exit_error, end, raised, cancelled_on_exit):
        """Before it ends, and so before the stage's thread learns of it, and,
        when it failed on its own, before its exits: the rest of the pool must
        not go on sending while they run. It claims the pool with its index,
        which makes its outcome the stage's however late it is read."""
        cancel = carrier_module._PoolCancel()
        cancel_on_exit: list[bool] = []

        @contextmanager
        def transaction():
            yield "t"
            cancel_on_exit.append(cancel.is_set())
            if exit_error is not None:
                raise exit_error

        def b():
            if end is KeyboardInterrupt:
                raise KeyboardInterrupt
            if end is not None:
                end("given up")
            return True

        stage = Stage.model_validate(
            {"name": "s", "request": {"url": "http://mock/{{ a() }}"}, "response": [{"verify": {"status": 200}}, {"verify": {"expressions": ["{{ b() }}"]}}]}
        )
        with _answered(lambda request: httpx.Response(status)) as cls:
            local_context = ChainMap(cls._build_stage_fixtures({"a": transaction, "b": b}))
            if raised is None:
                cls._run_iteration(stage, local_context, {}, limiter=None, max_rate_limit_delay=60, cancel=cancel, idx=3)
            else:
                with pytest.raises(raised):
                    cls._run_iteration(stage, local_context, {}, limiter=None, max_rate_limit_delay=60, cancel=cancel, idx=3)
        assert cancel_on_exit == [cancelled_on_exit]
        assert cancel.is_set() is (raised is not None)
        # Another iteration ending now is not the first to have.
        assert cancel.claim(4) is (raised is None)

    def test_a_failing_iteration_cancels_the_others_before_its_exits(self):
        """Its worker cancels the pool as soon as it fails, and the iterations
        cancelled are not the failure reported, though read first. The stage's
        thread cancelled it only once the failure was read, which is when the
        exits are done: while a slow one ran (a rollback), the queued
        iterations went on sending."""
        events: list[str] = []
        sent: list[str] = []
        ended: list[int] = []
        both_sent = threading.Barrier(2)

        def answer(request):
            sent.append(request.url.path)
            both_sent.wait(timeout=5)
            if request.url.path == "/0":
                return httpx.Response(500)
            # Held until iteration 0 has failed and begun its exits: only then
            # does this worker take the queued iterations.
            _wait_until(lambda: "exit 0" in events)
            return httpx.Response(200)

        @contextmanager
        def rollback(i):
            yield i
            events.append(f"exit {i}")
            if i == 0:
                # Slow: until every other iteration has ended, and then long
                # enough for the stage's thread to read their ends first.
                _wait_until(lambda: len(ended) == 9)
                time.sleep(0.1)

        def run_iteration(klass, stage, local_context, iter_vars, **kwargs):
            try:
                return Carrier._run_iteration.__func__(klass, stage, local_context, iter_vars, **kwargs)
            finally:
                if iter_vars["i"] != 0:
                    ended.append(iter_vars["i"])

        stage = Stage.model_validate(
            {
                "name": "s",
                "parallel": {"foreach": [{"individual": {"i": list(range(10))}}], "max_concurrency": 2},
                "request": {"url": "http://mock/{{ i }}?t={{ rollback(i) }}"},
                "response": [{"verify": {"status": 200}}],
            }
        )
        with _answered(answer, _run_iteration=classmethod(run_iteration)) as cls, pytest.raises(pytest.fail.Exception) as excinfo:
            cls.execute_stage(stage, {"rollback": rollback})
        assert str(excinfo.value) == _ITERATION_0_FAILED
        assert sorted(sent) == ["/0", "/1"]

    def test_error_on_exit_of_a_cancelled_iteration_is_reported(self):
        """One cancelled once its request was rendered has entered what the
        render called, and exits it: what that exit raises is listed like a
        straggler's. The cancellation itself is no failure to report, even
        with an exit error, though read before the failure that caused it."""
        events: list[str] = []
        sent: list[str] = []

        def answer(request):
            sent.append(request.url.path)
            # Iteration 1 is rendering: it got past the cancellation check
            # before its request is rendered.
            _wait_until(lambda: "render 1" in events)
            return httpx.Response(500)

        @contextmanager
        def transaction(i):
            events.append(f"enter {i}")
            yield i
            events.append(f"exit {i}")
            if i == 0:
                # Long enough for the stage's thread to read iteration 1 first.
                _wait_until(lambda: "exit 1" in events)
                time.sleep(0.1)
            else:
                raise RuntimeError(f"commit of {i} rejected")

        def a(i):
            if i == 1:
                events.append("render 1")
                # Until iteration 0 has failed, cancelling the pool, and begun its exits.
                _wait_until(lambda: "exit 0" in events)
            return transaction(i)

        stage = Stage.model_validate(
            {
                "name": "s",
                "parallel": {"foreach": [{"individual": {"i": [0, 1]}}], "max_concurrency": 2},
                "request": {"url": "http://mock/{{ i }}?t={{ a(i) }}"},
                "response": [{"verify": {"status": 200}}],
            }
        )
        with _answered(answer) as cls, pytest.raises(pytest.fail.Exception) as excinfo:
            cls.execute_stage(stage, {"a": a})
        assert str(excinfo.value) == f"{_ITERATION_0_FAILED}\n{_ITERATION_1_EXIT_ERROR}"
        assert sent == ["/0"]
        assert events[-2:] == ["enter 1", "exit 1"]

    @pytest.mark.parametrize(
        ("status", "message"),
        [
            pytest.param(
                500,
                [_ITERATION_0_FAILED, "Iteration 0: Exiting the context manager from fixture 'b' failed: RuntimeError: commit of b0 rejected"],
                id="iteration-failed",
            ),
            # Its exits are all it has to report, and the first one opens the message.
            pytest.param(
                200,
                [
                    "Parallel execution failed at iteration 0: Exiting the context manager from fixture 'b' failed: RuntimeError: commit of b0 rejected",
                ],
                id="iteration-passed",
            ),
        ],
    )
    def test_the_failing_iterations_exit_errors_are_labelled(self, status, message):
        """Like a straggler's, with the iteration, so they read apart from the
        stage's own, from what its substitutions entered, which are not."""
        events: list[str] = []

        def answer(request):
            return httpx.Response(status if request.url.path.startswith("/0/") else 200)

        def per_iteration(tag):
            return lambda i: self._resource(events, f"{tag}{i}", RuntimeError(f"commit of {tag}{i} rejected"))()

        stage = Stage.model_validate(
            {
                "name": "s",
                "substitutions": [{"vars": {"t": "{{ s() }}"}}],
                # One at a time: iteration 0 fails the stage, and 1 is cancelled before it starts.
                "parallel": {"foreach": [{"individual": {"i": [0, 1]}}], "max_concurrency": 1},
                "request": {"url": "http://mock/{{ i }}/{{ t }}/{{ a(i) }}/{{ b(i) }}"},
                "response": [{"verify": {"status": 200}}],
            }
        )
        fixtures = {"s": self._resource(events, "s", RuntimeError("commit of s rejected")), "a": per_iteration("a"), "b": per_iteration("b")}
        with _answered(answer) as cls, pytest.raises(pytest.fail.Exception) as excinfo:
            cls.execute_stage(stage, fixtures)
        assert str(excinfo.value).split("\n") == [
            *message,
            "Iteration 0: Exiting the context manager from fixture 'a' failed: RuntimeError: commit of a0 rejected",
            "Exiting the context manager from fixture 's' failed: RuntimeError: commit of s rejected",
        ]
        assert events == ["enter s", "enter a0", "enter b0", "exit b0", "exit a0", "exit s"]

    @pytest.mark.parametrize(
        "by_the_stages_exit",
        [
            pytest.param(False, id="interrupted-by-an-iteration"),
            # What the stage entered outside its iterations calls pytest.exit()
            # on exit. That exit logged its own errors alone, and the
            # straggler's, collected before, were dropped.
            pytest.param(True, id="interrupted-by-the-stages-exit"),
        ],
    )
    @_EITHER_READ_ORDER
    def test_error_on_exit_of_a_straggler_is_logged_on_an_interrupt(self, caplog, by_the_stages_exit, straggler_read_first):
        """No stage failure will carry it then."""
        events: list[str] = []

        def interrupt(reason):
            raise KeyboardInterrupt(reason)

        with pytest.raises(pytest.exit.Exception if by_the_stages_exit else KeyboardInterrupt):
            self._run_with_a_straggler(
                _make_carrier_subclass(),
                events,
                status=500 if by_the_stages_exit else 200,
                end=None if by_the_stages_exit else interrupt,
                straggler_read_first=straggler_read_first,
                stage_exit_error=pytest.exit.Exception("rollback of s failed") if by_the_stages_exit else None,
            )
        assert [event for event in events if event.startswith("exit")] == ["exit 0", "exit 1", *(["exit s"] if by_the_stages_exit else [])]
        assert _ITERATION_1_EXIT_ERROR in caplog.text

    @pytest.mark.parametrize("interrupt", [pytest.exit.Exception, KeyboardInterrupt], ids=["pytest-exit", "keyboard-interrupt"])
    def test_an_interrupt_on_exit_of_a_straggler_stops_the_run(self, interrupt):
        """It is raised once the other stragglers are taken in, a success for
        the HAR, an exit error for the report. pytest.exit()'s is an Exception,
        which was taken for a failure of the straggler's own and dropped: the
        run went on. A KeyboardInterrupt left the stragglers after it untaken."""
        result = IterationResult(saved_context={}, request=httpx.Request("GET", "http://mock/0"), response=httpx.Response(200), started=datetime.now(UTC))
        interrupted: Future[IterationResult] = Future()
        interrupted.set_exception(interrupt("rollback of 1 failed"))
        passed: Future[IterationResult] = Future()
        passed.set_result(result)
        failed_on_exit: Future[IterationResult] = Future()
        failed_on_exit.set_exception(carrier_module._IterationExitError(["Exiting the context manager from fixture 'a' failed: RuntimeError: commit of 2 rejected"]))
        interrupted_too: Future[IterationResult] = Future()
        interrupted_too.set_exception(interrupt("rollback of 3 failed"))
        results: list[IterationResult | None] = [None, None, None, None]
        exit_errors: list[str] = []
        with pytest.raises(interrupt, match="^rollback of 1 failed$"):
            Carrier._fold_in_unread({interrupted: 1, passed: 0, failed_on_exit: 2, interrupted_too: 3}, set(), results, exit_errors)
        assert results == [result, None, None, None]
        assert exit_errors == ["Iteration 2: Exiting the context manager from fixture 'a' failed: RuntimeError: commit of 2 rejected"]

    @pytest.mark.parametrize(
        ("aborted", "stage_fields", "reason"),
        [
            pytest.param(True, {"always_run": "{{ a() == 'never' }}"}, "Flow aborted", id="always-run"),
            # Evaluated after the stage's substitutions, which enter one too.
            pytest.param(False, {"substitutions": [{"vars": {"t": "{{ b() }}"}}], "skip_if": "{{ a() == 'a' }}"}, "skip_if: {{ a() == 'a' }}", id="skip-if"),
        ],
    )
    @pytest.mark.parametrize(
        ("exit_error", "outcome", "message"),
        [
            pytest.param(None, pytest.skip.Exception, None, id="skipped"),
            # A skipped stage has not failed, so the error on exit fails it.
            pytest.param(
                RuntimeError("rollback failed"),
                pytest.fail.Exception,
                "Exiting the context manager from fixture 'a' failed: RuntimeError: rollback failed",
                id="error-on-exit",
            ),
        ],
    )
    def test_exited_when_the_stage_skips(self, aborted, stage_fields, reason, exit_error, outcome, message):
        """An ``always_run`` or ``skip_if`` template can call a factory fixture
        and still skip the stage, which commits no saves either way."""
        events: list[str] = []
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://mock/"}, **stage_fields})
        # Both caught, so a wrong outcome fails this test rather than skipping it.
        with _answered(aborted=aborted) as cls, pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            cls.execute_stage(stage, {"a": self._resource(events, "a", exit_error), "b": self._resource(events, "b")})
        assert excinfo.type is outcome
        assert str(excinfo.value) == (message or reason)
        entered = ["enter b", "enter a", "exit a", "exit b"] if "skip_if" in stage_fields else ["enter a", "exit a"]
        assert events == entered
        assert cls.active_context_managers == []

    @pytest.mark.parametrize(
        "stage_fields",
        [
            pytest.param({}, id="in-the-request"),
            pytest.param({"substitutions": [{"vars": {"t": "{{ a() }}/{{ b() }}"}}], "request": {"url": "http://mock/{{ t }}"}}, id="in-substitutions"),
        ],
    )
    @pytest.mark.parametrize(
        ("end", "exit_error", "outcome", "message"),
        [
            pytest.param(pytest.skip, None, pytest.skip.Exception, "given up", id="skip"),
            pytest.param(pytest.xfail, None, pytest.xfail.Exception, "given up", id="xfail"),
            # An xfail is no failure either, so the error on exit fails the
            # stage. It was only logged, which pytest does not show for an xfail.
            pytest.param(
                pytest.xfail,
                RuntimeError("rollback failed"),
                pytest.fail.Exception,
                "Exiting the context manager from fixture 'a' failed: RuntimeError: rollback failed",
                id="xfail-error-on-exit",
            ),
            pytest.param(
                pytest.fail,
                RuntimeError("rollback failed"),
                pytest.fail.Exception,
                "given up\nExiting the context manager from fixture 'a' failed: RuntimeError: rollback failed",
                id="fail-error-on-exit",
            ),
        ],
    )
    def test_a_user_function_ending_the_stage(self, stage_fields, end, exit_error, outcome, message):
        """``b`` ends the stage with ``pytest.skip/xfail/fail()``, which passes
        through unchanged unless ``a`` raises on exit."""
        events: list[str] = []

        def b():
            end("given up")

        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as excinfo:
            self._run({"a": self._resource(events, "a", exit_error), "b": b}, **stage_fields)
        assert excinfo.type is outcome
        assert str(excinfo.value) == message
        assert events == ["enter a", "exit a"]

    def test_exited_when_the_stage_is_interrupted(self, caplog):
        """An interrupt or a plugin bug propagates as it is; an error on exit
        can then only be logged."""
        events: list[str] = []

        def b():
            raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            self._run({"a": self._resource(events, "a", RuntimeError("rollback failed")), "b": b})
        assert events == ["enter a", "exit a"]
        assert "Exiting the context manager from fixture 'a' failed: RuntimeError: rollback failed" in caplog.text

    def test_an_interrupt_on_exit_is_raised_once_all_are_exited(self, caplog):
        """``a``, entered first, is still exited; its error, which no stage
        failure will carry now, is logged."""
        events: list[str] = []
        with pytest.raises(KeyboardInterrupt):
            self._run({"a": self._resource(events, "a", RuntimeError("rollback failed")), "b": self._resource(events, "b", KeyboardInterrupt())})
        assert events == ["enter a", "enter b", "exit b", "exit a"]
        assert "Exiting the context manager from fixture 'a' failed: RuntimeError: rollback failed" in caplog.text

    @pytest.mark.parametrize("in_the_iterations_context", [False, True], ids=["empty-context", "iteration-context"])
    def test_one_entered_after_its_stage_ended_is_exited_with_the_chain(self, caplog, in_the_iterations_context):
        """By a thread a user function started, which outlived the stage. It
        goes on the stage's list, whose leftovers the chain's end exits, and
        what that exit raises is logged, as no stage is left to fail for it.
        The chain's end only reset the list, and the context manager was never
        exited. From a thread running in a copy of the iteration's context
        (``asyncio.to_thread``, or any thread on a free-threaded build), it
        went on the iteration's list instead, already exited, and was lost."""
        events: list[str] = []
        release = threading.Event()
        threads: list[threading.Thread] = []

        def later(factory):
            def enter():
                release.wait(timeout=5)
                factory()

            thread = threading.Thread(target=contextvars.copy_context().run, args=(enter,)) if in_the_iterations_context else threading.Thread(target=enter)
            thread.start()
            threads.append(thread)
            return "later"

        cls = self._run({"later": later, "t": self._resource(events, "t", RuntimeError("rollback failed"))}, request={"url": "http://mock/{{ later(t) }}"})
        release.set()
        for thread in threads:
            thread.join(timeout=5)
        assert events == ["enter t"]
        cls.teardown_class()
        assert events == ["enter t", "exit t"]
        assert "Exiting the context manager from fixture 't' failed: RuntimeError: rollback failed" in caplog.text


class _Poison:
    def __str__(self):
        raise RuntimeError("boom")


def _circular() -> dict:
    circular: dict = {}
    circular["self"] = circular
    return circular


def test_context_dump_serializes_plain_context():
    assert '"a": 1' in _context_dump({"a": 1})


@pytest.mark.parametrize(
    "context",
    [
        pytest.param(_circular(), id="circular"),
        pytest.param({"a": {(1, 2): 3}}, id="tuple-key"),
        pytest.param({"a": _Poison()}, id="poison-str"),
    ],
)
def test_context_dump_never_raises(context):
    """Dumps feed DEBUG logging only; whatever a user-function save put into
    the context, they must degrade rather than break the stage."""
    assert "unserializable" in _context_dump(context)


class TestRedirectExchangeRecording:
    """Redirect hops from response.history become their own exchanges: with
    HAR recording on, every wire exchange lands in last_exchanges instead of
    only the post-redirect one."""

    @staticmethod
    def _redirect_chain():
        hop_req = httpx.Request("GET", "http://t/a")
        hop = httpx.Response(302, request=hop_req, headers={"location": "http://t/b"})
        final_req = httpx.Request("GET", "http://t/b")
        final = httpx.Response(200, request=final_req, history=[hop])
        return hop_req, hop, final_req, final

    def test_hops_expanded_when_recording_all(self):
        hop_req, hop, final_req, final = self._redirect_chain()
        started = datetime.now(UTC)
        result = IterationResult(saved_context={}, request=final_req, response=final, started=started)

        cls = _make_carrier_subclass(record_all_exchanges=True)
        cls._record_exchanges([result], None, 1)

        # Hops carry the iteration's start (the first hop IS the request sent
        # then) rather than None, which the HAR writer would replace with
        # export time — placing the hop after the response that followed it.
        assert cls.last_exchanges == [(hop_req, hop, started), (final_req, final, started)]
        # The report still shows the final exchange.
        assert cls.last_request is final_req
        assert cls.last_response is final

    def test_only_final_exchange_kept_without_har(self):
        _, _, final_req, final = self._redirect_chain()
        started = datetime.now(UTC)
        result = IterationResult(saved_context={}, request=final_req, response=final, started=started)

        cls = _make_carrier_subclass()
        cls._record_exchanges([result], None, 1)

        assert cls.last_exchanges == [(final_req, final, started)]


class TestParallelCancellation:
    """The iteration pool must be cancellable: without it, an escaping
    exception (KeyboardInterrupt, a plugin bug) reaches the executor exit,
    which runs every queued iteration to completion — an unstoppable load test."""

    def test_unexpected_error_cancels_queued_iterations(self, monkeypatch):
        """One worker: iteration 0 fails with a plugin bug, and the iteration
        the worker takes next, if it gets to one before the stage's thread
        reacts, is held until that thread has shut the pool down. So exactly
        the iterations queued behind it are what the shutdown found, and none
        of them ran: drained instead of cancelled, all 40 would have.

        The hold is released by the shutdown itself, never by a clock: this
        asserted fewer than 20 of the 40 ran, and on a loaded machine the
        worker got through that many before the stage's thread was scheduled."""
        started: list[int] = []
        released: list[bool] = []
        shut_down = threading.Event()

        class Executor(carrier_module.ThreadPoolExecutor):
            def shutdown(self, wait=True, *, cancel_futures=False):
                if wait:
                    # About to join the worker: let the held iteration end,
                    # or a pool drained after all would hang, not fail.
                    shut_down.set()
                super().shutdown(wait=wait, cancel_futures=cancel_futures)
                # After cancelling: released earlier, the worker could take
                # another queued iteration before the shutdown dropped it.
                shut_down.set()

        def fake_iteration(cls, stage, local_context, iter_vars, limiter=None, max_rate_limit_delay=60, cancel=None, exchange_seconds=None):
            started.append(iter_vars["i"])
            if iter_vars["i"] == 0:
                raise RuntimeError("plugin bug")
            released.append(shut_down.wait(timeout=5))
            return IterationResult(saved_context={}, request=httpx.Request("GET", "http://mock/"), response=httpx.Response(200), started=datetime.now(UTC))

        monkeypatch.setattr(carrier_module, "ThreadPoolExecutor", Executor)
        cls = _make_carrier_subclass(_execute_single_iteration=classmethod(fake_iteration))
        config = ParallelRepeatConfig.model_validate({"repeat": 40, "max_concurrency": 1})
        plan = _StagePlan(parallel=config, iterations=[{"i": i} for i in range(40)], collect_saves=False, limits={}, retry=NO_RETRY, rate=rate_settings(config, 40, NO_RETRY))

        with pytest.raises(RuntimeError, match="plugin bug"):
            cls._run_iterations(None, ChainMap(), plan, [])

        # Iteration 1 ran only where the worker took it before the shutdown.
        assert started in ([0], [0, 1])
        assert released == [True] * (len(started) - 1)

    def test_rate_slot_wait_interrupted_by_cancellation(self):
        # A minute's window: the drained bucket stays empty, however slowly
        # the test runs, so only the cancellation can end the wait.
        limiter = Limiter(Rate(1, Duration.MINUTE))
        try:
            assert limiter.try_acquire("api", blocking=False)  # drain the bucket
            cancel = threading.Event()
            cancel.set()
            start = time.monotonic()
            assert Carrier._acquire_rate_slot(limiter, timeout=30, cancel=cancel) is False
            # Far below the 30s timeout: the cancellation interrupted the wait.
            assert time.monotonic() - start < 5
        finally:
            limiter.close()


class TestFailedExchangeShownFlag:
    """A failure that never recorded a request (template error, rate-limit
    timeout) falls back to showing the last COMPLETED exchange, which the
    report must not label as the failing one."""

    @staticmethod
    def _completed_result():
        req = httpx.Request("GET", "http://t/x")
        resp = httpx.Response(200, request=req)
        return IterationResult(saved_context={}, request=req, response=resp, started=datetime.now(UTC)), req

    def test_failure_without_request_info_not_marked_failing(self):
        result, req = self._completed_result()
        cls = _make_carrier_subclass()
        cls._record_exchanges([result], failed=TemplatesError("undefined variable"), attempted=3)

        assert cls.last_shown_exchange_is_failed is False
        assert cls.last_request is req

    def test_failure_with_request_info_marked_failing(self):
        result, _ = self._completed_result()
        failed_req = httpx.Request("GET", "http://t/failed")
        failed_resp = httpx.Response(400, request=failed_req)
        cls = _make_carrier_subclass()
        cls._record_exchanges([result], failed=RequestError("bad", request=failed_req, response=failed_resp), attempted=3)

        assert cls.last_shown_exchange_is_failed is True
        assert cls.last_request is failed_req


class TestParallelStageKeepsOneExchange:
    """Without HAR output a parallel stage keeps the one exchange its report
    shows, whatever the number of its iterations: each drops its response as
    it ends. Kept until the stage ended, they were a body per iteration in
    memory at once. What the report shows is as it was: the exchange of the
    passed iteration of the highest index, whichever ended last."""

    @staticmethod
    def _run(
        parallel: dict, respond: Callable[[httpx.Request], httpx.Response], carrier: type[Carrier] | None = None, fixtures: dict | None = None, **stage_fields
    ) -> type[Carrier]:
        """Run a stage fetching ``/item/{{ n }}`` in parallel from ``respond``,
        on ``carrier`` (a fresh one by default); the stage verifies a 200."""
        fields = {"name": "s", "parallel": parallel, "request": {"url": "http://mock/item/{{ n }}"}, "response": [{"verify": {"status": 200}}], **stage_fields}
        with _answered(respond, carrier=carrier) as carrier:
            carrier.execute_stage(Stage.model_validate(fields), fixtures or {})
        return carrier

    @staticmethod
    def _foreach(count: int, **settings) -> dict:
        return {"foreach": [{"individual": {"n": list(range(count))}}], **settings}

    @staticmethod
    def _item(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"path": request.url.path})

    def test_one_response_is_held_while_the_iterations_run(self):
        """One worker, so the iterations run in order: as the last of 50 is
        answered, the 49 before it have ended, and one of their responses is
        still alive, the one the report would show. Then the stage's is the
        last iteration's, the only one left."""
        responses: list[weakref.ref[httpx.Response]] = []
        alive: list[int] = []

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/item/49":
                # Collected first: a response and its stream refer to each other.
                gc.collect()
                alive.append(sum(response() is not None for response in responses))
            response = self._item(request)
            responses.append(weakref.ref(response))
            return response

        cls = self._run(self._foreach(50, max_concurrency=1), respond)
        assert alive == [1]
        gc.collect()
        assert [response() for response in responses if response() is not None] == [cls.last_response]
        assert [(request, response) for request, response, _started in cls.last_exchanges] == [(cls.last_request, cls.last_response)]
        assert cls.last_response.json() == {"path": "/item/49"}

    def test_the_report_shows_the_highest_iteration_whichever_ends_last(self):
        """Iteration 0 is answered only once iteration 1 has ended, so it is
        the last to end: the exchange kept is iteration 1's all the same."""
        ended = threading.Event()

        def run_iteration(cls, *args, idx: int, **kwargs):
            result = Carrier._run_iteration.__func__(cls, *args, idx=idx, **kwargs)
            if idx == 1:
                ended.set()
            return result

        def respond(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/item/0":
                assert ended.wait(timeout=5)
            return self._item(request)

        cls = self._run(self._foreach(2, max_concurrency=2), respond, carrier=_make_carrier_subclass(_run_iteration=classmethod(run_iteration)))
        assert cls.last_request.url.path == "/item/1"
        assert cls.last_response.json() == {"path": "/item/1"}
        assert [(request, response) for request, response, _started in cls.last_exchanges] == [(cls.last_request, cls.last_response)]
        assert not cls.last_shown_exchange_is_failed

    def test_the_report_numbers_the_attempt_shown(self, monkeypatch):
        """Iteration n passes at its attempt n + 1: the report shows iteration
        1's second attempt, and says which it is."""
        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        attempts: dict[str, int] = {}
        lock = threading.Lock()

        def respond(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            with lock:
                attempts[path] = attempts.get(path, 0) + 1
                attempt = attempts[path]
            return httpx.Response(200 if attempt > int(path.rsplit("/", 1)[-1]) else 503, json={"path": path, "attempt": attempt})

        cls = self._run(self._foreach(2), respond, retry={"attempts": 3})
        assert (cls.last_response.json(), cls.last_shown_attempt) == ({"path": "/item/1", "attempt": 2}, (2, 3))

    def test_a_failure_that_sent_nothing_shows_the_last_passed_iteration(self):
        """Iteration n fetches ``/item/<10 // (2 - n)>``: iteration 2's URL
        does not render, so the stage fails with nothing of its own to show,
        and the report has iteration 1's ``/item/10``, not as the one that failed."""
        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception, match=r"^Parallel execution failed at iteration 2: ZeroDivisionError in expression "):
            self._run(self._foreach(3, max_concurrency=1), self._item, carrier=cls, request={"url": "http://mock/item/{{ 10 // (2 - n) }}"})
        assert cls.last_request.url.path == "/item/10"
        assert [request.url.path for request, _response, _started in cls.last_exchanges] == ["/item/10"]
        assert not cls.last_shown_exchange_is_failed

    def test_an_iteration_its_exit_failed_still_shows_its_exchange(self):
        """Iteration 1's request was answered before its context manager
        raised on exit: the failure carries that exchange for the report."""

        @contextmanager
        def rollback(n):
            yield n
            if n == 1:
                raise RuntimeError("rollback failed")

        cls = _make_carrier_subclass()
        with pytest.raises(pytest.fail.Exception, match=r"^Parallel execution failed at iteration 1: Exiting the context manager from fixture 'rollback' failed: "):
            self._run(self._foreach(3, max_concurrency=1), self._item, carrier=cls, request={"url": "http://mock/item/{{ rollback(n) }}"}, fixtures={"rollback": rollback})
        assert cls.last_request.url.path == "/item/1"
        assert cls.last_response.json() == {"path": "/item/1"}
        assert cls.last_shown_exchange_is_failed


class TestScenarioRerunReset:
    """teardown_class must return the class to fresh_scenario_state and the
    pristine base context, so a rerun plugin's second pass actually re-executes
    the chain instead of replaying stale saves or skipping. A scenario's next
    chain resets the same way, short of its initialization, and each stage
    resets what it reports (fresh_stage_state)."""

    @pytest.fixture
    def executed(self, monkeypatch):
        """A one-stage scenario class after its first pass: it saved `v`."""
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"v": 1}))
        monkeypatch.setattr("pytest_httpchain.carrier.build_client_kwargs", lambda *args, **kwargs: {"transport": transport})
        scenario = Scenario.model_validate(
            {
                "substitutions": [{"vars": {"base": 1}}],
                "stages": [{"name": "s", "request": {"url": "http://mock/ok"}, "response": [{"save": {"jmespath": {"v": "v"}}}]}],
            }
        )
        cls = _make_carrier_subclass(scenario=scenario, _initialized=False)
        cls.execute_stage(scenario.stages[0], {})
        assert cls.global_context["v"] == 1
        yield cls, scenario.stages[0]
        cls.teardown_class()  # closes whichever client the test left open

    def test_teardown_restores_fresh_state(self, executed):
        cls, _ = executed
        client = cls.client
        cls.teardown_class()
        assert client.is_closed
        assert {name: getattr(cls, name) for name in fresh_scenario_state()} == fresh_scenario_state()
        # Saves are gone; the pristine scenario context survives.
        assert dict(cls.global_context) == {"base": 1}

    def test_an_item_set_up_again_starts_as_its_first_attempt_did(self):
        """A rerun plugin sets a failed item up again on the class its first
        attempt left (pytest-rerunfailures: tests/integration/test_rerun.py).
        The abort and the failed initialization of that attempt are undone; what
        an earlier item left before it stands."""
        cls = _make_carrier_subclass()
        start = cls.start_item()
        cls._init_failed = "token service unreachable"
        cls.abort(1)
        cls.restart_item(start)
        assert (cls.aborted, cls.stopped_by, cls._init_failed) == (False, None, None)

        cls.abort(0)
        start = cls.start_item()
        cls._init_failed = "token service unreachable"
        cls.abort(1)
        assert cls.stopped_by == (0, False)
        cls.restart_item(start)
        assert (cls.aborted, cls.stopped_by, cls._init_failed) == (True, (0, False), None)

    @pytest.mark.parametrize("torn_down", [False, True], ids=["class-kept", "class-torn-down"])
    def test_an_item_set_up_again_has_the_saves_and_initialization_it_had(self, executed, monkeypatch, torn_down):
        """An attempt can fail once its stage has saved (a fixture's teardown),
        and the class may be torn down before the next (pytest-retry, or the
        last item failing on teardown): neither its own saves nor a second
        initialization, whose user functions must not run again, is what the
        next one starts from."""
        cls, stage = executed
        start = cls.start_item()
        cls.global_context = cls.global_context.new_child({"v": 2, "own": 1})
        if torn_down:
            cls.teardown_class()

        def initialized_again(*args, **kwargs):
            raise AssertionError("scenario substitutions rendered again")

        monkeypatch.setattr("pytest_httpchain.carrier.process_substitutions", initialized_again)
        cls.restart_item(start)
        assert dict(cls.global_context) == {"base": 1, "v": 1}
        cls._ensure_initialized()
        assert not cls.client.is_closed

    @pytest.mark.parametrize("torn_down", [False, True], ids=["class-kept", "class-torn-down"])
    def test_an_item_set_up_again_has_the_cookies_it_had(self, executed, torn_down):
        """Whether the client is the one the failed attempt changed (a logout
        that answered 503 had its cookie deleted) or one built again."""
        cls, _ = executed
        cls.client.cookies.set("sid", "abc")
        start = cls.start_item()
        cls.client.cookies.clear()
        cls.client.cookies.set("own", "1")
        if torn_down:
            cls.teardown_class()
        for _attempt in range(2):
            cls.restart_item(start)
            cls._ensure_initialized()
            assert dict(cls.client.cookies) == {"sid": "abc"}
            cls.client.cookies.clear()

    def test_an_item_after_one_that_built_no_client_has_the_cookies_too(self, executed):
        """A rerun after a class teardown whose fixtures fail again sends
        nothing, and leaves the cookies for the next item: a cleanup stage."""
        cls, _ = executed
        cls.client.cookies.set("sid", "abc")
        start = cls.start_item()
        cls.teardown_class()
        cls.restart_item(start)
        cleanup = cls.start_item()
        cls.teardown_class()
        cls.restart_item(cleanup)
        cls._ensure_initialized()
        assert dict(cls.client.cookies) == {"sid": "abc"}

    def test_the_first_item_set_up_again_has_no_cookies(self, executed):
        cls, stage = executed
        cls.teardown_class()
        start = cls.start_item()
        cls.execute_stage(stage, {})
        cls.client.cookies.set("own", "1")
        cls.restart_item(start)
        cls._ensure_initialized()
        assert dict(cls.client.cookies) == {}

    def test_the_item_that_initialized_the_scenario_keeps_it_when_set_up_again(self, executed, monkeypatch):
        """Its attempt's saves go, and the initialization it made stays: the
        scenario's user functions have run."""
        cls, stage = executed
        cls.teardown_class()
        start = cls.start_item()
        cls.execute_stage(stage, {})
        cls.global_context.maps[-1]["resolved_once"] = True
        cls.restart_item(start)
        assert (cls._initialized, dict(cls.global_context)) == (True, {"base": 1, "resolved_once": True})

    def test_changing_chain_resets_and_staying_in_it_does_not(self, executed):
        """A parametrized fixture splits a scenario into chains that share one
        class, so class teardown alone would hand the next chain the previous
        one's saves, abort flag and client. Entering a different chain resets
        them; re-entering the current one keeps its state."""
        cls, _ = executed
        client = cls.client
        cls.aborted = True
        cls.begin_chain((("tenant", 0),))  # the chain the first pass ran in
        cls.begin_chain((("tenant", 0),))
        assert (cls.aborted, cls.global_context["v"], client.is_closed) == (True, 1, False)

        cls.begin_chain((("tenant", 1),))
        assert client.is_closed
        assert {name: getattr(cls, name) for name in fresh_chain_state()} == fresh_chain_state()
        assert dict(cls.global_context) == {"base": 1}

    def test_next_chain_keeps_the_scenario_initialization(self, executed, monkeypatch):
        """Entering a chain does not repeat the scenario's initialization: it
        cannot see the param, and its user functions (substitutions, auth) run
        at most once per scenario. The chain gets a client of its own, built
        from the arguments the first chain resolved."""
        cls, stage = executed
        first_client = cls.client
        # Only the first chain's resolution holds this; a second one would not.
        cls.global_context.maps[-1]["resolved_once"] = True

        def re_resolved(*args, **kwargs):
            raise AssertionError("scenario auth and ssl resolved again")

        monkeypatch.setattr("pytest_httpchain.carrier.build_client_kwargs", re_resolved)
        cls.begin_chain((("tenant", 0),))
        cls.begin_chain((("tenant", 1),))
        cls.execute_stage(stage, {})
        assert (cls.global_context["resolved_once"], cls.global_context["v"]) == (True, 1)
        assert cls.client is not first_client
        assert not cls.client.is_closed

    def test_second_pass_reinitializes_and_replays(self, executed):
        cls, stage = executed
        first_client = cls.client
        cls.teardown_class()
        cls.execute_stage(stage, {})
        assert cls.client is not first_client
        assert cls.global_context["v"] == 1

    def test_a_stage_that_skips_before_recording_reports_nothing(self, executed):
        """A stage starts from fresh_stage_state, before anything can skip or
        fail it: one that ends before it records an exchange reports none,
        not the previous stage's, which a reset only per chain left in place."""
        cls, _ = executed
        assert cls.last_request is not None  # the stage before recorded its exchange
        skipped = Stage.model_validate({"name": "skipped", "skip_if": True, "request": {"url": "http://mock/ok"}})
        with pytest.raises(pytest.skip.Exception, match=r"^skip_if: true$"):
            cls.execute_stage(skipped, {})
        assert {name: getattr(cls, name) for name in fresh_stage_state()} == fresh_stage_state()


# A stage before one nobody picked, that may save any value and has not.
NEVER_SAVED = {"name": "create", "skip_if": True, "request": {"url": "http://t.test/"}, "response": [{"save": {"user_functions": ["savers:create"]}}]}


class TestStageAFailureStops:
    """A stage that an earlier one's failure stops, skipped as in a full run."""

    @pytest.mark.parametrize("added", [False, True], ids=["in-the-run", "added-to-the-run"])
    def test_its_skip_names_the_stage_that_failed(self, added):
        """A report lists the skips apart from the failures, and a run may
        hold several aborted scenarios. That the stage which failed was added
        for a picked one is said to the picked one alone, which fails."""
        scenario = Scenario.model_validate({"stages": [{"name": name, "request": {"url": "http://t.test/"}} for name in ("create", "read")]})
        carrier = _make_carrier_subclass(scenario=scenario, entry=StageEntry(added=added))
        carrier.abort(0)
        with pytest.raises(pytest.skip.Exception) as skipped:
            carrier.execute_stage(scenario.stages[1], {})
        assert skipped.value.msg == "Flow aborted: the earlier stage 'create' failed"

    def test_a_later_instance_of_the_stage_that_failed_says_so(self):
        """A parametrized stage's other instances are stopped by their own
        stage: no earlier one failed."""
        scenario = Scenario.model_validate({"stages": [{"name": name, "request": {"url": "http://t.test/"}} for name in ("create", "read")]})
        carrier = _make_carrier_subclass(scenario=scenario)
        carrier.abort(0)
        with pytest.raises(pytest.skip.Exception) as skipped:
            carrier.execute_stage(scenario.stages[0], {})
        assert skipped.value.msg == "Flow aborted: an earlier instance of stage 'create' failed"


class TestNullSaveTraced:
    """A stage that fails over a saved value which is null inside text says
    where the null came from: the stage that saved it, and the save.jmespath
    expression that found nothing. The stage to fix is that one, and the
    message alone names neither."""

    NULL = (
        "Null value in expression '{{ user_id }}': it rendered to None inside text, which would write the word None there; "
        "where it may be null, say what to write instead, as in {{ value or '' }}"
    )
    TRACED = "\nuser_id is null: stage 'find' saved it from save.jmespath 'ident', which matched nothing, or a null"
    # The body has no ``ident``.
    FIND: dict[str, Any] = {"name": "find", "request": {"url": "http://t.test/user"}, "response": [{"save": {"jmespath": {"user_id": "ident"}}}]}
    READ: dict[str, Any] = {"name": "read", "request": {"url": "http://t.test/user/{{ user_id }}"}}

    @staticmethod
    def _failure(*stages: dict[str, Any], fixtures: dict[str, Any] | None = None) -> str:
        """What the last of ``stages`` fails with, given ``fixtures``, once
        the others have run, on a server answering ``{"id": 7}``."""
        scenario = Scenario.model_validate({"stages": list(stages)})
        *earlier, last = scenario.stages
        with _answered(lambda request: httpx.Response(200, json={"id": 7}), scenario=scenario) as carrier:
            for stage in earlier:
                carrier.execute_stage(stage, {})
            with pytest.raises(pytest.fail.Exception) as failed:
                carrier.execute_stage(last, fixtures or {})
        return failed.value.msg or ""

    @pytest.mark.parametrize(
        ("reads", "prefix"),
        [
            pytest.param({}, "", id="url"),
            pytest.param({"request": {"url": "http://t.test/", "headers": {"Authorization": "Bearer {{ user_id }}"}}}, "", id="header"),
            pytest.param({"parallel": {"repeat": 1}}, "Parallel execution failed at iteration 0: ", id="parallel-iteration"),
            pytest.param({"request": {"url": "http://t.test/"}, "parallel": {"foreach": [{"individual": {"n": ["id-{{ user_id }}"]}}]}}, "", id="foreach-values"),
            pytest.param({"request": {"url": "http://t.test/"}, "response": [{"verify": {"body": {"contains": ["id-{{ user_id }}"]}}}]}, "", id="verify-step"),
            pytest.param({"request": {"url": "http://t.test/"}, "response": [{"save": {"jmespath": {"name": "users[{{ user_id }}].name"}}}]}, "", id="save-step"),
        ],
    )
    def test_the_failure_names_the_stage_and_its_expression(self, reads, prefix):
        assert self._failure(self.FIND, self.READ | reads) == prefix + self.NULL + self.TRACED

    @pytest.mark.parametrize(
        ("fields", "fixtures", "prefix"),
        [
            pytest.param({}, {"user_id": None}, "", id="fixture-or-parameter"),
            pytest.param({"substitutions": [{"vars": {"user_id": None}}]}, {}, "", id="stage-substitution"),
            pytest.param({"parallel": {"foreach": [{"individual": {"user_id": [None]}}]}}, {}, "Parallel execution failed at iteration 0: ", id="foreach-parameter"),
        ],
    )
    def test_a_null_of_the_stage_s_own_is_not_the_save_s(self, fields, fixtures, prefix):
        """Each is layered over the saves: the name read is not the one saved."""
        assert self._failure(self.FIND, self.READ | fields, fixtures=fixtures) == prefix + self.NULL

    def test_a_connection_s_params_are_traced_too(self):
        """They render as a stage opens the connection, against the saves."""
        carrier, scenario = TestConnectionStages._carrier([self.FIND, {"name": "open", "connection": {"name": "dev", "open": True}}], params={"peer": "id-{{ user_id }}"})
        assert carrier.client is not None
        carrier.client.close()
        carrier.client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"id": 7})))
        assert TestConnectionStages._run(carrier, scenario) == ["passed", "failed: Stage 'open': connection 'dev' params did not render: " + self.NULL + self.TRACED]

    SAVED_ANOTHER_WAY: dict[str, Any] = {
        "name": "cleared",
        "request": {"url": "http://t.test/user", "auth": False},
        "response": [{"save": {"substitutions": [{"vars": {"user_id": None}}]}}],
    }

    @pytest.mark.parametrize(
        ("between", "fixtures", "traced"),
        [
            pytest.param([], [], TRACED, id="the-save"),
            # Neither is the null `find` saved: a later stage's, and a fixture's, which the auth reads before a save.
            pytest.param([SAVED_ANOTHER_WAY], [], "", id="saved-another-way-since"),
            pytest.param([], ["user_id"], "", id="a-fixture-of-the-name"),
        ],
    )
    def test_the_scenario_s_auth_is_traced_too(self, monkeypatch, between, fixtures, traced):
        """It is built by the first stage that sends it, from a copy of the
        saves it reads (`scoping.shared_context`), and the stages after it
        fail with the login that one could not build: each says where the
        null came from."""
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"id": 7}))
        monkeypatch.setattr("pytest_httpchain.carrier.build_client_kwargs", lambda *args, **kwargs: {"transport": transport})
        find = self.FIND | {"request": {"url": "http://t.test/user", "auth": False}}
        sending = [{"name": "read", "request": {"url": "http://t.test/"}}, {"name": "logout", "always_run": True, "request": {"url": "http://t.test/"}}]
        scenario = Scenario.model_validate({"fixtures": fixtures, "auth": {"bearer": "id-{{ user_id }}"}, "stages": [find, *between, *sending]})
        carrier = create_test_class(scenario, "Traced")
        try:
            outcomes = TestScenarioAuthReadingFixtures._run(carrier, **dict.fromkeys(fixtures))
        finally:
            carrier.teardown_class()
        assert outcomes == {stage.name: None for stage in scenario.stages[:-2]} | {
            name: f"Stage '{name}': the scenario's auth could not be built: " + self.NULL + traced for name in ("read", "logout")
        }

    def test_the_last_stage_to_save_the_name_is_the_one_named(self):
        again = {"name": "again", "request": {"url": "http://t.test/user"}, "response": [{"save": {"jmespath": {"user_id": "data.ident"}}}]}
        traced = "\nuser_id is null: stage 'again' saved it from save.jmespath 'data.ident', which matched nothing, or a null"
        assert self._failure(self.FIND, again, self.READ) == self.NULL + traced

    def test_a_null_saved_another_way_since_is_not_traced(self):
        cleared = {"name": "cleared", "request": {"url": "http://t.test/user"}, "response": [{"save": {"substitutions": [{"vars": {"user_id": None}}]}}]}
        assert self._failure(self.FIND, cleared, self.READ) == self.NULL

    def test_a_null_the_same_stage_saved_another_way_is_not_traced(self):
        """The null is read from the layer of a stage on record, for another
        name's expression: the line would name a save.jmespath that never
        saved this one."""
        both = [{"save": {"jmespath": {"group_id": "group"}}}, {"save": {"substitutions": [{"vars": {"user_id": None}}]}}]
        assert self._failure(self.FIND | {"response": both}, self.READ) == self.NULL

    def test_the_record_ends_with_its_chain(self):
        """It describes the chain's saves, and goes as they do
        (`fresh_chain_state`): the next chain's are another param's."""
        scenario = Scenario.model_validate({"stages": [self.FIND]})
        with _answered(lambda request: httpx.Response(200, json={"id": 7}), scenario=scenario) as carrier:
            carrier.execute_stage(scenario.stages[0], {})
            assert [(saved.stage, saved.paths) for saved in carrier._null_saves] == [("find", {"user_id": "ident"})]
            carrier._end_chain()
        assert carrier._null_saves == ()

    def test_a_null_no_iteration_saved_is_not_traced(self):
        """A stage that tolerates every iteration failing commits the names
        it saves as null (`_merged_saves`): no expression found that."""
        tolerant = {"parallel": {"repeat": 1, "thresholds": {"min_success_ratio": 0}}, "response": [{"verify": {"status": 201}}, *self.FIND["response"]]}
        assert self._failure(self.FIND | tolerant, self.READ) == self.NULL

    def test_a_save_a_rerun_undid_is_not_traced(self):
        """A rerun plugin's next attempt starts without what the item saved
        (`Carrier.restart_item`): a null of that name is then another's, here
        the scenario's own variable."""
        scenario = Scenario.model_validate({"stages": [self.FIND, self.READ]})
        with _answered(lambda request: httpx.Response(200, json={"id": 7}), scenario=scenario, global_context=ChainMap({"user_id": None})) as carrier:
            start = carrier.start_item()
            carrier.execute_stage(scenario.stages[0], {})
            carrier.restart_item(start)
            with pytest.raises(pytest.fail.Exception) as failed:
                carrier.execute_stage(scenario.stages[1], {})
        assert failed.value.msg == self.NULL

    def test_the_record_goes_with_a_save_a_rerun_undid(self, monkeypatch):
        """The scenario's first item committed its saves, and failed after (a
        fixture's teardown): its next attempt starts from none
        (`Carrier.restart_item`), and from no record of them, as the chain's
        end leaves none."""
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"id": 7}))
        monkeypatch.setattr("pytest_httpchain.carrier.build_client_kwargs", lambda *args, **kwargs: {"transport": transport})
        scenario = Scenario.model_validate({"stages": [self.FIND]})
        carrier = _make_carrier_subclass(scenario=scenario, _initialized=False)
        start = carrier.start_item()
        carrier.execute_stage(scenario.stages[0], {})
        try:
            assert [saved.stage for saved in carrier._null_saves] == ["find"]
            carrier.restart_item(start)
            assert (dict(carrier.global_context), carrier._null_saves) == ({}, ())
        finally:
            carrier.teardown_class()

    @pytest.mark.parametrize("torn_down", [False, True], ids=["class-kept", "class-torn-down"])
    def test_a_rerun_of_the_reading_stage_is_traced_too(self, torn_down):
        """A rerun plugin's next attempt has the null the earlier stage saved
        (`Carrier.restart_item`), and is told where it came from as the first
        one was: the last attempt's failure is the one reported. pytest-retry
        tears the class down between the attempts, which drops the chain's
        state."""
        scenario = Scenario.model_validate({"stages": [self.FIND, self.READ]})
        failures = []
        with _answered(lambda request: httpx.Response(200, json={"id": 7}), scenario=scenario) as carrier:
            carrier.execute_stage(scenario.stages[0], {})
            start = carrier.start_item()
            for _ in range(2):
                with pytest.raises(pytest.fail.Exception) as failed:
                    carrier.execute_stage(scenario.stages[1], {})
                failures.append(failed.value.msg)
                if torn_down:
                    carrier.teardown_class()
                carrier.restart_item(start)
        assert failures == [self.NULL + self.TRACED] * 2

    @pytest.mark.parametrize(
        ("response", "saves", "paths"),
        [
            pytest.param([{"save": {"jmespath": {"a": "x.a", "b": "x.b"}}}], {"a": None, "b": 1}, {"a": "x.a"}, id="the-null-ones"),
            pytest.param([{"save": {"jmespath": {"a": "x.a"}}}, {"save": {"jmespath": {"a": "y.a"}}}], {"a": None}, {"a": "y.a"}, id="its-last-expression"),
            pytest.param([{"save": {"substitutions": [{"vars": {"a": None}}]}}, {"save": {"jmespath": {"a": "x.a"}}}], {"a": None}, {"a": "x.a"}, id="saved-another-way-before"),
            # The step that ran last saved the null.
            pytest.param([{"save": {"jmespath": {"a": "x.a"}}}, {"save": {"substitutions": [{"vars": {"a": None}}]}}], {"a": None}, {}, id="saved-another-way-after"),
            # What a function's save returns has no names until it runs.
            pytest.param(
                [{"save": {"jmespath": {"a": "x.a"}}}, {"save": {"user_functions": ["tests.unit.response_steps_test_helpers:saves_item_id"]}}],
                {"a": None},
                {},
                id="a-function-saves-after",
            ),
            # A list of every iteration's, with `collect_saves`.
            pytest.param([{"save": {"jmespath": {"a": "x.a"}}}], {"a": [None, None]}, {}, id="collected"),
        ],
    )
    def test_the_expressions_a_stage_s_nulls_came_from(self, response, saves, paths):
        stage = Stage.model_validate({"name": "s", "request": {"url": "http://t.test/"}, "response": response})
        assert _null_paths(stage, saves) == paths


class TestUnpickedStage:
    """A stage nobody picked, that reads a value never saved."""

    @staticmethod
    def _run(respond: Callable[[httpx.Request], httpx.Response] = lambda request: httpx.Response(200), fixtures: dict[str, Any] | None = None, **fields: Any) -> str:
        """How it ends after `NEVER_SAVED`, as text: a skip raised in a test skips the test."""
        delete = {"name": "delete", "always_run": True, "request": {"url": "http://t.test/{{ gone }}"}, **fields}
        scenario = Scenario.model_validate({"stages": [NEVER_SAVED, delete]})
        with (
            _answered(respond, scenario=scenario, entry=StageEntry(added=True, skips_unsaved=True)) as carrier,
            pytest.raises((pytest.skip.Exception, pytest.fail.Exception)) as ended,
        ):
            carrier.execute_stage(scenario.stages[1], fixtures or {})
        return f"{type(ended.value).__name__}: {ended.value.msg}"

    def test_is_skipped(self):
        assert self._run() == "Skipped: Cleanup skipped: gone was never saved"

    @pytest.mark.parametrize("rerun", [False, True], ids=["once", "after-a-teardown"])
    @pytest.mark.parametrize(
        ("statuses", "ended"),
        [
            pytest.param([200], pytest.fail.Exception, id="passed"),
            pytest.param([500], pytest.skip.Exception, id="failed"),
            pytest.param([200, 500], pytest.skip.Exception, id="one-instance-failed"),
        ],
    )
    def test_fails_when_every_stage_before_it_passed(self, statuses, ended, rerun):
        """None of them can have been meant to save the value. ``statuses``
        answer the instances of the one there is."""
        create = {
            "name": "create",
            "request": {"url": "http://t.test/"},
            "response": [{"verify": {"status": 200}}, {"save": {"user_functions": ["tests.unit.response_steps_test_helpers:saves_item_id"]}}],
        }
        delete = {"name": "delete", "always_run": True, "request": {"url": "http://t.test/{{ gone }}"}}
        scenario = Scenario.model_validate({"stages": [create, delete]})
        answers = iter(statuses)
        with _answered(lambda request: httpx.Response(next(answers), json={"id": 1}), scenario=scenario, entry=StageEntry(added=True, skips_unsaved=True)) as carrier:
            for status in statuses:
                with nullcontext() if status == 200 else pytest.raises(pytest.fail.Exception):
                    carrier.execute_stage(scenario.stages[0], {})
            if rerun:
                start = carrier.start_item()
                carrier.teardown_class()
                carrier.restart_item(start)
            with pytest.raises((pytest.skip.Exception, pytest.fail.Exception), match="gone") as raised:
                carrier.execute_stage(scenario.stages[1], {})
        assert raised.type is ended

    def test_fails_when_a_context_manager_does_on_exit(self):
        """What it holds was not released."""

        @contextmanager
        def lease():
            yield "x"
            raise RuntimeError("not released")

        ended = self._run(fixtures={"lease": lease}, request={"url": "http://t.test/{{ lease() }}/{{ gone }}"})
        assert ended.startswith("Failed: ")
        assert "Exiting the context manager from fixture 'lease' failed: RuntimeError: not released" in ended

    def test_fails_when_another_iteration_sent_a_request(self):
        """Iteration 1 finds the value missing while iteration 0's request,
        which fails, is on its way: it is answered once iteration 1 has failed
        and begun its exits."""
        sent, failed = threading.Event(), threading.Event()

        def respond(request: httpx.Request) -> httpx.Response:
            sent.set()
            failed.wait(5)
            return httpx.Response(500)

        @contextmanager
        def once_sent():
            yield sent.wait(5)
            failed.set()

        ended = self._run(
            respond,
            {"once_sent": once_sent},
            request={"url": "http://t.test/{{ i == 0 or (once_sent() and gone) }}"},
            parallel={"foreach": [{"individual": {"i": [0, 1]}}]},
            response=[{"verify": {"status": 200}}],
        )
        assert ended.startswith("Failed: Parallel execution failed at iteration 1: ")
        assert "'gone'" in ended


class TestCauseThatLoops:
    """User code can raise an exception that is its own cause (``raise error
    from error``), or two that cause each other. What reads a stage's failure
    along its causes (`_null_name`, `_undefined_name`) reads each once: the
    stage fails with the function's message, where the walk never ended and
    the run hung."""

    FUNCTIONS = pytest.mark.parametrize(
        ("function", "said"),
        [("raises_its_own_cause", "upstream said no"), ("raises_two_causing_each_other", "second")],
        ids=["its-own-cause", "two-causing-each-other"],
    )

    @staticmethod
    def _failure(carrier: type[Carrier], stage: Stage, fixtures: dict[str, Any]) -> str:
        """What ``stage`` fails with. It runs on a thread of its own: a walk
        that never ends then fails the test, and does not hang the suite."""
        failed: list[str] = []

        def run() -> None:
            with pytest.raises(pytest.fail.Exception) as raised:
                carrier.execute_stage(stage, fixtures)
            failed.append(raised.value.msg or "")

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        thread.join(30)
        assert not thread.is_alive(), "the stage never ended"
        return failed[0]

    @FUNCTIONS
    def test_a_response_function_s_failure_fails_the_stage(self, function, said):
        """Every stage's failure is read for a null it may be about."""
        name = f"tests.unit.response_steps_test_helpers:{function}"
        stage = Stage.model_validate({"name": "check", "request": {"url": "http://t.test/"}, "response": [{"verify": {"user_functions": [name]}}]})
        with _answered() as carrier:
            assert self._failure(carrier, stage, {}) == f"Error calling user function '{name}': Error calling function '{name}': {said}"

    @FUNCTIONS
    def test_an_unpicked_stage_s_failure_before_it_sent_anything_fails_it(self, function, said):
        """One that is read for a value never saved (`Carrier._never_saved`):
        here a factory fixture's call in the URL failed."""
        raises = getattr(response_steps_test_helpers, function)
        delete = {"name": "delete", "always_run": True, "request": {"url": "http://t.test/{{ broken() }}"}}
        scenario = Scenario.model_validate({"stages": [NEVER_SAVED, delete]})
        with _answered(scenario=scenario, entry=StageEntry(added=True, skips_unsaved=True)) as carrier:
            assert self._failure(carrier, scenario.stages[1], {"broken": lambda: raises(None)}) == f"RuntimeError in expression '{{{{ broken() }}}}': {said}"


class TestConnectionStages:
    """A connection stage end to end in the carrier, on an in-process adapter
    (`tests.unit.connections_test_helpers`): the step's order, what the
    response steps see, retry, close, and the lifecycle rules. The sessions'
    own waits are test_connections.py's."""

    ADAPTER = "tests.unit.connections_test_helpers:FakeAdapter"

    @classmethod
    def _carrier(
        cls, stages: list[dict], *, adapter: str | None = None, fixtures: list[str] | None = None, params: dict | None = None, **scenario_fields
    ) -> tuple[type[Carrier], Scenario]:
        """A carrier for a scenario of ``stages`` on connection ``dev``, its
        substitutions resolved and its HTTP stages answered 200."""
        scenario = Scenario.model_validate(
            {
                "fixtures": fixtures or [],
                "connections": {"dev": {"adapter": adapter or cls.ADAPTER, "params": params if params is not None else {"peer": "carrier"}, "connect_timeout": 2}},
                "stages": stages,
                **scenario_fields,
            }
        )
        carrier = _make_carrier_subclass(
            scenario=scenario,
            global_context=base_global_context(process_substitutions(scenario.substitutions)),
            client=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200))),
        )
        return carrier, scenario

    @staticmethod
    def _run(carrier: type[Carrier], scenario: Scenario, fixtures: dict | None = None) -> list[str]:
        """Run every stage as pytest would, a failure aborting the chain, then end it: each stage's outcome."""
        outcomes: list[str] = []
        try:
            for index, stage in enumerate(scenario.stages):
                try:
                    carrier.execute_stage(stage, fixtures or {})
                    outcomes.append("passed")
                except pytest.skip.Exception as e:
                    outcomes.append(f"skipped: {e.msg}")
                except pytest.fail.Exception as e:
                    outcomes.append(f"failed: {e.msg}")
                    carrier.abort(index)
        finally:
            carrier.teardown_class()
        assert not readers()
        return outcomes

    @pytest.mark.parametrize(
        ("step", "outcome"),
        [
            pytest.param({"send": {"id": "{{ gone }}"}}, "skipped: Cleanup skipped: gone was never saved", id="send"),
            pytest.param({"expect": {"match": {"id": "{{ gone }}"}, "timeout": 2}}, "skipped: Cleanup skipped: gone was never saved", id="expect-alone"),
            pytest.param({"send": {"id": 1}, "expect": {"match": {"id": "{{ gone }}"}, "timeout": 2}}, "failed: ", id="expect-after-a-send"),
            pytest.param({"expect": {"timeout": 2}}, "failed: ", id="response-to-a-message"),
        ],
    )
    def test_a_stage_nobody_picked_without_a_value(self, step, outcome):
        """It is skipped only while it has neither sent nor taken a message."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", reply=lambda message: [{"id": 1}])
        hello = {"name": "hello", "connection": {"name": "dev", "open": True, "send": {"id": 0}}}
        bye = {"name": "bye", "always_run": True, "connection": {"name": "dev", **step}, "response": [{"verify": {"expressions": ["{{ gone }}"]}}]}
        carrier, scenario = self._carrier([NEVER_SAVED, hello, bye])
        carrier.entry = StageEntry(added=True, skips_unsaved=True)
        *_, ended = self._run(carrier, scenario)
        assert ended.startswith(outcome)
        assert "gone" in ended

    @pytest.mark.parametrize("setting", ["connections.dev.connect_timeout", "connection.expect.timeout"])
    def test_a_timeout_a_template_rendered_is_not_shown(self, setting):
        """Either is rendered alone, not through the guard of
        `rendering.render_declared`: the failure printed a saved token where
        the seconds belong."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier")
        timeouts = {"connections.dev.connect_timeout": 2, "connection.expect.timeout": 2, setting: "{{ token }}"}
        carrier, scenario = self._carrier(
            [{"name": "open", "connection": {"name": "dev", "open": True, "expect": {"timeout": timeouts["connection.expect.timeout"]}}}],
            substitutions=[{"vars": {"token": "s3cret"}}],
        )
        scenario.connections["dev"].connect_timeout = timeouts["connections.dev.connect_timeout"]
        assert self._run(carrier, scenario) == [f"failed: {setting} must be a positive number, got str"]

    @pytest.mark.parametrize("step", ["verify", "save"])
    def test_exception_quoting_a_sent_secret_hides_it(self, step):
        """A reply can echo what the stage sent, under a name of its own."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", reply=lambda message: [{"echo": message["token"]}])
        carrier, scenario = self._carrier(
            [
                {
                    "name": "login",
                    "connection": {"name": "dev", "open": True, "send": {"token": "s3cret"}, "expect": {"timeout": 2}},
                    "response": [{step: {"user_functions": ["tests.unit.response_steps_test_helpers:quotes_the_echo"]}}],
                }
            ]
        )
        [outcome] = self._run(carrier, scenario)
        assert outcome.endswith("the device answered '[REDACTED]'")

    def test_open_send_expect_and_the_response_steps(self):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier", greeting={"hello": "world"}, reply=lambda message: [{"op": "pong", "id": message["id"], "t": 7}], send_return={"seq": 3})
        carrier, scenario = self._carrier(
            [
                {
                    "name": "hello",
                    "connection": {"name": "dev", "open": True},
                    "response": [{"verify": {"jmespath": {"hello": "world"}, "expressions": ["{{ message.hello == 'world' }}"]}}],
                },
                {
                    "name": "ping",
                    "connection": {"name": "dev", "send": {"op": "ping", "id": "{{ next_id }}"}, "expect": {"match": {"op": "pong", "id": "{{ next_id }}"}, "timeout": 2}},
                    "response": [
                        {"save": {"jmespath": {"t": "t"}}},
                        {
                            "verify": {
                                "expressions": ["{{ sent.seq == 3 }}", "{{ message.op == 'pong' and t == 7 }}"],
                                "user_functions": ["tests.unit.connections_test_helpers:is_pong"],
                            }
                        },
                    ],
                },
                {"name": "later", "request": {"url": "http://mock/ok"}, "response": [{"verify": {"expressions": ["{{ t == 7 }}"]}}]},
            ],
            substitutions=[{"vars": {"next_id": 5}}],
        )
        snapshots = []
        original = carrier.execute_stage.__func__

        def recording(cls, stage, fixtures):
            try:
                original(cls, stage, fixtures)
            finally:
                snapshots.append(cls.last_connection_exchange)

        carrier.execute_stage = classmethod(recording)  # ty: ignore[invalid-assignment]
        assert self._run(carrier, scenario) == ["passed", "passed", "passed"]
        assert peer.sent == [{"op": "ping", "id": 5}]
        hello, ping, later = snapshots
        assert hello is not None
        assert hello.generation == 1
        assert hello.result is None
        assert ping is not None
        assert ping.taken is not None
        assert ping.taken.message == {"op": "pong", "id": 5, "t": 7}
        assert (ping.sent, ping.sent_return, ping.result, ping.timeout) == ({"op": "ping", "id": 5}, {"seq": 3}, "taken", 2.0)
        assert later is None, "an HTTP stage reports no connection exchange"

    @pytest.mark.parametrize("ending", ["close", "reopen", "teardown"])
    def test_params_factory_resources_live_until_the_session_closes(self, monkeypatch, ending):
        """An exclusive lease survives the opening iteration and a later send,
        and is released after the adapter closes, before a reopen acquires it."""
        from tests.unit import connections_test_helpers as helpers

        events = []
        active = set()
        generation = 0

        @contextmanager
        def resource():
            nonlocal generation
            assert not active, "the previous session still holds the exclusive resource"
            generation += 1
            value = generation
            active.add(value)
            events.append(("enter", value))
            try:
                yield value
            finally:
                active.remove(value)
                events.append(("exit", value))

        send, close = helpers.FakeAdapter.send, helpers.FakeAdapter.close

        def send_with_resource(adapter, message):
            assert adapter.params["resource"] in active
            return send(adapter, message)

        def close_with_resource(adapter):
            assert adapter.params["resource"] in active
            events.append(("close", adapter.params["resource"]))
            close(adapter)

        monkeypatch.setattr(helpers.FakeAdapter, "send", send_with_resource)
        monkeypatch.setattr(helpers.FakeAdapter, "close", close_with_resource)
        helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {"name": "open", "connection": {"name": "dev", "open": True}},
                {"name": "use", "connection": {"name": "dev", "send": {"op": "ping"}}},
                {"name": "end", "connection": {"name": "dev", "open": ending == "reopen", "close": ending != "reopen"}},
            ],
            fixtures=["resource"],
            params={"peer": "carrier", "resource": "{{ resource() }}"},
        )
        carrier.fixture_scopes = {"resource": "class"}
        try:
            for stage in scenario.stages[:2]:
                carrier.execute_stage(stage, {"resource": resource})
                assert active == {1}
                assert events == [("enter", 1)]
            if ending != "teardown":
                carrier.execute_stage(scenario.stages[2], {"resource": resource})
                assert events[:3] == [("enter", 1), ("close", 1), ("exit", 1)]
                assert active == ({2} if ending == "reopen" else set())
                if ending == "reopen":
                    carrier.execute_stage(scenario.stages[1], {"resource": resource})
        finally:
            carrier.teardown_class()
        assert not active
        assert events == [(action, value) for value in range(1, generation + 1) for action in ("enter", "close", "exit")]

    @pytest.mark.parametrize("failure", ["params", "timeout", "connect"])
    def test_failed_open_releases_params_resources_before_retry_or_return(self, failure):
        from tests.unit import connections_test_helpers as helpers

        events = []

        @contextmanager
        def resource():
            assert not events or events[-1] == "exit", "a failed attempt retained its lease"
            events.append("enter")
            try:
                yield "lease"
            finally:
                events.append("exit")

        peer = helpers.peer("carrier", connect_error=ConnectionRefusedError("refused") if failure == "connect" else None)
        params = {"peer": "carrier", "resource": "{{ resource() }}"}
        if failure == "params":
            params["bad"] = "{{ 1 / 0 }}"
        carrier, scenario = self._carrier(
            [{"name": "open", "retry": {"attempts": 2, "delay": 0}, "connection": {"name": "dev", "open": True}}],
            fixtures=["resource"],
            params=params,
        )
        if failure == "timeout":
            scenario.connections["dev"].connect_timeout = "{{ 1 / 0 }}"
        try:
            with pytest.raises(pytest.fail.Exception):
                carrier.execute_stage(scenario.stages[0], {"resource": resource})
            attempts = 2 if failure == "connect" else 1
            assert events == ["enter", "exit"] * attempts
            assert peer.connects == (attempts if failure == "connect" else 0)
        finally:
            carrier.teardown_class()
        assert events == ["enter", "exit"] * attempts

    def test_timeout_factory_keeps_its_iteration_lifetime(self):
        """The timeout's value is used only while connecting, so a function
        fixture providing it must not be retained with the session's params."""
        from tests.unit import connections_test_helpers as helpers

        events = []
        resource = TestContextManagerFixtureCleanup._resource(events, "lease")

        @contextmanager
        def timeout():
            events.append("enter timeout")
            yield 1
            events.append("exit timeout")

        helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [{"name": "open", "connection": {"name": "dev", "open": True}}],
            fixtures=["resource", "timeout"],
            params={"peer": "carrier", "resource": "{{ resource() }}"},
        )
        carrier.fixture_scopes = {"resource": "class", "timeout": "function"}
        scenario.connections["dev"].connect_timeout = "{{ timeout() }}"
        try:
            carrier.execute_stage(scenario.stages[0], {"resource": resource, "timeout": timeout})
            assert events == ["enter lease", "enter timeout", "exit timeout"]
        finally:
            carrier.teardown_class()
        assert events == ["enter lease", "enter timeout", "exit timeout", "exit lease"]

    @pytest.mark.parametrize("ending", ["close", "reopen", "failed-open", "teardown"])
    def test_params_resource_exit_errors_are_reported_and_cleanup_runs_once(self, ending, caplog):
        from tests.unit import connections_test_helpers as helpers

        exits = []

        @contextmanager
        def resource():
            try:
                yield "lease"
            finally:
                exits.append("exit")
                raise RuntimeError("lease release failed")

        peer = helpers.peer("carrier", connect_error=ConnectionRefusedError("refused") if ending == "failed-open" else None)
        carrier, scenario = self._carrier(
            [
                {"name": "open", "retry": {"attempts": 2, "delay": 0}, "connection": {"name": "dev", "open": True}},
                {
                    "name": "end",
                    "connection": {"name": "dev", "open": ending == "reopen", "close": ending != "reopen"},
                    "response": [{"save": {"substitutions": [{"vars": {"committed": True}}]}}],
                },
            ],
            fixtures=["resource"],
            params={"peer": "carrier", "resource": "{{ resource() }}"},
        )
        try:
            if ending == "failed-open":
                with pytest.raises(pytest.fail.Exception, match="(?s)refused.*lease release failed"):
                    carrier.execute_stage(scenario.stages[0], {"resource": resource})
                assert peer.connects == 1, "a resource exit error must stop retries"
            else:
                carrier.execute_stage(scenario.stages[0], {"resource": resource})
                if ending in {"close", "reopen"}:
                    with pytest.raises(pytest.fail.Exception, match="lease release failed"):
                        carrier.execute_stage(scenario.stages[1], {"resource": resource})
                    assert "committed" not in carrier.global_context
                    assert peer.connects == 1
        finally:
            carrier.teardown_class()
        assert exits == ["exit"]
        if ending == "teardown":
            assert "lease release failed" in caplog.text

    def test_first_stage_naming_the_connection_opens_it(self):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier", reply=lambda message: [message])
        carrier, scenario = self._carrier([{"name": "echo", "connection": {"name": "dev", "send": {"n": 1}, "expect": {}}, "response": [{"verify": {"jmespath": {"n": 1}}}]}])
        assert self._run(carrier, scenario) == ["passed"]
        assert peer.connects == 1

    def test_retry_sends_and_expects_anew(self, monkeypatch):
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        peer = helpers.peer("carrier", reply=lambda message: [{"attempt": len(peer.sent)}])
        carrier, scenario = self._carrier(
            [
                {
                    "name": "poll",
                    "retry": {"attempts": 3, "delay": 0, "on": "verify"},
                    "connection": {"name": "dev", "send": {"op": "status"}, "expect": {"timeout": 1}},
                    "response": [{"verify": {"jmespath": {"attempt": 2}}}],
                }
            ]
        )
        assert self._run(carrier, scenario) == ["passed"]
        assert len(peer.sent) == 2

    def test_expect_timeout_retried_and_counted(self, monkeypatch):
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        monkeypatch.setattr("pytest_httpchain.connections.LATE_WINDOW", 0)
        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {
                    "name": "wait",
                    "retry": {"attempts": 2, "delay": 0},
                    "connection": {"name": "dev", "send": {"op": "x"}, "expect": {"timeout": 0.05}},
                    "response": [{"verify": {"jmespath": {"a": 1}}}],
                }
            ]
        )
        [outcome] = self._run(carrier, scenario)
        assert outcome == "failed: Stage 'wait': no message on connection 'dev' matched any message within 0.05 s (0 messages arrived after the send) (after 2 attempts)"
        assert len(peer.sent) == 2

    def test_connect_oserror_is_retried_on_request(self, monkeypatch):
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {
                    "name": "reconnect",
                    "retry": {"attempts": 3, "delay": 0, "on": "request"},
                    "connection": {"name": "dev", "open": True},
                    "response": [{"verify": {"jmespath": {"ready": True}}}],
                }
            ],
            adapter="tests.unit.connections_test_helpers:RetryableAdapter",
        )
        assert self._run(carrier, scenario) == ["passed"]

    def test_close_runs_whatever_the_outcome(self):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier", greeting={"ok": False})
        carrier, scenario = self._carrier([{"name": "check", "connection": {"name": "dev", "open": True, "close": True}, "response": [{"verify": {"jmespath": {"ok": True}}}]}])
        [outcome] = self._run(carrier, scenario)
        assert outcome.startswith("failed: JMESPath 'ok' doesn't match")
        assert peer.closes == 1

    def test_close_error_fails_a_passing_stage_and_commits_no_saves(self):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", greeting={"id": 1}, close_error=RuntimeError("busy"))
        carrier, scenario = self._carrier([{"name": "bye", "connection": {"name": "dev", "open": True, "close": True}, "response": [{"save": {"jmespath": {"id": "id"}}}]}])
        stage = scenario.stages[0]
        try:
            with pytest.raises(pytest.fail.Exception, match=r"^Closing connection 'dev' failed: RuntimeError: busy$"):
                carrier.execute_stage(stage, {})
            assert "id" not in carrier.global_context
        finally:
            carrier.teardown_class()

    @pytest.mark.parametrize("failing", ["close", "exit"])
    def test_a_stage_failed_after_its_attempt_passed_is_reported_in_full(self, failing):
        """The attempt passes, so its snapshot is the light one, for a section
        nobody reads; then the stage fails all the same (its close raises, a
        context manager's exit does), and its report is printed: it has the
        adapter's debug_info(), asked before the close, and copies."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", reply=lambda message: [{"op": "pong"}], debug="buffer: 00ff", close_error=RuntimeError("busy") if failing == "close" else None)
        carrier, scenario = self._carrier(
            [{"name": "bye", "connection": {"name": "dev", "send": {"op": "ping"}, "expect": {"match": "op == 'pong'"}, "close": failing == "close"}}]
        )
        carrier.snapshot_passed_exchanges = False
        if failing == "exit":

            class Failing:
                def __exit__(self, *exc_info):
                    raise RuntimeError("rollback failed")

            original = carrier._execute_connection_attempt.__func__

            def entering(cls, stage, iter_context):
                cls.active_context_managers.append(("transaction", Failing()))
                return original(cls, stage, iter_context)

            carrier._execute_connection_attempt = classmethod(entering)  # ty: ignore[invalid-assignment]
        kept = self._recording(carrier)
        [outcome] = self._run(carrier, scenario)
        assert outcome.startswith("failed: ")
        snapshot = kept[0][0]
        assert (snapshot.full, snapshot.debug_info, snapshot.result) == (True, "buffer: 00ff", "taken")

    @pytest.mark.parametrize("expression", ["user.token", "n"])
    def test_a_match_that_does_not_validate_once_rendered_shows_no_operand(self, expression):
        """The validator's message quoted the operand a template rendered: on
        a listed key that is the secret itself, and on any other it can be."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [{"name": "bad", "connection": {"name": "dev", "send": {"op": "x"}, "expect": {"match": {expression: {"gt": "{{ secret }}"}}, "timeout": 1}}}],
            substitutions=[{"vars": {"secret": "s3cret-VALUE"}}],
        )
        [failed] = self._run(carrier, scenario)
        assert failed.startswith("failed: 3 validation errors for match\n")
        assert "s3cret-VALUE" not in failed

    @pytest.mark.parametrize(
        ("match", "reply"),
        [
            # A secret long enough for the reason to show it cut.
            pytest.param({"user.token": "{{ secret * 20 }}"}, {"user": {"token": "wrong"}}, id="long-expected"),
            pytest.param({"user.token": "short"}, {"user": {"token": "REPLY-s3cret-" * 20}}, id="long-actual"),
            # A listed key inside an expected object, which no expression names.
            pytest.param({"user": {"eq": {"token": "{{ secret }}", "name": "bob"}}}, {"user": {"token": "other", "name": "bob"}}, id="expected-object"),
        ],
    )
    def test_a_miss_reason_hides_listed_values_however_they_are_shown(self, match, reply):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", reply=lambda message: [reply])
        carrier, scenario = self._carrier(
            [{"name": "miss", "connection": {"name": "dev", "send": {"op": "who"}, "expect": {"match": match, "timeout": 0.05}}}],
            substitutions=[{"vars": {"secret": "s3cret-VALUE-"}}],
        )
        kept = self._recording(carrier)
        [failed] = self._run(carrier, scenario)
        [arrival] = kept[0][0].considered
        for text in (failed, arrival.miss.reason):
            assert "s3cret" not in text
        assert "[REDACTED]" in arrival.miss.reason

    def test_closed_connection_is_not_open_and_never_retried(self, monkeypatch):
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {"name": "bye", "connection": {"name": "dev", "send": {"op": "bye"}, "close": True}},
                {"name": "status", "retry": {"attempts": 3, "on": "request"}, "connection": {"name": "dev", "send": {"op": "status"}}},
                {"name": "again", "always_run": True, "connection": {"name": "dev", "open": True, "close": True}},
            ]
        )
        assert self._run(carrier, scenario) == [
            "passed",
            "failed: Stage 'status': connection 'dev' is not open (closed by stage 'bye'); set \"open\": true to connect again",
            "skipped: Flow aborted: the earlier stage 'status' failed, and connection 'dev' is not open",
        ]
        assert peer.sent == [{"op": "bye"}]
        assert peer.connects == 1, "an always_run stage after an abort never connects"

    def test_open_true_connects_again(self):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier", greeting={"hello": 1})
        carrier, scenario = self._carrier(
            [
                {"name": "bye", "connection": {"name": "dev", "open": True, "close": True}},
                {"name": "back", "connection": {"name": "dev", "open": True}, "response": [{"verify": {"jmespath": {"hello": 1}}}]},
            ]
        )
        assert self._run(carrier, scenario) == ["passed", "passed"]
        assert peer.connects == 2

    def test_always_run_after_abort_uses_an_open_connection(self):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {"name": "open", "connection": {"name": "dev", "open": True}},
                {"name": "fails", "request": {"url": "http://mock/ok"}, "response": [{"verify": {"status": 500}}]},
                {"name": "farewell", "always_run": True, "connection": {"name": "dev", "send": {"op": "bye"}}},
            ]
        )
        outcomes = self._run(carrier, scenario)
        assert outcomes[0] == outcomes[2] == "passed"
        assert peer.sent == [{"op": "bye"}]

    def test_sending_on_a_connection_the_other_side_ended_fails(self):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "open", "connection": {"name": "dev", "open": True}}, {"name": "send", "connection": {"name": "dev", "send": {"x": 1}}}])
        stage_open, stage_send = scenario.stages
        try:
            carrier.execute_stage(stage_open, {})
            peer.end(ConnectionResetError("reset"))
            session = carrier.connections.session("dev")
            assert session is not None
            deadline = time.monotonic() + 2
            while session.end is None and time.monotonic() < deadline:
                time.sleep(0.005)
            with pytest.raises(pytest.fail.Exception, match=r"connection 'dev' is not open \(failed: ConnectionResetError: reset\)"):
                carrier.execute_stage(stage_send, {})
        finally:
            carrier.teardown_class()

    def test_params_read_scenario_names_and_saves_never_the_stage_own(self):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [{"name": "open", "fixtures": ["stage_fx"], "connection": {"name": "dev", "open": True}}],
            params={"peer": "carrier", "token": "{{ stage_fx }}"},
        )
        [outcome] = self._run(carrier, scenario, {"stage_fx": "stage value"})
        assert outcome.startswith("failed: Stage 'open': connection 'dev' params did not render:")
        assert "stage_fx" in outcome

        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [{"name": "open", "connection": {"name": "dev", "open": True}}],
            fixtures=["scenario_fx"],
            params={"peer": "carrier", "token": "{{ scenario_fx }}-{{ base }}"},
            substitutions=[{"vars": {"base": "b"}}],
        )
        assert self._run(carrier, scenario, {"scenario_fx": "f"}) == ["passed"]
        assert peer.adapters[0].params == {"token": "f-b"}

    def test_params_refuse_a_function_scoped_fixture(self):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "open", "connection": {"name": "dev", "open": True}}], fixtures=["token"], params={"peer": "carrier", "token": "{{ token }}"})
        carrier.fixture_scopes = {"token": "function"}
        [outcome] = self._run(carrier, scenario, {"token": "t"})
        assert outcome == (
            "failed: Stage 'open': connection 'dev' params read fixture 'token', which is function-scoped: "
            "the connection outlives the stage that opens it, so a fixture its params read must be class-scoped or wider"
        )
        carrier, scenario = self._carrier([{"name": "open", "connection": {"name": "dev", "open": True}}], fixtures=["token"], params={"peer": "carrier", "token": "{{ token }}"})
        carrier.fixture_scopes = {"token": "class"}
        assert self._run(carrier, scenario, {"token": "t"}) == ["passed"]

    @pytest.mark.parametrize(
        ("given", "giver", "remedy"),
        [
            pytest.param(
                # The name needs a fixture without it, and there is none.
                GivenParameter(by_mark=True),
                "a parametrize mark",
                "Give the mark scope='class' to use its values there",
                id="mark",
            ),
            # The fixture would be refused next, were only the mark changed.
            pytest.param(
                GivenParameter(by_mark=True, fixture_scope="function"),
                "a parametrize mark",
                "Give the mark scope='class' to use its values there, or give its parameter another name and list that in the stage's fixtures. "
                "The fixture 'token' is function-scoped too: to use its own value there, where a stage has no such parameter, give it class scope or wider",
                id="mark-in-place-of-a-narrow-fixture",
            ),
            pytest.param(
                GivenParameter(by_mark=True, fixture_scope="session"),
                "a parametrize mark",
                "Give the mark scope='class' to use its values there, or give its parameter another name and list that in the stage's fixtures",
                id="mark-in-place-of-a-wide-fixture",
            ),
            # The parameter is the fixture's, under its name.
            pytest.param(
                GivenParameter(by_mark=True, indirect=True, fixture_scope="session"),
                "a parametrize mark",
                "Give the mark scope='class' to use its values there",
                id="indirect-mark",
            ),
            pytest.param(
                GivenParameter(by_mark=True, indirect=True, fixture_scope="function"),
                "a parametrize mark",
                "Give the mark scope='class' to use its values there. "
                "The fixture 'token' is function-scoped too: to use its own value there, where a stage has no such parameter, give it class scope or wider",
                id="indirect-mark-for-a-narrow-fixture",
            ),
            pytest.param(
                GivenParameter(by_mark=False),
                "a pytest_generate_tests hook",
                "Give its metafunc.parametrize() call scope='class' to use its values there",
                id="hook",
            ),
        ],
    )
    def test_params_refuse_a_parameter_for_one_stage(self, given, giver, remedy):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "open", "connection": {"name": "dev", "open": True}}], fixtures=["token"], params={"peer": "carrier", "token": "{{ token }}"})
        carrier.fixture_scopes, carrier.given_parameters = {"token": "function"}, {"token": given}
        [outcome] = self._run(carrier, scenario, {"token": "t"})
        assert outcome == (
            f"failed: Stage 'open': connection 'dev' params read 'token', which {giver} sets for one stage at a time, "
            f"while the connection outlives the stage that opens it. {remedy}"
        )

    def test_an_adapter_changing_its_message_changes_no_later_send(self, monkeypatch):
        """The adapter gets a copy: one that writes into the message it is
        given (a sequence number, a field taken out) changed the scenario's
        own `send`, where it has no template, and every later attempt sent
        what the first left of it."""
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [{"name": "ping", "retry": {"attempts": 3, "delay": 0}, "connection": {"name": "dev", "send": {"op": "ping", "body": {"n": [1]}}, "expect": {"timeout": 0.02}}}],
            adapter="tests.unit.connections_test_helpers:MutatingAdapter",
        )
        kept = self._recording(carrier)
        [outcome] = self._run(carrier, scenario)
        assert outcome.endswith("(after 3 attempts)")
        assert peer.frames == [{"op": "ping", "body": {"n": [1]}}] * 3
        step = scenario.stages[0].connection
        assert step is not None
        assert step.send == {"op": "ping", "body": {"n": [1]}}
        # The report shows the message as the scenario sent it.
        assert kept[0][0].sent == {"op": "ping", "body": {"n": [1]}}

    @pytest.mark.parametrize("step", [{"send": {"op": "x"}}, {"expect": {"timeout": 5}}], ids=["send", "expect"])
    def test_a_connection_ending_right_after_its_open_is_retried_by_reconnecting(self, monkeypatch, step):
        """The other side accepts, greets and hangs up, as a server still
        starting does: for a stage with open: true that is the connection
        ending under it, which the next attempt answers by connecting again.
        It read as "not open, set open: true", which no attempt retried."""
        import pytest_httpchain.connections as connections_module
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        start = connections_module.Session.start

        def start_and_see_the_end(session):
            start(session)
            if session.adapter.peer.connects <= session.adapter.peer.hangups:
                deadline = time.monotonic() + 2
                while session.end is None and time.monotonic() < deadline:
                    time.sleep(0.002)

        monkeypatch.setattr(connections_module.Session, "start", start_and_see_the_end)
        peer = helpers.peer("carrier", reply=lambda message: [{"op": "pong"}])
        peer.hangups, peer.welcome = 2, {"op": "hi"}
        carrier, scenario = self._carrier(
            [{"name": "hello", "retry": {"attempts": 3, "delay": 0}, "connection": {"name": "dev", "open": True, **step}}],
            adapter="tests.unit.connections_test_helpers:HangupAdapter",
        )
        assert self._run(carrier, scenario) == ["passed"]
        assert peer.connects == 3

    def test_a_connection_ending_right_after_an_open_says_so(self, monkeypatch):
        import pytest_httpchain.connections as connections_module
        from tests.unit import connections_test_helpers as helpers

        start = connections_module.Session.start

        def start_and_see_the_end(session):
            start(session)
            deadline = time.monotonic() + 2
            while session.end is None and time.monotonic() < deadline:
                time.sleep(0.002)

        monkeypatch.setattr(connections_module.Session, "start", start_and_see_the_end)
        peer = helpers.peer("carrier")
        peer.hangups = 9
        carrier, scenario = self._carrier(
            [{"name": "hello", "connection": {"name": "dev", "open": True, "send": {"op": "x"}}}], adapter="tests.unit.connections_test_helpers:HangupAdapter"
        )
        assert self._run(carrier, scenario) == ["failed: Stage 'hello': connection 'dev' closed by the other side before the stage could send"]
        assert peer.sent == []

    def test_a_stage_that_only_drains_opens_the_connection(self):
        """A drain leaves the connection open and listening, so the first
        stage naming it opens it, as any stage that does not only close does."""
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "listen", "connection": {"name": "dev", "drain": True}}])
        assert self._run(carrier, scenario) == ["passed"]
        assert peer.connects == 1

    @pytest.mark.parametrize("idle", [{"close": True}, {"drain": True, "close": True}], ids=["close", "drain-close"])
    def test_a_stage_that_would_only_close_it_again_never_connects(self, idle):
        """A connection never opened has nothing to close: the stage
        connected, handshake and all, only to close it again."""
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier", reply=lambda message: [message])
        carrier, scenario = self._carrier(
            [
                {"name": "cleanup", "connection": {"name": "dev", **idle}},
                {"name": "echo", "connection": {"name": "dev", "send": {"n": 1}, "expect": {}}, "response": [{"verify": {"jmespath": {"n": 1}}}]},
            ]
        )
        stage_cleanup, stage_echo = scenario.stages
        try:
            carrier.execute_stage(stage_cleanup, {})
            assert (peer.connects, peer.closes) == (0, 0)
            assert carrier.last_connection_exchange is not None
            assert carrier.last_connection_exchange.generation is None
            # Still never opened: the next stage that uses it opens it.
            carrier.execute_stage(stage_echo, {})
            assert peer.connects == 1
        finally:
            carrier.teardown_class()

    def test_a_passing_stage_snapshots_in_full_only_where_its_section_is_printed(self):
        """debug_info() is the adapter's own code and the snapshot copies
        every message: a stage that passes pays for neither unless passing
        stages' sections are printed (-rP, an xdist worker), which the plugin
        says. A failing stage's always is."""
        from tests.unit import connections_test_helpers as helpers

        calls: list[int] = []
        helpers.peer("carrier", reply=lambda message: [{"op": "pong"}])
        original = helpers.FakeAdapter.debug_info
        stages = [
            {"name": "passes", "connection": {"name": "dev", "send": {"op": "ping"}, "expect": {"match": "op == 'pong'"}}},
            {"name": "fails", "connection": {"name": "dev", "send": {"op": "ping"}, "expect": {"match": "op == 'never'", "timeout": 0.02}}},
        ]
        try:
            helpers.FakeAdapter.debug_info = lambda self: calls.append(1) or "state"
            carrier, scenario = self._carrier(stages)
            carrier.snapshot_passed_exchanges = False
            kept = self._recording(carrier)
            self._run(carrier, scenario)
            assert [snapshot.debug_info for snapshot, _ in kept] == [None, "state"]
            assert len(calls) == 1
            assert kept[0][0].result == "taken"

            calls.clear()
            helpers.peer("carrier", reply=lambda message: [{"op": "pong"}])
            carrier, scenario = self._carrier(stages[:1])
            carrier.snapshot_passed_exchanges = True
            kept = self._recording(carrier)
            self._run(carrier, scenario)
            assert [snapshot.debug_info for snapshot, _ in kept] == ["state"]
        finally:
            helpers.FakeAdapter.debug_info = original

    def test_late_messages_are_waited_for_once_by_the_failure_reported(self, monkeypatch):
        """Each attempt's wait ends at its deadline; the stage waits the late
        window out once, when its failure is final, and its report has what
        arrived in it. Every attempt used to, and a closed wait too."""
        import pytest_httpchain.connections as connections_module
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        asked: list[str] = []
        late = connections_module.Session.late
        peer = helpers.peer("carrier")

        def waits_for_one(session, outcome, since):
            asked.append(outcome.result)
            peer.push({"n": 1})
            return late(session, outcome, since)

        monkeypatch.setattr(connections_module.Session, "late", waits_for_one)
        carrier, scenario = self._carrier(
            [
                {"name": "polls", "retry": {"attempts": 3, "delay": 0}, "connection": {"name": "dev", "send": {"op": "x"}, "expect": {"match": "n == `9`", "timeout": 0.02}}},
            ]
        )
        kept = self._recording(carrier)
        started = time.monotonic()
        [outcome] = self._run(carrier, scenario)
        assert outcome.endswith("(after 3 attempts)")
        assert asked == ["timeout"]
        assert time.monotonic() - started < 3 * 0.02 + 2 * connections_module.LATE_WINDOW
        assert [arrival.message for arrival in kept[0][0].late] == [{"n": 1}]

    def test_a_closed_wait_that_times_out_waits_for_no_late_messages(self, monkeypatch):
        import pytest_httpchain.connections as connections_module
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(connections_module.Session, "late", lambda *args: pytest.fail("a closed wait has no late messages"))
        helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "stays", "connection": {"name": "dev", "expect": {"closed": True, "timeout": 0.02}}}])
        assert self._run(carrier, scenario) == ["failed: Stage 'stays': connection 'dev' did not close within 0.02 s"]

    def test_a_matcher_on_a_listed_key_is_redacted_in_a_miss_reason(self):
        """What a matcher on a listed key expects is as much that key's value
        as a plain expectation is: `{"eq": "{{ secret }}"}` printed the
        rendered secret in the report, where a plain value was hidden."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", reply=lambda message: [{"user": {"token": "tok-sent-back"}}])
        carrier, scenario = self._carrier(
            [
                {
                    "name": "matcher",
                    "connection": {"name": "dev", "send": {"op": "who"}, "expect": {"match": {"user.token": {"eq": "{{ secret }}", "matches": "^{{ secret }}$"}}, "timeout": 0.05}},
                }
            ],
            substitutions=[{"vars": {"secret": "s3cret"}}],
        )
        kept = self._recording(carrier)
        [failed] = self._run(carrier, scenario)
        assert "s3cret" not in failed
        [arrival] = kept[0][0].considered
        assert arrival.miss.reason == 'JMESPath \'user.token\' doesn\'t match: expected eq "[REDACTED]", got "[REDACTED]"'

    def test_an_absent_wait_cannot_pass_over_messages_dropped_unseen(self):
        """A burst past the inbox_limit drops messages before the wait looks
        at them: one of them may have matched, so "none matched" is not
        something the stage can say."""
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", reply=lambda message: [{"n": n} for n in range(6)])
        scenario = Scenario.model_validate(
            {
                "connections": {"dev": {"adapter": self.ADAPTER, "params": {"peer": "carrier"}, "inbox_limit": 2}},
                "stages": [{"name": "quiet", "connection": {"name": "dev", "send": {"op": "burst"}, "expect": {"match": "n == `0`", "absent": True, "timeout": 0.3}}}],
            }
        )
        carrier = _make_carrier_subclass(scenario=scenario, global_context=base_global_context({}))
        original = helpers.FakeAdapter.send

        def send_and_let_the_reader_catch_up(adapter, message):
            result = original(adapter, message)
            deadline = time.monotonic() + 2
            while not adapter.inbox.empty() and time.monotonic() < deadline:
                time.sleep(0.002)
            time.sleep(0.02)
            return result

        helpers.FakeAdapter.send = send_and_let_the_reader_catch_up  # ty: ignore[invalid-assignment]
        try:
            [outcome] = self._run(carrier, scenario)
        finally:
            helpers.FakeAdapter.send = original
        assert outcome == (
            "failed: Stage 'quiet': cannot tell that no message on connection 'dev' matched \"n == `0`\" within 0.3 s: "
            "4 messages were dropped by the connection's inbox_limit before the stage could look at them. Raise connections.dev.inbox_limit."
        )

    @staticmethod
    def _recording(carrier: type[Carrier]) -> list[tuple[Any, Any]]:
        """Each stage's connection snapshot and shown attempt, kept past the
        chain's end, which resets them."""
        kept: list[tuple[Any, Any]] = []
        original = carrier.execute_stage.__func__

        def recording(cls, stage, fixtures):
            try:
                original(cls, stage, fixtures)
            finally:
                kept.append((cls.last_connection_exchange, cls.last_shown_attempt))

        carrier.execute_stage = classmethod(recording)  # ty: ignore[invalid-assignment]
        return kept

    def test_miss_reasons_and_the_timeout_message_are_redacted(self, monkeypatch):
        """A miss reason quotes the message and what was expected: under a
        listed key, both are shown redacted, in the snapshot the report shows
        and in the timeout message, while the checks see the real values."""
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr("pytest_httpchain.connections.LATE_WINDOW", 0)
        helpers.peer("carrier", reply=lambda message: [{"user": {"token": "tok-sent-back"}}])
        carrier, scenario = self._carrier(
            [
                {
                    "name": "real values",
                    "connection": {"name": "dev", "send": {"op": "who"}, "expect": {"match": {"user.token": "tok-sent-back"}, "timeout": 1}},
                    "response": [{"verify": {"jmespath": {"user.token": "tok-sent-back"}}}],
                },
                {
                    "name": "object",
                    "connection": {"name": "dev", "send": {"op": "who"}, "expect": {"match": {"user.token": "{{ secret }}"}, "timeout": 0.05}},
                },
            ],
            substitutions=[{"vars": {"secret": "s3cret"}}],
        )
        kept = self._recording(carrier)
        [passed, failed] = self._run(carrier, scenario)
        assert passed == "passed"
        assert failed.startswith("failed: Stage 'object': no message on connection 'dev' matched")
        snapshot = kept[1][0]
        assert snapshot is not None
        [arrival] = snapshot.considered
        assert arrival.miss.reason == 'JMESPath \'user.token\' doesn\'t match: expected "[REDACTED]", got "[REDACTED]"'
        assert arrival.message == {"user": {"token": "tok-sent-back"}}, "the snapshot keeps the real message: the report redacts it"

    def test_evaluation_error_in_the_timeout_message_is_redacted(self, monkeypatch):
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr("pytest_httpchain.connections.LATE_WINDOW", 0)
        helpers.peer("carrier", reply=lambda message: [{"user": {"token": "s3cret"}}])
        carrier, scenario = self._carrier([{"name": "string", "connection": {"name": "dev", "send": {"op": "who"}, "expect": {"match": "abs(user.token) > `1`", "timeout": 0.05}}}])
        [failed] = self._run(carrier, scenario)
        assert failed.endswith(
            "the first that could not be evaluated: JMESPath 'abs(user.token) > `1`' cannot be evaluated against the message: abs() needs number, got \"[REDACTED]\" (string)"
        )
        assert "s3cret" not in failed

    def test_failed_attempt_is_the_shown_one(self, monkeypatch):
        """A connection stage's failure carries no request: the report's suffix
        still says which attempt its exchange is."""
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        monkeypatch.setattr("pytest_httpchain.connections.LATE_WINDOW", 0)
        helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "wait", "retry": {"attempts": 2, "delay": 0}, "connection": {"name": "dev", "send": {"op": "x"}, "expect": {"timeout": 0.05}}}])
        kept = self._recording(carrier)
        self._run(carrier, scenario)
        [(snapshot, shown_attempt)] = kept
        assert snapshot is not None
        assert shown_attempt == (2, 2)

    def test_undeclared_connection_fails_the_stage(self):
        carrier, scenario = self._carrier([{"name": "s", "connection": {"name": "nope", "open": True}}])
        assert self._run(carrier, scenario) == ["failed: Stage 's': connection 'nope' is not declared in the scenario's connections"]

    def test_parallel_is_refused(self):
        carrier, scenario = self._carrier([{"name": "s", "parallel": {"repeat": 2}, "connection": {"name": "dev", "open": True}}])
        assert self._run(carrier, scenario) == ["failed: Stage 's': parallel is not supported on a connection stage"]

    def test_absent_expect_binds_no_message(self):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {
                    "name": "quiet",
                    "connection": {"name": "dev", "expect": {"match": "op == 'push'", "absent": True, "timeout": 0.05}},
                    "response": [{"verify": {"jmespath": {"op": "x"}}}],
                }
            ]
        )
        [outcome] = self._run(carrier, scenario)
        assert outcome == "failed: Cannot check verify.jmespath: the stage took no message (it has no expect, or an absent one, and does not open)"

    def test_match_object_value_stays_a_value_after_rendering(self):
        """A value declared as a template compares by equality, even when it
        renders to an object with a matcher's keys."""
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier(
            [
                {"name": "open", "connection": {"name": "dev", "open": True}},
                {"name": "take", "connection": {"name": "dev", "expect": {"match": {"meta": "{{ shape }}"}, "timeout": 2}}, "response": [{"verify": {"jmespath": {"n": 2}}}]},
            ],
            substitutions=[{"vars": {"shape": {"type": "object"}}}],
        )
        stage_open, stage_take = scenario.stages
        try:
            carrier.execute_stage(stage_open, {})
            peer.push({"meta": {"a": 1}, "n": 1}, {"meta": {"type": "object"}, "n": 2})
            carrier.execute_stage(stage_take, {})
        finally:
            carrier.teardown_class()

    def test_unusable_match_operand_fails_at_once_never_retried(self, monkeypatch):
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr(carrier_module, "_wait_to_retry", lambda seconds, cancel: True)
        peer = helpers.peer("carrier", reply=lambda message: [{"n": 1}])
        carrier, scenario = self._carrier(
            [{"name": "s", "retry": {"attempts": 3}, "connection": {"name": "dev", "send": {}, "expect": {"match": {"n": {"gt": "{{ limit }}"}}, "timeout": 30}}}],
            # Rendered, the operand is template text, which the field's template branch takes.
            substitutions=[{"vars": {"limit": "\\{{ x }}"}}],
        )
        started = time.monotonic()
        [outcome] = self._run(carrier, scenario)
        assert time.monotonic() - started < 5
        assert outcome.startswith("failed: expect.match: JMESPath 'n': gt must resolve to a number")
        assert len(peer.sent) == 1

    @pytest.mark.parametrize("redaction", [DEFAULT_REDACTION, NO_REDACTION], ids=["default", "disabled"])
    @pytest.mark.parametrize(
        ("key", "secret", "actual", "problem"),
        [
            pytest.param("gt", "{{ s3cret-VALUE }}", 1, "gt must resolve to a number", id="number"),
            pytest.param("matches", "({{ s3cret-VALUE }}", "value", "matches must resolve to a regular expression", id="regex"),
        ],
    )
    def test_unusable_match_operand_redacts_the_raised_error(self, redaction, key, secret, actual, problem):
        """A template-looking rendered operand passes model validation, then
        raises while matching: that error needs the same redaction as misses."""
        match = Verify.model_validate({"jmespath": {"user.token": {key: "{{ secret }}"}}}).jmespath
        rendered = rendering_module.rendered_match(match, {"secret": secret})
        listed = rendering_module.listed_expectations(rendered, redaction)

        with pytest.raises(VerificationError, match=problem) as caught:
            carrier_module._message_miss(match, rendered, redaction, listed, {"user": {"token": actual}})

        error = caught.value
        assert error.retryable is False
        assert error.__cause__ is None
        assert error.__context__ is None
        for text in (str(error), repr(error), repr(error.args)):
            if redaction.message_keys:
                assert "s3cret-VALUE" not in text
                assert "[REDACTED]" in text
            else:
                assert "s3cret-VALUE" in text

    @pytest.mark.parametrize(
        ("expected", "message"),
        [
            # Past where the line cuts the two: the keys of an object under a
            # listed key, and true or false there, which no search looks for.
            pytest.param(
                {"note": "x" * 250, "credentials": {"user": "ann"}},
                {"note": "x" * 250, "credentials": {"user": "ann", "CANARY": 1}},
                id="key-in-a-hidden-object",
            ),
            pytest.param({"note": "x" * 250, "credentials": {"is_CANARY": True}}, {"note": "x" * 250, "credentials": {"is_CANARY": False}}, id="boolean-in-a-hidden-object"),
            pytest.param({"note": "x" * 250, "credentials": {"CANARY": [1, 2]}}, {"note": "x" * 250, "credentials": {"CANARY": [1]}}, id="length-in-a-hidden-object"),
        ],
    )
    def test_miss_names_no_place_in_what_the_report_hides(self, expected, message):
        """A miss's reason is searched once written, for the strings, bytes
        and numbers the report hides. Where two objects first differ is a
        path into the message, as it is: it would name what stands under a
        listed key, which the Connection Exchange section shows as
        ``[REDACTED]`` right under the reason. The reason says no place."""
        match = Verify.model_validate({"jmespath": {"@": {"eq": expected}}}).jmespath
        rendered = rendering_module.rendered_match(match, {})
        found = carrier_module._message_miss(match, rendered, DEFAULT_REDACTION, rendering_module.listed_expectations(rendered, DEFAULT_REDACTION), message)
        assert found is not None
        assert "CANARY" not in found.reason
        assert "first difference" not in found.reason

    def test_reserved_name_saved_dynamically_is_warned_of(self):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", greeting={"a": 1})
        carrier, scenario = self._carrier(
            [{"name": "s", "connection": {"name": "dev", "open": True}, "response": [{"save": {"user_functions": ["tests.unit.connections_test_helpers:saves_message"]}}]}]
        )
        with pytest.warns(ScenarioValidationWarning, match="reserved name 'message': inside response steps it is shadowed by the message the stage took"):
            assert self._run(carrier, scenario) == ["passed"]

    @pytest.mark.parametrize(
        ("stage", "variables", "failure"),
        [
            # A send that renders to text, not an object.
            (
                {"name": "s", "connection": {"name": "dev", "send": "{{ payload }}"}},
                {"payload": "\\{{ x }}"},
                "failed: Stage 's': connection.send must render to an object, got str",
            ),
            # A matcher operand that renders to None, as a field's would.
            (
                {"name": "s", "connection": {"name": "dev", "expect": {"match": {"n": {"gt": "{{ nothing }}"}}, "timeout": 1}}},
                {"nothing": None},
                "failed: 'connection.expect.match.n.gt' was declared as '{{ nothing }}' but rendered to None*",
            ),
            # A template the response steps cannot render, on a connection stage.
            (
                {"name": "s", "connection": {"name": "dev", "open": True}, "response": [{"save": {"substitutions": [{"vars": {"x": "{{ 1 / 0 }}"}}]}}]},
                {},
                "failed: *division by zero*",
            ),
        ],
    )
    def test_what_the_scenario_cannot_render_fails_the_stage(self, stage, variables, failure):
        from tests.unit import connections_test_helpers as helpers

        helpers.peer("carrier", greeting={"a": 1})
        carrier, scenario = self._carrier([stage], substitutions=[{"vars": variables}] if variables else [])
        [outcome] = self._run(carrier, scenario)
        assert fnmatch.fnmatchcase(outcome, failure), outcome

    def test_message_too_deep_for_templates_fails_the_stage(self):
        from tests.unit import connections_test_helpers as helpers

        deep: dict = {}
        node = deep
        for _ in range(5000):
            node["a"] = {}
            node = node["a"]
        helpers.peer("carrier", greeting=deep)
        carrier, scenario = self._carrier([{"name": "s", "connection": {"name": "dev", "open": True}, "response": [{"verify": {"expressions": ["{{ true }}"]}}]}])
        [outcome] = self._run(carrier, scenario)
        assert outcome.startswith("failed: Stage 's': the message is nested too deeply for templates to read")

    def test_miss_reasons_without_message_redaction(self, monkeypatch):
        """With no message key listed, a miss reason is shown as it is."""
        from tests.unit import connections_test_helpers as helpers

        monkeypatch.setattr("pytest_httpchain.connections.LATE_WINDOW", 0)
        helpers.peer("carrier", reply=lambda message: [{"token": "visible"}])
        carrier, scenario = self._carrier(
            [{"name": "s", "connection": {"name": "dev", "send": {}, "expect": {"match": {"token": "{{ want }}"}, "timeout": 0.05}}}], substitutions=[{"vars": {"want": "other"}}]
        )
        carrier.redaction = Redaction()
        kept = self._recording(carrier)
        [outcome] = self._run(carrier, scenario)
        assert outcome.startswith("failed: Stage 's': no message on connection 'dev' matched")
        snapshot = kept[0][0]
        assert snapshot is not None
        [arrival] = snapshot.considered
        assert arrival.miss.reason == 'JMESPath \'token\' doesn\'t match: expected "other", got "visible"'

    def test_end_chain_resets_state_when_client_close_raises(self, caplog):
        from tests.unit import connections_test_helpers as helpers

        peer = helpers.peer("carrier")
        carrier, scenario = self._carrier([{"name": "open", "connection": {"name": "dev", "open": True}}])
        carrier.execute_stage(scenario.stages[0], {})

        class BrokenClient:
            def close(self):
                raise RuntimeError("client close failed")

        carrier.client = BrokenClient()  # ty: ignore[invalid-assignment]
        carrier.aborted = True
        with caplog.at_level(logging.ERROR, logger="pytest_httpchain.carrier"):
            carrier._end_chain()
        assert "Closing the HTTP client at the end of the chain failed: RuntimeError: client close failed" in caplog.text
        assert carrier.client is None
        assert not carrier.aborted
        assert peer.closes == 1
        assert carrier.connections == Connections()
