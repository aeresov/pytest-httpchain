"""rendering.py: what the guard every declared model is rendered through
refuses (a field a template rendered to None, named with its template and
what the None would have done, declared or in a model rendered whole) and
what it lets through (a None that means something, auth rendered whole in
any form), the relocated report of a verify value validated alone, and an
escape rendered once.

Where the carrier applies the guard, at each render site of a stage, is
pinned in test_carrier.py.
"""

import warnings
from collections import ChainMap
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, get_args

import pytest
from pydantic import AfterValidator, BaseModel, ValidationError
from pydantic_core import PydanticCustomError, PydanticKnownError

import pytest_httpchain.rendering as rendering_module
from pytest_httpchain.errors import SaveError, StageExecutionError, VerificationError
from pytest_httpchain.models import (
    AuthCredentials,
    BearerAuth,
    ClientConfig,
    ConnectionExpect,
    ConnectionStep,
    DigestAuth,
    FilesBody,
    FileSpec,
    JMESPathSave,
    JsonBody,
    ParallelConfig,
    ParallelForeachConfig,
    ParallelRepeatConfig,
    RegexSave,
    Request,
    ResponseBody,
    RetryConfig,
    Save,
    SSLConfig,
    SubstitutionsSave,
    UnquotedRefusal,
    UserFunctionKwargs,
    UserFunctionName,
    UserFunctionsSave,
    VarsSubstitution,
    Verify,
)
from pytest_httpchain.redaction import DEFAULT_REDACTION
from pytest_httpchain.rendering import _at, _replaced, listed_expectations, render_declared, render_save, rendered_match, verify_renderer
from pytest_httpchain.response_steps import RenderFailure, _declared_values
from pytest_httpchain.utils import path_segment
from tests.unit.helpers import IntAsStr, Proxy
from tests.unit.models.helpers import GRAPHQL_QUERY_TAG, OBJECT_TAG

# What a failure says in place of a validator's own message, where that can
# quote the value a template rendered.
NOT_SHOWN = "Not valid (the check's own message is not shown, as it can quote the value)"


class TestClientWiring:
    """The requests sent on the shared client: a request rendered declares
    only the fields it declared, so the client's own settings apply to the
    rest. The client and what it sends are pinned in test_carrier.py
    (TestClientWiring)."""

    def test_rendered_request_keeps_its_declared_fields(self):
        """Rendering dumped every field, defaults included, so the rendered
        request declared a timeout and a redirect setting it never had, and
        they overrode the client's."""
        rendered = render_declared(Request.model_validate({"url": "{{ u }}", "headers": {"A": "{{ a }}"}}), {"u": "http://t/", "a": "1"}, "request")
        assert rendered.model_fields_set == {"url", "headers"}


def _header_matcher(field: str) -> Verify:
    """A matcher whose ``field`` is templated beside a static check, so it
    still re-validates (a matcher needs one field set) once ``field`` is gone."""
    static = "not_contains" if field == "contains" else "contains"
    return Verify.model_validate({"headers": {"Location": {field: "{{ x }}", static: "/items"}}})


