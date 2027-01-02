"""A model's ValidationError as an author reads it (models/validation_errors.py).

A field that takes a literal or a template refuses a value neither takes with
one error per branch; where the literal branch judged the string itself, the
template branch's "Must contain at least one template expression" goes, and
where the value a template rendered was refused by any other member. Errors
come from real pydantic validation here, so the rule is pinned against the
error structure pydantic produces, not one written by hand.
"""

from typing import Any

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError
from pydantic_core import PydanticCustomError

from pytest_httpchain.models.entities import (
    AuthCredentials,
    ClientConfig,
    ConnectionConfig,
    FileSpec,
    HeaderMatcher,
    JsonBody,
    ParallelRepeatConfig,
    RegexCapture,
    Request,
    RetryConfig,
    Scenario,
    Stage,
    StrictModel,
    UserFunctionKwargs,
    Verify,
)
from pytest_httpchain.models.types import (
    BaseUrlStr,
    GraphQLName,
    GraphQLQuery,
    NamespaceOrDict,
    PartialTemplateStr,
    ProxyUrlStr,
    UnquotedPartialTemplateStr,
    VariableName,
    XMLString,
)
from pytest_httpchain.models.validation_errors import model_at, reported, validation_error, without_template_hints
from tests.unit.models.helpers import GRAPHQL_NAME_TAG, GRAPHQL_QUERY_TAG, OBJECT_TAG, TEMPLATE_TAG, XML_TAG


class _Siblings(BaseModel):
    """Two fields whose errors share their parent's location: one a template
    alone, the other a literal alone, so neither error has a member tag."""

    template: PartialTemplateStr
    name: GraphQLName


class _Body(BaseModel):
    query: GraphQLQuery | PartialTemplateStr
    variables: NamespaceOrDict | PartialTemplateStr
    operation_name: GraphQLName | PartialTemplateStr


def _refusal(annotation: Any, value: Any) -> ValidationError:
    adapter: TypeAdapter[Any] = TypeAdapter(annotation)
    with pytest.raises(ValidationError) as excinfo:
        adapter.validate_python(value)
    return excinfo.value


def _where(errors: list) -> list[tuple]:
    return [(*error["loc"], error["type"]) for error in errors]


