"""What a stage's ``verify`` and ``save`` steps mean, and what a connection
stage's ``expect.match`` means for one message (`message_matches`).

Pure functions over ``(model, subject)`` — no chain state — raising
`VerificationError` / `SaveError` on failure: a verify step once it has run
every check, naming all that failed, a save step at its first error. A save
step comes resolved; a verify step comes as declared, with the carrier's way
to render each check's value (`VerifyRender`). The carrier owns the sequence,
and a step that fails ends it.

The subject is an HTTP stage's ``httpx.Response``, or a connection stage's
message (`MessageSubject`): a decoded dict, which JMESPath and a body schema
read as it is, with no codec, and user functions get as ``message=``. What
only an HTTP response has (a status, headers, a body's text) fails the step
on a message, as the scenario's own mistake.
"""

import functools
import operator
import re
from collections import ChainMap
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, NoReturn

import httpx
import jmespath
import jmespath.exceptions
import jmespath.functions
import jsonschema
import pytest
import referencing.exceptions

from pytest_httpchain.body_schema import UNBOUNDED, InvalidReferencedSchema, ReferenceBounds, SchemaFile, file_body_schema, inline_body_schema, schema_error_text
from pytest_httpchain.errors import SaveError, SchemaFileError, SchemaPointerError, StageExecutionError, VerificationError
from pytest_httpchain.failure_text import (
    _A_TYPE,
    _JMESPATH_EVALUATION_ERRORS,
    _SHOWN_MAX,
    BodyView,
    _shown,
    _shown_found,
    element_written_as,
    first_difference,
    json_type,
    jsonschema_words,
)
from pytest_httpchain.jsonref import json_equal
from pytest_httpchain.models import (
    JSON_TYPE_NAMES,
    HeaderMatcher,
    JMESPathMatcher,
    JMESPathSave,
    RegexCapture,
    RegexSave,
    ResponseBody,
    Save,
    SubstitutionsSave,
    UserFunctionsSave,
    Verify,
    is_status_class,
    regex_group,
)
from pytest_httpchain.redaction import DEFAULT_REDACTION, NO_REDACTION, REDACTED, Redaction, base_len, cut, is_jwt
from pytest_httpchain.templates import TemplatesError, contains_template
from pytest_httpchain.userfunc import UserFunctionError, call_target, call_user_function
from pytest_httpchain.utils import optional_as_list, path_segment, process_substitutions
from pytest_httpchain.wire_codec import MSGPACK_DECODE_ERRORS, NonTextKeys, ResponseCodec, selected_codec, unpack_msgpack


@dataclass(frozen=True, slots=True)
class MessageSubject:
    """A connection stage's message, as its response steps' subject: what
    its ``expect`` took (or its ``open`` connected with), a decoded dict.
    ``present`` is False for a stage that took none (`NO_MESSAGE`).
    ``others`` are the attempt's other messages (what it sent, what ``send()``
    and ``connect()`` returned), whose secrets a user function's exception may
    quote too."""

    message: Any
    present: bool = True
    others: tuple[Any, ...] = ()


# A connection stage's subject when it took no message: no expect, or an
# absent one, and no open.
NO_MESSAGE = MessageSubject(None, present=False)

# What a step reads: an HTTP response, or a connection stage's message.
type Subject = httpx.Response | MessageSubject


def _function_subject(subject: Subject) -> dict[str, Any]:
    """The keyword a verify or save function gets its subject by:
    ``response=``, or ``message=`` on a connection stage."""
    return {"message": subject.message} if isinstance(subject, MessageSubject) else {"response": subject}


def _no_message(purpose: str) -> str:
    return f"Cannot {purpose}: the stage took no message (it has no expect, or an absent one, and does not open)"


def _body_view(subject: Subject, redaction: Redaction, codec: ResponseCodec) -> BodyView:
    """What one step's failures may show of its subject."""
    if isinstance(subject, MessageSubject):
        return BodyView.of_message(subject.message, redaction, subject.others)
    return BodyView.of_response(subject, redaction, codec)


def _http_only(what: str) -> str:
    """A check an HTTP response alone can meet, declared on a connection stage."""
    return _Unusable(f"{what} checks an HTTP response, and a connection stage has a message instead")


def _selected_codec(response: httpx.Response, codec: ResponseCodec) -> Literal["json", "msgpack"]:
    return selected_codec(codec, response.headers.get("content-type", ""))


def _parse_structured(response: httpx.Response, codec: ResponseCodec) -> Any:
    if _selected_codec(response, codec) == "msgpack":
        return unpack_msgpack(response.content)
    return response.json()


def _parse_failure(error: Exception, codec: Literal["json", "msgpack"], purpose: str) -> str:
    if isinstance(error, RecursionError) and codec == "json":
        return f"Cannot {purpose}, response JSON is nested too deeply to parse: {error}"
    if isinstance(error, NonTextKeys):
        return f"Cannot {purpose}, response is MessagePack with {error}: JMESPath and JSON Schema address text keys only"
    label = "JSON" if codec == "json" else "MessagePack"
    return f"Cannot {purpose}, response is not valid {label}: {str(error) or type(error).__name__}"


# What ``re`` raises for a pattern it cannot compile: re.error, and
# OverflowError or RecursionError for a repeat count or a nesting too big. A
# pattern can be template text a template rendered, which its field's
# template branch takes as it is, so one that does not compile fails its
# check, or the save, as the scenario's own: raised out of a verify step, it
# would take the step's other failures with it.
_REGEX_ERRORS = (re.error, OverflowError, RecursionError)


def process_save(save_model: Save, response: Subject, context: ChainMap[str, Any], *, codec: ResponseCodec = "auto", redaction: Redaction = DEFAULT_REDACTION) -> dict[str, Any]:
    """Extract one save step's ``{name: value}`` contribution to the context,
    from ``response``, or a connection stage's message (`MessageSubject`).
    What it saves is the value itself; what a failure shows of the body goes
    through ``redaction`` (`BodyView`)."""
    step_saved: dict[str, Any] = {}

    match save_model:
        case JMESPathSave():
            response_json = _response_data(response, SaveError, "extract variables", codec)
            for var_name, jmespath_expr in save_model.jmespath.items():
                try:
                    step_saved[var_name] = jmespath.search(jmespath_expr, response_json)
                except _JMESPATH_EVALUATION_ERRORS as e:
                    # Another response may hold what it needs: retryable.
                    raise SaveError(f"Error saving variable {var_name}: {_evaluation_error(e, _body_view(response, redaction, codec).hides)}") from e

        case RegexSave():
            if not isinstance(response, httpx.Response):
                raise SaveError("save.regex reads an HTTP response body's text, and a connection stage has a message instead", retryable=False)
            for var_name, entry in save_model.regex.items():
                step_saved[var_name] = _regex_save(var_name, entry, response.text)

        case SubstitutionsSave():
            try:
                step_saved.update(process_substitutions(save_model.substitutions, context))
            except TemplatesError as e:
                # The step's own templates: no other response changes them.
                raise SaveError(f"Error processing substitutions: {e}", retryable=False) from e

        case UserFunctionsSave():
            for func_item in save_model.user_functions:
                try:
                    func_result = call_user_function(func_item, **_function_subject(response))
                except UserFunctionError as e:
                    # By its import name alone: the call's kwargs are what its
                    # templates rendered, a credential among them.
                    # What the function raised can quote the body.
                    why = _body_view(response, redaction, codec).exception_text(str(e))
                    raise SaveError(f"Error calling user function '{call_target(func_item)[0]}': {why}", retryable=_raised_retryable(e)) from e

                if not isinstance(func_result, dict):
                    raise SaveError(f"Save function must return dict, got {type(func_result).__name__}")
                step_saved.update(func_result)

        case _:
            raise RuntimeError(f"Unhandled save type: {type(save_model).__name__}")

    return step_saved