class TestRenderedAwayFields:
    """A field the scenario declared, whose template rendered to None, is
    refused. walk() re-validates the rendered model, but an optional field
    accepts None, so it arrived looking undeclared: the assertion went
    unchecked, the setting unapplied, and the stage was green. Only ``status``
    and ``body.schema`` used to be guarded; the guard now covers every model the
    carrier renders. Where validation rejects the None as well, the same message
    replaces pydantic's report for it. Each render site of a stage that applies
    the guard is pinned in test_carrier.py (TestRenderedAwayFields)."""

    RENDERS_NONE = ChainMap({"x": None})

    @pytest.mark.parametrize(
        ("where", "declared", "path"),
        [
            pytest.param("verify", Verify(status="{{ x }}"), "verify.status", id="verify-status"),
            pytest.param("verify", Verify(body=ResponseBody(schema="{{ x }}")), "verify.body.schema", id="verify-body-schema"),
            *(
                pytest.param("verify", _header_matcher(field), f"verify.headers.Location.{field}", id=f"header-{field}")
                for field in ("contains", "not_contains", "matches", "not_matches")
            ),
            # No limiter at all: the stage ran unthrottled.
            pytest.param("parallel", ParallelRepeatConfig.model_validate({"repeat": 2, "calls_per_sec": "{{ x }}"}), "parallel.calls_per_sec", id="calls-per-sec"),
            # Sent unauthenticated, or with the scenario-level credentials.
            pytest.param("request", Request.model_validate({"url": "http://t/", "auth": "{{ x }}"}), "request.auth", id="request-auth"),
            # Connected without the client certificate.
            pytest.param("ssl", SSLConfig(cert="{{ x }}"), "ssl.cert", id="ssl-cert"),
        ],
    )
    def test_rendered_away_field_is_refused(self, where, declared, path):
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, self.RENDERS_NONE, where)
        assert str(excinfo.value) == f"'{path}' was declared as " + "'{{ x }}' but rendered to None, which would silently disable it"

    def test_rendered_away_regex_group_says_what_it_would_have_saved(self):
        """A regex save's group left out does not disable the save: it saves
        the default group (group 1, or the whole match), so the refusal says
        that, not that the None would have disabled anything."""
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(RegexSave.model_validate({"regex": {"v": {"pattern": "(a)(b)", "group": "{{ x }}"}}}), self.RENDERS_NONE, "save")
        assert str(excinfo.value) == "'save.regex.v.group' was declared as '{{ x }}' but rendered to None, which would silently save the default group instead"

    @pytest.mark.parametrize("field", ["filename", "content_type"])
    def test_rendered_away_file_name_or_type_says_what_it_would_have_sent(self, field):
        """A multipart file's filename or content type left out is sent as
        the default one (the path's name, the guessed type), so the refusal
        says that."""
        declared = Request.model_validate({"url": "http://t/", "body": {"multipart": {"files": {"f": {"content": "c", field: "{{ x }}"}}}}})
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, self.RENDERS_NONE, "request")
        declared_as = f"'request.body.multipart.files.f.{field}' was declared as " + "'{{ x }}'"
        assert str(excinfo.value) == f"{declared_as} but rendered to None, which would silently send the default {field.replace('_', ' ')} instead"

    @pytest.mark.parametrize(
        "specs",
        [
            pytest.param([{"content": "a"}, {"content": "b", "filename": None}], id="list-of-dicts"),
            # `vars` objects in a tuple: the tuple is the list, each namespace
            # the file object it stands for.
            pytest.param((SimpleNamespace(content="a"), SimpleNamespace(content="b", filename=None)), id="tuple-of-namespaces"),
        ],
    )
    def test_file_objects_in_a_list_rendered_whole_are_refused_too(self, specs):
        """A list of file objects one template renders (``"f": "{{ specs }}"``)
        is a list of models known only once validated: each is checked as a
        model rendered whole, a key it set to None refused."""
        context = ChainMap({"specs": specs})
        declared = FilesBody.model_validate({"files": {"f": "{{ specs }}"}})
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, context, "request.body")
        assert str(excinfo.value) == "'request.body.files.f[1].filename' was declared as '{{ specs }}' but rendered to None, which would silently send the default filename instead"

    def test_other_list_rendered_whole_is_not_walked(self, monkeypatch):
        """Only a list of files holds models, one level deep: any other list
        a template renders, a JSON body of a million values say, holds none,
        and walking each of its items, and each list in them, doubled the time
        the body took to render."""
        calls = 0
        walk_whole = rendering_module._rendered_whole_away

        def counted(*args):
            nonlocal calls
            calls += 1
            return walk_whole(*args)

        monkeypatch.setattr(rendering_module, "_rendered_whole_away", counted)
        declared = Request.model_validate({"url": "http://t/", "method": "POST", "body": {"json": "{{ big }}"}})
        rendered = render_declared(declared, ChainMap({"big": [[i, i + 1] for i in range(1000)]}), "request")
        assert rendered.body.json[999] == [999, 1000]
        # The model's fields and the body's, but none of the list's items.
        assert calls < 50

    @pytest.mark.parametrize(
        ("spec", "sent"),
        [
            pytest.param({"path": "a.txt", "content": None, "base64": None}, FileSpec(path=Path("a.txt")), id="dict"),
            pytest.param(SimpleNamespace(content="a", path=None), FileSpec(content="a"), id="namespace"),
            pytest.param([{"content": "a", "path": None}], [FileSpec(content="a")], id="in-a-list"),
        ],
    )
    def test_file_object_rendered_whole_with_null_sources_is_sent(self, spec, sent):
        """A file object counts its sources by value: a None in the ones it
        does not use (a user function, a saved object filling every key) is
        not set, as in the same object written out, and disables nothing."""
        declared = FilesBody.model_validate({"files": {"f": "{{ spec }}"}})
        assert render_declared(declared, ChainMap({"spec": spec}), "request.body").files["f"] == sent

    @pytest.mark.parametrize(
        ("where", "declared", "path"),
        [
            # A multipart file's only source: "sets exactly one of: path,
            # content, base64", asking for what the scenario did set.
            pytest.param(
                "request",
                Request.model_validate({"url": "http://t/", "body": {"multipart": {"files": {"f": {"path": "{{ x }}"}}}}}),
                "request.body.multipart.files.f.path",
                id="multipart-file-path",
            ),
            # A matcher's only field: pydantic's report asked the scenario to
            # "set at least one of: contains, ..." — the field it did set.
            pytest.param("verify", Verify.model_validate({"headers": {"Location": {"contains": "{{ x }}"}}}), "verify.headers.Location.contains", id="single-field-matcher"),
            # A required field, which pydantic reported as "URL input should be
            # a string or URL", naming neither the template nor the None.
            pytest.param("request", Request.model_validate({"url": "{{ x }}"}), "request.url", id="required-field"),
            # A user-function name is a RootModel, dumped as its bare root value.
            pytest.param("auth", UserFunctionName("{{ x }}"), "auth", id="scenario-auth"),
            # A built-in's credential: not "no auth", which the stage would
            # have sent unauthenticated or with the scenario's credentials.
            pytest.param("request", Request.model_validate({"url": "http://t/", "auth": {"bearer": "{{ x }}"}}), "request.auth.bearer", id="request-auth-bearer"),
            pytest.param(
                "request",
                Request.model_validate({"url": "http://t/", "auth": {"basic": {"username": "u", "password": "{{ x }}"}}}),
                "request.auth.basic.password",
                id="request-auth-basic-password",
            ),
            pytest.param("auth", DigestAuth.model_validate({"digest": {"username": "{{ x }}", "password": "p"}}), "auth.digest.username", id="scenario-auth-digest-username"),
            pytest.param("verify", Verify.model_validate({"user_functions": ["{{ x }}"]}), "verify.user_functions[0]", id="function-name-in-a-list"),
            pytest.param("save", RegexSave.model_validate({"regex": {"v": {"pattern": "{{ x }}"}}}), "save.regex.v.pattern", id="regex-save-pattern"),
            pytest.param("save", RegexSave.model_validate({"regex": {"v": {"pattern": "(a)", "all": "{{ x }}"}}}), "save.regex.v.all", id="regex-save-all"),
            # A header is a dict's value, not a field, but one that is None is
            # no header: pydantic's "headers.X-Tenant: Input should be a valid
            # string" named neither the template nor the None.
            pytest.param("request", Request.model_validate({"url": "http://t/", "headers": {"X-Tenant": "{{ x }}"}}), "request.headers.X-Tenant", id="request-header"),
            pytest.param("client", ClientConfig.model_validate({"headers": {"X-Tenant": "{{ x }}"}}), "client.headers.X-Tenant", id="client-header"),
        ],
    )
    def test_rendered_away_field_validation_rejects_is_named(self, where, declared, path):
        """Nothing is silently disabled here — validation rejects the None — but
        the failure is still the guard's, naming the field and the template,
        without the "silently disable" clause that would not be true."""
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, self.RENDERS_NONE, where)
        assert str(excinfo.value) == f"'{path}' was declared as " + "'{{ x }}' but rendered to None"
        assert isinstance(excinfo.value.__cause__, ValidationError)

    @pytest.mark.parametrize(
        "template",
        [
            pytest.param("{{ {'contains': x, 'not_contains': 'error'} }}", id="built-by-the-expression"),
            # Saved whole from the response: a JMESPath multiselect such as
            # `{contains: no_such_key, not_contains: 'error'}` gives the key null.
            pytest.param("{{ matcher }}", id="saved-whole"),
        ],
    )
    def test_matcher_rendered_whole_is_refused_too(self, template):
        """A header matcher written as one template is a string until it renders,
        so its fields are known only from the validated matcher: a key the
        rendered mapping set to None is refused like a declared field (the static
        sibling kept the matcher valid, and ``contains`` went unchecked)."""
        context = self.RENDERS_NONE.new_child({"matcher": {"contains": None, "not_contains": "error"}})
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(Verify.model_validate({"headers": {"Location": template}}), context, "verify")
        assert str(excinfo.value) == f"'verify.headers.Location.contains' was declared as {template!r} but rendered to None, which would silently disable it"

    @pytest.mark.parametrize("source", ["saved", "vars"])
    def test_regex_capture_rendered_whole_is_refused_too(self, source):
        """A ``save.regex`` entry written as one template renders a capture
        object, as a header matcher can be: a key it set to None is refused,
        from a saved object or from a ``vars`` one (a namespace), saying what
        the None would have done, as for a group declared as a template."""
        capture = {"pattern": "(a)(b)", "group": None}
        context = ChainMap(VarsSubstitution(vars={"capture": capture}).vars) if source == "vars" else {"capture": capture}
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(RegexSave.model_validate({"regex": {"v": "{{ capture }}"}}), context, "save")
        assert str(excinfo.value) == "'save.regex.v.group' was declared as '{{ capture }}' but rendered to None, which would silently save the default group instead"

    @pytest.mark.parametrize(
        ("declared", "context", "path", "invalid"),
        [
            # None is a valid auth: before, the refusal alone was reported, and
            # the url error was only in its __cause__.
            pytest.param(Request.model_validate({"url": "{{ u }}", "auth": "{{ x }}"}), {"u": "ftp://t/", "x": None}, "request.auth", "url", id="beside-a-none-that-validates"),
            pytest.param(
                Verify.model_validate({"status": "{{ u }}", "headers": {"H": {"contains": "{{ x }}", "not_contains": "e"}}}),
                {"u": 999, "x": None},
                "verify.headers.H.contains",
                "status",
                id="beside-a-matcher-field",
            ),
            # None is invalid for timeout too, but that is the refusal's to say:
            # the report lists only what else is wrong.
            pytest.param(
                Request.model_validate({"url": "{{ u }}", "timeout": "{{ x }}"}), {"u": "ftp://t/", "x": None}, "request.timeout", "url", id="beside-a-none-that-is-rejected"
            ),
        ],
    )
    def test_other_validation_errors_are_reported_under_the_refusal(self, declared, context, path, invalid):
        """A rendered-away field does not hide a validation error it did not
        cause, nor take the blame for it: the refusal comes first, then
        pydantic's report on the rest, found by validating again with the
        declared templates back in place."""
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, context, path.split(".")[0])
        refusal, *report = str(excinfo.value).split("\n")
        assert refusal == f"'{path}' was declared as " + "'{{ x }}' but rendered to None"
        if invalid == "status":
            # A verify step's failure names the template of the other value too.
            assert report.pop(0) == "'verify.status' was declared as '{{ u }}' but rendered to a value that is not valid there (int):"
        assert {line.split(".")[0] for line in report[1:] if not line.startswith(" ")} == {invalid}

    @pytest.mark.parametrize(("value", "kind"), [(42, "int"), (1.5, "float")])
    @pytest.mark.parametrize(
        ("where", "declared"),
        [
            pytest.param("request", Request.model_validate({"url": "http://t/", "headers": {"X-Tenant": "{{ tenant_id }}"}}), id="request"),
            pytest.param("client", ClientConfig.model_validate({"headers": {"X-Tenant": "{{ tenant_id }}"}}), id="client"),
        ],
    )
    def test_header_rendered_to_a_number_is_named_with_what_to_write(self, where, declared, value, kind):
        """A whole-value template keeps its value's type, and a header is
        text, so the ids, counts and timestamps headers carry failed as
        pydantic's "headers.X-Tenant: Input should be a valid string", naming
        neither the template nor what it rendered. The type is named, never
        the value: a header can carry a credential."""
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, {"tenant_id": value}, where)
        assert str(excinfo.value) == f"'{where}.headers.X-Tenant' was declared as '{{{{ tenant_id }}}}' but rendered to {kind}; a header is text: write '{{{{ str(tenant_id) }}}}'"
        assert isinstance(excinfo.value.__cause__, ValidationError)

    def test_header_rendered_to_a_number_does_not_hide_another_error(self):
        """As beside a rendered-away field: the first refusal, then pydantic's
        report on what the templates, put back, do not account for."""
        declared = Request.model_validate({"url": "{{ u }}", "headers": {"X-Count": "{{ len(items) }}", "X-Tenant": "{{ x }}"}})
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(declared, {"u": "ftp://t/", "items": [1, 2], "x": None}, "request")
        refusal, report = str(excinfo.value).split("\n", 1)
        assert refusal == "'request.headers.X-Count' was declared as '{{ len(items) }}' but rendered to int; a header is text: write '{{ str(len(items)) }}'"
        assert {line.split(".")[0] for line in report.splitlines()[1:] if not line.startswith(" ")} == {"url"}

    @pytest.mark.parametrize("value", [True, ["a"], {"a": 1}], ids=["boolean", "list", "object"])
    def test_header_rendered_to_anything_else_keeps_the_validation_report(self, value):
        """str() is what to write for a number alone."""
        with pytest.raises(ValidationError, match=r"headers\.X-Tenant\n  Input should be a valid string"):
            render_declared(Request.model_validate({"url": "http://t/", "headers": {"X-Tenant": "{{ x }}"}}), {"x": value}, "request")

    def test_invalid_value_other_than_none_keeps_the_validation_report(self):
        """Only a rendered-away field is the guard's to name: any other value
        validation rejects surfaces as pydantic reports it."""
        with pytest.raises(ValidationError, match="timeout"):
            render_declared(Request.model_validate({"url": "http://t/", "timeout": "{{ x }}"}), {"x": "slow"}, "request")

    @pytest.mark.parametrize(
        ("url", "reason"),
        [
            pytest.param("http://t/?key=s3cret ", "URL must not start or end with a space or control character", id="space"),
            pytest.param("http://t%2e/?key=s3cret", "URL host must not be percent-encoded (httpx sends it undecoded)", id="host"),
        ],
    )
    def test_a_url_a_template_rendered_is_refused_without_quoting_it(self, url, reason):
        """The reason, less the URL it ends with for one written out: a
        rendered one can hold a key in its query."""
        with pytest.raises(ValidationError) as excinfo:
            render_declared(Request.model_validate({"url": "{{ x }}"}), {"x": url}, "request")
        assert str(excinfo.value).splitlines()[2] == f"  Value error, {reason} [type=value_error]"
        assert "s3cret" not in str(excinfo.value)

    @pytest.mark.parametrize(
        "graphql",
        [
            pytest.param({"query": "query A { a } query B { b }", "operation_name": "{{ x }}"}, id="name"),
            pytest.param({"query": "{{ q }}", "operation_name": "C"}, id="query"),
            pytest.param({"query": "{{ q }}"}, id="no-name"),
            # A fault of the query alone, found here where its text holds braces.
            pytest.param({"query": "{{ twice }}", "operation_name": "A"}, id="two-of-one-name"),
        ],
    )
    def test_the_operations_of_a_rendered_query_are_refused_naming_the_fields(self, graphql):
        """The error stands at the GraphQL object, whose variables can be a
        template too, so the message names the two fields it is about, and
        quotes neither the name nor the query's operations."""
        declared = Request.model_validate({"url": "http://t/", "method": "POST", "body": {"graphql": graphql}})
        with pytest.raises(ValidationError) as excinfo:
            render_declared(declared, {"x": "s3cret", "q": "query s3cret { a } query B { b }", "twice": 'query A { a(x: "{{ s3cret }}") } query A { b }'}, "request")
        assert str(excinfo.value).splitlines()[1:3] == [
            "body.graphql.graphql",
            "  The query's operations or its operation_name are not valid (the check's own message is not shown, as it can quote the value) [type=value_error]",
        ]
        assert "s3cret" not in str(excinfo.value)

    @pytest.mark.parametrize(
        ("graphql", "context", "error"),
        [
            pytest.param(
                {"query": "{{ q }}"},
                {"q": "query A { a } query A { b }"},
                [
                    f"body.graphql.graphql.query.{GRAPHQL_QUERY_TAG}",
                    f"  {NOT_SHOWN} [type=value_error]",
                ],
                id="value-refusal",
            ),
            # As the scenario loads, the hint stays beside a type refusal: a
            # string there may have been meant as a template. This one was.
            pytest.param(
                {"query": "{ a }", "variables": "{{ v }}"},
                {"v": "x"},
                [
                    f"body.graphql.graphql.variables.`{OBJECT_TAG}`",
                    "  Input should be a valid dictionary [type=dict_type]",
                ],
                id="type-refusal",
            ),
        ],
    )
    def test_rendered_literal_refused_is_not_told_to_hold_a_template(self, graphql, context, error):
        """A value a template rendered that its field's other member refuses
        fails on that member's error alone: the template branch's "Must contain
        at least one template expression" beside it read as if the template
        had gone missing."""
        declared = Request.model_validate({"url": "http://t/", "method": "POST", "body": {"graphql": graphql}})
        with pytest.raises(ValidationError) as excinfo:
            render_declared(declared, context, "request")
        assert str(excinfo.value).splitlines()[:3] == ["1 validation error for Request", *error]

    @pytest.mark.parametrize(
        ("declared", "context"),
        [
            pytest.param(Verify(), RENDERS_NONE, id="undeclared"),
            pytest.param(Verify(status="{{ x }}"), {"x": 200}, id="rendered-to-a-value"),
            # A JSON body of null, which request_builder sends as such.
            pytest.param(Request.model_validate({"url": "http://t/", "body": {"json": "{{ x }}"}}), RENDERS_NONE, id="json-body"),
            pytest.param(Verify(description="{{ x }}"), RENDERS_NONE, id="description"),
            # Values handed on rather than fields left undeclared: a query
            # parameter (httpx sends `?q=`), a user-function kwarg.
            pytest.param(Request.model_validate({"url": "http://t/", "params": {"q": "{{ x }}"}}), RENDERS_NONE, id="param-value"),
            pytest.param(Request.model_validate({"url": "http://t/", "auth": {"name": "mod:fn", "kwargs": {"token": "{{ x }}"}}}), RENDERS_NONE, id="kwarg-value"),
            # The same in a call a template rendered whole: kwargs is a map.
            pytest.param(
                Request.model_validate({"url": "http://t/", "auth": "{{ call }}"}), {"call": {"name": "mod:fn", "kwargs": {"token": None}}}, id="kwarg-value-rendered-whole"
            ),
            # A matcher rendered whole checks only the keys it has: a left-out
            # key was never declared.
            pytest.param(Verify.model_validate({"headers": {"Location": "{{ matcher }}"}}), {"matcher": {"not_contains": "error"}}, id="matcher-rendered-whole"),
        ],
    )
    def test_none_that_means_something_passes(self, declared, context):
        render_declared(declared, context, "model")

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            pytest.param(False, False, id="false"),
            pytest.param({"bearer": "tok"}, BearerAuth(bearer="tok"), id="builtin"),
            pytest.param("mod:fn", UserFunctionName("mod:fn"), id="function-name"),
        ],
    )
    @pytest.mark.parametrize("source", ["saved", "vars"])
    def test_auth_rendered_whole_takes_any_form(self, value, expected, source):
        """A request's auth written as one template is whatever it renders to,
        ``false`` included; only None is refused (above). From ``vars``, an
        object is a namespace, which stands for the object it was written as:
        refused, the stage failed where ``validate`` had passed it."""
        context = ChainMap(VarsSubstitution(vars={"a": value}).vars) if source == "vars" else {"a": value}
        rendered = render_declared(Request.model_validate({"url": "http://t/", "auth": "{{ a }}"}), context, "request")
        assert rendered.auth == expected

    @pytest.mark.parametrize(
        ("auth", "expected"),
        [
            # A whole call from a vars object: its kwargs as written inline,
            # dicts all the way down.
            pytest.param("{{ call }}", UserFunctionKwargs(name=UserFunctionName("mod:fn"), kwargs={"config": {"realm": "r"}}), id="call-whole"),
            # A kwarg a template rendered is handed on as it is, as any user
            # function's is.
            pytest.param(
                {"name": "mod:fn", "kwargs": {"config": "{{ config }}"}},
                UserFunctionKwargs(name=UserFunctionName("mod:fn"), kwargs={"config": SimpleNamespace(realm="r")}),
                id="kwarg-rendered",
            ),
            # Credentials from a vars object, put in place by the expression.
            pytest.param("{{ {'digest': login} }}", DigestAuth(digest=AuthCredentials(username="u", password="p")), id="credentials-rendered"),
        ],
    )
    def test_auth_from_vars_objects(self, auth, expected):
        context = ChainMap(
            VarsSubstitution(vars={"call": {"name": "mod:fn", "kwargs": {"config": {"realm": "r"}}}, "config": {"realm": "r"}, "login": {"username": "u", "password": "p"}}).vars
        )
        rendered = render_declared(Request.model_validate({"url": "http://t/", "auth": auth}), context, "request")
        assert rendered.auth == expected