@pytest.mark.parametrize(
    ("annotation", "value", "kept"),
    [
        # A string the literal branch takes as a string and refuses for what
        # it says: its error alone.
        pytest.param(GraphQLQuery | PartialTemplateStr, "query { user { } }", [(GRAPHQL_QUERY_TAG, "value_error")], id="literal-refuses-the-value"),
        pytest.param(ProxyUrlStr | UnquotedPartialTemplateStr, "ftp://proxy.test", [("function-wrap[validate_proxy_url()]", "value_error")], id="unquoted-template-branch"),
        # pydantic's own check of a URL's text refuses the value, not its type.
        pytest.param(BaseUrlStr | UnquotedPartialTemplateStr, "ftp://x.test", [("function-wrap[validate_base_url()]", "url_scheme")], id="url-scheme"),
        # A string where the literal branch takes an object may have been meant
        # as a template: the hint stays.
        pytest.param(
            NamespaceOrDict | PartialTemplateStr,
            "id=1",
            [(OBJECT_TAG, "dict_type"), (TEMPLATE_TAG, "value_error")],
            id="literal-refuses-the-type",
        ),
        # The template branch's complaint is another: an empty expression.
        pytest.param(GraphQLQuery | PartialTemplateStr, "{ a(x: {{ }}) }", [(GRAPHQL_QUERY_TAG, "value_error"), (TEMPLATE_TAG, "value_error")], id="empty-expression"),
        # A key's error shares the entry's location, as a member's does, but is
        # no branch of the value: the value's type refusal keeps its hint.
        pytest.param(
            dict[VariableName, NamespaceOrDict | PartialTemplateStr],
            {"a-b": "id=1"},
            [("a-b", "[key]", "value_error"), ("a-b", OBJECT_TAG, "dict_type"), ("a-b", TEMPLATE_TAG, "value_error")],
            id="key-error-is-no-member",
        ),
        # Two fields alone, their errors at their parent's location and one
        # more: neither is a branch of the other.
        pytest.param(_Siblings, {"template": "plain", "name": "1st"}, [("template", "value_error"), ("name", "value_error")], id="sibling-fields"),
        # Each field of a model judged on its own: a literal one refuses keeps
        # its sibling's hint, which a string where an object goes earned.
        pytest.param(
            _Body,
            {"query": "{ }", "variables": "id=1", "operation_name": "1st"},
            [
                ("query", GRAPHQL_QUERY_TAG, "value_error"),
                ("variables", OBJECT_TAG, "dict_type"),
                ("variables", TEMPLATE_TAG, "value_error"),
                ("operation_name", GRAPHQL_NAME_TAG, "value_error"),
            ],
            id="sibling-unions",
        ),
        # A list's items are fields of their own, by index.
        pytest.param(list[GraphQLQuery | PartialTemplateStr], ["{ a }", "{ }"], [(1, GRAPHQL_QUERY_TAG, "value_error")], id="list-item"),
        # Braces written to open a template that the engine does not read as
        # one (unclosed, or empty): the hint is what says it was not, beside a
        # literal error that seems to be about something else.
        pytest.param(
            GraphQLQuery | PartialTemplateStr,
            "query { user(id: {{ id }) { name } }",
            [(GRAPHQL_QUERY_TAG, "value_error"), (TEMPLATE_TAG, "value_error")],
            id="unclosed-template",
        ),
        pytest.param(XMLString | PartialTemplateStr, "<a>{{ x </a", [(XML_TAG, "value_error"), (TEMPLATE_TAG, "value_error")], id="unclosed-template-in-xml"),
        pytest.param(GraphQLQuery | PartialTemplateStr, "{ a(x: {{}}) }", [(GRAPHQL_QUERY_TAG, "value_error"), (TEMPLATE_TAG, "value_error")], id="empty-braces"),
        # An escaped `\{{` is text, no template the author meant: the literal
        # branch judged it (as the text it renders to), alone.
        pytest.param(GraphQLQuery | PartialTemplateStr, r"{ a(x: \{{ y) }", [(GRAPHQL_QUERY_TAG, "value_error")], id="escaped-braces"),
    ],
)
def test_without_template_hints(annotation, value, kept):
    assert _where(without_template_hints(_refusal(annotation, value).errors())) == kept


@pytest.mark.parametrize(
    ("annotation", "value", "kept"),
    [
        # A value a template rendered: its text is final, so the hint, which
        # read as if the template had gone missing, goes beside any other
        # member's error, a type refusal included ...
        pytest.param(NamespaceOrDict | PartialTemplateStr, "x", [(OBJECT_TAG, "dict_type")], id="type-refusal"),
        pytest.param(list[Any] | PartialTemplateStr, "abc", [("list[any]", "list_type")], id="list-type-refusal"),
        pytest.param(GraphQLQuery | PartialTemplateStr, "query { user { } }", [(GRAPHQL_QUERY_TAG, "value_error")], id="value-refusal"),
        # ... braces a value put there included: no template the author wrote.
        pytest.param(GraphQLQuery | PartialTemplateStr, "query { user(id: {{ id }) { name } }", [(GRAPHQL_QUERY_TAG, "value_error")], id="unclosed-braces"),
        # Still only another member's: a key's error is none, and sibling
        # fields are judged each alone.
        pytest.param(
            dict[VariableName, NamespaceOrDict | PartialTemplateStr],
            {"a-b": "id=1"},
            [("a-b", "[key]", "value_error"), ("a-b", OBJECT_TAG, "dict_type")],
            id="key-error-is-no-member",
        ),
        pytest.param(_Siblings, {"template": "plain", "name": "1st"}, [("template", "value_error"), ("name", "value_error")], id="sibling-fields"),
        # The template branch's other complaints are kept, as they are at load.
        pytest.param(GraphQLQuery | PartialTemplateStr, "{ a(x: {{ }}) }", [(GRAPHQL_QUERY_TAG, "value_error"), (TEMPLATE_TAG, "value_error")], id="empty-expression"),
    ],
)
def test_without_template_hints_rendered(annotation, value, kept):
    assert _where(without_template_hints(_refusal(annotation, value).errors(), rendered=True)) == kept