def _regex_save(name: str, entry: str | RegexCapture, text: str) -> Any:
    """What one ``save.regex`` entry saves from the body's ``text``: its
    group (`regex_group`) in the first match, or with ``all`` a list of it
    from every match, empty when there is none. A group that took no part in
    its match is None, as ``re`` has it.

    The entry comes rendered and validated, its literal pattern's group
    checked at load. A template can render to template text, though, which
    each field's template branch takes as it is: a pattern that ``re``
    refuses, a group or an ``all`` that is none. Each fails the step here,
    as does a group the pattern a template rendered does not have, checked
    before any match is tried so that ``all`` finding nothing cannot hide it.
    """
    pattern, group, every = (entry.pattern, entry.group, entry.all) if isinstance(entry, RegexCapture) else (entry, None, False)
    # Each refusal is of what the step's templates rendered, as a value that
    # does not validate is (`rendering.render_save`): not retryable.
    if not isinstance(every, bool):
        raise SaveError(f"Error saving variable {name}: all must resolve to true or false, got {every!r}", retryable=False)
    if isinstance(group, str) and not group.isidentifier():
        raise SaveError(f"Error saving variable {name}: group must resolve to a group's number or name, got {group!r}", retryable=False)
    try:
        compiled = re.compile(pattern)
    except _REGEX_ERRORS as e:
        raise SaveError(f"Error saving variable {name}: pattern must resolve to a regular expression, got {pattern!r} ({e})", retryable=False) from e
    try:
        chosen = regex_group(compiled, group)
    except ValueError as e:
        raise SaveError(f"Error saving variable {name}: {e}", retryable=False) from e
    if every:
        return [match.group(chosen) for match in compiled.finditer(text)]
    match = compiled.search(text)
    if match is None:
        raise SaveError(f"Error saving variable {name}: regex '{pattern}' does not match the response body")
    return match.group(chosen)


# Where a value is declared in a verify step: ``("status",)``, ``("headers",
# "Location")``, ``("body", "contains", 2)``.
type VerifyWhere = tuple[str | int, ...]


@dataclass(frozen=True, slots=True)
class RenderFailure:
    """A value of a verify step that did not render, and why: the
    `VerificationError` that is its check's failure (its message, and what
    caused it)."""

    error: VerificationError


@dataclass(frozen=True, slots=True)
class RenderOutcome:
    """A value of a verify step whose rendering raised a pytest outcome: a
    function a template calls skipped, xfailed or failed."""

    outcome: BaseException


# How `process_verify` gets the values its checks run on: ``render(values)``
# takes the step's values that are rendered, each where it is declared, in the
# order their checks run (`_declared_values`), and gives back, by where, what each
# rendered to: the value with its templates rendered, or a `RenderFailure`. A
# value whose rendering raised a pytest outcome is a `RenderOutcome`, and the
# values after it are left out: the rendering ends there.
type VerifyRender = Callable[[list[tuple[VerifyWhere, Any]]], dict[VerifyWhere, Any]]