class TestVerifyObjectsFromVars:
    """``vars`` turns each object into a SimpleNamespace, and walk()'s
    re-validation of a rendered verify step refused one where the step takes an
    object: a ``body.schema`` or a header matcher written as one template over
    ``vars`` failed the stage with pydantic's report, while the same template
    over a saved value worked. Each is now the object it was declared as; the
    checks it then makes are pinned in test_carrier.py
    (TestVerifyObjectsFromVars)."""

    @staticmethod
    def _context(**values):
        return ChainMap(VarsSubstitution(vars=values).vars)

    def test_matcher_key_set_to_none_is_refused(self):
        """As for a matcher saved whole from the response
        (``TestRenderedAwayFields``): a key it sets to None is refused."""
        context = self._context(matcher={"contains": None, "not_contains": "error"})
        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(Verify.model_validate({"headers": {"Location": "{{ matcher }}"}}), context, "verify")
        assert str(excinfo.value) == "'verify.headers.Location.contains' was declared as '{{ matcher }}' but rendered to None, which would silently disable it"


class TestVerifyRenderedValueByValue:
    """A verify step renders one value at a time, a list item validated alone,
    at index 0: its errors are moved back to the item's place in the step
    (`rendering._refused`). The step's failures, one per value that fails,
    are pinned in test_carrier.py (TestVerifyRenderedValueByValue)."""

    def test_relocated_report_reads_as_pydantic_wrote_it(self):
        """Its own errors rebuilt with their context, link included; a custom
        one, whose template is gone, with its type and message. Without its
        input, as `Verify` raised it. Errors of the scenario's own text, as
        here, keep their words."""
        custom = PydanticCustomError("custom_kind", "Custom {text}", {"text": "words"})
        error = ValidationError.from_exception_data(
            "Verify",
            [
                {"type": "value_error", "loc": ("body", "matches", 0), "input": "(", "ctx": {"error": ValueError("Invalid regular expression")}},
                {"type": custom, "loc": ("body", "matches", 0, "x"), "input": 1},
                {"type": "missing", "loc": ("status",), "input": {}},
            ],
            hide_input=True,
        )
        declared = Verify.model_validate({"body": {"matches": ["a"]}})
        message, moved = rendering_module._refused("verify", declared, {}, error, rendering_module._relocation(("body", "matches", 0), ("body", "matches", 7)))
        assert message == str(moved) == str(error).replace("body.matches.0", "body.matches.7")
        assert [(e["type"], e["loc"], e["msg"]) for e in moved.errors()] == [
            ("value_error", ("body", "matches", 7), "Value error, Invalid regular expression"),
            ("custom_kind", ("body", "matches", 7, "x"), "Custom words"),
            ("missing", ("status",), "Field required"),
        ]


