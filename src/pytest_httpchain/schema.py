"""The JSON Schema for scenario files: the ``Scenario`` model's schema, widened
so editors accept a reference directive wherever a named type or a root-level
property is expected."""

from http import HTTPMethod, HTTPStatus
from typing import Any, override

from pydantic.json_schema import GenerateJsonSchema, JsonSchemaValue
from pydantic_core import core_schema

from pytest_httpchain.models import Scenario

SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"
SCHEMA_ID = "https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json"


class _AnyOfTaggedUnions(GenerateJsonSchema):
    """Emit tagged unions as ``anyOf`` instead of pydantic's ``oneOf``.

    A reference object matches the JsonRef branch of every member, which
    ``oneOf`` rejects as "valid under more than one". ``anyOf`` keeps the same
    accept set otherwise, since members forbid each other's tag fields.
    """

    @override
    def tagged_union_schema(self, schema: core_schema.TaggedUnionSchema) -> JsonSchemaValue:
        json_schema = super().tagged_union_schema(schema)
        if "oneOf" in json_schema:
            json_schema["anyOf"] = json_schema.pop("oneOf")
        return json_schema


def _widen_with_jsonref(subschema: dict[str, Any], default_title: str | None = None) -> dict[str, Any]:
    """Wrap a subschema so a reference object is accepted in its place.

    Title and description are moved onto the wrapper rather than copied: left on
    the inner branch as well, editors show the same text twice at some sites and
    once at others.
    """
    wrapper: dict[str, Any] = {"anyOf": [{"$ref": "#/$defs/JsonRef"}, subschema]}
    title = subschema.pop("title", default_title)
    if title is not None:
        wrapper["title"] = title
    if "description" in subschema:
        wrapper["description"] = subschema.pop("description")
    return wrapper


def _accepts_jsonref(subschema: dict[str, Any]) -> bool:
    """Whether a subschema already admits a reference object: every named type
    is widened, so a `$ref` to one — alone or as an `anyOf` branch — does."""
    return any("$ref" in branch for branch in (subschema, *subschema.get("anyOf", [])))


def _add_jsonref_support(schema: dict[str, Any]) -> dict[str, Any]:
    """Accept reference objects at named-type, model-field and root-property sites.

    The resolver can substitute any element, but wrapping every inline subschema
    would balloon the output, so schemas nested below a field (array items,
    mapping values) are left untouched: a reference still resolves there at
    runtime, it is just not described.
    """
    defs = schema.setdefault("$defs", {})
    properties = schema.setdefault("properties", {})

    defs["JsonRef"] = {
        "type": "object",
        "description": "Reference to external JSON file or JSON pointer. Use $include or $merge (preferred) or $ref. Resolved when the scenario file is loaded.",
        "properties": {
            "$include": {
                "type": "string",
                "description": "Path to external JSON file, JSON pointer (#/path), or combined (file.json#/path). Preferred over $ref to avoid VS Code conflicts.",
            },
            "$merge": {
                "type": "string",
                "description": "Alias for $include. Path to external JSON file, JSON pointer (#/path), or combined (file.json#/path).",
            },
            "$ref": {
                "type": "string",
                "description": "Legacy alias for $include. May conflict with VS Code's own $ref handling.",
            },
        },
        # Without at least one directive key this branch would match EVERY
        # object, silencing the strict alternative in the surrounding anyOf.
        "anyOf": [
            {"required": ["$include"]},
            {"required": ["$merge"]},
            {"required": ["$ref"]},
        ],
        "additionalProperties": True,
    }

    for type_name, original_def in defs.items():
        if type_name != "JsonRef":
            fields = original_def.get("properties", {})
            for field_name, field_def in fields.items():
                if not _accepts_jsonref(field_def):
                    fields[field_name] = _widen_with_jsonref(field_def)
            defs[type_name] = _widen_with_jsonref(original_def)

    for prop_name, prop_def in properties.items():
        properties[prop_name] = _widen_with_jsonref(prop_def, default_title=prop_name)

    # The root forbids extra keys, so keys handled before model validation must
    # be declared: "$schema" and the directives the loader resolves.
    properties["$schema"] = {
        "type": "string",
        "description": "URL of this schema, for editor as-you-type validation. Dropped during model validation.",
    }
    properties.update(defs["JsonRef"]["properties"])

    return schema


def _same_for_every_python(defs: dict[str, Any]) -> None:
    """Leave out of the standard library's enumerations what changes with the
    Python version: the aliases `HTTPStatus` has from 3.13 on, which pydantic
    lists as values again, and the docstrings, lists of RFCs, which are not the
    fields' descriptions either."""
    for enumeration in (HTTPMethod, HTTPStatus):
        definition = defs[enumeration.__name__]
        definition["enum"] = list(dict.fromkeys(definition["enum"]))
        definition.pop("description", None)


def build_schema() -> dict[str, Any]:
    """Return the augmented JSON Schema dict for the ``Scenario`` model."""
    schema = Scenario.model_json_schema(schema_generator=_AnyOfTaggedUnions)
    _same_for_every_python(schema["$defs"])
    schema["$schema"] = SCHEMA_DIALECT
    schema["$id"] = SCHEMA_ID
    return _add_jsonref_support(schema)