def process_verify(
    verify_model: Verify,
    response: Subject,
    scenario_dir: Path | None = None,
    redaction: Redaction = DEFAULT_REDACTION,
    render: VerifyRender | None = None,
    ref_bounds: ReferenceBounds = UNBOUNDED,
    codec: ResponseCodec = "auto",
) -> None:
    """Run one verify step's assertions, raising one `VerificationError` that
    names every check that failed.

    A failed check does not stop the step, where stopping cost one run per
    wrong assertion to fix a scenario. The checks run in this order, the one
    docs/usage/responses.md documents, and their failures are listed in it:
    status, headers, jmespath, expressions, user_functions, body.schema, then
    the body's contains, not_contains, matches and not_matches. Headers,
    jmespath entries, expressions, user functions and body operands run in the
    order they are written, and each is a check of its own; so is each field
    a header matcher sets, in the order contains, not_contains, matches,
    not_matches, and each key a `JMESPathMatcher` sets, in the model's order.
    One failure reads as it always has, several are listed under a count
    (`_Failures`).

    ``verify_model`` is the step as declared, and ``render`` renders its
    values (the carrier's renders them in the response step's context);
    without one, the model is taken as rendered already. Every value is
    rendered once, before the first check runs (`_RenderedStep`). A value
    whose templates cannot be rendered is one failure of the step, listed in
    its check's place, and its check does not run: the others still do.

    A check that cannot run fails once, not once per assertion it held: the
    body is parsed as JSON at most once for the step, by the first check that
    reads it, and one that is not JSON is one failure however many of the
    step's checks wanted it, jmespath entries and body.schema (`_StructuredBody`).

    A user function's pytest.skip(), xfail() or fail() ends the step there, as
    it ends the stage, and so does one that a function a template calls
    raises, once the checks reach that template. If the step has failures by
    then, those are what it raises: the checks before it that failed, and
    every value of the step that did not render, the ones after it included,
    as does a template after it that called pytest.fail(). The function ran
    only because a failure no longer stops the step, and a template that fails
    fails the stage wherever it sits, as it did when the step was rendered
    whole before any check: neither may be turned into a skipped or xfailed
    stage. A fail() is listed with them, in its place; a skip or an xfail is
    dropped. A fail() that is the step's one failure is raised as itself, as
    it always was.

    ``response`` is the HTTP response, or a connection stage's message
    (`MessageSubject`), which jmespath and body.schema read as it is: a
    status, a header or a body text check on one fails, once per field, and
    its values are not rendered, as nothing reads them.

    What a failure shows of the body, and of the value a jmespath entry
    expects, is what ``redaction`` leaves of them (`BodyView`). A header
    check's message shows the header's value through it too, as the report
    does, and so does an exact-match expected value: it is a whole value of
    that header. A matcher operand shows as written unless its failure would
    echo what the redaction hides (`text_matcher_failures`).

    ``scenario_dir`` is what a body schema's file path and an inline schema's
    references to files are relative to, and ``ref_bounds`` what a schema's
    references to files are held to (`body_schema.ReferenceBounds`): the
    carrier passes pytest's rootdir and the parent traversal depth, which
    bound a scenario's ``$include`` too. Without them, a relative reference
    may name any local file.
    """
    failures = _Failures()
    body = _StructuredBody(response, failures, codec)
    view = _body_view(response, redaction, codec)
    message = response if isinstance(response, MessageSubject) else None
    http = response if isinstance(response, httpx.Response) else None
    step = _RenderedStep(verify_model, render, http=http is not None)
    headers = http.headers if http is not None else httpx.Headers()

    def end_step(outcome: BaseException, raised_by: str, where: VerifyWhere) -> NoReturn:
        """End the step at ``where`` on a pytest outcome ``raised_by`` a
        function: the outcome itself, or the failures the step has by then.

        Those past the checks that ran: the outcome, if a fail(), then each
        value after ``where`` that did not render, or whose template called
        pytest.fail() (nothing after that one was rendered)."""
        ending: list[tuple[str, BaseException | None, BaseException | None]] = []
        if _is_fail(outcome):
            ending.append((f"{raised_by} called pytest.fail(): {outcome}", None, outcome))
        for later_where, value in step.after(where):
            match value:
                case RenderFailure(error=error):
                    ending.append((str(error), error.__cause__, None))
                case RenderOutcome(outcome=later) if _is_fail(later):
                    ending.append((f"{_template_at(later_where)} called pytest.fail(): {later}", None, later))
        if not failures and not ending:
            raise outcome
        if not failures and len(ending) == 1 and (fail := ending[0][2]) is not None:
            # Raised where a function's skip or xfail is being handled: `from`
            # keeps that outcome out of the report, which would otherwise open
            # with it, as the aggregate's does (`_Failures.error`).
            raise fail from fail.__cause__
        # Each a value that did not render or a pytest.fail(), neither of
        # which a stage's retry retries.
        for message, cause, _outcome in ending:
            failures.add(message, cause=cause, retryable=False)
        error = failures.error()
        raise error from error.__cause__

    def rendered(*where: str | int) -> Any:
        """The value declared at ``where``, as its check runs on it, or
        `_UNRENDERED` once the step has its failure to render."""
        match value := step.value(where):
            case RenderFailure(error=error):
                failures.add(str(error), cause=error.__cause__, retryable=False)
                return _UNRENDERED
            case RenderOutcome(outcome=outcome):
                end_step(outcome, _template_at(where), where)
        return value

    if verify_model.description is not None:
        # No check reads it, but it is rendered as every template of the step
        # is: the validator checks the names it uses, as it checks the others'.
        rendered("description")

    # `is not None`, not truthiness: None means undeclared, and only that — the
    # carrier refuses an assertion a template rendered to None.
    if http is None:
        if verify_model.status is not None:
            failures.add(_http_only("verify.status"))
        if verify_model.headers:
            failures.add(_http_only("verify.headers"))
    elif verify_model.status is not None and (status := rendered("status")) is not _UNRENDERED:
        failures.add(_status_failure(status, http.status_code))

    for header_name in verify_model.headers if http is not None else ():
        expected_value = rendered("headers", header_name)
        if expected_value is _UNRENDERED:
            continue
        match expected_value:
            case HeaderMatcher():
                # An absent header behaves as an empty string, as bodies do.
                actual = headers.get(header_name) or ""
                shown = redaction.header(header_name, actual)
                failures.extend(
                    text_matcher_failures(
                        f"Header '{header_name}' (value: {shown!r})",
                        actual,
                        contains=optional_as_list(expected_value.contains),
                        not_contains=optional_as_list(expected_value.not_contains),
                        matches=optional_as_list(expected_value.matches),
                        not_matches=optional_as_list(expected_value.not_matches),
                        shown=shown,
                        hide_jwt=bool(redaction.headers) and not redaction.shows_header(header_name),
                    )
                )
            case _:
                actual = headers.get(header_name)
                if actual != expected_value:
                    shown = redaction.header(header_name, actual) if actual is not None else None
                    failures.add(f"Header '{header_name}' doesn't match: expected {redaction.header(header_name, expected_value)}, got {shown}")

    # Before the expressions, where the save + expression it replaces checked
    # the body: this is that check, without the save. The body is parsed by the
    # first entry that renders.
    for expression in verify_model.jmespath:
        expected = rendered("jmespath", expression)
        if expected is not _UNRENDERED and (parsed := body.parsed("check verify.jmespath")) is not _UNPARSABLE:
            _verify_jmespath(expression, expected, parsed, failures, "the message" if message is not None else "the response body", view)

    for i in range(len(verify_model.expressions)):
        # An expression is a predicate, not a value. Truthiness alone would pass a
        # stage on "{{ response.status }}" against a 500, and an entry that
        # rendered away to None needs nothing from the carrier's rendered-away
        # guard (which watches model fields, not list items): it is a non-bool,
        # and fails right below.
        expression = rendered("expressions", i)
        if expression is _UNRENDERED:
            continue
        if not isinstance(expression, bool):
            # The type alone, never the value, as for skip_if: `{{
            # response.headers['Set-Cookie'] }}` renders a credential, which
            # the report redacts in the headers but this line would print.
            failures.add(f"Verify expression {i} must evaluate to bool, got {type(expression).__name__}, a value written where a condition belongs")
        elif not expression:
            # Which condition it was, by its template as written, as skip_if's
            # failure names its own: never by what the template read.
            declared = verify_model.expressions[i]
            written = f"{cut(repr(declared.strip()), _SHOWN_MAX)} " if isinstance(declared, str) else ""
            failures.add(f"Expression {i} failed: {written}evaluated to {expression}")

    for i in range(len(verify_model.user_functions)):
        func_item = rendered("user_functions", i)
        if func_item is _UNRENDERED:
            continue
        # A function is named by its import name, never as the model prints:
        # the call's kwargs are what its templates rendered, a credential
        # among them. Among several failures its index tells two calls of one
        # function apart; a lone failure keeps the words it always had.
        name = call_target(func_item)[0]
        named = f"'{name}' (user_functions[{i}])"
        try:
            if message is not None and not message.present:
                failures.add(_no_message(f"call user function {named}"), retryable=False)
                continue
            result = call_user_function(func_item, **_function_subject(response))
        except UserFunctionError as e:
            why = view.exception_text(str(e))
            failures.add(f"Error calling user function '{name}': {why}", cause=e, listed=f"Error calling user function {named}: {why}", retryable=_raised_retryable(e))
            continue
        except (pytest.skip.Exception, pytest.fail.Exception) as e:
            end_step(e, f"Function {named}", ("user_functions", i))

        if not isinstance(result, bool):
            got = type(result).__name__
            failures.add(f"Verify function must return bool, got {got}", listed=f"Function {named} must return bool, got {got}")
        elif not result:
            failures.add(f"Function '{name}' verification failed", listed=f"Function {named} verification failed")

    if verify_model.body.schema is not None and (schema := rendered("body", "schema")) is not _UNRENDERED:
        _verify_body_schema(schema, body, scenario_dir, ref_bounds, failures, view)

    def operands(field: str) -> Iterator[Any]:
        """The body operands of ``field`` as rendered, `_UNRENDERED` for one
        that did not, its failure listed in its place."""
        for i in range(len(getattr(verify_model.body, field))):
            yield rendered("body", field, i)

    if http is None:
        for field in ResponseBody.TEXT_CHECKS:
            if getattr(verify_model.body, field):
                failures.add(_http_only(f"verify.body.{field}"))
    elif any(getattr(verify_model.body, field) for field in ResponseBody.TEXT_CHECKS):
        # Only for a check that reads it: httpx keeps the decoded text on the
        # response, a second copy of the body for as long as that is held.
        failures.extend(
            text_matcher_failures(
                "Body",
                http.text,
                contains=operands("contains"),
                not_contains=operands("not_contains"),
                matches=operands("matches"),
                not_matches=operands("not_matches"),
                shown=view.text,
                hide_jwt=bool(redaction.message_keys),
                placed=True,
            )
        )

    if failures:
        raise failures.error()