class TestRenderedSaveValue:
    """A value a save step's template rendered that does not validate is the
    step's `SaveError`, which no attempt retries: pydantic's report, under the
    template the value was declared as. The report is without its input,
    which is what the template rendered: a saved token's text, which the
    stage's report writes as ``[REDACTED]`` where the response body holds it.
    Its type alone is named."""

    @staticmethod
    def _failure(declared, context: dict) -> list[str]:
        """The failure's lines, less pydantic's link, which names its version."""
        with pytest.raises(SaveError) as excinfo:
            render_save(declared, context)
        assert excinfo.value.retryable is False
        return [line for line in str(excinfo.value).split("\n") if "For further information visit" not in line]

    @pytest.mark.parametrize(
        ("declared", "lines"),
        [
            pytest.param(
                JMESPathSave.model_validate({"jmespath": {"id": "items[?k=={{ token }}]"}}),
                [
                    "'save.jmespath.id' was declared as 'items[?k=={{ token }}]' but rendered to a value that is not valid there (str):",
                    "1 validation error for JMESPathSave",
                    "jmespath.id.function-after[validate_jmespath_expression(), str]",
                    "  Value error, Invalid JMESPath expression [type=value_error]",
                ],
                id="expression",
            ),
            # Over 50 characters, pydantic showed the two ends of it.
            pytest.param(
                JMESPathSave.model_validate({"jmespath": {"id": "items[?size > `1`] | [0].some.path {{ token }} | some.more.of.the.path.after.it"}}),
                [
                    "'save.jmespath.id' was declared as 'items[?size > `1`] | [0].some.path {{ token }} | some.more.of.the.path.after.it'"
                    " but rendered to a value that is not valid there (str):",
                    "1 validation error for JMESPathSave",
                    "jmespath.id.function-after[validate_jmespath_expression(), str]",
                    "  Value error, Invalid JMESPath expression [type=value_error]",
                ],
                id="long-expression",
            ),
            pytest.param(
                RegexSave.model_validate({"regex": {"id": "({{ token }}"}}),
                [
                    "'save.regex.id' was declared as '({{ token }}' but rendered to a value that is not valid there (str):",
                    "1 validation error for RegexSave",
                    "regex.id.pattern.function-after[validate_regex_pattern(), str]",
                    "  Value error, Invalid regular expression [type=value_error]",
                ],
                id="pattern",
            ),
            # Named where the step declares it, less the tags pydantic gives
            # a union's members.
            pytest.param(
                RegexSave.model_validate({"regex": {"id": {"pattern": "({{ token }}", "all": True}}}),
                [
                    "'save.regex.id.pattern' was declared as '({{ token }}' but rendered to a value that is not valid there (str):",
                    "1 validation error for RegexSave",
                    "regex.id.capture.pattern.function-after[validate_regex_pattern(), str]",
                    "  Value error, Invalid regular expression [type=value_error]",
                ],
                id="pattern-of-an-object",
            ),
            # The template is named, and the type of what it rendered, not of
            # the value inside it that is refused, and the report's location
            # ends at the template: past it are the keys of what it rendered.
            pytest.param(
                RegexSave.model_validate({"regex": {"id": "{{ {'pattern': '(' + token} }}"}}),
                [
                    """'save.regex.id' was declared as "{{ {'pattern': '(' + token} }}" but rendered to a value that is not valid there (dict):""",
                    "1 validation error for RegexSave",
                    "regex.id",
                    "  Value error, Invalid regular expression [type=value_error]",
                ],
                id="object-rendered-whole",
            ),
            pytest.param(
                RegexSave.model_validate({"regex": {"id": "{{ {'pattern': 'a', token: 1} }}"}}),
                [
                    """'save.regex.id' was declared as "{{ {'pattern': 'a', token: 1} }}" but rendered to a value that is not valid there (dict):""",
                    "1 validation error for RegexSave",
                    "regex.id",
                    "  Extra inputs are not permitted [type=extra_forbidden]",
                ],
                id="key-of-an-object-rendered-whole",
            ),
            # A validator's own message, where it can quote the value.
            pytest.param(
                UserFunctionsSave.model_validate({"user_functions": [{"name": "{{ token }}", "kwargs": {"a": 1}}]}),
                [
                    "'save.user_functions[0].name' was declared as '{{ token }}' but rendered to a value that is not valid there (str):",
                    "3 validation errors for UserFunctionsSave",
                    "user_functions.0.UserFunctionName.function-after[validate_function_import_name(), str]",
                    "  Input should be a valid string [type=string_type]",
                    "user_functions.0.UserFunctionName.function-after[validate_partial_template_str(), str]",
                    "  Input should be a valid string [type=string_type]",
                    "user_functions.0.UserFunctionKwargs.name.function-after[validate_function_import_name(), str]",
                    f"  {NOT_SHOWN} [type=value_error]",
                ],
                id="function-name",
            ),
            pytest.param(
                RegexSave.model_validate({"regex": {"id": {"pattern": "(a)", "all": "{{ token }}"}}}),
                [
                    "'save.regex.id.all' was declared as '{{ token }}' but rendered to a value that is not valid there (str):",
                    "2 validation errors for RegexSave",
                    "regex.id.capture.all.literal[True,False]",
                    "  Input should be True or False [type=literal_error]",
                    "regex.id.capture.all.function-after[validate_template_expression(), str]",
                    f"  {NOT_SHOWN} [type=value_error]",
                ],
                id="text-where-only-a-template-is-taken",
            ),
            # A group the pattern does not have is refused of the entry, by a
            # check of its own, which names no one template.
            pytest.param(
                RegexSave.model_validate({"regex": {"id": {"pattern": "(?P<id>a)", "group": "{{ token[:6] }}"}}}),
                ["1 validation error for RegexSave", "regex.id.capture", f"  {NOT_SHOWN} [type=value_error]"],
                id="group-the-pattern-lacks",
            ),
            # Each template once, whatever the number of its errors.
            pytest.param(
                JMESPathSave.model_validate({"jmespath": {"id": "items[?k=={{ token }}]", "ok": "a.b", "name": "{{ token }}["}}),
                [
                    "'save.jmespath.id' was declared as 'items[?k=={{ token }}]' but rendered to a value that is not valid there (str):",
                    "'save.jmespath.name' was declared as '{{ token }}[' but rendered to a value that is not valid there (str):",
                    "2 validation errors for JMESPathSave",
                    "jmespath.id.function-after[validate_jmespath_expression(), str]",
                    "  Value error, Invalid JMESPath expression [type=value_error]",
                    "jmespath.name.function-after[validate_jmespath_expression(), str]",
                    "  Value error, Invalid JMESPath expression [type=value_error]",
                ],
                id="two-expressions",
            ),
        ],
    )
    def test_the_failure_names_the_template_and_shows_nothing_it_rendered(self, declared, lines):
        assert self._failure(declared, {"token": "CANARY-9f8e7d"}) == lines

    def test_a_value_rendered_to_none_is_said_to_be(self):
        """None is no secret, and says what went wrong: an expression is a
        dict's value, which the guard hands on (`_rendered_away`)."""
        assert self._failure(JMESPathSave.model_validate({"jmespath": {"id": "{{ gone }}"}}), {"gone": None})[:3] == [
            "'save.jmespath.id' was declared as '{{ gone }}' but rendered to a value that is not valid there (None):",
            "2 validation errors for JMESPathSave",
            "jmespath.id.function-after[validate_jmespath_expression(), str]",
        ]

    @pytest.mark.parametrize(
        ("loc", "keys", "template", "read"),
        [
            pytest.param(("headers", "A", "str"), ("headers", "A"), "{{ a }}", 2, id="a-member-s-tag-after-it"),
            pytest.param(("headers", "B", "a-tag", "matches", "x"), ("headers", "B", "matches"), "({{ b }}", 4, id="a-member-s-tag-before-it"),
            pytest.param(("user_functions", 0, "UserFunctionName", "root"), ("user_functions", 0), "{{ f }}", 2, id="a-function-s-name"),
            pytest.param(("user_functions", 3), ("user_functions",), None, 1, id="an-index-it-does-not-hold"),
            pytest.param(("status", "k"), ("status",), None, 1, id="a-field-it-leaves-unset"),
            pytest.param((), (), None, 0, id="the-step-itself"),
        ],
    )
    def test_an_error_s_location_is_read_as_far_as_the_step_declares_it(self, loc, keys, template, read):
        declared = Verify.model_validate({"headers": {"A": "{{ a }}", "B": {"matches": "({{ b }}"}}, "user_functions": ["{{ f }}"]})
        found, at, count = rendering_module._declared_at(declared, loc)
        assert (found, at if isinstance(at, str) else None, count) == (keys, template, read)

    @pytest.mark.parametrize(
        ("value", "loc", "keys"),
        [
            pytest.param({"dict": {"b": "x"}, "a": "{{ t }}"}, ("dict", "a", "dict", "b"), ("a",), id="beside-a-key-of-that-name"),
            pytest.param({"dict": {"a": "{{ t }}"}, "a": "x"}, ("dict", "dict", "dict", "a", "dict", "a"), ("dict", "a"), id="within-a-key-of-that-name"),
            pytest.param({"dict": "{{ t }}"}, ("dict", "dict", "dict", "a"), ("dict",), id="at-a-key-of-that-name"),
            pytest.param([{"dict": 1, "a": "{{ t }}"}], ("list", 0, "dict", "a", "dict", "b"), (0, "a"), id="in-a-list"),
            pytest.param({"dict": 1, "a": "{{ t }}"}, ("json-or-python[...]", "dict", "a", "dict", "b"), ("a",), id="after-a-tag-of-the-value-s-own"),
        ],
    )
    def test_a_json_object_s_tag_is_not_read_as_a_key(self, value, loc, keys):
        """Pydantic puts ``dict`` before each key of a JSON value's objects.
        Read as a key, it led past the template, and the location showed what
        was in the value the template rendered."""
        found, at, _ = rendering_module._declared_at(JsonBody(json=value), ("json", "json", *loc))
        assert (found, at) == (("json", *keys), "{{ t }}")

    @pytest.mark.parametrize(
        ("render", "start"),
        [
            pytest.param(
                lambda context: render_save(RegexSave.model_validate({"regex": {"dict": {"pattern": "(a)", "group": "{{ text }}"}, "capture": "b"}}), context),
                [
                    "'save.regex.dict.group' was declared as '{{ text }}' but rendered to a value that is not valid there (str):",
                    "3 validation errors for RegexSave",
                    "regex.dict.capture.group.constrained-int",
                ],
                id="regex",
            ),
            pytest.param(
                lambda context: rendered_match(ConnectionExpect.model_validate({"match": {"dict": {"gt": "{{ text }}"}, "matcher": 1}, "timeout": 1}).match, context),
                ["3 validation errors for match", "dict.matcher.gt.int"],
                id="expect-match",
            ),
            pytest.param(
                lambda context: rendered_match(ConnectionExpect.model_validate({"match": {"a": {"eq": {"dict": 1, "b": "{{ bag }}"}}}, "timeout": 1}).match, context),
                ["2 validation errors for match", ".dict.b"],
                id="object-of-a-matcher",
            ),
            pytest.param(
                lambda context: render_declared(ConnectionStep.model_validate({"name": "c", "send": {"a": {"dict": 1, "b": "{{ bag }}"}}}), context, "connection"),
                ["3 validation errors for ConnectionStep", ".dict.b"],
                id="send",
            ),
            pytest.param(
                lambda context: render_declared(Request.model_validate({"url": "http://t/", "body": {"files": {"dict": "{{ bag }}", "object": "f.bin"}}}), context, "request"),
                ["1 validation error for Request", "body.files.files.dict"],
                id="files",
            ),
        ],
    )
    def test_a_key_named_as_one_of_pydantic_s_tags(self, render, start):
        """A scenario may name a variable, an expression or a file ``dict``
        beside one named as the tag that follows in an error's location: read
        otherwise than as the key it is there, it led to the text of the
        other, and the report showed what the template rendered."""
        with pytest.raises((StageExecutionError, ValidationError)) as excinfo:
            render({"text": CANARY, "bag": {CANARY: {1}}})
        assert all(line.endswith(end) for line, end in zip(str(excinfo.value).split("\n"), start, strict=False))
        assert CANARY not in str(excinfo.value)