def test_the_hint_is_told_apart_by_its_words_where_its_context_is_gone():
    """A wrap validator re-raising errors as custom ones (a jmespath matcher's
    hint does) keeps their type and message, not their context."""
    errors = _refusal(GraphQLQuery | PartialTemplateStr, "{ }").errors()
    for error in errors:
        error.pop("url", None)
    rebuilt = validation_error("query", errors)
    assert [error.get("ctx") for error in rebuilt.errors()] == [None, None]
    assert _where(without_template_hints(rebuilt.errors())) == [(GRAPHQL_QUERY_TAG, "value_error")]


class TestValidationError:
    def test_reads_as_pydantic_wrote_it(self):
        """Its own errors rebuilt with their context, link included; a custom
        one, whose template is gone, with its type and message."""
        custom = PydanticCustomError("custom_kind", "Custom {text}", {"text": "words"})
        error = ValidationError.from_exception_data(
            "Verify",
            [
                {"type": "value_error", "loc": ("body", "matches", 0), "input": "(", "ctx": {"error": ValueError("Invalid regular expression")}},
                {"type": custom, "loc": ("body", "matches", 0, "x"), "input": 1},
                {"type": "missing", "loc": ("status",), "input": {}},
            ],
        )
        rebuilt = validation_error(error.title, error.errors())
        assert str(rebuilt) == str(error)
        assert [(e["type"], e["loc"], e["msg"]) for e in rebuilt.errors()] == [(e["type"], e["loc"], e["msg"]) for e in error.errors()]

    def test_hides_the_input_when_asked(self):
        """As the ``hide_input_in_errors`` of the model that raised it does: a
        client's proxy URL carries credentials."""
        error = _refusal(ProxyUrlStr | UnquotedPartialTemplateStr, "ftp://user:secret@proxy.test")
        assert "secret" not in str(validation_error(error.title, error.errors(), hide_input=True))
        assert "secret" in str(validation_error(error.title, error.errors()))


class TestReported:
    def test_is_the_error_itself_when_nothing_goes(self):
        error = _refusal(NamespaceOrDict | PartialTemplateStr, "id=1")
        assert reported(error) is error

    def test_rebuilt_without_the_hint(self):
        error = _refusal(GraphQLQuery | PartialTemplateStr, "{ }")
        assert _where(reported(error).errors()) == [(GRAPHQL_QUERY_TAG, "value_error")]
        assert reported(error).title == error.title

    def test_rendered_drops_the_hint_beside_a_type_refusal(self):
        error = _refusal(NamespaceOrDict | PartialTemplateStr, "x")
        assert reported(error) is error
        assert _where(reported(error, rendered=True).errors()) == [(OBJECT_TAG, "dict_type")]

    def test_rebuilt_hiding_the_input_when_asked(self):
        error = _refusal(ProxyUrlStr | UnquotedPartialTemplateStr, "ftp://user:secret@proxy.test")
        assert "secret" not in str(reported(error, hide_input=True))
        assert _where(reported(error, hide_input=True).errors()) == [("function-wrap[validate_proxy_url()]", "value_error")]


def _scenario(*, request: dict[str, Any] | None = None, **stage: Any) -> dict[str, Any]:
    return {"stages": [{"name": "s", "request": {"url": "https://x.test/a", **(request or {})}, **stage}]}


class _Left(StrictModel):
    left: int = 0


class _Right(StrictModel):
    right: int = 0