# What `process_verify` has for a value whose templates did not render: its
# failure is recorded, and its check does not run.
_UNRENDERED = object()


def _is_fail(outcome: BaseException) -> bool:
    """Whether a pytest outcome is a fail(): an XFailed is a Failed too."""
    return isinstance(outcome, pytest.fail.Exception) and not isinstance(outcome, pytest.xfail.Exception)


def _template_at(where: VerifyWhere) -> str:
    """A template's value named for a failure: ``The template at
    'verify.expressions[0]'``."""
    return f"The template at 'verify{''.join(map(path_segment, where))}'"


def _declared_values(verify_model: Verify, *, http: bool) -> Iterator[tuple[VerifyWhere, Any]]:
    """Each value of a verify step that is rendered (`_RenderedStep`), where
    it is declared, in the order `process_verify` runs their checks: a
    header's expectation and a jmespath entry's whole, a list item by item.

    Without ``http``, on a connection stage's message, the values of the
    checks only an HTTP response has (status, headers and the body's text
    checks) are left out: those checks fail there as they are (`_http_only`),
    reading none of them. Rendered, a pytest outcome raised in one ended the
    rendering at a value no check reaches, and the next check found its own
    value missing."""
    if verify_model.description is not None:
        yield ("description",), verify_model.description
    if http and verify_model.status is not None:
        yield ("status",), verify_model.status
    for name, expected in verify_model.headers.items() if http else ():
        yield ("headers", name), expected
    for expression, expected in verify_model.jmespath.items():
        yield ("jmespath", expression), expected
    for i, expression in enumerate(verify_model.expressions):
        yield ("expressions", i), expression
    for i, function in enumerate(verify_model.user_functions):
        yield ("user_functions", i), function
    if verify_model.body.schema is not None:
        yield ("body", "schema"), verify_model.body.schema
    for field in ResponseBody.TEXT_CHECKS if http else ():
        for i, operand in enumerate(getattr(verify_model.body, field)):
            yield ("body", field, i), operand


class _RenderedStep:
    """A verify step's values as its checks run on them: each rendered once,
    all before the first check runs (`VerifyRender`), kept by where it is
    declared, in check order.

    Rendered check by check instead, a user function's skip or xfail ended the
    step before the templates after it had been looked at, and a stage whose
    template failed passed as skipped. Rendered up front, a value that did not
    render is kept as its failure (`RenderFailure`), both for its check's
    place in the list and for an outcome that ends the step before that place
    (`after`). An outcome a template raises ends the rendering there
    (`RenderOutcome`): the step ends when its checks reach it, so nothing
    after it is rendered, as nothing after it was when the step rendered whole.
    """

    __slots__ = ("_values",)

    def __init__(self, verify_model: Verify, render: VerifyRender | None, *, http: bool) -> None:
        declared = list(_declared_values(verify_model, http=http))
        if render is None:
            self._values: dict[VerifyWhere, Any] = dict(declared)
        else:
            rendered = render(declared)
            self._values = {where: rendered[where] for where, _ in declared if where in rendered}

    def value(self, where: VerifyWhere) -> Any:
        """What the value declared at ``where`` rendered to, or why it did not."""
        return self._values[where]

    def after(self, where: VerifyWhere) -> list[tuple[VerifyWhere, Any]]:
        """The values declared after ``where`` that were rendered, in order,
        each where it is declared."""
        items = list(self._values.items())
        return items[list(self._values).index(where) + 1 :]


class _Failures:
    """The failed checks of one verify step, in the order they ran, raised as
    one `VerificationError` when the step is done.

    One failure is raised as its own message, as when a step stopped at its
    first, so a single wrong assertion reads as it always has. Several are
    counted on a first line (``3 verification checks failed:``), then listed
    one numbered line each; a message of several lines (a schema error's)
    keeps its later lines, indented under its first.

    The error is retryable (a stage's ``retry`` may attempt the stage again)
    unless one of its failures is not: one of the scenario's own, which the
    next attempt would repeat (a value that did not render, or rendered one
    its check cannot take, an `_Unusable`; a body schema that cannot be read;
    a user function that cannot be called, or crashed), or a pytest.fail(),
    which ends the stage wherever it is raised.
    """

    __slots__ = ("_items", "_retryable")

    def __init__(self) -> None:
        self._items: list[tuple[str, BaseException | None, str]] = []
        self._retryable = True

    def __bool__(self) -> bool:
        return bool(self._items)

    def add(self, message: str | None, *, cause: BaseException | None = None, listed: str | None = None, retryable: bool = True) -> None:
        """Record a failed check's ``message``, if any: None is a check that passed.
        ``cause`` is what the check caught, chained when the failure is the only one.
        ``listed`` is how the failure reads among several, where it differs:
        one that must say which of several like it failed (a user function).
        ``retryable`` is False for a failure another attempt would not change,
        as an `_Unusable` message is."""
        if message is not None:
            self._items.append((message, cause, message if listed is None else listed))
            self._retryable = self._retryable and retryable and not isinstance(message, _Unusable)

    def extend(self, messages: Iterable[str]) -> None:
        for message in messages:
            self.add(message)

    @property
    def items(self) -> list[tuple[str, BaseException | None, str]]:
        """Each failure so far, in order: its message, its cause, how it is listed."""
        return list(self._items)

    def error(self) -> VerificationError:
        """The step's failure, for a step with at least one. Its message is
        the whole report: nothing is chained to it but the cause of a lone
        failure, and no exception being handled where it is raised."""
        if len(self._items) == 1:
            [(message, cause, _listed)] = self._items
        else:
            lines = [f"{len(self._items)} verification checks failed:"]
            for number, (_message, _cause, item) in enumerate(self._items, start=1):
                first, *rest = item.split("\n")
                marker = f"  {number}. "
                lines.append(f"{marker}{first}")
                lines.extend(f"{' ' * len(marker)}{line}" if line else "" for line in rest)
            message, cause = "\n".join(lines), None
        error = VerificationError(message, retryable=self._retryable)
        # Set even to None: that suppresses the context too.
        error.__cause__ = cause
        return error


class _Unusable(str):
    """A check's failure message saying the value one of the step's templates
    rendered is not one the check can take: template text where a status, a
    number, a JSON type, a length or a regular expression belongs, which the
    field's template branch took as it is. It is the scenario's, as a value
    that does not validate is, so a stage's ``retry`` does not retry the step
    (`_Failures.add`); a prefix written onto one keeps the class.
    """

    __slots__ = ()