CANARY = "s3cret-CANARY"

# What a template renders where something else is taken: text, text that is no
# expression of any kind, text holding a lone surrogate (which JSON's `\ud800`
# is read as, and pydantic cannot encode in a message), a list and objects
# holding it, as a value and as a key, and an object no JSON text holds, refused
# where any JSON value is taken.
WRONG = [CANARY, f"({CANARY}[", f"{CANARY}\ud800", [CANARY], {"k": CANARY}, {f"{CANARY}\ud800": 1}, {CANARY: {1}}, SimpleNamespace(k=CANARY)]

_COMBINATIONS = {"combinations": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}], "ids": ["x", "y"]}
_THRESHOLDS = {"min_success_ratio": 0.5, "max_mean_ms": 1, "max_p50_ms": 1, "max_p95_ms": 1, "max_p99_ms": 1, "min_rps": 1}
_PARALLEL = {"max_concurrency": 1, "calls_per_sec": 1, "max_rate_limit_delay": 1, "collect_saves": True, "thresholds": _THRESHOLDS, "stats_as": "stats"}
_TEXT_CHECKS = {"contains": "a", "not_contains": "b", "matches": "a", "not_matches": "b"}
_MATCHER = {"eq": {"a": [1]}, "ne": {"dict": 1, "a": [1]}, "gt": 1, "ge": 1, "lt": 1, "le": 1, **_TEXT_CHECKS, "type": "string", "length": 1}
_FUNCTIONS = ["m:f", {"name": "m:f", "kwargs": {"a": {"b": [1]}}}]
_FILE = {"content": "a", "filename": "f", "content_type": "text/plain"}

