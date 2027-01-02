"""A model's `ValidationError` as an author reads it: pydantic's errors, less
the template branch's hint where a literal branch already said what is wrong.

A field that takes a literal or a template (``GraphQLQuery |
PartialTemplateStr``, ``XMLString | PartialTemplateStr``, ...) refuses a value
neither branch takes with one error per branch: the literal's (``Invalid
GraphQL query: ...``) and the template's (``Must contain at least one template
expression ...``). Where the literal branch judged the string itself, the hint
is noise, and it misleads: written as a template, the value escapes the check
it failed. Shared by the loader (``HTTPCHAIN000``) and the models' rendered
validation (`entities.validate_rendered` and its kin), whose errors the carrier
reports as a stage's failure, and by the factory's re-validation of a
parametrize step's rendered values: once rendered, a value's text is final,
and the hint is never kept beside another member's error.

Also the model an error's location leads to (`model_at`), by which the loader
reads an unknown key against the fields of the model that refused it.
"""

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, LiteralString, cast

from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails, InitErrorDetails, PydanticCustomError

from pytest_httpchain.models.types import NO_TEMPLATE, validate_partial_template_str, validate_unquoted_partial_template_str
from pytest_httpchain.templates import TEMPLATE_PATTERN

# The member tags pydantic gives the template branch of a union, last in an
# error's location, after the field's own: built from the validators' names,
# as pydantic builds them.
_TEMPLATE_BRANCHES = frozenset(f"function-after[{validator.__name__}(), str]" for validator in (validate_partial_template_str, validate_unquoted_partial_template_str))

# The types of error by which a union member refuses what a string says, not
# that it is a string: a validator's ValueError, and pydantic's checks of a
# URL's text. Any other (``dict_type``, ``list_type``, ``int_parsing``, ...)
# refuses the input's type, where the template branch's hint helps as the
# scenario loads: a string there is no literal, and may have been meant as a
# template.
_VALUE_REFUSALS = frozenset({"value_error", "url_parsing", "url_scheme", "url_syntax_violation", "url_too_long"})

# Where pydantic puts the error of a dict's key: after the entry's location,
# as a union member's tag is after the entry's value's.
_KEY = "[key]"

# What pydantic writes before a `value_error`'s own message.
_VALUE_ERROR = "Value error, "

# The tokens rendering rewrites in a string: its templates, and the escapes
# (``\{{`` and the text it covers) and runs of backslashes that are none.
_TOKENS = re.compile(TEMPLATE_PATTERN)


def _holds_no_template(error: ErrorDetails) -> bool:
    """True for a union's template branch refusing a string for holding no
    template (not for any other complaint: an empty ``{{ }}`` is one)."""
    loc = error["loc"]
    return bool(loc) and loc[-1] in _TEMPLATE_BRANCHES and error["type"] == "value_error" and error["msg"].removeprefix(_VALUE_ERROR).startswith(NO_TEMPLATE)


def _opens_braces(error: ErrorDetails) -> bool:
    """True when the string refused holds a ``{{`` no escape covers (an
    unclosed ``{{ id }``, an empty ``{{}}``): braces written to open a
    template, which the engine does not read as one. The hint is what tells
    the author so, where the literal branch's error seems to be about
    something else."""
    value = error.get("input")
    return isinstance(value, str) and "{{" in _TOKENS.sub(lambda match: "" if match.group("escape") is not None else match.group(0), value)


def _refused_by_a_member(error: ErrorDetails, *, rendered: bool) -> bool:
    """True for a union member other than a template branch refusing the
    value, at the member itself: its location is the field's, then the
    member's tag. As the scenario loads, only a refusal of a value of a type
    the member takes counts (`_VALUE_REFUSALS`); ``rendered``, any."""
    loc = error["loc"]
    return bool(loc) and isinstance(loc[-1], str) and loc[-1] not in _TEMPLATE_BRANCHES and loc[-1] != _KEY and (rendered or error["type"] in _VALUE_REFUSALS)


def without_template_hints(errors: Iterable[ErrorDetails], *, rendered: bool = False) -> list[ErrorDetails]:
    """``errors`` (as `ValidationError.errors` lists them) less each template
    branch's "Must contain at least one template expression" where another
    branch of the same field refused the value itself (`_VALUE_REFUSALS`).

    A template branch's error is told apart by its location's last element,
    the branch's member tag: so the field is the location before it, and an
    error whose location is that field's and one more element is another
    member's, never a sibling field's (a sibling's location shares the
    field's parent, not the field). A dict entry's key error shares the
    entry's location too, and is not a member. Both errors are kept where the
    hint helps: a literal branch that refused the input's type, a template
    branch with another complaint (an empty ``{{ }}``), and a value holding
    braces no template reads (an unclosed ``{{ id }``).

    ``rendered`` judges a value a template rendered (`entities.validate_rendered`
    and its kin, a parametrize step's values): its text is final, so the hint
    is never kept beside another member's error, whatever that member refused
    (the input's type included) and whatever braces the text holds. The
    author wrote a template there, and the hint read as if it had gone
    missing.
    """
    errors = list(errors)
    refused = {error["loc"][:-1] for error in errors if _refused_by_a_member(error, rendered=rendered)}
    return [error for error in errors if not (_holds_no_template(error) and error["loc"][:-1] in refused and (rendered or not _opens_braces(error)))]