def _raised_retryable(error: UserFunctionError) -> bool:
    """Whether a verify or save function whose call failed with ``error`` may
    pass on the next attempt: when what it raised is itself a retryable stage
    failure, a `VerificationError` or `SaveError` the function raises to say
    the response is not what it waits for yet. One that could not be imported
    or found, or that raised anything else (a KeyError, a TypeError), fails
    every attempt alike, and a crash is the function's to fix."""
    cause = error.__cause__
    return isinstance(cause, StageExecutionError) and cause.retryable


def _status_failure(expected: Any, actual: int) -> str | None:
    """``verify.status``: a code or a class (``"2xx"``), or a list of them, any
    one of which passes. Why ``actual`` fails it, or None.

    Every entry is checked before any is matched: a list must not pass on one
    entry while another could never have matched. Text other than a class is a
    template that rendered to template text, which the model's template branch
    takes as it is (a client setting's does too, `request_builder`).
    """
    accepted = expected if isinstance(expected, list) else [expected]
    for entry in accepted:
        if isinstance(entry, str) and not is_status_class(entry):
            return _Unusable(f"verify.status must resolve to a status code or a class such as 2xx, got {entry!r}")
    if any(actual // 100 == int(entry[0]) if isinstance(entry, str) else actual == entry for entry in accepted):
        return None
    shown = f"one of [{', '.join(map(str, accepted))}]" if isinstance(expected, list) else str(expected)
    return f"Status code doesn't match: expected {shown}, got {actual}"


# A `_StructuredBody` no check has read yet: None is a body, JSON's null.
_UNPARSED = object()
# A `_StructuredBody` could not decode, which the step has a failure for.
_UNPARSABLE = object()


class _StructuredBody:
    """A verify step's response body, parsed by the first check that
    reads it and kept for the next: jmespath and body.schema share one parse.

    A body the codec cannot read is one failure of the step, recorded by the
    check that asked first; the checks after it that need the body do not run.
    A connection stage's message is the structure itself, never parsed; a
    stage that took none fails the first check that asks, once.
    """

    __slots__ = ("_codec", "_failures", "_response", "_value")

    def __init__(self, response: Subject, failures: _Failures, codec: ResponseCodec) -> None:
        self._response = response
        self._failures = failures
        self._codec = codec
        self._value: Any = _UNPARSED

    def parsed(self, check: str) -> Any:
        """The body as `_response_data` reads it, or `_UNPARSABLE`. The first
        time, a body it cannot read, or a message the stage did not take, is
        recorded as the failure it raises, saying ``check`` (``"check
        verify.jmespath"``) cannot be done on it."""
        if self._value is _UNPARSED:
            try:
                self._value = _response_data(self._response, VerificationError, check, self._codec)
            except VerificationError as e:
                self._value = _UNPARSABLE
                self._failures.add(str(e), cause=e.__cause__, retryable=e.retryable)
        return self._value


# A view of a body all of which may be shown: `message_matches`' view of a
# message, whose line is searched, once it is written, for what the report
# hides (`Redaction.message_text`).
_AS_IS = BodyView.of_message(None, NO_REDACTION)


def _verify_jmespath(expression: str, expected: Any, body: Any, failures: _Failures, against: str = "the response body", view: BodyView = _AS_IS) -> None:
    """A ``verify.jmespath`` entry: the expression's value in the parsed
    ``body`` against its expectation, a value it must equal (JSON equality) or
    a `JMESPathMatcher`, each key of which is a check of its own. ``against``
    names the body in an evaluation error: a connection stage's is a message.
    ``view`` is what a failure may show of the body, everything without one.

    A missing path extracts null, as JMESPath has it, so ``null`` cannot tell a
    missing key from a null one.
    """
    try:
        actual = jmespath.search(expression, body)
    except _JMESPATH_EVALUATION_ERRORS as e:
        # One failure: no key of a matcher can be judged.
        failures.add(_cannot_evaluate(expression, against, e, view.hides), cause=e)
        return
    if isinstance(expected, JMESPathMatcher):
        failures.extend(_jmespath_matcher_failures(expression, expected, actual, view))
    elif not json_equal(actual, expected):
        failures.add(f"JMESPath {expression!r} doesn't match: expected {_unequal(expression, expected, actual, view)}")


def _unequal(expression: str, expected: Any, actual: Any, view: BodyView) -> str:
    """What a mismatch says of ``expected`` and of ``actual``, the value
    ``expression`` found, which is not equal to it: the two as ``view`` lets
    them show, a MessagePack timestamp or extension value found named for
    what it is (`_shown_found`), then where two objects or arrays first
    differ (`first_difference`).

    No place for `_AS_IS`, which shows a message as it is: the place would be
    a path into that, at any depth, naming the keys of an object under a
    listed key, and true or false there, where the search that line goes
    through looks for strings, bytes and numbers."""
    found = view.found(expression, actual)
    wanted = view.expected(expression, expected, actual, found)
    place = "" if view is _AS_IS else first_difference(expected, actual, wanted, found.value)
    return f"{_shown(wanted)}, got {_shown_found(found.value)}{place}"


# JMESPath's names for its types, which its type error gives for an argument
# and for what a ``*_by()`` function's expression gave. For an element of an
# array argument it gives the element's Python type name (``int``, ``str``)
# instead: none of these.
_JMESPATH_TYPE_NAMES = frozenset(jmespath.functions.TYPES_MAP.values())

# What jmespath calls the type of an argument, or of what a ``*_by()``
# function's expression gave, that it has no name for. It knows a type by
# the name of the value's class, so that is a MessagePack body's binary,
# timestamp or extension value, and any value of a connection's message
# whose class is a subclass of a JSON type's, an enum's member for one
# (`_unread_class`). It is no Python type's name, which is what an element
# of an array argument is named by.
_JMESPATH_UNNAMED = "unknown"

# The functions that sort or pick an array's elements by what an expression
# reference gives for each one.
_BY_FUNCTIONS = frozenset({"sort_by", "min_by", "max_by"})


def _unread_class(value: Any, taken: Collection[str]) -> str:
    """What a type error goes on with for a value of one of the JSON types
    the function takes there (``taken``) that jmespath reads as of none, its
    class being a subclass of the type's, under a name jmespath does not
    know: ``; JMESPath does not read the class Code as a number``, which says
    what the adapter that returned it can change. Nothing for any other
    value: of another type, a plain one is refused the same."""
    kind, name = json_type(value), type(value).__name__
    if kind not in taken or name in jmespath.functions.TYPES_MAP:
        return ""
    return f"; JMESPath does not read the class {name} as {_A_TYPE[kind]}"


def _evaluation_error(error: Exception, hides: bool = False) -> str:
    """Why an expression cannot be evaluated against the body.

    jmespath's type error is rebuilt from its fields: its message puts the
    value it refused whole, as a Python repr (``True``, ``None``, a whole array
    for ``keys(items)``). Here the value shows as `_shown` shows one, its type
    named as JSON names it, and the error says which of three things it is
    about. An argument, the common case: ``keys() needs object, got [1, 2]
    (array)``. An element of an array argument, which a function taking an
    array of strings or numbers checks one by one (``join()``, ``sort()``,
    ``sum()``, ``max()``), and jmespath then holds the element alone: ``join()
    needs array-string, got an array holding 1 (number)``, or ``of mixed
    types`` when the element is of a type the function takes but the first
    one is not (``max()`` of ``[1, "x"]``). Or what a ``*_by()`` function's
    expression gave for an element, whose type is all the error says for
    certain (``sort_by()`` holds the element, not what the expression gave for
    it, when it is the first one): ``max_by() needs its expression to give
    number or string for every element, got null for one``.

    A type jmespath has no name for (`_JMESPATH_UNNAMED`) is an argument's,
    not an element's: ``abs() needs number, got "2023-11-14T22:13:20Z"
    (timestamp)``. Given by a ``*_by()`` function's expression it is ``a
    value of a type JMESPath has no name for``, the error holding nothing
    that says which.

    A value of a connection's message may be of a JSON type and of a class
    jmespath does not read as that type (`_unread_class`): the sentence goes
    on to name the class, where it would else say ``abs() needs number, got
    200 (number)`` and no more. Such an element is not said to be of mixed
    types, nor is it where the array has others too: the error holds the
    element alone. Not for the first element ``sort_by()`` holds, which is
    not what the expression gave.

    ``hides`` says that something in the body is not to be shown. The value
    refused is then named by its type alone (``got a string``): it comes from
    anywhere in the expression, so which of the body's it is, is unknown.
    """
    if not isinstance(error, jmespath.exceptions.JMESPathTypeError):
        return str(error)
    expected = " or ".join(error.expected_types)
    value = error.current_value
    got = _A_TYPE[json_type(value)] if hides else f"{_shown(value)} ({json_type(value)})"
    unnamed = error.actual_type == _JMESPATH_UNNAMED
    if error.actual_type not in _JMESPATH_TYPE_NAMES and not unnamed:
        taken = {each.removeprefix("array-") for each in error.expected_types}
        unread = _unread_class(value, taken)
        mixed = " of mixed types" if json_type(value) in taken and not unread else ""
        return f"{error.function_name}() needs {expected}, got an array{mixed} holding {got}{unread}"
    unread = _unread_class(value, {each.partition("-")[0] for each in error.expected_types})
    if error.function_name in _BY_FUNCTIONS and not {"array", "expref"} & set(error.expected_types):
        # `sort_by()` refuses what its expression gave for the first element
        # with both the types it takes, and holds the element.
        holds_element = error.function_name == "sort_by" and len(error.expected_types) > 1
        gave = f"got for one a value of a type JMESPath has no name for{'' if holds_element else unread}" if unnamed else f"got {error.actual_type} for one"
        return f"{error.function_name}() needs its expression to give {expected} for every element, {gave}"
    return f"{error.function_name}() needs {expected}, got {got}{unread}"


def _cannot_evaluate(expression: str, against: str, error: Exception, hides: bool = False) -> str:
    """Why ``expression`` cannot be evaluated against ``against`` (the
    response body, the message), which raised ``error`` (`_evaluation_error`)."""
    return f"JMESPath {expression!r} cannot be evaluated against {against}: {_evaluation_error(error, hides)}"


_ORDERINGS = {"gt": operator.gt, "ge": operator.ge, "lt": operator.lt, "le": operator.le}


def _jmespath_matcher_failures(expression: str, matcher: JMESPathMatcher, actual: Any, view: BodyView) -> Iterator[str]:
    """Why ``actual``, what ``expression`` found, fails each key the matcher
    sets, in the model's order.

    A key the matcher leaves out is not a check; a key it sets is, a null
    operand included (`JMESPathMatcher.NULL_OPERANDS`).
    """
    subject = f"JMESPath {expression!r}"
    for key in type(matcher).model_fields:
        if key in matcher.model_fields_set:
            failure = _matcher_failure(key, getattr(matcher, key), actual, expression, view)
            if failure is not None:
                yield type(failure)(f"{subject}{failure}")


def _matcher_failure(key: str, operand: Any, actual: Any, expression: str, view: BodyView) -> str | None:
    """Why ``actual``, what ``expression`` found, fails the matcher key
    ``key``, or None when it passes.

    Three kinds: a mismatch (``doesn't match: expected gt 0, got -1``); an
    actual value the key cannot judge (``gt needs a number, got "5"
    (string)``), which is a failure too, never a pass; and an operand that is
    text where a number, a type, a length or a regex belongs. That last is
    template text a template rendered, which the field's template branch took
    as it is, as ``verify.status``'s does: refused by name.

    ``actual`` shows as ``view`` lets it, its type and length being the real
    ones, and so does an operand that is a value or text to look for. A
    number, a type or a length to compare with is shown as written. An ``eq``
    of two objects or arrays goes on to where they first differ (`_unequal`),
    a ``contains`` to the element that reads as its operand and is not equal
    to it (`element_written_as`).
    """

    def got() -> str:
        return _shown(view.found(expression, actual).value)

    def wanted() -> Any:
        return view.expected(expression, operand, actual, view.found(expression, actual))

    def cannot_judge(what: str) -> str:
        return f": {key} needs {what}, got {got()} ({json_type(actual)})"

    match key:
        case "eq":
            return None if json_equal(actual, operand) else f" doesn't match: expected eq {_unequal(expression, operand, actual, view)}"
        case "ne":
            return f" doesn't match: expected ne {_shown(wanted())}, got {got()}" if json_equal(actual, operand) else None
        case "gt" | "ge" | "lt" | "le":
            if not is_json_type(operand, "number"):
                return _Unusable(f": {key} must resolve to a number, got {operand!r}")
            if not is_json_type(actual, "number"):
                return cannot_judge("a number")
            return None if _ORDERINGS[key](actual, operand) else f" doesn't match: expected {key} {_shown(operand)}, got {got()}"
        case "contains" | "not_contains":
            if isinstance(actual, list):
                found = any(json_equal(item, operand) for item in actual)
            elif not isinstance(actual, str | dict):
                return cannot_judge("a string, array or object")
            elif not isinstance(operand, str):
                looked_for = "on a string needs a string" if isinstance(actual, str) else "on an object needs a key (a string)"
                return f": {key} {looked_for} to look for, got {_shown(wanted())} ({json_type(operand)})"
            else:
                found = operand in actual
            if found == (key == "contains"):
                return None
            shown, looked_for = view.found(expression, actual).value, wanted()
            # An element may read as the operand does, and be none. Not said
            # of a message shown as it is, as no first difference is
            # (`_unequal`): the line is searched for what the report hides,
            # and would then tell that a hidden element is the operand's text.
            alike = element_written_as(shown, looked_for) if key == "contains" and view is not _AS_IS else ""
            return f" doesn't match: expected {key} {_shown(looked_for)}, got {_shown(shown)}{alike}"
        case "matches" | "not_matches":
            if not isinstance(actual, str):
                return cannot_judge("a string")
            try:
                found = re.search(operand, actual) is not None
            except _REGEX_ERRORS as e:
                # Why re refuses it can quote the pattern: a hidden one goes
                # without.
                shown = wanted()
                return _Unusable(f": {key} must resolve to a regular expression, got {shown!r}{f' ({e})' if shown == operand else ''}")
            return None if found == (key == "matches") else f" doesn't match: expected {key} {_shown(wanted())}, got {got()}"
        case "type":
            if operand not in JSON_TYPE_NAMES:
                return _Unusable(f": type must resolve to one of {', '.join(JSON_TYPE_NAMES)}, got {operand!r}")
            return None if is_json_type(actual, operand) else f" doesn't match: expected type {operand}, got {got()} ({json_type(actual)})"
        case "length":
            if not is_json_type(operand, "integer") or operand < 0:
                return _Unusable(f": length must resolve to a non-negative integer, got {operand!r}")
            if not isinstance(actual, str | list | dict):
                return cannot_judge("a string, array or object")
            size = base_len(actual)
            return None if size == operand else f" doesn't match: expected length {operand}, got {got()} (length {size})"
        case _:
            raise RuntimeError(f"Unhandled JMESPath matcher key: {key}")


def is_json_type(value: Any, name: str) -> bool:
    """The ``type`` matcher: whether ``value`` is of the JSON type ``name``.
    ``integer`` is a number written without a fraction or exponent (``1``, not
    ``1.0`` or ``1e0``), ``number`` any number; neither is a boolean."""
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    return json_type(value) == name


def _verify_body_schema(schema: Any, body: _StructuredBody, scenario_dir: Path | None, ref_bounds: ReferenceBounds, failures: _Failures, view: BodyView) -> None:
    """Validate the response body against an inline JSON Schema, or one in a
    file, where a JSON pointer may select it (`body_schema`): one check, which
    fails once, for its first violation, or for why it cannot run.

    Every failure to read the schema is one: a file that is not there or not
    JSON, a pointer that leads nowhere, a schema its meta-schema refuses, a
    ``$ref`` that does not resolve, the file named, with the pointer. Each is
    the scenario's, and not retryable: only the body failing the schema, or
    nested too deeply to validate, is this response's."""
    if isinstance(schema, str):
        # Template text a template rendered, which the field's template
        # branch takes as it is (`_status_failure` refuses its own).
        if contains_template(schema):
            failures.add(f"verify.body.schema must resolve to a JSON Schema or a schema file, got {schema!r}", retryable=False)
            return
        file = SchemaFile.locate(schema, scenario_dir)
        try:
            body_schema = file_body_schema(file, ref_bounds)
        except SchemaFileError as e:
            failures.add(f"Error reading body schema file '{file}': {e}", cause=e, retryable=False)
            return
        except SchemaPointerError as e:
            failures.add(f"Body schema pointer '#{file.fragment}' leads nowhere in file '{file.path}': {e}", cause=e, retryable=False)
            return
        try:
            body_schema.check()
        except Exception as e:
            # A SchemaError, or a crash checking the schema, as the inline
            # schema's check and `validate --deep` catch it: ``re`` refusing a
            # ``pattern`` too big to compile (OverflowError, RecursionError), or
            # the meta-validator's own recursion on a deeply nested schema,
            # which would take the step's other failures with it. The message
            # must not recurse too (see `schema_error_text`).
            failures.add(f"Invalid JSON Schema in file '{file}': {schema_error_text(e)}", cause=e, retryable=False)
            return
    else:
        # Already meta-checked, at model validation.
        body_schema = inline_body_schema(schema, scenario_dir, ref_bounds)

    response_json = body.parsed("validate schema")
    if response_json is _UNPARSABLE:
        return

    try:
        body_schema.validate(response_json)
    except jsonschema.ValidationError as e:
        failures.add(_schema_violation(e, view), cause=e)
    except RecursionError as e:
        # Validation recurses in Python, several frames per level of the body
        # (or of a schema that follows it down, ``"items": {"$ref": "#"}``), so
        # it gives out long before the C decoder does.
        failures.add(f"Cannot validate schema, response or schema is nested too deeply: {e}", cause=e)
    except referencing.exceptions.Unresolvable as e:
        # A $ref (or $dynamicRef) that does not resolve, or an $id that cannot
        # be read, must fail the stage cleanly, not escape as a raw traceback
        # past the abort machinery; and in words that say what it looked for,
        # where referencing's quote a whole document.
        failures.add(f"Cannot resolve a reference in {body_schema.where}: {body_schema.why_unresolvable(e)[0]}", cause=e, retryable=False)
    except InvalidReferencedSchema as e:
        # The schema was meta-checked, but not the ones its references reach,
        # whose keywords crash on a value their meta-schema refuses
        # (jsonschema's UnknownType for `"type": "strin"`): the reference's
        # target is meta-checked then, and named, as `validate --deep` names it.
        failures.add(f"Cannot validate against {body_schema.where}: {e}", cause=e, retryable=False)
    except Exception as e:
        if _pattern_met_binary_key(e, response_json):
            # The body's, not the schema's: another response may have no
            # such key, so it is retryable, as a key of another kind is
            # (`_parse_failure`). Nothing of the body is said.
            failures.add(
                "Cannot validate schema, response is MessagePack with map keys that are not text (binary), "
                "which a patternProperties of the schema cannot read: JSON Schema addresses text keys only",
                cause=e,
            )
            return
        # Whatever else validating raises. It gets here three ways: a
        # reference's target whose meta-check ran out of the stack a deep
        # validation left it (`body_schema._raise_if_invalid`), so what its
        # keyword raised is raised as it is; a keyword crashing on a value its
        # meta-schema allows, in a referenced document or in the selected
        # schema itself (`multipleOf` on an integer too large for a float, an
        # OverflowError, with no reference involved); or a defect of the
        # plugin's own, in the reference handling validation goes through. The
        # message speaks to the first.
        failures.add(f"Cannot validate against {body_schema.where}, a schema it references is not valid: {schema_error_text(e)}", cause=e, retryable=False)


def _pattern_met_binary_key(error: Exception, body: Any) -> bool:
    """Whether validating ``body`` raised ``error`` for a regular expression
    of the schema held to a binary key: a TypeError that ``re`` raised, over
    a body that has such a key, which a MessagePack map may (`unpack_msgpack`
    reads one; no JSON has it, and a connection's message is keyed by text).

    jsonschema matches each ``patternProperties`` pattern against every key
    of an object, as it is, and looks for those keys again for an
    ``additionalProperties`` or ``unevaluatedProperties`` beside them. It
    holds a regular expression to nothing else that may be bytes: ``pattern``
    and ``format`` are for what it takes for a string, which bytes are not.
    """
    if not isinstance(error, TypeError):
        return False
    traceback = error.__traceback__
    while traceback is not None and traceback.tb_next is not None:
        traceback = traceback.tb_next
    if traceback is None or traceback.tb_frame.f_globals.get("__name__") != "re":
        return False
    pending = [body]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            if any(isinstance(key, bytes) for key in value):
                return True
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return False


def _response_data(response: Subject, error: type[StageExecutionError], purpose: str, codec: ResponseCodec) -> Any:
    """A structured body, or an error naming why it could not be decoded: a
    connection stage's message as it is, or an error when it took none."""
    if isinstance(response, MessageSubject):
        if not response.present:
            raise error(_no_message(purpose), retryable=False)
        return response.message
    try:
        return _parse_structured(response, codec)
    except MSGPACK_DECODE_ERRORS as e:
        raise error(_parse_failure(e, _selected_codec(response, codec), purpose)) from e


def _schema_violation(error: jsonschema.ValidationError, view: BodyView) -> str:
    """A schema violation as jsonschema words it: its message, then the
    schema and the value that failed, pretty-printed. Where that would say a
    secret, or is too long to print (`jsonschema_words`), in the plugin's
    words (`BodyView.schema_violation`).
    """
    words = jsonschema_words(error)
    if (short := view.schema_violation(error, fits=words is not None)) is not None:
        return f"Body schema validation failed: {short}"
    return f"Body schema validation failed: {words}"


def text_matcher_failures(
    subject: str,
    text: str,
    *,
    contains: Iterable[Any],
    not_contains: Iterable[Any],
    matches: Iterable[Any],
    not_matches: Iterable[Any],
    shown: str | Callable[[], str] | None = None,
    hide_jwt: bool = False,
    placed: bool = False,
) -> Iterator[str]:
    """The contains/matches semantics, shared by body and header checks
    (patterns use ``re.search``): why ``text`` fails each operand, one
    failure per operand, in the order given. An operand that did not render
    (`_UNRENDERED`) is no check, but counts for the place of those after it.

    ``shown`` is ``text`` as the report shows it when a redaction hides part of
    it (a Set-Cookie's value), or what gives that, asked for only where a
    failure needs it; None, or ``text`` itself, hides nothing. A
    failed ``not_contains`` or ``not_matches`` found its operand in ``text``,
    so quoting it could echo the hidden part: it is quoted only when nothing is
    hidden or ``shown`` already holds its text (a pattern's text, not what it
    matched), and is ``[REDACTED]`` otherwise. A failed ``contains``/``matches``
    operand is not in ``text``, reveals nothing of it, and is quoted as
    written, but for a JWT with ``hide_jwt``. With ``placed``, a hidden
    operand is named by its place in the scenario: ``(not_contains[1])``.

    A pattern ``re`` refuses (`_REGEX_ERRORS`) fails its check, in the words
    a `JMESPathMatcher` key's does. A header matcher's can be template text a
    template rendered (``{{ ( }}``, saved from a response), which the field's
    template branch takes as it is.
    """

    @functools.cache
    def shown_text() -> str:
        """``text`` as it is shown: itself, for a header the redaction leaves alone."""
        return text if shown is None else shown if isinstance(shown, str) else shown()

    def quoted(operand: Any, key: str, place: int, hidden: bool) -> str:
        if not hidden:
            return f"'{operand}'"
        return f"'{REDACTED}' ({key}[{place}])" if placed else f"'{REDACTED}'"

    def missing(operand: Any, key: str, place: int) -> str:
        return quoted(operand, key, place, hide_jwt and isinstance(operand, str) and is_jwt(operand))

    def present(operand: Any, key: str, place: int) -> str:
        return quoted(operand, key, place, shown_text() != text and str(operand) not in shown_text())

    for i, substring in enumerate(contains):
        if substring is not _UNRENDERED and substring not in text:
            yield f"{subject} doesn't contain {missing(substring, 'contains', i)}"

    for i, substring in enumerate(not_contains):
        if substring is not _UNRENDERED and substring in text:
            yield f"{subject} contains {present(substring, 'not_contains', i)} while it shouldn't"

    for key, patterns in (("matches", matches), ("not_matches", not_matches)):
        for i, pattern in enumerate(patterns):
            if pattern is _UNRENDERED:
                continue
            try:
                found = re.search(pattern, text) is not None
            except _REGEX_ERRORS as e:
                # Quoted unless its text is in the hidden part.
                in_hidden = str(pattern) in text and str(pattern) not in shown_text()
                yield _Unusable(f"{subject}: {key} must resolve to a regular expression, got {REDACTED if in_hidden else repr(pattern)} ({e})")
                continue
            if key == "matches" and not found:
                yield f"{subject} doesn't match {missing(pattern, key, i)}"
            elif key == "not_matches" and found:
                yield f"{subject} matches {present(pattern, key, i)} while it shouldn't"


@dataclass(frozen=True, slots=True)
class Match:
    """A message a connection stage's ``expect.match`` takes."""


@dataclass(frozen=True, slots=True)
class NoMatch:
    """A message ``expect.match`` does not take, and why: the first
    expectation it fails, or, where ``error``, why the match cannot be
    evaluated against it (a ``length()`` of its null)."""

    reason: str
    error: bool = False


MATCH = Match()


def _jmespath_false(value: Any) -> bool:
    """JMESPath's own falsiness: false, null, and an empty string, array or
    object. Not 0, which JMESPath holds true, unlike Python."""
    return value is None or value is False or (isinstance(value, str | list | dict) and base_len(value) == 0)


def message_matches(match: str | Mapping[str, Any] | None, rendered_match: Mapping[str, Any] | None, message: Any) -> Match | NoMatch:
    """Whether a connection stage's ``expect.match`` takes ``message``.

    ``match`` as declared: None takes any message; a string is a JMESPath
    expression, never rendered, which takes a message its result is true for
    as JMESPath has truth (`_jmespath_false`); an object is expectations
    written as ``verify.jmespath``'s, ``rendered_match`` with their templates
    rendered (`models.validate_rendered_expectations`), every one of which
    must hold, checked as ``verify.jmespath`` checks its own.

    An expression this message cannot be evaluated against (``length()`` of
    its null) is no match, the error kept as its reason: another message may
    hold what it needs. An expectation the scenario rendered unusable (a
    ``gt`` of template text, a pattern that does not compile) fails every
    message alike, so it raises at once, a `VerificationError` that no attempt
    retries, rather than leave the stage to wait out its timeout.
    """
    if match is None:
        return MATCH
    if isinstance(match, str):
        try:
            result = jmespath.search(match, message)
        except _JMESPATH_EVALUATION_ERRORS as e:
            return NoMatch(_cannot_evaluate(match, "the message", e), error=True)
        return NoMatch(f"JMESPath {match!r} gave {_shown(result)}") if _jmespath_false(result) else MATCH
    assert rendered_match is not None, "an object match comes rendered"
    for expression, expected in rendered_match.items():
        failures = _Failures()
        _verify_jmespath(expression, expected, message, failures, "the message")
        for failure, _cause, _listed in failures.items:
            if isinstance(failure, _Unusable):
                raise VerificationError(f"expect.match: {failure}", retryable=False)
        if failures:
            failure, cause, _listed = failures.items[0]
            return NoMatch(failure, error=cause is not None)
    return MATCH