# The blocks the guard renders, by the name their messages give them, as a
# scenario writes them: between a block's rows, each field is set of each
# model the block can hold (`test_the_blocks_set_every_field`). Keys the
# scenario chooses are named as the tags of an error's location, too.
BLOCKS = [
    ("save", JMESPathSave, {"description": "d", "jmespath": {"a": "b"}}),
    ("save", RegexSave, {"description": "d", "regex": {"a": "b", "dict": {"pattern": "(a)", "group": 1, "all": True}, "capture": "b"}}),
    ("save", UserFunctionsSave, {"description": "d", "user_functions": _FUNCTIONS}),
    (
        "verify",
        Verify,
        {
            "description": "d",
            "status": [200, "2xx"],
            "headers": {"A": "b", "dict": _TEXT_CHECKS, "matcher": "b"},
            "jmespath": {"a": [1, {"b": 1}], "dict": _MATCHER, "matcher": 1, "value": 1},
            "expressions": ["{{ 1 }}"],
            "user_functions": _FUNCTIONS,
            "body": {"schema": {"type": "object", "properties": {"a": {"type": "string"}}}, **{check: [text] for check, text in _TEXT_CHECKS.items()}},
        },
    ),
    ("parallel", ParallelRepeatConfig, {"repeat": 2, **_PARALLEL}),
    ("parallel", ParallelForeachConfig, {"foreach": [{"individual": {"a": [1, {"b": 1}]}, "ids": ["x", "y"]}, _COMBINATIONS], **_PARALLEL}),
    ("retry", RetryConfig, {"attempts": 2, "delay": 1, "backoff": 2, "max_delay": 3, "on": ["verify", "save"]}),
    ("ssl", SSLConfig, {"verify": "ca.pem", "cert": ["c.pem", "k.pem"]}),
    (
        "client",
        ClientConfig,
        {
            "base_url": "http://t/",
            "headers": {"A": "b"},
            "params": {"a": [1]},
            "timeout": 1,
            "follow_redirects": True,
            "max_redirects": 1,
            "proxy": "http://t/",
            "http2": True,
            "max_connections": 1,
            "max_keepalive_connections": 1,
        },
    ),
    *(
        ("request", Request, {"url": "http://t/", "method": "POST", "params": {"a": [1]}, "headers": {"A": "b"}, "timeout": 1, "allow_redirects": True, "auth": auth, "body": body})
        for auth, body in [
            ({"basic": {"username": "u", "password": "p"}}, {"json": {"json": "a", "dict": {"c": 1}, "a": [1, {"b": 1}]}}),
            ({"digest": {"username": "u", "password": "p"}}, {"xml": "<a/>"}),
            ({"bearer": "t"}, {"form": {"a": [1]}}),
            ("m:f", {"text": "a"}),
            ({"name": "m:f", "kwargs": {"a": 1}}, {"base64": "YQ=="}),
            (False, {"binary": "f.bin"}),
            (False, {"bytes": "{{ b }}"}),
            (False, {"msgpack": {"a": [1]}}),
            (False, {"files": {"a": "f.bin", "dict": ["f.bin", _FILE], "list": "f.bin", "object": "f.bin"}}),
            (False, {"multipart": {"fields": {"a": "b", "c": [1, True]}, "files": {"dict": {"path": "f.bin"}, "b": [{"base64": "YQ=="}], "object": "f.bin"}}}),
            (False, {"graphql": {"query": "query A($v: Int) { a(v: $v) } query B { b }", "variables": {"v": {"dict": 1, "w": 1}}, "operation_name": "A"}}),
        ]
    ),
]


