"""The load + $ref-resolve + model-validate path shared by the CLI and pytest collection."""

import difflib
import json
import warnings
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError
from pydantic_core import ErrorDetails

from pytest_httpchain.constants import DEFAULT_REF_PARENT_TRAVERSAL_DEPTH
from pytest_httpchain.jsonref import FileLoadError, InvalidJSONError, ReferenceResolverError, load_json
from pytest_httpchain.models import Request, Scenario, model_at, without_template_hints
from pytest_httpchain.validation.diagnostics import Diagnostic, DiagnosticCode, diag
from pytest_httpchain.validation.discovery import pytest_rootdir
from pytest_httpchain.warnings import AmbiguousReferenceWarning


def resolve_root_path(path: Path) -> Path:
    """Directory that constrains ``$ref`` resolution when no explicit root is given.

    pytest's rootdir for a run on ``path`` from the current directory
    (`discovery.pytest_rootdir`), which collection passes explicitly: the
    directory of the configuration file pytest would read, else of the
    nearest ``setup.py``, else the common ancestor of the current directory
    and the file's. A narrower root rejects ``$ref`` targets that collection
    resolves fine, a red CI on a working scenario.
    """
    return pytest_rootdir([path])


def _verify_subpath(path: tuple[str | int, ...]) -> tuple[str | int, ...] | None:
    """The part of a raw-JSON position below a step's ``verify``, or None when
    the position is not inside one.

    The grammar is ``stages[K].response[K].verify``, where stages and response
    steps accept both the list form (``K`` is an index) and the name-keyed
    mapping form, and a response mapping value may itself be a list.
    """
    match path:
        case ("stages", _, "response", _, "verify", *rest):
            return tuple(rest)
        case ("stages", _, "response", _, int(), "verify", *rest):
            return tuple(rest)
        case _:
            return None


def is_inline_schema_position(path: tuple[str | int, ...]) -> bool:
    """True for raw-JSON positions holding an inline verify schema, whose
    ``$ref``/``$defs`` address the schema validator rather than the scenario's
    reference resolver (passed to the loader as its ``opaque`` predicate)."""
    return _verify_subpath(path) == ("body", "schema")


def is_alternatives_position(path: tuple[str | int, ...]) -> bool:
    """True for raw-JSON positions whose list holds alternatives, any one of
    which passes: ``verify.status``, and a stage's ``retry.on``, any one of
    whose kinds makes another attempt (one half of the loader's ``atomic``
    predicate, `merges_whole`).

    Everywhere else a longer list checks more, so a sibling list merged onto a
    fragment's is concatenated. Here concatenation would widen the check: a
    sibling ``[404]`` on a fragment's ``["2xx"]`` would pass a 200, and a
    sibling ``["request"]`` written to narrow a shared ``["verify"]`` would
    resend a request that timed out. The value merges as a whole instead, as a
    scalar does: equal keeps, different is a merge conflict.
    """
    match path:
        case ("stages", _, "retry", "on"):
            return True
    return _verify_subpath(path) == ("status",)


def _expectations_subpath(path: tuple[str | int, ...]) -> tuple[str, tuple[str | int, ...]] | None:
    """``(the field, the part of the position below it)`` for a raw-JSON
    position inside a mapping of JMESPath expectations, or None: a step's
    ``verify.jmespath``, or a connection stage's ``connection.expect.match``,
    whose object form is written as ``verify.jmespath`` is (one object, so
    unlike a response step it has no mapping-form variant)."""
    match path:
        case ("stages", _, "connection", "expect", "match", *rest):
            return "expect.match", tuple(rest)
    subpath = _verify_subpath(path)
    if subpath is not None and subpath[:1] == ("jmespath",):
        return "verify.jmespath", subpath[1:]
    return None


def expectations_field(path: tuple[str | int, ...]) -> str | None:
    """The field a raw-JSON position holding a mapping of JMESPath
    expectations is (``verify.jmespath`` or ``expect.match``), for a message
    to name it; None for any other position."""
    found = _expectations_subpath(path)
    return found[0] if found is not None and found[1] == () else None