class _Either(StrictModel):
    either: _Left | _Right | None = None
    text: str = ""


class TestModelAt:
    """The model an error's location leads to, so that an unknown key's error
    can be read against the fields of the model that refused it. Located in
    real errors: the location is pydantic's, union member tags and all."""

    @pytest.mark.parametrize(
        ("scenario", "model"),
        [
            pytest.param({"stagez": []}, Scenario, id="scenario"),
            pytest.param(_scenario(reponse=[]), Stage, id="stage"),
            pytest.param(_scenario(request={"methd": "GET"}), Request, id="request"),
            pytest.param({"stages": {"s": {"request": {"url": "https://x.test/a", "methd": "GET"}}}}, Request, id="stages-keyed-by-name"),
            pytest.param({"client": {"allow_redirects": True}}, ClientConfig, id="client"),
            # An optional field's model, and one a dict holds by name.
            pytest.param(_scenario(retry={"dely": 1}), RetryConfig, id="optional-field"),
            pytest.param({"connections": {"dev": {"adapter": "m:A", "parms": {}}}}, ConnectionConfig, id="dict-value"),
            # Through a union told by key: the tag, then the field of that name.
            pytest.param(_scenario(response=[{"verify": {"staus": 200}}]), Verify, id="tagged-union"),
            pytest.param(_scenario(response={"check": {"verify": {"staus": 200}}}), Verify, id="steps-keyed-by-name"),
            pytest.param(_scenario(parallel={"repeat": 2, "max_concurency": 1}), ParallelRepeatConfig, id="tagged-union-member"),
            pytest.param(_scenario(request={"body": {"json": {}, "xml": "<a/>"}}), JsonBody, id="second-body-kind"),
            pytest.param(_scenario(request={"body": {"files": {"f": {"path": "a.txt", "content_typ": "text/plain"}}}}), FileSpec, id="tag-that-is-no-key"),
            pytest.param(_scenario(response=[{"save": {"regex": {"v": {"pattern": "a", "grp": 1}}}}]), RegexCapture, id="regex-capture"),
            pytest.param({"auth": {"basic": {"username": "u", "password": "p", "pasword": "p"}}}, AuthCredentials, id="auth-credentials"),
            # Through a union pydantic tries member by member: the member's
            # tag is the model's name, or its validator's around it.
            pytest.param({"substitutions": [{"functions": {"f": {"name": "m:f", "kwarg": {}}}}]}, UserFunctionKwargs, id="union-beside-a-root-model"),
            pytest.param(_scenario(response=[{"verify": {"headers": {"X": {"contain": "a"}}}}]), HeaderMatcher, id="union-member-with-a-validator"),
        ],
    )
    def test_unknown_key_leads_to_the_model_that_refused_it(self, scenario, model):
        with pytest.raises(ValidationError) as excinfo:
            Scenario.model_validate(scenario)
        [loc] = [error["loc"] for error in excinfo.value.errors() if error["type"] == "extra_forbidden"]
        assert model_at(Scenario, loc[:-1]) is model

    def test_none_where_a_union_leaves_several(self):
        """Two members' errors differ in the member's tag alone, which the
        walk does not read: it names no model where either could be meant."""
        errors = _refusal(_Either, {"either": {"lft": 1}}).errors()
        assert {error["loc"][-1] for error in errors} == {"lft"}
        assert [model_at(_Either, error["loc"][:-1]) for error in errors] == [None, None]

    @pytest.mark.parametrize(
        "loc",
        [
            pytest.param(("text",), id="no-model-there"),
            pytest.param(("text", "deeper"), id="past-a-string"),
            pytest.param(("nowhere",), id="no-such-field"),
            pytest.param(("either", "_Left", 0), id="index-into-a-model"),
        ],
    )
    def test_none_where_the_location_leads_to_no_model(self, loc):
        assert model_at(_Either, loc) is None

    def test_the_model_itself_at_its_root(self):
        assert model_at(_Either, ()) is _Either