def _places(value: Any, at: tuple[str | int, ...] = ()) -> Iterator[tuple[str | int, ...]]:
    """Each place in a block as a scenario writes it, its own first."""
    yield at
    for key, inner in value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ():
        yield from _places(inner, (*at, key))


def _models(annotation: Any) -> set[type[BaseModel]]:
    """The models a value of the type ``annotation`` can hold, itself among them."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        return {annotation}.union(*(_models(field.annotation) for field in annotation.model_fields.values()))
    return set().union(*map(_models, get_args(annotation)))


def _set_fields(value: Any) -> Iterator[tuple[type[BaseModel], str]]:
    """Each field set of each model ``value`` holds."""
    match value:
        case BaseModel():
            for name in value.model_fields_set:
                yield type(value), name
                yield from _set_fields(getattr(value, name))
        case dict() | list() | tuple():
            for inner in value.values() if isinstance(value, dict) else value:
                yield from _set_fields(inner)


class TestNothingRenderedIsShown:
    """A failure never shows the value a template rendered: denied for every
    error of pydantic's or a validator's at once (`rendering._refused`), not
    by each validator's own wording, so that the rule holds for the next one
    as well."""

    @staticmethod
    def _failures(where: str, declared: BaseModel, rendered: Any) -> list[BaseException]:
        """What ``declared`` fails with where ``{{ canary }}`` renders ``rendered``."""
        context = {"canary": rendered, "b": b"b"}
        try:
            if isinstance(declared, Verify):
                values = verify_renderer(declared, context)(list(_declared_values(declared, http=True)))
                return [value.error for value in values.values() if isinstance(value, RenderFailure)]
            render_save(declared, context) if where == "save" else render_declared(declared, context, where)
        except (StageExecutionError, ValidationError) as e:
            return [e]
        return []

    @pytest.mark.parametrize(("where", "model", "block"), [pytest.param(*row, id=f"{row[0]}-{i}") for i, row in enumerate(BLOCKS)])
    def test_whatever_a_template_renders_in_any_place(self, where, model, block):
        """Each place of the block that takes a template, which renders each
        wrong kind of value there, and where the block holds an object or a
        list, that one with the wrong kind at each place within it."""
        shown, unnamed, never_fails = set(), set(), set()
        for at in list(_places(block))[1:]:
            try:
                declared = model.model_validate(_replaced(block, at, "{{ canary }}"))
            except ValidationError:
                continue  # takes no template
            written = _at(block, at)
            failures = [failure for inner in _places(written) for wrong in WRONG for failure in self._failures(where, declared, _replaced(written, inner, wrong))]
            if not failures:
                never_fails.add(at)
            shown |= {(at, text) for failure in failures for text in (str(failure), str(failure.__cause__)) if CANARY in text}
            line = f"'{where}{''.join(map(path_segment, at))}' was declared as '{{{{ canary }}}}' but rendered to a value that is not valid there ("
            if not all(str(failure).startswith(line) for failure in failures):
                unnamed.add(at)
        assert shown == set()
        if where not in ("client", "request"):
            # The template is named, but where the check is of the object that
            # holds it: a group the pattern has, as many ids as values, the
            # same names in every combination.
            assert unnamed <= {("regex", "dict", "pattern"), ("foreach", 0, "individual", "a"), ("foreach", 1, "combinations")}
        # What takes any value: a function's arguments, a parameter set's
        # values, a query parameter's, a form field's, a body packed as it is,
        # and an expression, whose value is the check's to judge.
        takes_any = {"kwargs", "individual", "combinations", "params", "form", "msgpack", "expressions"}
        assert {at for at in never_fails if takes_any.isdisjoint(at)} == set()

    @pytest.mark.parametrize(
        ("where", "model", "block", "rendered", "place", "message"),
        [
            pytest.param(
                "verify",
                Verify,
                {"headers": {"A": "{{ canary }}"}},
                {},
                "headers.A",
                "Header matcher must set at least one of: contains, not_contains, matches, not_matches",
                id="header-matcher",
            ),
            pytest.param(
                "parallel",
                ParallelForeachConfig,
                {"foreach": [{"individual": {"a": "{{ canary }}"}, "ids": ["x", "y"]}]},
                [1],
                "foreach.0.individual",
                "Number of ids (2) must match number of values (1)",
                id="ids-of-values",
            ),
            pytest.param(
                "parallel",
                ParallelForeachConfig,
                {"foreach": [{"combinations": "{{ canary }}", "ids": ["x", "y"]}]},
                [{"a": 1}],
                "foreach.0.combinations",
                "Number of ids (2) must match number of combinations (1)",
                id="ids-of-combinations",
            ),
            pytest.param(
                "parallel",
                ParallelForeachConfig,
                {"foreach": [{"combinations": "{{ canary }}"}]},
                [{"a": 1}, {CANARY: 1}],
                "foreach.0.combinations",
                "Combination 1 has different parameters than combination 0",
                id="names-of-combinations",
            ),
            pytest.param(
                "request",
                Request,
                {"url": "http://t/", "body": {"files": {"f": "{{ canary }}"}}},
                {"path": CANARY, "content": CANARY},
                "body.files.files.f",
                "A file object sets exactly one of: path, content, base64, got path and content",
                id="file-object",
            ),
            pytest.param(
                "request",
                Request,
                {"url": "http://t/", "body": {"multipart": {"fields": {"f": "{{ canary }}"}}}},
                [CANARY, {"k": CANARY}],
                "body.multipart.multipart.fields.f",
                "A multipart field's list holds text, numbers or booleans, got an object at [1]",
                id="multipart-field",
            ),
            pytest.param(
                "client",
                ClientConfig,
                {"base_url": "{{ canary }}"},
                f"http://t/?key={CANARY}",
                "base_url.function-wrap[validate_base_url()]",
                "base_url must not have a query or fragment (the stage's URL would be appended after it; put default query parameters in client.params)",
                id="base-url",
            ),
        ],
    )
    def test_a_check_whose_message_quotes_nothing_keeps_it(self, where, model, block, rendered, place, message):
        [failure] = self._failures(where, model.model_validate(block), rendered)
        lines = str(failure).splitlines()
        assert (place, f"  Value error, {message} [type=value_error]") in zip(lines, lines[1:], strict=False)
        assert CANARY not in str(failure)

    def test_the_blocks_set_every_field(self):
        """So a field added to a model is swept once it is written above,
        which this test asks for. A ``substitutions`` save is rendered entry
        by entry, and never validated again."""
        held = {field for _, model, block in BLOCKS for field in _set_fields(model.model_validate(block))}
        takes = set().union(*map(_models, (Save, Verify, ParallelConfig, RetryConfig, SSLConfig, ClientConfig, Request))) - _models(SubstitutionsSave)
        missing = {(model.__name__, name) for model in takes for name in model.model_fields} - {(model.__name__, name) for model, name in held}
        assert missing == set()

    @pytest.mark.parametrize(
        ("refusal", "shown"),
        [
            pytest.param(lambda v: ValueError(f"{v} is no good"), NOT_SHOWN, id="ValueError"),
            pytest.param(lambda v: AssertionError(f"{v} is no good"), NOT_SHOWN, id="AssertionError"),
            pytest.param(lambda v: PydanticCustomError("custom_kind", "{v} is no good", {"v": v}), NOT_SHOWN, id="a-custom-error"),
            pytest.param(lambda v: PydanticCustomError("custom_kind", f"{v} is no good"), NOT_SHOWN, id="a-custom-error-without-context"),
            pytest.param(
                lambda v: PydanticKnownError("union_tag_invalid", {"tag": v, "discriminator": "d()", "expected_tags": "'a'"}), NOT_SHOWN, id="one-of-pydantic-s-that-quotes"
            ),
            pytest.param(lambda v: PydanticKnownError("greater_than", {"gt": 1}), "Input should be greater than 1", id="one-of-pydantic-s-that-does-not"),
            pytest.param(
                lambda v: PydanticKnownError("too_long", {"field_type": "Tuple", "max_length": 2, "actual_length": 3}),
                "Tuple should have at most 2 items after validation, not 3",
                id="one-of-pydantic-s-that-counts",
            ),
            pytest.param(lambda v: UnquotedRefusal("The value is no good"), "Value error, The value is no good", id="a-validator-that-says-it-quotes-nothing"),
        ],
    )
    def test_the_message_of_a_validator_yet_to_be_written(self, refusal, shown):
        """Denied unless it says it quotes nothing (`UnquotedRefusal`), or is
        pydantic's, written from the model alone."""

        def check(v: str) -> str:
            if "{{" not in v:
                raise refusal(v)
            return v

        class Block(BaseModel):
            setting: Annotated[str, AfterValidator(check)]

        with pytest.raises(StageExecutionError) as excinfo:
            render_declared(Block(setting="{{ canary }}"), {"canary": CANARY}, "retry")
        first, _, place, message, *_ = str(excinfo.value).split("\n")
        assert first == "'retry.setting' was declared as '{{ canary }}' but rendered to a value that is not valid there (str):"
        assert (place, message.rpartition(" [type=")[0]) == ("setting", f"  {shown}")