def is_expected_value_position(path: tuple[str | int, ...]) -> bool:
    """True for raw-JSON positions holding what one ``verify.jmespath`` (or
    ``expect.match``) expression must be (a value it must equal, or a
    matcher), and for each operand of such a matcher.

    An expected value is one value, not a list of checks: a sibling's
    ``["b"]`` concatenated onto a fragment's ``["a"]`` would assert
    ``["a", "b"]``, which neither side wrote, and two objects under ``eq``
    would blend into a third. So the expectation merges as a whole, as a
    scalar does: equal keeps, different is a merge conflict. Different
    expressions still merge key by key.

    A matcher's operand is one value for the same reason. It only merges with
    another when a reference is written at the expectation itself (the merge
    root is exempt from ``atomic``, so ``{"$merge": ..., "lt": 100}`` composes
    a matcher key by key): an ``eq`` or ``contains`` both sides give must then
    agree whole, as a ``gt`` does. One level below the expectation is always
    an operand: an array expectation is kept whole before its items are
    reached, and a reference with siblings is an object.
    """
    found = _expectations_subpath(path)
    return found is not None and len(found[1]) in (1, 2)


def merges_whole(path: tuple[str | int, ...]) -> bool:
    """The loader's ``atomic`` predicate: `is_alternatives_position` or
    `is_expected_value_position`."""
    return is_alternatives_position(path) or is_expected_value_position(path)


def load_scenario_json(path: Path, *, root_path: Path | None = None, ref_parent_traversal_depth: int = DEFAULT_REF_PARENT_TRAVERSAL_DEPTH) -> dict[str, Any]:
    """Load a scenario file and ``$ref``-resolve it, unvalidated: the document
    collection, ``validate`` and ``resolve`` all see.

    Raises ``ReferenceResolverError``, a `FileLoadError` for a file that
    cannot be read or parsed (the ``OSError``, ``json.JSONDecodeError`` or
    ``RecursionError`` its ``__cause__``); without ``root_path``, an
    ``OSError`` where the root cannot be found (the current directory gone).
    """
    if root_path is None:
        root_path = resolve_root_path(path)
    return load_json(
        path,
        max_parent_traversal_depth=ref_parent_traversal_depth,
        root_path=root_path,
        opaque=is_inline_schema_position,
        atomic=merges_whole,
    )


def load_scenario(path: Path, *, root_path: Path | None = None, ref_parent_traversal_depth: int = DEFAULT_REF_PARENT_TRAVERSAL_DEPTH) -> tuple[Scenario, dict[str, Any]]:
    """Load, ``$ref``-resolve and validate a scenario file -> ``(scenario, raw_data)``.

    Raises what `load_scenario_json` raises, and ``pydantic.ValidationError``;
    callers map these to user-facing errors.
    """
    test_data = load_scenario_json(path, root_path=root_path, ref_parent_traversal_depth=ref_parent_traversal_depth)
    return Scenario.model_validate(test_data), test_data


# Keys other HTTP clients take for what a field here holds, and that read like
# no field here: by the model refusing the key, what to write in its place, as
# the message words it.
_OTHER_CLIENTS_KEYS: dict[tuple[type[BaseModel], str], str] = {
    (Request, "json"): '"body": {"json": ...}',
    (Request, "data"): "'body'",
}

# How alike (difflib's ratio) a field's name is to an unknown key for the key
# to be read as the field misspelled: one letter wrong in five, or one letter
# more or less. difflib's own 0.6 reads 'vars' as 'marks', and 0.75 'path' as
# 'auth'.
_MISSPELLING = 0.8


def _field_meant(loc: tuple[int | str, ...]) -> str | None:
    """What the unknown key a model error's location ends in stands for, as
    its message words it, or None: what another HTTP client's key is written
    as here, else the field it misspells, of the model refusing it
    (`model_at`)."""
    model, key = model_at(Scenario, loc[:-1]), loc[-1]
    if model is None or not isinstance(key, str):
        return None
    # Every field's name is lower case, and so is every key of the table: a
    # key in another case is compared as one.
    key = key.lower()
    if (model, key) in _OTHER_CLIENTS_KEYS:
        return _OTHER_CLIENTS_KEYS[model, key]
    close = difflib.get_close_matches(key, model.model_fields, n=1, cutoff=_MISSPELLING)
    return repr(close[0]) if close else None


def _told_by_key(what: str, error: ErrorDetails) -> str:
    """The message of an object told by its key (a body, a response step)
    that holds none of the keys, or is no object: the keys, and what was
    found in their place, by its key or its type, never its value."""
    value, context = error["input"], error["ctx"]
    if not isinstance(value, dict):
        found = f"got {'null' if value is None else type(value).__name__}"
    elif not value:
        found = "and this one is empty"
    else:
        found = f"and {context['tag']!r} is not one"
    kinds = context["expected_tags"].replace("'", "")
    return f"{what} is an object whose key names its kind ({kinds}), {found}"