def validation_error(title: str, errors: Iterable[ErrorDetails], *, hide_input: bool = False) -> ValidationError:
    """``errors``, as `ValidationError.errors` lists them, as one
    `ValidationError` titled ``title``: the same errors, in the same order,
    each of its type, location, message and input. One of pydantic's own (it
    has a ``url``) is rebuilt as that type with its context, which writes its
    message, the link included, as pydantic did; a custom one, whose template
    is not kept, as a custom error of the same type and message.
    ``hide_input`` keeps each input out of the text, as the
    ``hide_input_in_errors`` of the model that raised them does."""
    details: list[InitErrorDetails] = []
    for error in errors:
        detail: InitErrorDetails = {"type": error["type"], "loc": error["loc"], "input": error["input"]}
        if "url" not in error:
            detail["type"] = PydanticCustomError(cast(LiteralString, error["type"]), cast(LiteralString, error["msg"]))
        elif "ctx" in error:
            detail["ctx"] = error["ctx"]
        details.append(detail)
    return ValidationError.from_exception_data(title, details, hide_input=hide_input)


def reported(e: ValidationError, *, hide_input: bool = False, rendered: bool = False) -> ValidationError:
    """``e`` as `without_template_hints` leaves it (``rendered`` passed on):
    ``e`` itself when no error goes, else rebuilt (`validation_error`) with
    ``hide_input``, which the caller passes as the model that raised ``e``
    hides its input."""
    errors = e.errors()
    kept = without_template_hints(errors, rendered=rendered)
    return e if len(kept) == len(errors) else validation_error(e.title, kept, hide_input=hide_input)


def _models_at(schema: Mapping[str, Any], loc: tuple[int | str, ...], definitions: Mapping[str, Any]) -> Iterator[type[BaseModel]]:
    """The models ``loc`` may lead to from ``schema``, a core schema, read as
    pydantic writes an error's location from one: a field's name, a list
    item's index, a dict entry's key, and for a union the tag of the member
    the error is of. A union told by a discriminator gives its members by
    tag; in any other the tag is the name pydantic makes up for the member,
    which is not read, so every member is followed. A model that is one
    value (a ``RootModel``) holds no keys, and is no model to lead to. A
    schema of a kind not listed here leads nowhere."""
    match schema["type"]:
        case "definitions":
            yield from _models_at(schema["schema"], loc, {**definitions, **{definition["ref"]: definition for definition in schema["definitions"]}})
        case "definition-ref" if schema["schema_ref"] in definitions:
            yield from _models_at(definitions[schema["schema_ref"]], loc, definitions)
        case "model" if not loc and not schema.get("root_model"):
            yield schema["cls"]
        case "model" | "default" | "nullable" | "function-before" | "function-after" | "function-wrap":
            yield from _models_at(schema["schema"], loc, definitions)
        case "model-fields" if loc and loc[0] in schema["fields"]:
            yield from _models_at(schema["fields"][loc[0]]["schema"], loc[1:], definitions)
        case "list" if loc and isinstance(loc[0], int) and "items_schema" in schema:
            yield from _models_at(schema["items_schema"], loc[1:], definitions)
        case "dict" if loc and "values_schema" in schema:
            yield from _models_at(schema["values_schema"], loc[1:], definitions)
        case "tagged-union" if loc and loc[0] in schema["choices"]:
            yield from _models_at(schema["choices"][loc[0]], loc[1:], definitions)
        case "union" if loc:
            for choice in schema["choices"]:
                yield from _models_at(choice[0] if isinstance(choice, tuple) else choice, loc[1:], definitions)


def model_at(model: type[BaseModel], loc: tuple[int | str, ...]) -> type[BaseModel] | None:
    """The model ``loc`` leads to in a `ValidationError` of ``model``: the
    one the object there was validated as, so the model that refused a key
    of it, whose ``extra_forbidden`` is located one element further. None
    where the location leads to no model, or to several, a union's members
    (`_models_at`)."""
    found = set(_models_at(model.__pydantic_core_schema__, loc, {}))
    return found.pop() if len(found) == 1 else None