class TestEscapedBraces:
    """A declared model holding an escaped `\\{{` and no template is rendered
    all the same, since only rendering removes the escape: handed back as it
    was, it sent the backslash. What a template renders is final. The
    response steps' escapes, through a stage, are pinned in test_carrier.py
    (TestEscapedBraces)."""

    def test_request_with_only_an_escape_is_rendered(self):
        declared = Request.model_validate({"url": "http://t/", "headers": {"X-T": r"\{{name}}"}, "body": {"json": {"t": r"\{{ name }}"}}})
        rendered = render_declared(declared, {}, "request")
        assert (rendered.headers, rendered.body.json) == ({"X-T": "{{name}}"}, {"t": "{{ name }}"})

    def test_rendered_value_holding_an_escape_is_final(self):
        """A path a template rendered is validated again as it rendered: a
        value's `\\{{` is the value's own, never unescaped."""
        rendered = render_declared(Request.model_validate({"url": "http://t/", "body": {"binary": "{{ path }}"}}), {"path": r"files/\{{x}}.bin"}, "request")
        assert rendered.body.binary == Path(r"files/\{{x}}.bin")

    @pytest.mark.parametrize("context", [{}, {"name": "other"}], ids=["name-undefined", "name-defined"])
    @pytest.mark.parametrize(
        ("body", "path_of"),
        [
            pytest.param({"binary": r"data/\{{name}}.bin"}, lambda body: body.binary, id="binary"),
            pytest.param({"files": {"f": r"data/\{{name}}.bin"}}, lambda body: body.files["f"], id="files"),
            pytest.param({"files": {"f": {"path": r"data/\{{name}}.bin"}}}, lambda body: body.files["f"].path, id="file-object"),
            pytest.param({"multipart": {"files": {"f": [r"data/\{{name}}.bin"]}}}, lambda body: body.multipart.files["f"][0], id="multipart"),
        ],
    )
    def test_escaped_literal_path_renders_once(self, body, path_of, context):
        """A path with an escape is rendered once, as any value is: its
        `{{name}}` is the file's own braces, never a template, whatever the
        context holds. Unescaped as it loaded, it was rendered again: a stage
        failure on an undefined `name`, or another file. Its rendered text
        holds a template's syntax, so the field's template branch takes it as
        well as the path branch, and the smart union keeps it a `str`: the
        type pinned here, which the request builder reads as a path."""
        rendered = render_declared(Request.model_validate({"url": "http://t/", "method": "POST", "body": body}), context, "request")
        assert path_of(rendered.body) == "data/{{name}}.bin"

    def test_escaped_ssl_paths_render_once(self):
        """`ssl.verify` has no template branch, so it renders to a `Path`;
        a `cert` path whose rendered text holds braces stays a `str`, beside
        a `Path` rendered from a template."""
        declared = SSLConfig.model_validate({"verify": r"certs/\{{ca}}.pem", "cert": [r"certs/\{{c}}.pem", "{{ dir }}/k.pem"]})
        rendered = render_declared(declared, {"ca": "other", "c": "other", "dir": "keys"}, "ssl")
        assert (rendered.verify, rendered.cert) == (Path("certs/{{ca}}.pem"), ("certs/{{c}}.pem", Path("keys/k.pem")))
        assert isinstance(rendered.cert, tuple)
        assert [type(path) for path in (rendered.verify, *rendered.cert)] == [type(Path()), str, type(Path())]

    def test_graphql_query_with_only_an_escape_renders(self):
        """A literal judged as it renders loads, and renders to that text."""
        declared = Request.model_validate({"url": "http://t/", "method": "POST", "body": {"graphql": {"query": r'query { render(template: "Hello \{{name}}") }'}}})
        assert render_declared(declared, {}, "request").body.graphql.query == 'query { render(template: "Hello {{name}}") }'


class TestListedExpectations:
    """What a connection's rendered ``expect.match`` expects, as the
    redaction of a miss reads it (`listed_expectations`)."""

    FRAME = {"token": "s3cret", "raw": b"\x00\x01"}

    @pytest.mark.parametrize("key", ["eq", "ne", "contains", "not_contains"])
    def test_an_operand_holding_bytes_is_read_as_it_is(self, key):
        """A binary protocol's frame, an object holding bytes, rendered into
        a matcher's operand. Each operand was read by dumping the matcher,
        whose serializer takes JSON or bytes and no object holding them:
        pydantic warned, which under warnings as errors ended the stage with
        a traceback, and its warning quoted the operand, a listed key's value
        among it, where the miss beside it shows [REDACTED]."""
        match = ConnectionExpect.model_validate({"match": {"frame": {key: "{{ frame }}"}}, "timeout": 1}).match
        rendered = rendered_match(match, {"frame": self.FRAME})
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            assert listed_expectations(rendered, DEFAULT_REDACTION) == [{key: self.FRAME}]

    def test_a_refused_operand_posing_as_a_string_is_the_stage_s_failure(self):
        """A template on a listed key renders a value posing as a string (a
        proxy): validated again, it is refused, and the refusal is shown
        through the redaction, which read the value as the string it poses
        as and raised TypeError in the failure's place."""
        match = ConnectionExpect.model_validate({"match": {"token": "{{ t }}"}, "timeout": 1}).match
        with pytest.raises(VerificationError) as excinfo:
            rendered_match(match, {"t": Proxy("s3cret")})
        assert "s3cret" not in str(excinfo.value)

    def test_a_refused_operand_whose_class_is_not_its_type_is_the_stage_s_failure(self):
        """A template renders a real int whose ``__class__`` says str into a
        regex operand on a listed key: refused, as no string, and the
        redaction showing the refusal read it as the string it claims."""
        match = ConnectionExpect.model_validate({"match": {"token": {"matches": "{{ t }}"}}, "timeout": 1}).match
        with pytest.raises(VerificationError) as excinfo:
            rendered_match(match, {"t": IntAsStr(4111)})
        assert "4111" not in str(excinfo.value)

    def test_operands_are_listed_in_the_matcher_s_order(self):
        """Each set one, whatever order the scenario wrote them in."""
        match = ConnectionExpect.model_validate({"match": {"n": {"lt": "{{ high }}", "gt": 1, "ne": 5}}, "timeout": 1}).match
        [listed] = listed_expectations(rendered_match(match, {"high": 9}), DEFAULT_REDACTION)
        assert list(listed.items()) == [("ne", 5), ("gt", 1), ("lt", 9)]