def _model_error_text(error: ErrorDetails) -> str:
    """One of the model's errors as HTTPCHAIN000 words it: pydantic's own
    message, but for the two an author meets first.

    An unknown key ("Extra inputs are not permitted") also names the field it
    stands for, where one is found (`_field_meant`). A body or a response
    step holding none of the keys that tell its kind says what one is, in
    place of "Input tag 'status' found using discriminator() does not match
    any of the expected tags". A step's also says how ``response`` holds its
    steps, since ``"response": {"verify": {...}}`` ends here: an object there
    is steps by name, so that one is a step named verify, and its content is
    read as the step.
    """
    match error["type"], error["loc"]:
        case "extra_forbidden", loc if (meant := _field_meant(loc)) is not None:
            return f"{error['msg']}; did you mean {meant}?"
        case "union_tag_invalid", ("stages", int(), "request", "body"):
            return _told_by_key("A body", error)
        case "union_tag_invalid", ("stages", int(), "response", int()):
            text = _told_by_key("A response step", error)
            if isinstance(error["input"], dict):
                text += """: "response" is a list of steps ([{"verify": {...}}]), and written as an object its keys are the steps' names ({"check": {"verify": {...}}})"""
            return text
    return error["msg"]


def load_with_diagnostics(
    path: Path,
    *,
    root_path: Path | None = None,
    ref_parent_traversal_depth: int = DEFAULT_REF_PARENT_TRAVERSAL_DEPTH,
) -> tuple[tuple[Scenario, dict[str, Any]] | None, list[Diagnostic]]:
    """`load_scenario`, with every failure mapped to a coded `Diagnostic`.

    The single owner of the load-failure taxonomy, so ``validate`` and pytest
    collection cannot report the same broken file differently — they once did:
    the CLI said ``[HTTPCHAIN014] Invalid JSON syntax``, collection said an
    uncoded "Cannot load JSON file".

    Returns ``(None, diagnostics)`` when the file could not be loaded. Resolver
    warnings are recorded rather than raised: under ``filterwarnings = error``
    an escaping warning would surface as a misleading parse failure. Ambiguity
    warnings become HTTPCHAIN026; anything else is re-emitted at its original
    site, after the load, so a caller's own filters still apply.
    """
    diagnostics: list[Diagnostic] = []
    loaded: tuple[Scenario, dict[str, Any]] | None = None

    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always")
        try:
            loaded = load_scenario(path, root_path=root_path, ref_parent_traversal_depth=ref_parent_traversal_depth)
        except ReferenceResolverError as e:
            # Content the reader rejected (not UTF-8 — RFC 8259 requires it — a
            # duplicate key, ...) and a plain syntax error the resolver wrapped
            # are JSON content problems — no reference is involved in either.
            # Deep nesting is not: the text is valid, but deeper than the
            # parser or the resolver can go. Either one in a file the scenario
            # pulls in names that file: the diagnostic is the scenario's, so a
            # line and column would read as the scenario's own. (An
            # InvalidJSONError's message names its file already.)
            other = e.path if isinstance(e, FileLoadError) and e.path not in (None, path) else None
            if isinstance(e, InvalidJSONError):
                diagnostics.append(diag(DiagnosticCode.INVALID_JSON, f"Invalid JSON: {e}"))
            elif isinstance(e.__cause__, json.JSONDecodeError):
                where = f" in {other}" if other else ""
                diagnostics.append(diag(DiagnosticCode.INVALID_JSON, f"Invalid JSON syntax{where}: {e.__cause__}"))
            elif isinstance(e.__cause__, RecursionError):
                where = f" {other}" if other else ""
                diagnostics.append(diag(DiagnosticCode.PARSE_ERROR, f"Failed to parse JSON file{where}: nested too deeply ({e.__cause__})"))
            else:
                diagnostics.append(diag(DiagnosticCode.REF_ERROR, f"JSON reference resolution error: {e}"))
        except ValidationError as e:
            # A literal its field's literal branch refused is not also told to
            # hold a template (`without_template_hints`): the hint invites
            # templating it, which escapes the check it failed.
            for err in without_template_hints(e.errors()):
                loc = " -> ".join(str(x) for x in err["loc"])
                diagnostics.append(diag(DiagnosticCode.SCHEMA, f"Schema validation failed: {loc}: {_model_error_text(err)}", location=loc))
        except Exception as e:
            diagnostics.append(diag(DiagnosticCode.PARSE_ERROR, f"Failed to parse JSON file: {e}"))

    for caught in caught_warnings:
        if isinstance(caught.message, AmbiguousReferenceWarning):
            diagnostics.append(diag(DiagnosticCode.AMBIGUOUS_REF, str(caught.message)))
        else:
            warnings.warn_explicit(caught.message, caught.category, caught.filename, caught.lineno)

    return loaded, diagnostics
