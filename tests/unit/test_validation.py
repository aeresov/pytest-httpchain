"""The shared scenario validator (pytest_httpchain.validation), file level.

Each file under ``test_validation/`` is a minimal scenario built to trigger
exactly one finding (or none), so the two tables below pin the complete
diagnostic list — code, location and message — rather than the presence of
one code: a check that starts firing on a neighbour's fixture fails here too.
"""

import builtins
import errno
import importlib
import importlib.machinery
import importlib.util
import json
import re
import sys
import sysconfig
import types
from pathlib import Path

import pytest
from pydantic import ValidationError

import pytest_httpchain.validation.deep as validation_deep
import pytest_httpchain.validation.discovery as discovery
import pytest_httpchain.validation.validate as validation_validate
from pytest_httpchain.body_schema import BodySchema
from pytest_httpchain.models import JMESPathMatcher, Scenario
from pytest_httpchain.validation import SEVERITY, DiagnosticCode, DiscoveryError, load_scenario, resolve_root_path, validate_paths, validate_scenario
from pytest_httpchain.validation.deep import _method_problem
from tests.unit.helpers import LOADABLE_BUT_DEEP, TOO_DEEP_TO_PARSE, TOO_DEEP_TO_WALK, nested, on_bounded_stack
from tests.unit.models.helpers import GRAPHQL_NAME_TAG, GRAPHQL_QUERY_TAG, OBJECT_TAG, TEMPLATE_TAG, XML_TAG

C = DiagnosticCode
# A stable importable directory so `userfuncs:<name>` refs resolve under --syspath.
USERFUNCS_DIR = Path(__file__).parent / "test_validation_userfuncs"
DOCS_PAGE = Path(__file__).resolve().parents[2] / "docs" / "diagnostics.md"


def _validate(datadir, fixture):
    """Through `validate_paths`, as `validate` validates, so a fixture may be a
    directory. Fixtures named ``deep_*`` exercise deep validation (imports,
    signatures, files)."""
    deep = fixture.startswith("deep_")
    [(_, result)] = validate_paths([datadir / fixture], suffix="http", deep=deep, syspaths=[USERFUNCS_DIR] if deep else None)
    return result


def _codes(result):
    return [d.code for d in result.diagnostics]


def _stage(**fields):
    return {"name": "s", "request": {"url": "http://server/x"}, "response": [{"verify": {"status": 200}}], **fields}


def _connection_stage(name="c", response=None, **step):
    """A stage on the connection ``dev`` (`_DEV`), declared as ``step``."""
    stage = {"name": name, "connection": {"name": "dev", **step}}
    return stage if response is None else {**stage, "response": response}


_DEV = {"connections": {"dev": {"adapter": "userfuncs:GoodAdapter"}}}


def _merge_conflict(where, reference):
    """The HTTPCHAIN012 message of a sibling that differs from what
    ``reference`` brings at ``where``, a position in the document."""
    return f"JSON reference resolution error: Merge conflict at {where} between {reference} and the keys beside it: a reference adds and never overrides"


def _write(directory, stages, **top):
    path = directory / "test_x.http.json"
    path.write_text(json.dumps({"stages": stages, **top}))
    return path


def _skip_if_ancestors_set_a_rootdir(tmp_path):
    """For a test of the rootdir pytest falls back to without a configuration
    file: skip it when a directory above tmp_path holds one, or a setup.py."""
    for directory in tmp_path.parents:
        if any((directory / name).is_file() for name in ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "setup.py")):
            pytest.skip(f"{directory} holds a configuration file or a setup.py")


@pytest.mark.parametrize(
    "fixture",
    [
        "valid_scenario.json",
        "valid_markers.json",
        "verify_template_expression_ok.json",
        # jmespath alone asserts something (no HTTPCHAIN006), and its values
        # see the response namespace and a prior step's save.
        "verify_jmespath_ok.json",
        # Comments and trailing commas, in a .jsonc file (no HTTPCHAIN013) and
        # the file it includes, and in a .json file whose body schema file the
        # deep checks read as the runtime does.
        "jsonc_ok.jsonc",
        "deep_jsonc_schema_ok.json",
        "schema_key_tolerated.json",  # the editor-integration "$schema" key is stripped by the loader
        # Names a template may reference without being flagged undefined:
        "parametrize_individual.json",
        "parametrize_combinations.json",
        "parallel_foreach.json",
        "functions_substitution.json",  # a `functions` alias is callable
        "scenario_fixtures_available.json",
        "comprehension_vars.json",  # a comprehension target is a local binding
        # A `vars` object, a saved one and `response` read by key, `in`, len(),
        # iteration and their methods: the name is the reference, never a key
        # or a method (`trace['X-Request-Id']`, `trace.get(...)`, `trace.items`).
        "vars_mapping_access_ok.json",
        "always_run_refs_ok.json",  # fixtures, scenario substitutions, earlier saves
        # skip_if sees the stage's own substitutions and parametrize
        # parameters too. A name a stage that may skip saves is always there
        # where a stage without skip_if (or with skip_if: false) saves it as
        # well, and get() and exists() read one that may not be.
        "skip_if_refs_ok.json",
        # foreach values resolve at execution against the full local context,
        # unlike parametrize values, so a stage substitution is in scope.
        "foreach_value_stage_scope.json",
        # collect_saves resolves with the rest of the parallel config (a stage
        # substitution is in scope), and a collecting stage saves its names as
        # any stage does: a later stage's foreach iterates over them.
        "parallel_collect_saves_ok.json",
        # retry resolves once per stage, against what skip_if sees: the
        # stage's substitutions and parametrize parameters, the scenario's
        # and an earlier stage's saves.
        "retry_refs_ok.json",
        # thresholds resolve with the rest of the parallel config (a stage
        # substitution, a parametrize parameter, an earlier save and a
        # scenario variable are in scope), and stats_as is a save of its
        # stage that the stages after it read, by attribute or by key.
        "parallel_stats_refs_ok.json",
        # `ids` are never substituted: no collection-resolution info, no
        # undefined-variable warning for display-only text.
        "parametrize_ids_template_no_info.json",
        # The `{name: stage}` form reads each stage's templates from its own
        # raw body, in order: the second stage reads what the first saves.
        "stages_mapping_form_refs_ok.json",
        # Steps resolve in order; each may read what an EARLIER step produced.
        "substitution_prior_step_ok.json",
        "response_step_prior_save_ok.json",
        # process_save renders a substitutions save's entries itself, in order.
        "response_save_substitutions_sequential.json",
        # A user_functions save returns arbitrary keys, so nothing after it can
        # be called a forward reference.
        "response_opaque_save_no_false_forward_ref.json",
        # A regex save's names are known, to later steps and later stages, and
        # its pattern sees a prior step's save.
        "save_regex_ok.json",
        # The built-in helpers are engine-provided in every phase, scenario
        # level included; calling one whose name a stage saves (timestamp())
        # reaches the built-in, and reading it after the save reads the save.
        "template_helpers_ok.json",
        "substitution_function_kwargs_literal_ok.json",  # only a template is dead text
        # An `=` that assigns nothing (a keyword argument, a comparison, one in
        # a string), a `;` in a string or ending the one statement, and a dict
        # literal spaced from the closing braces: each template is one expression.
        "template_equals_signs_ok.json",
        # client.base_url (templated from scenario substitutions) completes a
        # relative URL, literal or after a template; an absolute one ignores it.
        "relative_url_with_base_url.json",
        # An escaped `\{{` is text wherever it is rendered, and so is what
        # follows it up to its `}}`, template syntax included (a Handlebars raw
        # block, a Jinja `{{ '{{' }}`, a nested `{{ }}`): no name it holds is
        # read, and no expression in it is parsed, in a value, a parametrize
        # value (no collection-time resolution), a pattern or a file path. A doubled backslash is one before a real
        # template, which is read: the `vars` step reading `greeting` comes
        # after the one defining it. A literal is judged as it renders: a
        # GraphQL or JMESPath string holding one, whose own grammar has no
        # `\{` escape, is valid.
        "escaped_braces_ok.json",
        # $ref/$defs inside verify.body.schema are JSON Schema vocabulary, in
        # every response-step shape and through a spliced-in stage fragment.
        "inline_schema_standard_ref.json",
        "inline_schema_dict_form.json",
        "inline_schema_mapping_form_response.json",
        "inline_schema_fragment_stage.json",
        # An '$include' PROPERTY maps to a schema object, never a string.
        "inline_schema_property_named_include.json",
        # A $ref to a file is JSON Schema's own, resolved at runtime (HTTPCHAIN028
        # flagged it when it could not be).
        "inline_schema_file_ref.json",
        "deep_import_ok.json",
        # The built-in schemes import nothing, and their templates are in
        # scope: scenario substitutions at scenario level, an earlier save in
        # a request's.
        "deep_auth_builtins.json",
        "deep_binary_exists.json",
        # Every form of multipart file whose path is there, content given
        # inline (no file to look for), and a path a template completes.
        "deep_multipart_files_exist.json",
        "deep_templated_func.json",  # a templated reference cannot be resolved statically
        "deep_sig_var_keyword.json",  # **kwargs makes every supplied name fillable
        # Substitution functions are called from templates with arguments the
        # validator cannot see: importing is the whole check.
        "deep_substitution_function_required_arg.json",
        # Some C callables have no retrievable signature; that is not a bad call.
        "deep_non_introspectable_func.json",
        # A pointer into an OpenAPI document, whose schema references another
        # schema of the document and one in a file beside it; an inline
        # schema's reference to that file, relative to the scenario.
        "deep_schema_pointer_ok.json",
        "deep_inline_schema_ref_ok.json",
        # A reference a template completes is known only once rendered.
        "deep_inline_schema_ref_template.json",
        # A pointer into a Draft 7 document, from a 2020-12 schema: the target
        # is checked in its document's dialect, as the runtime validates it.
        "deep_inline_schema_ref_other_dialect.json",
        # An `$id` is the base of the references inside it, so a root-relative
        # `$ref` under an `https:` one names an embedded resource, not a file:
        # at an inline schema's root, and in an OpenAPI component, where JSON
        # Schema itself does not look for one.
        "deep_inline_schema_bundled_id.json",
        "deep_schema_component_id.json",
        # A pointer past a component into it: the component's `$id` is on its
        # way, so it is the base there too.
        "deep_schema_component_id_pointer_into.json",
        # Draft 3 to 7 ignore a `$ref`'s siblings, at runtime, so a missing
        # file referenced beside one is never looked for.
        "deep_inline_schema_ref_siblings_draft7.json",
        # ssl.verify's path a template completes is the one the runtime
        # renders and opens, known only then.
        "deep_ssl_verify_templated.json",
        # A connection stage needs no verify step (no HTTPCHAIN005); its send,
        # its expect's timeout and match values (which see `sent`) and its
        # response steps (which see `message` and `sent`) are all in scope.
        "connection_stage_ok.json",
        # params read a scenario substitution, a scenario fixture (also in
        # connect_timeout) and an earlier stage's save, never 016/017.
        "connection_params_ok.json",
        # A close a stage may skip leaves the connection maybe-closed, which
        # the runtime reports if it comes to that (no HTTPCHAIN044).
        "connection_close_maybe_skipped.json",
        # The first stage opens the never-opened connection implicitly; after
        # its close, open: true connects again.
        "connection_reopen_ok.json",
        # Adapters the plugin can use: plain, static and class methods, a
        # constructor's optional param, one taking any keyword; and a verify
        # function on a connection stage, called with message=.
        "deep_connection_ok.json",
    ],
)
def test_clean_fixture_has_no_diagnostics(datadir, fixture):
    result = _validate(datadir, fixture)
    assert result.diagnostics == []
    assert result.valid is True


# Where a GraphQL body's fields are in a schema error's location. A field that
# takes a literal or a template is followed there by its union member's tag
# (`tests.unit.models.helpers`).
_GRAPHQL = "stages -> 0 -> request -> body -> graphql -> graphql"

# What HTTPCHAIN000 says of an object told by its key, a body or a response
# step, that holds none of the keys: the kinds, and for a step how `response`
# holds its steps.
_BODY_KINDS = "json, xml, form, text, base64, binary, bytes, msgpack, files, multipart, graphql"
_STEPS_HINT = """"response" is a list of steps ([{"verify": {...}}]), and written as an object its keys are the steps' names ({"check": {"verify": {...}}})"""

DIAGNOSED = [
    ("does_not_exist.json", [(C.FILE_NOT_FOUND, None, "File not found")]),
    # A directory holding no file pytest would collect: its one scenario is
    # not named test_<name>.http.json.
    (
        "no_scenario_files",
        [(C.NO_SCENARIO_FILES, None, r"^No scenario files named test_<name>\.http\.json or test_<name>\.http\.jsonc in directory: \S*no_scenario_files$")],
    ),
    ("invalid_json.json", [(C.INVALID_JSON, None, "Invalid JSON syntax")]),
    # A duplicated organizational key is a JSON-content error at load, not
    # a silent last-wins, and not a $ref error.
    ("duplicate_json_key.json", [(C.INVALID_JSON, None, "Duplicate key 'check'")]),
    # Saved as Latin-1. RFC 8259 requires UTF-8, so the file is invalid JSON,
    # like a syntax error, and not an unexplained parse failure.
    ("not_utf8.json", [(C.INVALID_JSON, None, r"^Invalid JSON: .*not_utf8\.json is not valid UTF-8: 'utf-8' codec can't decode byte 0xe9")]),
    # A comment never closed is a syntax error at its opening, and one after
    # comments is at its line and column in the file as written. Only one
    # trailing comma is accepted: the second is where the error is.
    ("jsonc_unterminated_comment.json", [(C.INVALID_JSON, None, r"^Invalid JSON syntax: Unterminated comment: line 6 column 1 \(char \d+\)$")]),
    ("jsonc_double_comma.json", [(C.INVALID_JSON, None, r"^Invalid JSON syntax: Expecting value: line 5 column 113 \(char \d+\)$")]),
    # A stage with neither a request nor a connection fails on the rule itself.
    ("schema_error.json", [(C.SCHEMA, "stages -> 0", "A stage sets exactly one of: request, connection")]),
    # Models forbid extra keys: a typo fails naming the key and its location,
    # and the field of the model refusing it that the key is close to.
    ("request_field_typo.json", [(C.SCHEMA, "stages -> 0 -> request -> headerz", r": Extra inputs are not permitted; did you mean 'headers'\?$")]),
    # A stage's `request` misspelled is the unknown key alone: the rule that a
    # stage sets one is not checked once a key is refused.
    ("stage_request_typo.json", [(C.SCHEMA, "stages -> 0 -> requests", r": Extra inputs are not permitted; did you mean 'request'\?$")]),
    # A key other HTTP clients take, close to no field of a request: where
    # its value goes.
    ("request_json_key.json", [(C.SCHEMA, "stages -> 0 -> request -> json", r': Extra inputs are not permitted; did you mean "body": \{"json": \.\.\.\}\?$')]),
    # Close to no field: nothing is suggested ('marks' shares three letters).
    ("toplevel_vars_unknown_key.json", [(C.SCHEMA, "vars", r": Extra inputs are not permitted$")]),
    # A step written where the list of steps goes is read as steps by name,
    # and its content as a step: the error says what a step is and how
    # `response` holds them, not pydantic's "Input tag ... found using
    # discriminator()".
    (
        "response_steps_as_object.json",
        [
            (
                C.SCHEMA,
                "stages -> 0 -> response -> 0",
                rf": A response step is an object whose key names its kind \(save, verify\), and 'status' is not one: {re.escape(_STEPS_HINT)}$",
            )
        ],
    ),
    (
        "body_kind_unknown.json",
        [
            (
                C.SCHEMA,
                "stages -> 0 -> request -> body",
                rf": A body is an object whose key names its kind \({_BODY_KINDS}\), and 'jsn' is not one$",
            )
        ],
    ),
    # A JMESPath expression's refusal carries the parser's reason, its column.
    (
        "jmespath_syntax_error.json",
        [
            (
                C.SCHEMA,
                "stages -> 0 -> response -> 0 -> save -> save -> jmespath -> jmespath -> first -> function-after[validate_jmespath_expression(), str]",
                r': Value error, Invalid JMESPath expression: invalid token: Parse error at column 11, token "1" \(NUMBER\)$',
            )
        ],
    ),
    ("duplicate_stage_names.json", [(C.DUPLICATE_STAGE, "stages", r"\['dup'\]")]),
    ("fixture_var_conflict.json", [(C.FIXTURE_CONFLICT, None, r"\['token'\]")]),
    # M6: a malformed marker crashes collection, so the pre-flight gate errors too.
    ("invalid_scenario_marker.json", [(C.INVALID_MARKER, "marks", r"'skip\('")]),
    ("invalid_stage_marker.json", [(C.INVALID_MARKER, "stages[0].marks", "'foo.bar'")]),
    ("invalid_marker_unpacking.json", [(C.INVALID_MARKER, "stages[0].marks", r"\*\* unpacking")]),
    # A name pytest.mark holds an attribute of its own under is no mark's:
    # reading it in one's place crashed the check.
    ("invalid_marker_own_name.json", [(C.INVALID_MARKER, "stages[0].marks", "'_config': Marker name must NOT start with underscore")]),
    # xdist joins a stage's own group with the scenario's, so --dist loadgroup
    # ran the stage on another worker than the rest of its chain.
    ("stage_xdist_group_mark.json", [(C.STAGE_XDIST_GROUP, "stages[0].marks", r"marker \"xdist_group\('db'\)\"")]),
    # xdist drops a group whose name has a ']' after its last '@', so every
    # stage became a work unit of its own under --dist loadgroup.
    ("scenario_xdist_group_bracket.json", [(C.UNREADABLE_XDIST_GROUP, "marks", r"Remove the '\]' from 'db\[main\]'")]),
    # The name lands in the node id: pytest cannot select the stage by it, and
    # --dist loadscope cut the chain at its last '::'.
    ("stage_name_node_id_separator.json", [(C.NODE_ID_SEPARATOR_IN_STAGE_NAME, "stages[0].name", r"'Users::list' contains '::'")]),
    ("contradiction_contains.json", [(C.CONTAINS_CONTRADICTION, "stages[0].response[0].verify.body", r"substring\(s\): \['ERROR'\]")]),
    ("contradiction_matches.json", [(C.MATCHES_CONTRADICTION, "stages[0].response[0].verify.body", r"pattern\(s\): \['\^OK\$'\]")]),
    # A jmespath matcher holds one operand per key; contains operands are JSON
    # values, compared as the check compares them (1 is 1.0).
    (
        "contradiction_jmespath_contains.json",
        [
            (
                C.CONTAINS_CONTRADICTION,
                'stages[0].response[0].verify.jmespath["users[*].id"]',
                r"jmespath 'users\[\*\]\.id' verification both requires and forbids 1 \(contains and not_contains\)",
            )
        ],
    ),
    (
        "contradiction_jmespath_matches.json",
        [
            (
                C.MATCHES_CONTRADICTION,
                "stages[0].response[0].verify.jmespath.name",
                r"""jmespath 'name' verification both requires and forbids pattern "\^A" \(matches and not_matches\)""",
            )
        ],
    ),
    # The scenario-level context never includes fixture values: a guaranteed
    # crash at scenario initialization.
    (
        "scenario_template_fixture_ref.json",
        [(C.FIXTURE_IN_SCENARIO_TEMPLATE, "substitutions", r"\['srv'\]"), (C.FIXTURE_IN_SCENARIO_TEMPLATE, "ssl", r"\['ca_path'\]")],
    ),
    # A call under a built-in's name that the scenario defines as a fixture or
    # function substitution, made where no scenario-level template can see
    # that definition, runs the built-in: nothing fails, so it is a warning,
    # not the 016/017 error a fixture or undefined READ there is. In the stage,
    # where the definition is in scope, the call reaches it.
    (
        "scenario_builtin_named_fixture_call.json",
        [
            (
                C.BUILTIN_STANDS_IN,
                "substitutions",
                r"^Scenario-level 'substitutions' uses the function now\(\), but the scenario's own definition of 'now' is not in scope there "
                r"\(a scenario-level substitution step sees only the steps before it: no fixture, and nothing a stage defines\), "
                r"so the template built-in runs instead$",
            )
        ],
    ),
    # A stage faking the clock leaves the built-in to the scenario level.
    (
        "scenario_builtin_named_call_stage_function.json",
        [(C.BUILTIN_STANDS_IN, "substitutions", r"uses the function timestamp\(\), but the scenario's own definition of 'timestamp'")],
    ),
    # A step before the one that defines the function runs the built-in, where
    # a read of a name defined later crashes (017).
    ("scenario_builtin_named_call_later_step.json", [(C.BUILTIN_STANDS_IN, "substitutions", r"uses the function now\(\), but the scenario's own definition of 'now'")]),
    # Where the function substitution IS in scope, no 036 anywhere: a later
    # scenario-level step, client, a parametrize value (resolved against the
    # scenario substitutions) and always_run each call the user's timestamp().
    # Only the parametrize timing note remains.
    (
        "scenario_builtin_named_function_in_scope.json",
        [(C.PARAMETRIZE_COLLECTION_RESOLUTION, "stages[0].parametrize", "resolve at collection time")],
    ),
    # `client` reads the scenario's own fixtures too, which every stage has:
    # not one only some stages request, nor what a stage saves.
    ("client_template_fixture_ref.json", []),
    ("client_template_stage_fixture.json", [(C.FIXTURE_IN_SCENARIO_TEMPLATE, "client", r"'client' templates: \['token'\].*list it in the scenario's fixtures")]),
    ("client_template_saved_value.json", [(C.SCENARIO_UNDEFINED_VAR, "client", r"\['api_root'\].*the client is built before any stage saves a value")]),
    (
        "client_template_unlisted_fixture.json",
        [(C.SCENARIO_UNDEFINED_VAR, "client", r"\['server_url'\].*'client' reads the scenario's substitutions and the fixtures its \"fixtures\" list names")],
    ),
    ("client_template_undefined.json", [(C.SCENARIO_UNDEFINED_VAR, "client", r"'client' templates: \['api_root'\]")]),
    # A built-in auth's credentials are templates like any other: a scenario's
    # resolve against scenario substitutions, a request's in the request's scope.
    # So does `auth`.
    ("scenario_auth_fixture.json", []),
    ("scenario_auth_stage_fixture.json", [(C.FIXTURE_IN_SCENARIO_TEMPLATE, "auth", r"'auth' templates: \['token'\].*list it in the scenario's fixtures")]),
    # And what stages save, judged for each stage that sends it.
    ("scenario_auth_saved_value.json", []),
    (
        "scenario_auth_variable_and_save.json",
        [
            (
                C.AUTH_IGNORES_SAVE,
                "auth",
                r"^Scenario-level 'auth' reads 'token', which the scenario's substitutions define and stage 'login' saves too: "
                r"'auth' takes the scenario's own, so stage 'me' sends that, not the saved value\. "
                r"Give the one 'auth' is not meant to read another name\.$",
            )
        ],
    ),
    # No stage sends the auth once the value is saved, so none sends the wrong one.
    ("scenario_auth_variable_saved_last.json", []),
    # Nor where a mark keeps the stage that saves it from ever running.
    ("scenario_auth_variable_never_saved.json", []),
    (
        "scenario_auth_variable_saved_twice.json",
        [(C.AUTH_IGNORES_SAVE, "auth", r"and stages 'login', 'again' save too: 'auth' takes the scenario's own, so stages 'me', 'you' send that, not the saved value\.")],
    ),
    (
        "scenario_auth_login_inherits.json",
        [(C.FORWARD_REF, "auth", r"stage 'login' sends it before 'token' is saved \(saved in stage 'login'\), and so fails unless .* exists\('token'\) first: .*\"auth\": false")],
    ),
    ("scenario_auth_sent_early.json", [(C.FORWARD_REF, "auth", r"stages 'a', 'b' send it before 'token' is saved \(saved in stage 'login'\)")]),
    ("scenario_auth_skippable_login.json", [(C.UNDEFINED_VAR, "auth", r"only stage 'login' saves, and it has skip_if: when it skips.*fails unless .* exists\('token'\) first")]),
    ("scenario_auth_user_function_save.json", [(C.UNDEFINED_VAR, "auth", r"'token'.*a user function's save may define it")]),
    ("scenario_auth_stage_fixture_and_function_save.json", [(C.FIXTURE_IN_SCENARIO_TEMPLATE, "auth", r"'token'.*list it in the scenario's fixtures")]),
    (
        "scenario_auth_template_undefined.json",
        [
            (
                C.SCENARIO_UNDEFINED_VAR,
                "auth",
                r"'auth' templates: \['token'\] \('auth' reads the scenario's substitutions, the fixtures its \"fixtures\" list names and the values stages save\)",
            )
        ],
    ),
    ("request_auth_forward_reference.json", [(C.FORWARD_REF, "stages[0].request", r"'token' is referenced before it is saved \(saved in stage 'login'\)")]),
    # Nothing to turn off at scenario level: the message says where it belongs.
    ("scenario_auth_false.json", [(C.SCHEMA, "auth", "false turns the scenario's auth off for one stage, so it belongs in a stage's request")]),
    # Rendered, an escape would leave literal braces, which the stage fails
    # as template text left in the client's URL: refused as it loads instead.
    ("escaped_braces_client_url.json", [(C.SCHEMA, "client -> base_url", r"base_url cannot hold a backslash before '\{\{'")]),
    # A GraphQL query holding a template is checked as it loads, its template
    # standing as a name, where the rendered query cannot help failing: one
    # finding, at the query, in the words of a query written out.
    (
        "graphql_templated_query_invalid.json",
        [
            (
                C.SCHEMA,
                "stages -> 0 -> request -> body -> graphql -> graphql -> query",
                r": Value error, Invalid GraphQL query: There can be only one operation named 'User'\.$",
            )
        ],
    ),
    # A field that takes a literal or a template, given a literal its literal
    # branch refuses: that branch's error alone. The template branch's "Must
    # contain at least one template expression" is not reported beside it: it
    # invited templating the value, which escapes the check it failed.
    (
        "literal_or_template_graphql_query.json",
        [(C.SCHEMA, f"{_GRAPHQL} -> query -> {GRAPHQL_QUERY_TAG}", r": Value error, Invalid GraphQL query: There can be only one operation named 'A'\.$")],
    ),
    ("literal_or_template_xml_body.json", [(C.SCHEMA, f"stages -> 0 -> request -> body -> xml -> xml -> {XML_TAG}", r": Value error, Invalid XML$")]),
    (
        "literal_or_template_operation_name.json",
        [(C.SCHEMA, f"{_GRAPHQL} -> operation_name -> {GRAPHQL_NAME_TAG}", r": Value error, Invalid GraphQL operation name '1st': a name is")],
    ),
    # pydantic's check of a URL's text refuses what the string says, as a validator does.
    (
        "literal_or_template_url_scheme.json",
        [(C.SCHEMA, "stages -> 0 -> request -> url -> function-wrap[validate_http_url_reference()]", r": URL scheme should be 'http' or 'https'$")],
    ),
    # Both kept where the hint helps: a string where the literal branch takes
    # an object may have been meant as a template ...
    (
        "literal_or_template_variables_string.json",
        [
            (C.SCHEMA, f"{_GRAPHQL} -> variables -> {OBJECT_TAG}", r": Input should be a valid dictionary$"),
            (C.SCHEMA, f"{_GRAPHQL} -> variables -> {TEMPLATE_TAG}", r": Value error, Must contain at least one template expression like '\{\{ expr \}\}', got: 'id=1'$"),
        ],
    ),
    # ... the template branch's complaint is another one: the value holds a
    # template, an empty one ...
    (
        "literal_or_template_empty_expression.json",
        [
            (C.SCHEMA, f"{_GRAPHQL} -> query -> {GRAPHQL_QUERY_TAG}", r": Value error, Invalid GraphQL query: Syntax Error: Expected Name, found '\{'\.$"),
            (C.SCHEMA, f"{_GRAPHQL} -> query -> {TEMPLATE_TAG}", r": Value error, Template expression cannot be empty at position 17$"),
        ],
    ),
    # ... and the value opens braces no template reads (unclosed): the hint is
    # what says the template was not read, beside the literal's error.
    (
        "literal_or_template_unclosed_template.json",
        [
            (C.SCHEMA, f"{_GRAPHQL} -> query -> {GRAPHQL_QUERY_TAG}", r": Value error, Invalid GraphQL query: Syntax Error: Expected Name, found '\{'\.$"),
            (
                C.SCHEMA,
                f"{_GRAPHQL} -> query -> {TEMPLATE_TAG}",
                r": Value error, Must contain at least one template expression like '\{\{ expr \}\}', got: 'query \{ user\(id: \{\{ id \}\) \{ name \} \}'$",
            ),
        ],
    ),
    # Sibling fields share their model's location: a literal one refuses does
    # not take the other's hint away, and each is reported as it would be alone.
    (
        "literal_or_template_siblings.json",
        [
            (C.SCHEMA, f"{_GRAPHQL} -> variables -> {OBJECT_TAG}", r": Input should be a valid dictionary$"),
            (C.SCHEMA, f"{_GRAPHQL} -> variables -> {TEMPLATE_TAG}", r": Value error, Must contain at least one template expression"),
            (C.SCHEMA, f"{_GRAPHQL} -> operation_name -> {GRAPHQL_NAME_TAG}", r": Value error, Invalid GraphQL operation name '1st'"),
        ],
    ),
    # A relative URL has nowhere to go without client.base_url, whether all of
    # it is literal or only the text before its first template.
    ("relative_url_without_base_url.json", [(C.RELATIVE_URL_WITHOUT_BASE_URL, "stages[0].request.url", r"'/users/1' is relative, but the scenario sets no client.base_url")]),
    (
        "relative_url_template_after_prefix.json",
        [(C.RELATIVE_URL_WITHOUT_BASE_URL, "stages[0].request.url", r"'users/\{\{ user_id \}\}' is relative, but the scenario sets no client.base_url")],
    ),
    ("undefined_variables.json", [(C.UNDEFINED_VAR, "stages[0].request", r"\['undefined_var'\]")]),
    # response/status_code/body only reach save/verify handlers, never templates.
    ("ambient_response.json", [(C.UNDEFINED_VAR, "stages[0].response", r"\['status_code'\]")]),
    ("no_response_validation.json", [(C.NO_VERIFY, "stages[0]", "no response validation")]),
    # A no-op verify step still counts as a verify step: NO_VERIFY stays quiet.
    ("noop_verify.json", [(C.NOOP_VERIFY, "stages[0].response[0].verify", "asserts nothing")]),
    # An object is a matcher, always: one written for equality is told to use eq.
    (
        "verify_jmespath_literal_object.json",
        [(C.SCHEMA, "stages -> 0 -> response -> 0 -> verify -> verify -> jmespath -> meta -> matcher", r"'page' is not one of its keys .*give it as eq")],
    ),
    # M2: a plain-string expression is never the bool an expression must be.
    ("verify_nontemplate_expression.json", [(C.NONTEMPLATE_EXPRESSION, "stages[0].response[0].verify", "is not a template")]),
    # Scenario fixtures sit above the global context: the save is unreadable.
    ("scenario_fixture_shadows_save.json", [(C.FIXTURE_SHADOWS_SAVE, None, r"\['token'\]")]),
    # stats_as is a save: the same name checks apply to it.
    ("parallel_stats_as_fixture_shadow.json", [(C.FIXTURE_SHADOWS_SAVE, None, r"\['load_stats'\]")]),
    ("parallel_stats_as_reserved_name.json", [(C.RESERVED_NAME, None, r"^Name\(s\) \['response'\] are shadowed by the reserved response metadata namespace")]),
    # Saved later is an ordering bug, reported as such rather than as undefined.
    ("forward_reference.json", [(C.FORWARD_REF, "stages[0].request", "'token' is referenced before it is saved")]),
    # A save named like a built-in helper: reading it ahead of the save gets
    # the built-in function, which is no value, so it is still an ordering
    # bug, and the stage fails. The call (timestamp()) beside it reaches the
    # built-in and is not.
    (
        "builtin_name_forward_ref.json",
        [
            (
                C.FORWARD_REF,
                "stages[0].request",
                r"'timestamp' is referenced before it is saved \(saved in stage 'clock'\); where no definition of 'timestamp' is in scope, "
                r"the name is the template built-in function, not a value, and a template that renders to it fails the stage$",
            )
        ],
    ),
    # A fixture may hold a function, which a call reaches first: outside the
    # fixture's stage the call silently runs the built-in timestamp() instead.
    (
        "builtin_named_fixture_call_out_of_scope.json",
        [
            (
                C.BUILTIN_STANDS_IN,
                "stages[0].request",
                r"^Stage 'early': request uses the function timestamp\(\), but the scenario's own definition of 'timestamp' is not in scope there, "
                r"so the template built-in runs instead$",
            )
        ],
    ),
    # A helper without its parentheses gets the function, not its value; one
    # handed to a key= stays a function, as it should.
    (
        "uncalled_helper.json",
        [
            (
                C.UNCALLED_BUILTIN,
                "stages[0].request",
                r"^Stage 'search': request uses the built-in functions \['now', 'timestamp_ms'\] without calling them: .* Write now\(\), timestamp_ms\(\)$",
            )
        ],
    ),
    # A template that holds no single expression fails wherever it renders,
    # with the reason given here, and that is its one finding: read as a
    # regex's identifiers, `True`, `and` and attribute names were reported
    # undefined besides (HTTPCHAIN003, at scenario level the error 017).
    (
        "template_assignment.json",
        [
            (
                C.INVALID_EXPRESSION,
                "stages[0].response",
                r"^Stage 'profile': response has an invalid expression '\{\{ active = True \}\}', and rendering it fails the stage: "
                r"a template holds one expression, not an assignment; to compare two values, write '=='$",
            )
        ],
    ),
    (
        "template_syntax_error.json",
        [
            (
                C.INVALID_EXPRESSION,
                "stages[0].response",
                r"^Stage 'health': response has an invalid expression '\{\{ response\.status == 200 and True\) \}\}', and rendering it fails the stage: unmatched '\)'$",
            )
        ],
    ),
    # At scenario level it fails initialization, and every stage with it: an
    # error, as the 017 it used to get was, so `validate` exits 1 on it.
    (
        "template_multiple_statements.json",
        [
            (
                C.SCENARIO_INVALID_EXPRESSION,
                "substitutions",
                r"^Scenario-level 'substitutions' has an invalid expression '\{\{ env\('TOKEN', 'dev'\); 'fallback' \}\}', and rendering it crashes "
                r"scenario initialization: a template holds one expression, not 2 statements separated by ';'$",
            )
        ],
    ),
    # The dict literal's `}` ran into the template's `}}`, which ended the
    # template a brace early.
    (
        "template_dict_literal_truncated.json",
        [
            (
                C.INVALID_EXPRESSION,
                "stages[0].request",
                r"^Stage 'search': request has an invalid expression '\{\{ \{'status': status \}\}', and rendering it fails the stage: '\{' was never closed$",
            )
        ],
    ),
    # The engine evaluates no lambda. simpleeval refused it only once
    # evaluation reached it, so `validate` passed it, and its parameter was
    # read as a local binding.
    (
        "template_lambda.json",
        [
            (
                C.INVALID_EXPRESSION,
                "stages[0].request",
                r"^Stage 'sorted': request has an invalid expression '\{\{ sorted\(ids, key=lambda i: -i\) \}\}', and rendering it fails the stage: "
                r"the template engine does not evaluate a lambda$",
            )
        ],
    ),
    # A lone surrogate, a JSON \u escape: written escaped, as the file writes
    # it, where the parser's UnicodeEncodeError crashed validation.
    (
        "template_lone_surrogate.json",
        [
            (
                C.INVALID_EXPRESSION,
                "stages[0].request",
                r"^Stage 'odd': request has an invalid expression '\{\{ 'a\\ud800' \}\}', and rendering it fails the stage: "
                r"the expression holds '\\ud800', which is not valid text \(surrogates not allowed\)$",
            )
        ],
    ),
    ("same_stage_forward.json", [(C.FORWARD_REF, "stages[0].request", "'sid', which is only saved in this stage's response")]),
    ("substitution_intra_list_forward.json", [(C.FORWARD_REF, "stages[0].substitutions", "'b' before the substitution step that defines it")]),
    ("response_step_forward.json", [(C.FORWARD_REF, "stages[0].response", "'token' before the save that produces it")]),
    # One unavailable name is one finding, however many steps reference it.
    ("substitution_duplicate_forward_refs.json", [(C.FORWARD_REF, "stages[0].substitutions", "'t' before")]),
    ("response_duplicate_forward_refs.json", [(C.FORWARD_REF, "stages[0].response", "'token' before")]),
    # A regex save's names are known one by one, like a JMESPath save's: after
    # an earlier regex save, a pattern reading a later one's name is still
    # a forward reference, and not a name that may already exist.
    ("save_regex_forward_ref.json", [(C.FORWARD_REF, "stages[0].response", "'customer' before the save that produces it")]),
    # A group a literal pattern does not have fails at load, as at runtime.
    (
        "save_regex_group_unknown.json",
        [
            (
                C.SCHEMA,
                "stages -> 0 -> response -> 0 -> save -> save -> regex -> regex -> order_id -> capture",
                r"regex 'Order #\(\?P<id>\\d\+\)' has no group named 'order' \(its named groups: 'id'\)",
            )
        ],
    ),
    # always_run is evaluated before stage substitutions and before the stage runs.
    (
        "always_run_out_of_scope.json",
        [(C.UNDEFINED_VAR, "stages[1].always_run", "always_run references 'flag'"), (C.UNDEFINED_VAR, "stages[1].always_run", "always_run references 'missing_name'")],
    ),
    (
        "always_run_forward_ref.json",
        [
            (C.FORWARD_REF, "stages[0].always_run", r"'created' before it is saved \(saved in stage 'create'\)"),
            (C.FORWARD_REF, "stages[1].always_run", "'self_saved', which is only saved in this stage's response"),
        ],
    ),
    # skip_if decides once per stage, before any foreach iteration and before
    # the stage's own response.
    ("skip_if_out_of_scope.json", [(C.UNDEFINED_VAR, "stages[0].skip_if", r"^Stage 'fan_out': skip_if references potentially undefined variable\(s\): \['item'\]$")]),
    ("skip_if_forward_ref.json", [(C.FORWARD_REF, "stages[0].skip_if", r"^Stage 'create': skip_if references 'sid', which is only saved in this stage's response$")]),
    # So does the parallel config, collect_saves included: one list shape for
    # the whole stage, decided before its iterations exist.
    (
        "parallel_collect_saves_out_of_scope.json",
        [(C.UNDEFINED_VAR, "stages[0].parallel", r"^Stage 'create': parallel references potentially undefined variable\(s\): \['name'\]$")],
    ),
    # So does retry: the attempts of every iteration follow one schedule,
    # resolved before the first attempt and its response exist.
    ("retry_out_of_scope.json", [(C.UNDEFINED_VAR, "stages[0].retry", r"^Stage 'fan_out': retry references potentially undefined variable\(s\): \['polls'\]$")]),
    ("retry_forward_ref.json", [(C.FORWARD_REF, "stages[0].retry", r"^Stage 'poll': retry references 'retry_after', which is only saved in this stage's response$")]),
    # thresholds render with the parallel config, before any iteration.
    (
        "parallel_thresholds_out_of_scope.json",
        [(C.UNDEFINED_VAR, "stages[0].parallel", r"^Stage 'fan_out': parallel references potentially undefined variable\(s\): \['budget'\]$")],
    ),
    # A stage's stats exist once every iteration has ended: none of its own
    # phases reads them, its response steps and always_run included.
    (
        "parallel_stats_as_read_in_own_stage.json",
        [
            (
                C.FORWARD_REF,
                "stages[0].response",
                r"^Stage 'load': response step references 'load_stats', which is only saved as this stage's parallel\.stats_as, once every iteration has ended$",
            ),
            (
                C.FORWARD_REF,
                "stages[1].always_run",
                r"^Stage 'cleanup': always_run references 'cleanup_stats', which is only saved as this stage's parallel\.stats_as — always_run is evaluated before the stage runs$",
            ),
        ],
    ),
    # Saved after the response steps' saves, the stats replace one of the same name.
    (
        "parallel_stats_as_replaces_save.json",
        [
            (
                C.STATS_REPLACE_SAVE,
                "stages[0].parallel.stats_as",
                r"^Stage 'load': parallel\.stats_as 'result' is also a name its response saves: the stats are saved after the response steps' saves "
                r"and replace that one, which no later stage can read\. Rename one of them\.$",
            )
        ],
    ),
    # A skipped stage saves nothing and the chain goes on: a later stage then
    # reads a name only it saves, and fails.
    (
        "skip_if_skippable_save.json",
        [
            (
                C.UNDEFINED_VAR,
                "stages[1].request",
                r"^Stage 'profile': request references 'token', which only stage 'login' saves, and it has skip_if: when it skips, 'token' is undefined "
                r"here — read it with get\('token', <default>\)$",
            )
        ],
    ),
    # So does a stage its own skip, skipif or xfail mark skips: pytest reports
    # it skipped, which leaves the chain going.
    (
        "skip_mark_skippable_save.json",
        [
            (
                C.UNDEFINED_VAR,
                "stages[1].request",
                r"^Stage 'profile': request references 'token', which only stage 'login' saves, and it has the mark \"skip\(reason='login is not "
                r"deployed yet'\)\": when it skips, 'token' is undefined here — read it with get\('token', <default>\)$",
            )
        ],
    ),
    # Template parametrize VALUES resolve at collection against scenario
    # substitutions only: an info that affects neither validity nor warnings,
    # plus an undefined-variable warning for a stage-scope name.
    ("parametrize_template_values_info.json", [(C.PARAMETRIZE_COLLECTION_RESOLUTION, "stages[0].parametrize", "resolve at collection time")]),
    ("parametrize_value_scenario_scope.json", [(C.PARAMETRIZE_COLLECTION_RESOLUTION, "stages[0].parametrize", "resolve at collection time")]),
    (
        "parametrize_value_stage_scope.json",
        [(C.UNDEFINED_VAR, "stages[0].parametrize", "'stage_var'"), (C.PARAMETRIZE_COLLECTION_RESOLUTION, "stages[0].parametrize", "resolve at collection time")],
    ),
    # $include/$merge are never JSON Schema keywords: a migration leftover.
    ("inline_schema_scenario_directive.json", [(C.SCHEMA_SCENARIO_DIRECTIVE, "stages[0].response[0].verify.body.schema", r"\['\$include'\]")]),
    # functions-substitution kwargs reach wrap_function raw: a template there
    # is dead text (and, not being rendered, not a data-flow reference).
    ("substitution_function_kwargs_template_ok.json", [(C.TEMPLATE_IN_KWARGS, "stages[0].substitutions", "'helper' kwarg 'arg'")]),
    ("scenario_function_kwargs_template.json", [(C.TEMPLATE_IN_KWARGS, "substitutions", "'seed' kwarg 'arg'")]),
    ("response_save_function_kwargs_template.json", [(C.TEMPLATE_IN_KWARGS, "stages[0].response[1].save.substitutions", "'extract' kwarg 'path'")]),
    # Never rendered, a kwarg or a key keeps an escape's backslash, which was
    # meant to be removed: said so, as a template there is.
    (
        "escaped_braces_in_kwargs.json",
        [(C.TEMPLATE_IN_KWARGS, "substitutions", r"^Function 'render' kwarg 'template' has a backslash before '\{\{', but .* unrendered, backslash included")],
    ),
    (
        "escaped_braces_in_key.json",
        [(C.TEMPLATE_IN_KEY, "stages[0].request.headers", r"^Key '\\\\\{\{ name \}\}' has a backslash before '\{\{', but .* the key is sent as written")],
    ),
    (
        "escaped_braces_in_jmespath_key.json",
        [(C.TEMPLATE_IN_KEY, "stages[0].response[0].verify.jmespath", r"but a verify.jmespath key is never rendered, so JMESPath evaluates it as written")],
    ),
    # A connection stage has a message, not an HTTP response: what only an
    # HTTP stage has fails it (or does nothing), one finding per field.
    ("connection_unsupported_status.json", [(C.CONNECTION_STAGE_UNSUPPORTED, "stages[0].response[0].verify.status", r"^Stage 'c': verify\.status checks an HTTP response")]),
    # A codec chosen for a message, which comes decoded. The default, "auto",
    # is what a model dumped whole writes for a stage that never set one.
    ("connection_unsupported_response_codec.json", [(C.CONNECTION_STAGE_UNSUPPORTED, "stages[0].response_codec", "it does nothing here. Remove it")]),
    ("connection_unsupported_parallel.json", [(C.CONNECTION_STAGE_UNSUPPORTED, "stages[0].parallel", "parallel repeats an HTTP request")]),
    ("connection_unsupported_save_regex.json", [(C.CONNECTION_STAGE_UNSUPPORTED, "stages[0].response[0].save.regex", "Save from the message with save.jmespath")]),
    # A read of the response namespace is this, not an undefined name (003).
    ("connection_unsupported_response_read.json", [(C.CONNECTION_STAGE_UNSUPPORTED, "stages[0].response[0]", r"reads 'response'.* as 'message'")]),
    ("connection_undefined.json", [(C.UNDEFINED_CONNECTION, "stages[0].connection.name", r"connection 'devv' is not one of the scenario's connections \(it declares 'dev'\)")]),
    # A step whose subject is the message, on a stage that takes none: no
    # expect (an implicit open binds none), or an absent one.
    ("connection_no_message.json", [(C.NO_MESSAGE, "stages[0].response[0].verify.jmespath", r"takes none \(it has no expect")]),
    ("connection_no_message_absent.json", [(C.NO_MESSAGE, "stages[0].response[0].save.user_functions", r"its expect is absent: true")]),
    # Any other step runs there, and reads `message` as an undefined name.
    ("connection_message_undefined.json", [(C.UNDEFINED_VAR, "stages[0].response", r"\['message'\]")]),
    # Closed by an unskippable stage, with no open: true since: never reopened implicitly.
    ("connection_not_open_after_close.json", [(C.CONNECTION_NOT_OPEN, "stages[2].connection", r"^Stage 'late': connection 'dev' is closed by then, by stage 'bye'")]),
    # A parametrized closer: its second instance finds its own close.
    ("connection_parametrized_closer.json", [(C.CONNECTION_NOT_OPEN, "stages[0].connection", "after its first parametrize instance")]),
    # The stage's binding is layered over every user name.
    (
        "connection_reserved_message_var.json",
        [(C.RESERVED_MESSAGE_NAME, "stages[0].response", r"^Stage 'c': 'message' is a scenario substitution, but .* the message the stage took")],
    ),
    ("connection_reserved_message_save.json", [(C.RESERVED_MESSAGE_NAME, "stages[0].response[0].save", "save step produced the reserved name 'message'")]),
    # params render when a stage opens the connection, against scenario
    # names and earlier saves only, reported once, at the field.
    ("connection_params_stage_fixture.json", [(C.UNDEFINED_VAR, "connections.dev.params", r"only a stage defines .* and stage 'hello' opens it")]),
    ("connection_params_forward_ref.json", [(C.FORWARD_REF, "connections.dev.params", r"stage 'hello' opens it before stage 'lookup' saves it")]),
    ("connection_params_skippable_save.json", [(C.UNDEFINED_VAR, "connections.dev.params", r"when stage 'hello' opens it, which only stage 'lookup' saves, and it has skip_if")]),
    # The stage-level wording and severity: params fail the stage that opens the connection.
    ("connection_params_uncalled_builtin.json", [(C.UNCALLED_BUILTIN, "connections.dev.params", "fails the stage that opens connection 'dev'. Write now()")]),
    ("connection_params_invalid_expression.json", [(C.INVALID_EXPRESSION, "connections.dev.params", "rendering it fails the stage that opens connection 'dev'")]),
    # A match object is written as verify.jmespath is, and judged so.
    (
        "connection_match_contradiction.json",
        [(C.CONTAINS_CONTRADICTION, "stages[0].connection.expect.match.tags", r"expect\.match 'tags' verification both requires and forbids \"a\"")],
    ),
    ("connection_match_key_template.json", [(C.TEMPLATE_IN_KEY, "stages[0].connection.expect.match", "an expect.match key is never rendered")]),
    ("connection_send_undefined.json", [(C.UNDEFINED_VAR, "stages[0].connection", r"connection references potentially undefined variable\(s\): \['nowhere'\]")]),
    # Deep findings (opt-in) are warnings, never errors.
    ("deep_import_missing.json", [(C.IMPORT_FAILED, "stages[0].response[0].verify.user_functions[0]", "'does_not_exist' not found")]),
    ("deep_import_bad_module.json", [(C.IMPORT_FAILED, "stages[0].request.auth", "nosuchmodule_xyz")]),
    # M-review: substitutions saves declare functions too.
    ("deep_save_substitutions_missing.json", [(C.IMPORT_FAILED, "stages[0].response[0].save.substitutions.functions.tok", "nosuchmodule_subsave")]),
    # verify and save user_functions get `response` injected; anything else required is missing.
    ("deep_sig_missing_arg.json", [(C.MISSING_ARG, "stages[0].response[0].verify.user_functions[0]", "missing required argument 'x'")]),
    ("deep_save_user_function_sig.json", [(C.MISSING_ARG, "stages[0].response[1].save.user_functions[0]", "missing required argument 'x'")]),
    # On a connection stage the subject is message=, so a function needing response= misses it.
    ("deep_connection_user_function_sig.json", [(C.MISSING_ARG, "stages[0].response[0].verify.user_functions[0]", "missing required argument 'response'")]),
    # A connection's adapter, as the plugin uses it.
    ("deep_adapter_import_missing.json", [(C.ADAPTER_INVALID, "connections.dev.adapter", "cannot import adapter 'userfuncs:NoSuchAdapter'")]),
    ("deep_adapter_not_a_class.json", [(C.ADAPTER_INVALID, "connections.dev.adapter", "is not a class")]),
    ("deep_adapter_missing_method.json", [(C.ADAPTER_INVALID, "connections.dev.adapter", r"has no close\(\) method")]),
    # Inherited from the published Protocol, whose stub does nothing: as good as missing.
    ("deep_adapter_protocol_stub.json", [(C.ADAPTER_INVALID, "connections.dev.adapter", r"has no receive\(\) method \(only ProtocolAdapter's stub")]),
    # A plain method binds the instance first, so send(self) cannot take the message.
    ("deep_adapter_bad_signature.json", [(C.ADAPTER_INVALID, "connections.dev.adapter", r"send\(self\) cannot be called as send\(message\)")]),
    # A staticmethod binds no instance, so its `self` takes the timeout.
    ("deep_adapter_bad_staticmethod.json", [(C.ADAPTER_INVALID, "connections.dev.adapter", r"receive\(self, timeout\) cannot be called as receive\(timeout\)")]),
    ("deep_adapter_unknown_param.json", [(C.ADAPTER_INVALID, "connections.dev.params", "unexpected argument 'hots'")]),
    ("deep_adapter_missing_param.json", [(C.ADAPTER_INVALID, "connections.dev.params", "missing required argument 'host'")]),
    # Without an __init__ of its own, a Protocol subclass takes no argument,
    # whatever typing's placeholder signature says.
    ("deep_adapter_protocol_no_init.json", [(C.ADAPTER_INVALID, "connections.dev.params", "unexpected argument 'host'")]),
    ("deep_sig_unknown_kwarg.json", [(C.UNKNOWN_ARG, "stages[0].response[0].verify.user_functions[0]", "unexpected argument 'y'")]),
    # auth gets nothing injected, and the keyword-only call convention can
    # never fill a positional-only parameter.
    ("deep_auth_required_missing.json", [(C.MISSING_ARG, "auth", "missing required argument 'token'")]),
    ("deep_auth_posonly.json", [(C.MISSING_ARG, "auth", "missing required argument 'token'")]),
    ("deep_auth_posonly_kwarg.json", [(C.MISSING_ARG, "auth", "missing required argument 'token'")]),
    ("deep_binary_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.binary", "definitely_missing_file")]),
    # A path with only an escape names the file it renders to: the one the
    # stage opens, braces and all.
    ("deep_binary_escaped_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.binary", r"^Referenced file not found: definitely_missing_\{\{name\}\}\.bin$")]),
    # Named per field / per element, not once for the whole value.
    ("deep_files_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.files.absent", "definitely_missing_upload")]),
    # A file object's path, and one in a list, named where it is written.
    ("deep_files_object_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.files.absent.path", "definitely_missing_upload")]),
    ("deep_multipart_file_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.multipart.files.images[1].path", "definitely_missing_image")]),
    ("deep_ssl_cert_pair_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "ssl.cert[0]", r"\.crt"), (C.REFERENCED_FILE_NOT_FOUND, "ssl.cert[1]", r"\.key")]),
    ("deep_ssl_verify_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "ssl.verify", "ca-bundel.pem")]),
    # A name longer than the OS takes names no file: up to Python 3.13
    # Path.exists() raises for it, which ended the whole `validate --deep` run
    # with a traceback.
    ("deep_binary_name_too_long.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.binary", r"^Referenced file not found: x{300}\.bin")]),
    ("deep_schema_name_too_long.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].response[0].verify.body.schema", r"^Schema file not found: .*x{300}\.json")]),
    # Three schema-file outcomes: missing, unparseable, parseable but not a schema.
    ("deep_schema_file_missing.json", [(C.REFERENCED_FILE_NOT_FOUND, "stages[0].response[0].verify.body.schema", "Schema file not found")]),
    ("deep_schema_invalid.json", [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", "is not valid JSON")]),
    ("deep_schema_not_a_schema.json", [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", "not a valid JSON Schema")]),
    # A JSON pointer into the file: it leads nowhere, or to what is not a schema.
    (
        "deep_schema_pointer_nowhere.json",
        [
            (
                C.SCHEMA_FILE_INVALID,
                "stages[0].response[0].verify.body.schema",
                r"Schema pointer '#/components/schemas/Nobody' leads nowhere in .*openapi\.json: '#/components/schemas' has no key 'Nobody'$",
            )
        ],
    ),
    (
        "deep_schema_pointer_not_a_schema.json",
        [
            (
                C.SCHEMA_FILE_INVALID,
                "stages[0].response[0].verify.body.schema",
                r"^Schema file is not a valid JSON Schema: .*openapi\.json#/components/schemas/Invalid: 12 is not valid",
            )
        ],
    ),
    # The references the schema reaches, followed as the runtime follows them:
    # a file that is not there is a missing file, anything else an invalid schema.
    (
        "deep_schema_ref_file_missing.json",
        [
            (
                C.REFERENCED_FILE_NOT_FOUND,
                "stages[0].response[0].verify.body.schema",
                r"RefsMissingFile': \$ref 'missing\.json' names .*schema_refs[/\\]missing\.json, which does not exist$",
            )
        ],
    ),
    (
        "deep_schema_ref_remote.json",
        [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", r"\$ref 'https://schemas\.example\.com/user\.json' .* remote references are not fetched")],
    ),
    # Only deep checks a reference's target against its meta-schema: the
    # runtime meta-checks the schema the pointer selects.
    (
        "deep_schema_ref_invalid_target.json",
        [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", r"\$ref '#/components/schemas/Invalid' points to an invalid JSON Schema: 12 is not valid")],
    ),
    # An inline schema's references resolve against the scenario's directory.
    (
        "deep_inline_schema_ref_file_missing.json",
        [
            (
                C.REFERENCED_FILE_NOT_FOUND,
                "stages[0].response[0].verify.body.schema",
                r"^Inline body schema: \$ref 'shared_schema_that_does_not_exist\.json' names .*test_validation[/\\]shared_schema",
            )
        ],
    ),
    (
        "deep_inline_schema_ref_pointer_nowhere.json",
        [
            (
                C.SCHEMA_FILE_INVALID,
                "stages[0].response[0].verify.body.schema",
                r"\$ref 'schema_refs/common\.json#/\$defs/Phone' points to nothing: '#/\$defs/Phone' is not in .*common\.json$",
            )
        ],
    ),
    # Only an inline schema is rendered before it is used: a file's template
    # is resolved as the text it is, at runtime and here.
    (
        "deep_schema_file_ref_template.json",
        [
            (
                C.REFERENCED_FILE_NOT_FOUND,
                "stages[0].response[0].verify.body.schema",
                r"templated_ref\.json': \$ref '\{\{ which \}\}\.json#/\$defs/Email' names .*schema_refs[/\\]\{\{ which \}\}\.json, which does not exist$",
            )
        ],
    ),
    # The runtime resolves a $dynamicRef through the same registry as a $ref.
    (
        "deep_inline_schema_dynamic_ref_missing.json",
        [
            (
                C.REFERENCED_FILE_NOT_FOUND,
                "stages[0].response[0].verify.body.schema",
                r"^Inline body schema: \$dynamicRef 'shared_schema_that_does_not_exist\.json#/\$defs/Email' names ",
            )
        ],
    ),
    # An $id JSON Schema reads on the pointer's way that is not a string: it
    # crashed the whole `validate --deep` run with a TypeError.
    (
        "deep_schema_pointer_id_not_a_string.json",
        [
            (
                C.SCHEMA_FILE_INVALID,
                "stages[0].response[0].verify.body.schema",
                r"^Body schema file '.*id_not_a_string\.json#/\$defs/a': \$id 5 is not a string: an \$id is a URI reference$",
            )
        ],
    ),
    # urljoin refuses the $id, where it crashed the whole `validate` run.
    (
        "deep_inline_schema_bad_id.json",
        [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", r"^Inline body schema: \$id 'http://\[x' cannot be resolved: Invalid IPv6 URL$")],
    ),
    # A reference to a file keeps the rules a scenario's $include path keeps.
    (
        "deep_inline_schema_ref_absolute.json",
        [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", r"\$ref '/schemas/common\.json#/\$defs/Email' is an absolute path, which is not allowed")],
    ),
    (
        "deep_inline_schema_ref_too_deep.json",
        [
            (
                C.SCHEMA_FILE_INVALID,
                "stages[0].response[0].verify.body.schema",
                r"\$ref '\.\./\.\./\.\./\.\./schemas/common\.json#/\$defs/Email' exceeds the maximum parent traversal depth of 3 \(httpchain_ref_parent_traversal_depth\)",
            )
        ],
    ),
]


@pytest.mark.parametrize(("fixture", "expected"), [pytest.param(*row, id=row[0].removesuffix(".json")) for row in DIAGNOSED])
def test_fixture_diagnostics(datadir, fixture, expected):
    result = _validate(datadir, fixture)

    assert [(d.code, d.location) for d in result.diagnostics] == [(code, location) for code, location, _ in expected]
    for diagnostic, (_, _, pattern) in zip(result.diagnostics, expected, strict=True):
        assert re.search(pattern, diagnostic.message), diagnostic.message
    # Every message is mirrored into errors/warnings by severity; info is neither.
    assert result.errors == [d.message for d in result.diagnostics if d.severity == "error"]
    assert result.warnings == [d.message for d in result.diagnostics if d.severity == "warning"]
    assert result.valid is not any(SEVERITY[code] == "error" for code, _, _ in expected)


def _schema_errors(tmp_path, scenario):
    """The HTTPCHAIN000 findings of ``scenario``, each ``(location, message)``
    less the words every one starts with."""
    path = tmp_path / "test_x.http.json"
    path.write_text(json.dumps(scenario))
    result = validate_scenario(path)
    assert _codes(result) == [C.SCHEMA] * len(result.diagnostics)
    return [(d.location, d.message.removeprefix(f"Schema validation failed: {d.location}: ")) for d in result.diagnostics]


@pytest.mark.parametrize(
    ("scenario", "where", "meant"),
    [
        pytest.param({"stages": [_stage(reponse=[])]}, "stages -> 0 -> reponse", "'response'", id="stage"),
        pytest.param({"stages": [_stage(request={"url": "http://server/x", "methd": "GET"})]}, "stages -> 0 -> request -> methd", "'method'", id="request"),
        pytest.param({"stages": {"s": _stage(request={"url": "http://server/x", "methd": "GET"})}}, "stages -> 0 -> request -> methd", "'method'", id="stages-keyed-by-name"),
        # The two levels spell one setting differently: each names its own.
        pytest.param(
            {"stages": [_stage(request={"url": "http://server/x", "follow_redirects": False})]},
            "stages -> 0 -> request -> follow_redirects",
            "'allow_redirects'",
            id="request-redirects",
        ),
        pytest.param({"client": {"allow_redirects": False}, "stages": [_stage()]}, "client -> allow_redirects", "'follow_redirects'", id="client-redirects"),
        # Through a union's member tags, which are no keys of the document.
        pytest.param({"stages": [_stage(response=[{"verify": {"staus": 200}}])]}, "stages -> 0 -> response -> 0 -> verify -> verify -> staus", "'status'", id="verify"),
        pytest.param(
            {"substitutions": [{"functions": {"f": {"name": "m:f", "kwarg": {}}}}], "stages": [_stage()]},
            "substitutions -> 0 -> functions -> functions -> f -> UserFunctionKwargs -> kwarg",
            "'kwargs'",
            id="user-function",
        ),
        pytest.param({"stages": [_stage(request={"url": "http://server/x", "data": {"a": 1}})]}, "stages -> 0 -> request -> data", "'body'", id="data-key-of-another-client"),
        # Field names are lower case: another case is the field all the same.
        pytest.param({"stages": [_stage(request={"URL": "http://server/x"})]}, "stages -> 0 -> request -> URL", "'url'", id="another-case"),
        # And another client's key in another case is that key.
        pytest.param(
            {"stages": [_stage(request={"url": "http://server/x", "JSON": {"a": 1}})]},
            "stages -> 0 -> request -> JSON",
            '"body": {"json": ...}',
            id="json-key-of-another-client-in-capitals",
        ),
        pytest.param(
            {"stages": [_stage(request={"url": "http://server/x", "Json": {"a": 1}})]}, "stages -> 0 -> request -> Json", '"body": {"json": ...}', id="json-key-capitalized"
        ),
        pytest.param({"stages": [_stage(request={"url": "http://server/x", "Data": {"a": 1}})]}, "stages -> 0 -> request -> Data", "'body'", id="data-key-capitalized"),
    ],
)
def test_unknown_key_names_the_field_meant(tmp_path, scenario, where, meant):
    found = [error for error in _schema_errors(tmp_path, scenario) if error[0] == where]
    assert found == [(where, f"Extra inputs are not permitted; did you mean {meant}?")]


@pytest.mark.parametrize(
    ("scenario", "where"),
    [
        pytest.param({"stages": [_stage(notes="x")]}, "stages -> 0 -> notes", id="close-to-no-field"),
        # Three letters of four in common is no misspelling: not 'auth'.
        pytest.param({"stages": [_stage(request={"url": "http://server/x", "path": "/x"})]}, "stages -> 0 -> request -> path", id="short-key-alike-by-chance"),
        # `json` goes in a request's body, and means nothing to a client.
        pytest.param({"client": {"json": {}}, "stages": [_stage()]}, "client -> json", id="alias-of-another-model"),
        # A built-in auth beside a user function's name: `basic` is the one key.
        pytest.param({"auth": {"basic": {"username": "u", "password": "p"}, "name": "m:f"}, "stages": [_stage()]}, "auth -> basic -> name", id="one-field-model"),
    ],
)
def test_unknown_key_close_to_no_field_suggests_none(tmp_path, scenario, where):
    assert _schema_errors(tmp_path, scenario) == [(where, "Extra inputs are not permitted")]


@pytest.mark.parametrize(
    ("stage", "where", "message"),
    [
        pytest.param(
            _stage(response={"verify": {"status": 200}, "save": {"jmespath": {"id": "id"}}}),
            ["stages -> 0 -> response -> 0", "stages -> 0 -> response -> 1"],
            [
                f"A response step is an object whose key names its kind (save, verify), and 'status' is not one: {_STEPS_HINT}",
                f"A response step is an object whose key names its kind (save, verify), and 'jmespath' is not one: {_STEPS_HINT}",
            ],
            id="steps-written-as-the-response",
        ),
        pytest.param(
            _stage(response=[{"verfy": {"status": 200}}]),
            ["stages -> 0 -> response -> 0"],
            [f"A response step is an object whose key names its kind (save, verify), and 'verfy' is not one: {_STEPS_HINT}"],
            id="step-kind-typo",
        ),
        pytest.param(
            _stage(response=[{}]),
            ["stages -> 0 -> response -> 0"],
            [f"A response step is an object whose key names its kind (save, verify), and this one is empty: {_STEPS_HINT}"],
            id="empty-step",
        ),
        # Not an object: how `response` holds its steps is not what went wrong.
        pytest.param(
            _stage(response=["verify"]),
            ["stages -> 0 -> response -> 0"],
            ["A response step is an object whose key names its kind (save, verify), got str"],
            id="step-not-an-object",
        ),
        pytest.param(
            _stage(response=[None]),
            ["stages -> 0 -> response -> 0"],
            ["A response step is an object whose key names its kind (save, verify), got null"],
            id="null-step",
        ),
        pytest.param(
            _stage(request={"url": "http://server/x", "body": {}}),
            ["stages -> 0 -> request -> body"],
            [f"A body is an object whose key names its kind ({_BODY_KINDS}), and this one is empty"],
            id="empty-body",
        ),
        pytest.param(
            _stage(request={"url": "http://server/x", "body": "text"}),
            ["stages -> 0 -> request -> body"],
            [f"A body is an object whose key names its kind ({_BODY_KINDS}), got str"],
            id="body-not-an-object",
        ),
    ],
)
def test_step_and_body_told_by_their_key_say_so(tmp_path, stage, where, message):
    assert _schema_errors(tmp_path, {"stages": [stage]}) == list(zip(where, message, strict=True))


def test_other_unions_told_by_key_keep_pydantics_words(tmp_path):
    """Only a response step's and a body's are reworded: a substitution step
    written as the ``substitutions`` object reads as pydantic words it."""
    scenario = {"substitutions": {"vars": {"base": "x"}}, "stages": [_stage()]}
    with pytest.raises(ValidationError) as excinfo:
        Scenario.model_validate(scenario)
    [error] = excinfo.value.errors()
    assert error["type"] == "union_tag_invalid"
    assert _schema_errors(tmp_path, scenario) == [("substitutions -> 0", error["msg"])]


def test_valid_scenario_info(datadir):
    info = validate_scenario(datadir / "valid_scenario.json").scenario_info
    assert info.num_stages == 2
    assert info.stage_names == ["get_user", "update_user"]
    assert "base_url" in info.vars_referenced
    assert "base_url" in info.vars_defined
    assert "user_name" in info.vars_saved


def test_scenario_info_lists_connections(datadir):
    assert validate_scenario(datadir / "connection_stage_ok.json").scenario_info.connections == ["dev"]


def test_deep_schema_check_that_crashes_is_one_finding(datadir, monkeypatch):
    """Whatever a body schema's walk raises is that schema's finding, not a
    traceback that ends the run, and every other file's findings with it."""

    def crash(self):
        raise TypeError("Cannot mix str and non-str arguments")
        yield

    monkeypatch.setattr(BodySchema, "unresolvable", crash)
    [diagnostic] = _validate(datadir, "deep_schema_pointer_ok.json").diagnostics
    assert (diagnostic.code, diagnostic.location) == (C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema")
    assert re.search(r"^Body schema file '.*openapi\.json#/components/schemas/User': its references cannot be checked: Cannot mix str and non-str arguments$", diagnostic.message)


def test_deep_file_the_os_refuses_to_look_for_is_not_found(tmp_path, monkeypatch):
    """A directory the user may not search, a name too long: up to Python 3.13
    Path.exists() raises what the OS answers, which ended the `validate --deep`
    run with a traceback. The file is not found, for the OS's reason, a path's
    and a schema file's alike. Staged: Python 3.14's exists() reads any such
    answer as a file that is not there, and root may search every directory."""
    exists = Path.exists

    def refused(self, **kwargs):
        if self.parent.name == "locked":
            raise PermissionError(errno.EACCES, "Permission denied", str(self))
        return exists(self, **kwargs)

    monkeypatch.setattr(Path, "exists", refused)
    request = {"url": "http://server/x", "method": "POST", "body": {"binary": "locked/payload.bin"}}
    stage = _stage(request=request, response=[{"verify": {"status": 200, "body": {"schema": "locked/user.json#/$defs/User"}}}])
    diagnostics = validate_scenario(_write(tmp_path, [stage]), deep=True).diagnostics

    assert [(d.code, d.location, d.message) for d in diagnostics] == [
        (C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.binary", f"Referenced file not found: {Path('locked', 'payload.bin')}: Permission denied"),
        (C.REFERENCED_FILE_NOT_FOUND, "stages[0].response[0].verify.body.schema", f"Schema file not found: {tmp_path / 'locked' / 'user.json'}#/$defs/User: Permission denied"),
    ]


def test_deep_disabled_does_not_check_imports(datadir):
    """Without deep=True the validator never imports user code."""
    assert validate_scenario(datadir / "deep_import_missing.json").diagnostics == []


@pytest.mark.parametrize(
    ("top_level", "why"),
    [
        pytest.param("import pytest\n\npytest.exit('API_TOKEN is not set', returncode=7)\n", "API_TOKEN is not set", id="exit"),
        pytest.param("import pytest\n\npytest.skip('needs the vendor SDK', allow_module_level=True)\n", "needs the vendor SDK", id="skip"),
        pytest.param("import pytest\n\npytest.fail('misconfigured')\n", "misconfigured", id="fail"),
        pytest.param("import sys\n\nsys.exit('SDK missing')\n", "SystemExit: SDK missing", id="sys-exit"),
        pytest.param("import sys\n\nsys.exit(3)\n", "SystemExit: 3", id="sys-exit-code"),
        # With no reason given, the kind of stop: the message ended at its colon.
        pytest.param("import pytest\n\npytest.skip(allow_module_level=True)\n", "Skipped", id="skip-no-reason"),
        pytest.param("import pytest\n\npytest.fail()\n", "Failed", id="fail-no-reason"),
    ],
)
def test_deep_reports_a_module_that_stops_as_one_that_does_not_import(tmp_path, top_level, why):
    """A user module's top level that stops a test run (pytest.exit()),
    skips or fails what imports it, or exits the interpreter: `validate
    --deep` imports the module in no run, so it reports one that does not
    import, with the reason given, a function's module and an adapter's
    alike. A skip or a fail ended `validate` with a traceback, and a
    SystemExit with the module's exit status, where every other file's
    findings were lost. One that got through would skip this test, or end
    the session it runs in, so getting through is this test's failure."""
    (tmp_path / "deep_stops.py").write_text(top_level)
    stages = [_stage(response=[{"verify": {"status": 200, "user_functions": ["deep_stops:check"]}}]), {"name": "c", "connection": {"name": "dev", "send": {"a": 1}}}]
    scenario = _write(tmp_path, stages, connections={"dev": {"adapter": "deep_stops:Adapter"}})
    try:
        diagnostics = validate_scenario(scenario, deep=True, syspaths=[tmp_path]).diagnostics
    except (pytest.skip.Exception, pytest.exit.Exception) as e:
        pytest.fail(f"validate --deep let {type(e).__name__} through: {e}")
    assert [(d.code, d.message) for d in diagnostics] == [
        (C.IMPORT_FAILED, f"Cannot import function 'deep_stops:check': Failed to import module 'deep_stops': {why}"),
        (C.ADAPTER_INVALID, f"Connection 'dev': cannot import adapter 'deep_stops:Adapter': Failed to import module 'deep_stops': {why}"),
    ]


def test_deep_lets_a_keyboard_interrupt_through(tmp_path):
    """Ctrl-C, or a module raising what it raises, still ends `validate`."""
    (tmp_path / "deep_interrupts.py").write_text("raise KeyboardInterrupt\n")
    scenario = _write(tmp_path, [_stage(response=[{"verify": {"status": 200, "user_functions": ["deep_interrupts:check"]}}])])
    with pytest.raises(KeyboardInterrupt):
        validate_scenario(scenario, deep=True, syspaths=[tmp_path])


class TestDeepCheckThatRaises:
    """Whatever a deep check raises is one finding of the file it checks,
    under the check's own code, in place of the findings it did not get to:
    not a traceback that ends the `validate --deep` run, the other checks'
    findings and every other file's with it."""

    MODULE = "deep_lazy_probe"

    @pytest.fixture(autouse=True)
    def _fresh_module(self):
        """The module imports, so each test leaves none behind: one whose
        every attribute raises, to whatever reads ``sys.modules`` later."""
        sys.modules.pop(self.MODULE, None)
        yield
        sys.modules.pop(self.MODULE, None)

    def test_the_other_checks_still_run(self, tmp_path):
        """A module that makes its attributes on demand, with code that
        raises: reading a function or an adapter class from it raises what
        no import takes for a failure to import."""
        (tmp_path / f"{self.MODULE}.py").write_text("def __getattr__(name):\n    raise RuntimeError('lazy loader is not configured')\n")
        request = {"url": "http://server/x", "method": "POST", "body": {"binary": "no_such_file.bin"}}
        stages = [
            _stage(request=request, response=[{"verify": {"status": 200, "user_functions": [f"{self.MODULE}:check"]}}]),
            {"name": "c", "connection": {"name": "dev", "send": {"a": 1}}},
        ]
        scenario = _write(tmp_path, stages, connections={"dev": {"adapter": f"{self.MODULE}:Adapter"}})
        diagnostics = validate_scenario(scenario, deep=True, syspaths=[tmp_path]).diagnostics
        assert [(d.code, d.location, d.message) for d in diagnostics] == [
            (C.REFERENCED_FILE_NOT_FOUND, "stages[0].request.body.binary", "Referenced file not found: no_such_file.bin"),
            (C.IMPORT_FAILED, None, "Cannot finish checking the user functions: RuntimeError: lazy loader is not configured"),
            (C.ADAPTER_INVALID, None, "Cannot finish checking the connection adapters: RuntimeError: lazy loader is not configured"),
        ]

    @pytest.mark.parametrize(
        ("crashing", "finding"),
        [
            pytest.param("_check_path_value", (C.REFERENCED_FILE_NOT_FOUND, None, "Cannot finish checking the referenced files: TypeError: boom"), id="files"),
            # A body schema's, where the schema is.
            pytest.param(
                "file_body_schema",
                (C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema", "Cannot finish checking the body schema: TypeError: boom"),
                id="body-schema",
            ),
        ],
    )
    def test_a_file_check(self, datadir, monkeypatch, crashing, finding):
        def crash(*args, **kwargs):
            raise TypeError("boom")

        monkeypatch.setattr(validation_deep, crashing, crash)
        diagnostics = _validate(datadir, "deep_schema_pointer_ok.json").diagnostics
        assert [(d.code, d.location, d.message) for d in diagnostics] == [finding]

    @pytest.mark.parametrize("interrupt", [KeyboardInterrupt, SystemExit, pytest.exit.Exception], ids=["ctrl-c", "sys-exit", "pytest-exit"])
    def test_an_interrupt_still_ends_validate(self, datadir, monkeypatch, interrupt):
        """`errors.INTERRUPTS` are no findings, pytest.exit()'s, which is an
        Exception, included."""

        def stop(*args, **kwargs):
            raise interrupt("stop")

        monkeypatch.setattr(validation_deep, "_check_path_value", stop)
        with pytest.raises(interrupt):
            _validate(datadir, "deep_schema_pointer_ok.json")


class TestDeepSysPath:
    """Where `validate --deep` imports a user module from: the ``--syspath``
    directories in the order given, then the current directory, ahead of the
    rest of ``sys.path``, as pytest puts its ``pythonpath`` entries in the
    order listed ahead of the current directory (`check_scenario_deep`)."""

    MODULE = "deep_syspath_probe"
    # A module the probe imports from a directory of its own. Its name
    # starts with the probe's, and it is none of its submodules.
    VENDORED = "deep_syspath_probe_vendored"
    # What the probe puts in ``sys.modules`` itself.
    MADE = "deep_syspath_made"
    # A module that cannot import twice, as one that sets a start method or
    # registers a metric cannot: it defines ``check``.
    ONCE = (
        "from pathlib import Path\n\nmarker = Path(__file__).with_suffix('.imported')\nif marker.exists():\n    raise RuntimeError('imported twice')\n"
        "marker.touch()\n\n\ndef check(response):\n    return None\n"
    )

    @classmethod
    def _forget(cls):
        for name in [name for name in sys.modules if name.startswith("deep_syspath_")]:
            del sys.modules[name]

    @pytest.fixture(autouse=True)
    def _fresh_module(self):
        """Each test imports the module anew, from whichever directory comes
        first, and leaves none behind."""
        self._forget()
        yield
        self._forget()

    @classmethod
    def _module_in(cls, directory, function):
        """``directory``, made, holding a copy of the module that defines
        ``function`` alone and keeps the ``sys.path`` it was imported under."""
        directory.mkdir()
        (directory / f"{cls.MODULE}.py").write_text(f"import sys\n\nimported_under = list(sys.path)\n\n\ndef {function}(response):\n    return None\n")
        return directory

    @classmethod
    def _deep(cls, tmp_path, syspaths, *functions):
        """What a deep validation with ``syspaths`` finds in a verify step
        calling ``functions`` from the module, each finding's code and
        message; it leaves ``sys.path`` as it found it."""
        scenario = _write(tmp_path, [_stage(response=[{"verify": {"user_functions": [f"{cls.MODULE}:{name}" for name in functions]}}])])
        before = list(sys.path)
        diagnostics = validate_scenario(scenario, deep=True, syspaths=syspaths).diagnostics
        assert sys.path == before
        return [(d.code, d.message) for d in diagnostics]

    @classmethod
    def _not_found(cls, function):
        """The finding for a ``function`` the imported copy does not define."""
        return (C.IMPORT_FAILED, f"Cannot import function '{cls.MODULE}:{function}': Function '{function}' not found in module '{cls.MODULE}'")

    @classmethod
    def _no_module(cls, function):
        """The finding for a ``function`` of the module where no directory
        holds one."""
        return (C.IMPORT_FAILED, f"Cannot import function '{cls.MODULE}:{function}': Failed to import module '{cls.MODULE}': No module named '{cls.MODULE}'")

    def test_directories_in_the_order_given(self, tmp_path):
        """The first directory's module is the one imported: the function only
        the second one's defines is not found."""
        first = self._module_in(tmp_path / "first", "in_first")
        second = self._module_in(tmp_path / "second", "in_second")
        assert self._deep(tmp_path, [first, second], "in_first", "in_second") == [self._not_found("in_second")]

    def test_a_directory_before_the_current_directory(self, tmp_path, monkeypatch):
        """A module the current directory holds too is imported from the
        directory given."""
        given = self._module_in(tmp_path / "given", "in_given")
        monkeypatch.chdir(self._module_in(tmp_path / "cwd", "in_cwd"))
        assert self._deep(tmp_path, [given], "in_given", "in_cwd") == [self._not_found("in_cwd")]

    def test_a_directory_sys_path_holds_already_goes_in_its_place(self, tmp_path, monkeypatch):
        """pytest puts each ``pythonpath`` entry at the front whether or not
        ``sys.path`` holds it already (PYTHONPATH, an editable install's
        ``.pth``). Left where it was, a directory given first lost to one
        given after it."""
        first = self._module_in(tmp_path / "first", "in_first")
        second = self._module_in(tmp_path / "second", "in_second")
        monkeypatch.setattr(sys, "path", [*sys.path, str(first)])
        assert self._deep(tmp_path, [first, second], "in_first", "in_second") == [self._not_found("in_second")]

    def test_each_entry_once(self, tmp_path, monkeypatch):
        """While the checks run, the directories given and then the current
        directory, each once, are ahead of what ``sys.path`` held, one it
        held already among them."""
        first = self._module_in(tmp_path / "first", "in_first")
        (held := tmp_path / "held").mkdir()
        (cwd := tmp_path / "cwd").mkdir()
        monkeypatch.syspath_prepend(str(held))
        monkeypatch.chdir(cwd)
        before = list(sys.path)
        assert self._deep(tmp_path, [first, held, first], "in_first") == []
        assert sys.modules[self.MODULE].imported_under == [str(first), str(held), str(cwd), *before]

    @classmethod
    def _deep_paths(cls, paths, *functions, **options):
        """What `validate_paths`, deep, finds in each of ``paths``, a
        directory made a project's: its scenario calls ``functions`` from the
        module."""
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": [f"{cls.MODULE}:{name}" for name in functions]}}])]) for path in paths]
        return [[(d.code, d.message) for d in result.diagnostics] for _, result in validate_paths(files, deep=True, **options)]

    def test_the_pythonpath_of_pytests_configuration(self, tmp_path, monkeypatch):
        """The directories a run finds the module in are read from the
        configuration file pytest would read, each from its directory: the
        module is found from any current directory, no ``--syspath`` given."""
        (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        self._module_in(tmp_path / "helpers", "in_helpers")
        (tmp_path / "elsewhere").mkdir()
        monkeypatch.chdir(tmp_path / "elsewhere")
        assert self._deep_paths([tmp_path], "in_helpers") == [[]]

    def test_the_pythonpath_after_the_directories_given_and_before_the_current_directory(self, tmp_path, monkeypatch):
        """A directory given outranks the configuration's, as an option
        outranks a setting, and those the current directory, as in a run."""
        (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        given = self._module_in(tmp_path / "given", "in_given")
        helpers = self._module_in(tmp_path / "helpers", "in_helpers")
        monkeypatch.chdir(self._module_in(tmp_path / "cwd", "in_cwd"))
        before = list(sys.path)
        assert self._deep_paths([tmp_path], "in_given", "in_helpers", syspaths=[given]) == [[self._not_found("in_helpers")]]
        assert sys.modules[self.MODULE].imported_under == [str(given), str(helpers), str(tmp_path / "cwd"), *before]
        sys.modules.pop(self.MODULE)
        assert self._deep_paths([tmp_path], "in_helpers", "in_cwd") == [[self._not_found("in_cwd")]]

    def test_a_file_of_another_project_takes_its_own_pythonpath(self, tmp_path):
        """As it takes its own root and depth: the run's configuration, the
        first project's, is not the one a run on it reads."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
        (tmp_path / "a" / "pytest.ini").write_text("[pytest]\n")
        (tmp_path / "b" / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        self._module_in(tmp_path / "b" / "helpers", "in_helpers")
        assert self._deep_paths([tmp_path / "a", tmp_path / "b"], "in_helpers") == [[self._no_module("in_helpers")], []]

    @classmethod
    def _two_projects(cls, tmp_path):
        """Projects ``a`` and ``b`` side by side, each with a copy of the
        module in the directory its ``pythonpath`` names, which defines
        ``in_a`` or ``in_b``."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
            cls._module_in(tmp_path / name / "helpers", f"in_{name}")
        return [tmp_path / "a", tmp_path / "b"]

    def test_a_file_of_another_project_is_checked_against_its_own_module(self, tmp_path):
        """Two projects, each with a module of the same name in its own
        ``pythonpath``: the second one's file was checked against the first
        one's module, which ``sys.modules`` still held, so it was told its
        own function is not found, or lost a finding a run on it alone
        makes."""
        assert self._deep_paths(self._two_projects(tmp_path), "in_a", "in_b") == [[self._not_found("in_b")], [self._not_found("in_a")]]

    def test_a_third_project_is_held_to_its_own_path_too(self, tmp_path):
        """Each file is checked against what its own path finds, whatever the
        files before it imported: a third project, whose path holds no
        module of the name, is told so, though the second one's is the one
        imported last."""
        projects = self._two_projects(tmp_path)
        (tmp_path / "c").mkdir()
        (tmp_path / "c" / "pytest.ini").write_text("[pytest]\n")
        assert self._deep_paths([*projects, tmp_path / "c"], "in_b") == [[self._not_found("in_b")], [], [self._no_module("in_b")]]

    def test_a_pythonpath_above_the_project(self, tmp_path):
        """``pythonpath = ../lib``: the module one project imported from the
        directory that names is not the next project's, which has none."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        for name in ("a", "b"):
            (tmp_path / name / "proj").mkdir(parents=True)
            (tmp_path / name / "proj" / "pytest.ini").write_text("[pytest]\npythonpath = ../lib\n")
        self._module_in(tmp_path / "a" / "lib", "in_a")
        assert self._deep_paths([tmp_path / "a" / "proj", tmp_path / "b" / "proj"], "in_a") == [[], [self._no_module("in_a")]]

    def test_a_module_the_first_project_found_in_the_current_directory(self, tmp_path, monkeypatch):
        """The current directory is on every file's path, behind its
        ``pythonpath``. A module a project without one of its own imported
        from there stood in for the module the next project's ``pythonpath``
        holds, which a run on that project alone, and pytest, import."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
        (tmp_path / "a" / "pytest.ini").write_text("[pytest]\n")
        (tmp_path / "b" / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        self._module_in(tmp_path / "b" / "helpers", "in_b")
        monkeypatch.chdir(self._module_in(tmp_path / "cwd", "in_cwd"))
        assert self._deep_paths([tmp_path / "a", tmp_path / "b"], "in_cwd", "in_b") == [[self._not_found("in_b")], [self._not_found("in_cwd")]]

    def test_a_module_both_projects_find_is_imported_once_for_each(self, tmp_path):
        """Two projects of a monorepo whose ``pythonpath`` both name one
        shared directory: the module there is imported for the first
        project's file, and again for the second one's. So one that cannot
        be imported twice in a process is a finding against the second
        project, which passes alone (docs/cli.md says so)."""
        files = self._sharing(tmp_path, {f"{self.MODULE}.py": self.ONCE}, {})
        assert self._messages(files[1:]) == [[]]
        self._forget()
        (tmp_path / "common" / f"{self.MODULE}.imported").unlink()
        assert self._messages(files) == [[], [self._imported_twice(self.MODULE)]]

    # Modules beside the probe in a directory two projects share: one it
    # imports from, a package without an ``__init__.py`` and one with.
    BETWEEN = "deep_syspath_between"
    PARTS = "deep_syspath_parts"
    PACKAGE = "deep_syspath_package"
    CHECK = "def check(response):\n    return None\n"
    CHECK_WITH_A_LIMIT = "def check(response, limit):\n    return None\n"

    @classmethod
    def _sharing(cls, tmp_path, shared, own, call=f"{MODULE}:check"):
        """Projects ``a`` and ``b`` side by side, each one's ``pythonpath``
        naming its own ``helpers`` and then the directory ``common``, and
        each one's scenario, which makes ``call``. ``shared`` is what
        ``common`` holds, ``own`` what each project's ``helpers`` does, a
        file's text by its path; a project ``own`` does not name has none."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        directories = {"common": shared, **{f"{name}/helpers": own.get(name, {}) for name in ("a", "b")}}
        for directory, holds in directories.items():
            (tmp_path / directory).mkdir(parents=True)
            for name, text in holds.items():
                (tmp_path / directory / name).parent.mkdir(parents=True, exist_ok=True)
                (tmp_path / directory / name).write_text(text)
        for name in ("a", "b"):
            (tmp_path / name / "pytest.ini").write_text("[pytest]\npythonpath = helpers ../common\n")
        return [_write(tmp_path / name, [_stage(response=[{"verify": {"user_functions": [call]}}])]) for name in ("a", "b")]

    @staticmethod
    def _installed(tmp_path, monkeypatch, holds, where="site-packages"):
        """A directory ``where`` packages are installed to, on ``sys.path``:
        ``holds`` is each file's text by its path."""
        for name, text in holds.items():
            (tmp_path / where / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / where / name).write_text(text)
        monkeypatch.syspath_prepend(str(tmp_path / where))

    @staticmethod
    def _messages(files, **options):
        return [[d.message for d in result.diagnostics] for _, result in validate_paths(files, deep=True, **options)]

    @staticmethod
    def _imported_twice(module, function="check"):
        """The finding for a module that may import once (``ONCE``), imported
        a second time."""
        return f"Cannot import function '{module}:{function}': Failed to import module '{module}': imported twice"

    @pytest.mark.parametrize(
        ("shared", "call"),
        [
            pytest.param({f"{MODULE}.py": f"from {VENDORED} import check\n"}, f"{MODULE}:check", id="imported-by-the-module"),
            pytest.param(
                {f"{MODULE}.py": f"from {BETWEEN} import check\n", f"{BETWEEN}.py": f"import {VENDORED}\n\ncheck = {VENDORED}.check\n"},
                f"{MODULE}:check",
                id="imported-by-a-module-it-imports",
            ),
            # A package without an __init__.py: each of its modules is one of
            # its own, and only the import ties `checks` to `conf`.
            pytest.param(
                {f"{PARTS}/inner/checks.py": "from .conf import check\n", f"{PARTS}/inner/conf.py": f"from {VENDORED} import check\n"},
                f"{PARTS}.inner.checks:check",
                id="imported-by-a-module-beside-it-in-a-package-without-init",
            ),
            pytest.param(
                {f"{PARTS}/inner/checks.py": "from ..conf import check\n", f"{PARTS}/conf.py": f"from {VENDORED} import check\n"},
                f"{PARTS}.inner.checks:check",
                id="imported-by-a-module-above-it-in-a-package-without-init",
            ),
            # `from . import conf` takes the attribute `conf` of the package
            # where there is one, and imports nothing: the module that goes
            # is no attribute of a package that stays.
            pytest.param(
                {f"{PARTS}/checks.py": "from . import conf\n\ncheck = conf.check\n", f"{PARTS}/conf.py": f"from {VENDORED} import check\n"},
                f"{PARTS}.checks:check",
                id="imported-from-its-package-without-init",
            ),
            # The same of a package with an __init__.py, found in one
            # directory: what of it imported nothing that went stays.
            pytest.param(
                {f"{PACKAGE}/__init__.py": "", f"{PACKAGE}/checks.py": "from . import conf\n\ncheck = conf.check\n", f"{PACKAGE}/conf.py": f"from {VENDORED} import check\n"},
                f"{PACKAGE}.checks:check",
                id="imported-by-a-module-of-its-package",
            ),
            # By a call, which no `import` statement makes.
            pytest.param({f"{MODULE}.py": f"import importlib\n\ncheck = importlib.import_module({VENDORED!r}).check\n"}, f"{MODULE}:check", id="by-import-module"),
            pytest.param({f"{MODULE}.py": f"check = __import__({VENDORED!r}).check\n"}, f"{MODULE}:check", id="by-the-import-function"),
        ],
    )
    def test_a_module_both_projects_find_is_held_to_what_each_has_of_what_it_imports(self, tmp_path, shared, call):
        """A shared module that imports one each project has its own of
        (its ``settings``), itself or through another: kept for the second
        project, it kept the first project's module bound in it, and the
        second project's file passed against that where a run on it alone,
        and pytest, fail."""
        files = self._sharing(tmp_path, shared, {"a": {f"{self.VENDORED}.py": self.CHECK}, "b": {f"{self.VENDORED}.py": self.CHECK_WITH_A_LIMIT}}, call)
        assert self._messages(files) == [[], [f"Function '{call}': missing required argument 'limit'"]]

    @pytest.mark.parametrize("installed", [False, True], ids=["in-a-directory-both-list", "installed"])
    def test_a_package_extended_into_each_project(self, tmp_path, monkeypatch, installed):
        """A package whose ``__init__.py`` looks for more of it along
        ``sys.path`` (`pkgutil.extend_path`) has a module in each project:
        where the package stayed, so did the first project's directory in
        its ``__path__``, and the first project's module, which the second
        project's file was checked against. An installed package so
        extended goes as well: not all of it is installed."""
        extended = {f"{self.PACKAGE}/__init__.py": "from pkgutil import extend_path\n\n__path__ = extend_path(__path__, __name__)\n"}
        own = {name: {f"{self.PACKAGE}/part.py": check} for name, check in (("a", self.CHECK), ("b", self.CHECK_WITH_A_LIMIT))}
        files = self._sharing(tmp_path, {} if installed else extended, own, f"{self.PACKAGE}.part:check")
        if installed:
            self._installed(tmp_path, monkeypatch, extended)
        assert self._messages(files) == [[], [f"Function '{self.PACKAGE}.part:check': missing required argument 'limit'"]]

    def test_a_module_both_projects_find_where_the_next_lacks_what_it_imports(self, tmp_path):
        """The shared module imports one only the first project's
        ``pythonpath`` reaches: the second project's file is told that the
        module does not import, as it is alone."""
        files = self._sharing(tmp_path, {f"{self.MODULE}.py": f"import {self.VENDORED}\n\n\n{self.CHECK}"}, {"a": {f"{self.VENDORED}.py": ""}})
        assert self._messages(files) == [
            [],
            [f"Cannot import function '{self.MODULE}:check': Failed to import module '{self.MODULE}': No module named '{self.VENDORED}'"],
        ]

    @pytest.mark.parametrize(
        ("module", "optional"),
        [
            pytest.param(MODULE, VENDORED, id="a-module"),
            # Looked for in the directories of its package, the second
            # project's part of it among them.
            pytest.param(f"{PARTS}.checks", f"{PARTS}.optional", id="a-module-of-a-package-without-init"),
        ],
    )
    def test_a_module_both_projects_find_where_the_next_has_what_it_went_without(self, tmp_path, module, optional):
        """The other way round: an import the shared module made in vain,
        and did without, finds the second project's module."""
        does_without = f"try:\n    from {optional} import check\nexcept ImportError:\n\n    {self.CHECK.replace('    return', '        return')}"
        files = self._sharing(
            tmp_path, {f"{module.replace('.', '/')}.py": does_without}, {"b": {f"{optional.replace('.', '/')}.py": self.CHECK_WITH_A_LIMIT}}, call=f"{module}:check"
        )
        assert self._messages(files) == [[], [f"Function '{module}:check': missing required argument 'limit'"]]

    def test_a_built_in_or_frozen_module_a_project_imported_stays(self, tmp_path, monkeypatch):
        """A module compiled into the interpreter, as an extension or from
        its frozen code, is in no file, as a stand-in a project's code makes
        is, and it stays."""
        monkeypatch.delitem(sys.modules, "__hello_only__", raising=False)
        built_in = next((name for name in sys.builtin_module_names if name not in sys.modules), None)
        if built_in is None:
            pytest.skip("the process holds every built-in module already")
        projects = self._two_projects(tmp_path)
        with (tmp_path / "a" / "helpers" / f"{self.MODULE}.py").open("a") as module:
            module.write(f"\n\nimport __hello_only__\nimport {built_in}\n")
        assert self._deep_paths(projects, "in_a") == [[], [self._not_found("in_a")]]
        assert {built_in, "__hello_only__"} <= set(sys.modules)

    @pytest.mark.parametrize(
        "linked",
        [
            pytest.param(False, id="where-the-interpreter-says"),
            pytest.param(True, id="by-a-link", marks=pytest.mark.skipif(sys.platform == "win32", reason="making a symbolic link takes a privilege there")),
        ],
    )
    def test_a_standard_library_module_a_project_imported_stays(self, tmp_path, monkeypatch, linked):
        """Imported again for the next project, it would be a second copy
        beside the one other modules hold. An interpreter may reach a part
        of its library by a link (one uv installed, its extension
        modules)."""
        if linked:
            (tmp_path / "link").symlink_to(sysconfig.get_path("stdlib"), target_is_directory=True)
            monkeypatch.syspath_prepend(str(tmp_path / "link"))
        monkeypatch.delitem(sys.modules, "tabnanny", raising=False)
        projects = self._two_projects(tmp_path)
        with (tmp_path / "a" / "helpers" / f"{self.MODULE}.py").open("a") as module:
            module.write("\n\nimport tabnanny\n")
        assert self._deep_paths(projects, "in_a") == [[], [self._not_found("in_a")]]
        assert (Path(sys.modules["tabnanny"].__file__).parent == tmp_path / "link") is linked

    @pytest.mark.parametrize("projects", [1, 2])
    def test_the_import_function_is_the_interpreters_own(self, tmp_path, projects):
        """A module the run imports finds ``builtins.__import__`` as the
        interpreter has it, whether the run has one import path or two:
        nothing stands in its place."""
        paths = self._two_projects(tmp_path)
        for path in paths:
            with (path / "helpers" / f"{self.MODULE}.py").open("a") as module:
                module.write("\n\nimport builtins\n\nimported_by = builtins.__import__\n")
        before = builtins.__import__
        self._deep_paths(paths[:projects], "in_a")
        assert sys.modules[self.MODULE].imported_by is before

    def test_a_module_an_editable_install_finds_is_imported_once_for_each(self, tmp_path, monkeypatch):
        """A package installed editable is found by a finder its
        installation put on ``sys.meta_path``, in its project's own
        directory: it is that project's code, not an installed package's,
        and imports again for the next project."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        (tmp_path / "src").mkdir()
        (installed := tmp_path / "src" / f"{self.MODULE}.py").write_text(self.ONCE)

        class Editable:
            @staticmethod
            def find_spec(name, path=None, target=None):
                return importlib.util.spec_from_file_location(name, installed) if name == self.MODULE else None

        monkeypatch.setattr(sys, "meta_path", [*sys.meta_path, Editable])
        files = [_write(tmp_path / name, [_stage(response=[{"verify": {"user_functions": [f"{self.MODULE}:check"]}}])]) for name in ("a", "b")]
        assert self._messages(files) == [[], [self._imported_twice(self.MODULE)]]

    @classmethod
    def _three_projects(cls, tmp_path):
        """Projects ``a``, ``b`` and ``c`` side by side: ``a`` and ``c``
        share a module that may import once, ``b`` between them has one of
        its name that defines ``in_b``."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        (tmp_path / "common").mkdir()
        (tmp_path / "common" / f"{cls.MODULE}.py").write_text(cls.ONCE)
        for name, pythonpath in (("a", "../common"), ("b", "helpers"), ("c", "../common")):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pytest.ini").write_text(f"[pytest]\npythonpath = {pythonpath}\n")
        cls._module_in(tmp_path / "b" / "helpers", "in_b")
        return [tmp_path / name for name in ("a", "b", "c")]

    def test_the_files_of_one_import_path_are_checked_together(self, tmp_path):
        """Checked in the report's order, the third project's file came
        after the second one's, for which the module the first and the third
        share was forgotten: imported a second time for the third, a module
        that may import once was a finding against a file that passes
        alone. The report is still in the order of the paths."""
        projects = self._three_projects(tmp_path)
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": [f"{self.MODULE}:check"]}}])]) for path in projects]
        results = validate_paths(list(reversed(files)), deep=True)
        assert [(path, [d.message for d in result.diagnostics]) for path, result in results] == [
            (files[0], []),
            (files[1], [f"Cannot import function '{self.MODULE}:check': Function 'check' not found in module '{self.MODULE}'"]),
            (files[2], []),
        ]

    def test_the_files_of_the_next_import_path_share_their_modules(self, tmp_path):
        """What goes before the first file of a path stays from there on:
        a second file of the project imports nothing again."""
        _, b, c = self._three_projects(tmp_path)
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": [f"{self.MODULE}:check"]}}])]) for path in (b, c)]
        (c / "test_y.http.json").write_text(files[1].read_text())
        results = validate_paths([*files, c / "test_y.http.json"], deep=True)
        assert [len(result.diagnostics) for _, result in results] == [1, 0, 0]

    def test_a_project_named_by_two_paths_is_one_import_path(self, tmp_path, monkeypatch):
        """One project's files, named by an absolute and by a relative
        path, sort to either side of another project's."""
        a, b, _ = self._three_projects(tmp_path)
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": [f"{self.MODULE}:check"]}}])]) for path in (a, b)]
        (a / "test_y.http.json").write_text(files[0].read_text())
        monkeypatch.chdir(tmp_path)
        results = validate_paths([*files, Path("a", "test_y.http.json")], deep=True)
        assert [(path, len(result.diagnostics)) for path, result in results] == [(files[0], 0), (files[1], 1), (Path("a", "test_y.http.json"), 0)]

    @classmethod
    def _packages(cls, tmp_path, a, b, pythonpath="helpers", calls=("checks:in_a",)):
        """Projects ``a`` and ``b`` side by side, each with ``pythonpath``,
        and each one's scenario, which ``calls`` functions of a package
        named alike in both: ``in_a`` from its ``checks`` module. ``a`` and
        ``b`` say what each project's ``helpers`` directory holds of the
        package: its ``checks``, which defines ``in_a`` or ``in_b``, in a
        package with an ``__init__.py`` (True) or without (False), its
        directory alone ("empty"), or nothing (None)."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        files = []
        for name, holds in (("a", a), ("b", b)):
            (helpers := tmp_path / name / "helpers").mkdir(parents=True)
            (tmp_path / name / "pytest.ini").write_text(f"[pytest]\npythonpath = {pythonpath}\n")
            if holds is not None:
                (helpers / cls.MODULE).mkdir()
            if holds is True:
                (helpers / cls.MODULE / "__init__.py").write_text("")
            if holds in (True, False):
                (helpers / cls.MODULE / "checks.py").write_text(f"def in_{name}(response):\n    return None\n")
            files.append(_write(tmp_path / name, [_stage(response=[{"verify": {"user_functions": [f"{cls.MODULE}.{call}" for call in calls]}}])]))
        return files

    @pytest.mark.parametrize(
        ("a", "b", "on_sys_path"),
        [
            pytest.param(True, True, False, id="package"),
            pytest.param(False, False, False, id="namespace-package"),
            # A directory of the package's name on the process's own path (the
            # current directory's `tests/` under `python -m`, a stray one in
            # site-packages) is a part of such a package for every project.
            pytest.param(False, False, True, id="namespace-package-sys-path-holds-a-part-of"),
            pytest.param(False, True, False, id="namespace-package-then-package"),
            pytest.param(True, False, False, id="package-then-namespace-package"),
        ],
    )
    def test_a_package_of_another_project_goes_with_its_modules(self, tmp_path, monkeypatch, a, b, on_sys_path):
        """The same of a package both projects name alike, with an
        ``__init__.py`` or without: the second one's file is checked against
        its own package's module."""
        if on_sys_path:
            (tmp_path / "elsewhere" / self.MODULE).mkdir(parents=True)
            monkeypatch.syspath_prepend(str(tmp_path / "elsewhere"))
        assert [[d.message for d in result.diagnostics] for _, result in validate_paths(self._packages(tmp_path, a, b), deep=True)] == [
            [],
            [f"Cannot import function '{self.MODULE}.checks:in_a': Function 'in_a' not found in module '{self.MODULE}.checks'"],
        ]

    @pytest.mark.parametrize(
        ("a", "b", "missing"),
        [
            pytest.param(True, None, MODULE, id="package"),
            pytest.param(False, None, MODULE, id="namespace-package"),
            # The second project has a part of the package, without the module.
            pytest.param(False, "empty", f"{MODULE}.checks", id="namespace-package-without-the-module"),
        ],
    )
    def test_a_package_the_next_project_lacks_goes_too(self, tmp_path, a, b, missing):
        """The second project's path holds no package of the name, or none
        of its module: its file is told so, as it is alone."""
        assert [[d.message for d in result.diagnostics] for _, result in validate_paths(self._packages(tmp_path, a, b), deep=True)] == [
            [],
            [f"Cannot import function '{self.MODULE}.checks:in_a': Failed to import module '{self.MODULE}.checks': No module named '{missing}'"],
        ]

    @pytest.mark.parametrize("where", ["site-packages", "dist-packages", "a/.venv/lib/python3/site-packages"])
    def test_an_installed_package_stays(self, tmp_path, monkeypatch, where):
        """A package in a directory named as installers name theirs is
        imported once, though a project between the two that use it has a
        module of its name, and though it lies below a project (its
        ``.venv``). Imported again for the third project, one whose
        extension module starts once (PyYAML's) failed there. All of it
        stays, the submodules it makes itself too, which are in no file.

        The project between them is checked against the package, not its
        own module, where a run on it alone is not (docs/cli.md says so)."""
        projects = self._three_projects(tmp_path)
        (tmp_path / "common" / f"{self.MODULE}.py").write_text(f"from {self.PACKAGE}.part import check\n")
        (tmp_path / "c" / "pytest.ini").write_text("[pytest]\npythonpath = helpers ../common\n")
        (tmp_path / "b" / "helpers" / f"{self.PACKAGE}.py").write_text("def in_b(response):\n    return None\n")
        makes_its_own = "\n\nimport sys\n\nfor name in (__name__ + '.made', __name__ + '.made.inner'):\n    sys.modules[name] = type(sys)(name)\n"
        self._installed(tmp_path, monkeypatch, {f"{self.PACKAGE}/__init__.py": self.ONCE + makes_its_own, f"{self.PACKAGE}/part.py": self.ONCE}, where)
        calls = {"a": f"{self.MODULE}:check", "b": f"{self.PACKAGE}:in_b", "c": f"{self.MODULE}:check"}
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": [calls[path.name]]}}])]) for path in projects]
        assert self._messages(files[1:2]) == [[]]
        self._forget()
        assert self._messages(files) == [[], [f"Cannot import function '{self.PACKAGE}:in_b': Function 'in_b' not found in module '{self.PACKAGE}'"], []]
        assert {f"{self.PACKAGE}.made", f"{self.PACKAGE}.made.inner"} <= set(sys.modules)

    @pytest.mark.skipif(sys.platform == "win32", reason="making a symbolic link takes a privilege there")
    def test_an_installed_package_that_is_a_link_stays(self, tmp_path, monkeypatch):
        """A package is installed where the import found it, also where its
        directory there is a link to one an installer keeps elsewhere."""
        files = self._sharing(tmp_path, {f"{self.MODULE}.py": f"from {self.PACKAGE} import check\n"}, {})
        (tmp_path / "store").mkdir()
        (tmp_path / "store" / "__init__.py").write_text(self.ONCE)
        self._installed(tmp_path, monkeypatch, {"other.py": ""})
        (tmp_path / "site-packages" / self.PACKAGE).symlink_to(tmp_path / "store", target_is_directory=True)
        assert self._messages(files) == [[], []]

    @pytest.mark.parametrize(
        ("own", "imported_again"),
        [
            pytest.param(None, False, id="installed"),
            # A part of it in each project, of which nothing was imported:
            # the next project's own part is found where the import path
            # leads.
            pytest.param("empty", False, id="installed-beside-a-directory-of-its-name"),
            pytest.param(False, True, id="partly-in-a-project"),
        ],
    )
    def test_an_installed_package_without_init(self, tmp_path, monkeypatch, own, imported_again):
        """A package without an ``__init__.py`` may have a part among the
        installed packages and one in a project, as ``google`` has parts of
        several distributions: where its modules are says whose it is. One
        with modules of a project goes whole, and the next project's module
        is its own."""
        files = self._packages(tmp_path, own, own, calls=("once:check", *(("checks:in_a",) if own is False else ())))
        self._installed(tmp_path, monkeypatch, {f"{self.MODULE}/once.py": self.ONCE})
        own_module = f"Cannot import function '{self.MODULE}.checks:in_a': Function 'in_a' not found in module '{self.MODULE}.checks'"
        assert self._messages(files) == [[], [self._imported_twice(f"{self.MODULE}.once"), own_module] if imported_again else []]

    def test_a_stand_in_in_an_installed_package_without_init(self, tmp_path, monkeypatch):
        """A module of such a package that one project's code put in
        ``sys.modules`` itself (a mock of a client it does not install) is
        that project's, in no file: the package goes whole, and the next
        project's file is checked against the module its own run imports."""
        stands_in = f"import sys\n\nimport {self.PARTS}.other\n\nsys.modules['{self.PARTS}.made'] = type(sys)('{self.PARTS}.made')\n\n\n{self.CHECK}"
        own = {"a": {f"{self.MODULE}.py": stands_in}, "b": {f"{self.MODULE}.py": f"from {self.PARTS}.made import check\n", f"{self.PARTS}/made.py": self.CHECK_WITH_A_LIMIT}}
        files = self._sharing(tmp_path, {}, own)
        self._installed(tmp_path, monkeypatch, {f"{self.PARTS}/other.py": ""})
        assert self._messages(files) == [[], [f"Function '{self.MODULE}:check': missing required argument 'limit'"]]

    def test_a_package_without_init_of_which_nothing_was_imported(self, tmp_path):
        """A project's directory of that name without the module asked for
        leaves the package behind, empty: the next project's own package of
        the name, which has an ``__init__.py``, is the one imported."""
        checks = f"{self.MODULE}.checks"
        assert self._messages(self._packages(tmp_path, "empty", True)) == [
            [f"Cannot import function '{checks}:in_a': Failed to import module '{checks}': No module named '{checks}'"],
            [f"Cannot import function '{checks}:in_a': Function 'in_a' not found in module '{checks}'"],
        ]

    def test_a_package_without_init_the_process_held(self, tmp_path, monkeypatch):
        """Such a package the process held before the run (a ``.pth`` file
        of an installed one imports it) has a part in each project all the
        same: the module the run imported of it goes, and is no attribute of
        the package any more, where ``from package import module`` would
        take it from."""
        files = self._sharing(
            tmp_path,
            {f"{self.MODULE}.py": f"from {self.PARTS} import conf\n\ncheck = conf.check\n"},
            {"a": {f"{self.PARTS}/conf.py": self.CHECK}, "b": {f"{self.PARTS}/conf.py": self.CHECK_WITH_A_LIMIT}},
        )
        self._installed(tmp_path, monkeypatch, {f"{self.PARTS}/other.py": ""})
        held = importlib.import_module(self.PARTS)
        assert self._messages(files) == [[], [f"Function '{self.MODULE}:check': missing required argument 'limit'"]]
        assert sys.modules[self.PARTS] is held

    def test_what_a_project_found_by_its_own_means_goes(self, tmp_path):
        """A module one project's code imported from a directory it put on
        ``sys.path`` itself, which no file's path names, is that project's
        as much as one beside it: the next project imports its own."""
        projects = self._two_projects(tmp_path)
        (vendor := tmp_path / "vendor").mkdir()
        (vendor / f"{self.VENDORED}.py").write_text(self.CHECK)
        with (tmp_path / "a" / "helpers" / f"{self.MODULE}.py").open("a") as module:
            module.write(f"\n\nsys.path.insert(0, {str(vendor)!r})\nimport {self.VENDORED}\n")
        (tmp_path / "b" / "helpers" / f"{self.VENDORED}.py").write_text(self.CHECK_WITH_A_LIMIT)
        calls = {"a": [f"{self.MODULE}:in_a"], "b": [f"{self.MODULE}:in_b", f"{self.VENDORED}:check"]}
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": calls[path.name]}}])]) for path in projects]
        assert self._messages(files) == [[], [f"Function '{self.VENDORED}:check': missing required argument 'limit'"]]

    STAND_INS = ("blocked", "mock", "bare", "odd", "misplaced", "unplaced", "virtual", "raising", "refused", "unlisted", "orphan")

    @classmethod
    def _made_by(cls, module):
        """The names of what the module at ``module``, added to, leaves in
        ``sys.modules`` that no file tells of, by their kind: a ``None``,
        which blocks an import; a mock; a module it made itself, which has
        no spec, or has something else for one, or for its file, or a spec,
        a file or a list of directories that cannot be read; a module whose
        spec names an origin that is no file to load, or none; a module
        below one that is not there."""
        made = {kind: f"{cls.MADE}_{kind}" for kind in cls.STAND_INS}
        with module.open("a") as text:
            text.write(
                f"\n\nfrom importlib.machinery import ModuleSpec\nfrom importlib.util import module_from_spec\nfrom unittest.mock import MagicMock\n\n"
                f"sys.modules[{made['blocked']!r}] = None\n"
                f"sys.modules[{made['mock']!r}] = MagicMock(spec=type(sys))\n"
                f"sys.modules[{made['bare']!r}] = type(sys)({made['bare']!r})\n"
                f"sys.modules[{made['odd']!r}] = type(sys)({made['odd']!r})\n"
                f"sys.modules[{made['odd']!r}].__spec__ = 'no spec'\n"
                f"sys.modules[{made['misplaced']!r}] = type(sys)({made['misplaced']!r})\n"
                f"sys.modules[{made['misplaced']!r}].__file__ = object()\n"
                f"sys.modules[{made['unplaced']!r}] = module_from_spec(ModuleSpec({made['unplaced']!r}, None, origin=__file__))\n"
                f"sys.modules[{made['virtual']!r}] = module_from_spec(ModuleSpec({made['virtual']!r}, None))\n"
                f"sys.modules[{made['raising']!r}] = type(sys)({made['raising']!r})\n"
                f"sys.modules[{made['raising']!r}].__spec__ = type('Spec', (), {{'origin': property(lambda self: 1 / 0)}})()\n"
                f"sys.modules[{made['refused']!r}] = type(sys)({made['refused']!r})\n"
                f"sys.modules[{made['refused']!r}].__file__ = '/a\\0b/c.py'\n"
                f"sys.modules[{made['unlisted']!r}] = type(sys)({made['unlisted']!r})\n"
                f"sys.modules[{made['unlisted']!r}].__file__ = __file__\n"
                f"sys.modules[{made['unlisted']!r}].__path__ = 5\n"
                f"sys.modules[{made['orphan']!r} + '.part'] = type(sys)({made['orphan']!r} + '.part')\n"
            )
        return made

    @pytest.mark.parametrize("kind", STAND_INS)
    def test_what_is_no_module_found_in_a_file_gives_way_to_the_next_projects_file(self, tmp_path, kind):
        """A stand-in one project's code put in ``sys.modules`` (for a
        vendor's SDK it does not ship) stood in for the module of that name
        the next project does ship: its file passed against the stand-in's
        function, where a run on it alone imports its own. One whose place
        cannot be read ended the run in a traceback."""
        projects = self._two_projects(tmp_path)
        name = self._made_by(tmp_path / "a" / "helpers" / f"{self.MODULE}.py")[kind]
        (tmp_path / "b" / "helpers" / f"{name}.py").write_text(self.CHECK_WITH_A_LIMIT)
        calls = {"a": [f"{self.MODULE}:in_a"], "b": [f"{self.MODULE}:in_b", f"{name}:check"]}
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": calls[path.name]}}])]) for path in projects]
        assert self._messages(files) == [[], [f"Function '{name}:check': missing required argument 'limit'"]]

    @staticmethod
    def _lazy(name, file):
        """The module ``file`` holds, which loads when an attribute of it
        is first read: the recipe of the ``importlib`` documentation."""
        loader = importlib.util.LazyLoader(importlib.machinery.SourceFileLoader(name, str(file)))
        spec = importlib.util.spec_from_file_location(name, file, loader=loader)
        assert spec is not None
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        return module

    # A module that says so when it is loaded, and fails to.
    LOADS = "from pathlib import Path\n\nPath(__file__).with_suffix('.loaded').touch()\nraise RuntimeError('needs a GPU')\n"

    def test_a_module_the_process_loads_lazily_is_not_loaded(self, tmp_path, monkeypatch):
        """An environment may put off a heavy import until the module is
        first read (`importlib.util.LazyLoader`). Reading where it came
        from, as ``module.__dict__`` does, loaded it, and where that load
        fails ended the run in its traceback: the place is read past the
        module's own attribute access."""
        projects = self._two_projects(tmp_path)
        (heavy := tmp_path / f"{self.MADE}.py").write_text(self.LOADS)
        monkeypatch.setitem(sys.modules, self.MADE, self._lazy(self.MADE, heavy))
        assert self._deep_paths(projects, "in_a") == [[], [self._not_found("in_a")]]
        assert not heavy.with_suffix(".loaded").exists()

    def test_a_module_a_project_loads_lazily_is_forgotten_unloaded(self, tmp_path):
        """The same of one a project's own code set up: it goes as it is."""
        projects = self._two_projects(tmp_path)
        (heavy := tmp_path / "a" / "helpers" / f"{self.MADE}.py").write_text(self.LOADS)
        with (tmp_path / "a" / "helpers" / f"{self.MODULE}.py").open("a") as module:
            module.write(
                "\n\nimport importlib.util\n\n"
                f"spec = importlib.util.spec_from_file_location({self.MADE!r}, {str(heavy)!r})\n"
                "spec.loader = importlib.util.LazyLoader(spec.loader)\n"
                f"sys.modules[{self.MADE!r}] = importlib.util.module_from_spec(spec)\n"
                f"spec.loader.exec_module(sys.modules[{self.MADE!r}])\n"
            )
        assert self._deep_paths(projects, "in_a") == [[], [self._not_found("in_a")]]
        assert self.MADE not in sys.modules
        assert not heavy.with_suffix(".loaded").exists()

    def test_a_run_of_one_import_path_forgets_nothing(self, tmp_path):
        """Nothing another project's file imported is there to forget: a
        module two files of one project call is imported once."""
        (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        (tmp_path / "helpers").mkdir()
        (tmp_path / "helpers" / f"{self.MODULE}.py").write_text(self.ONCE)
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
        assert self._deep_paths([tmp_path / "a", tmp_path / "b"], "check") == [[], []]

    def test_a_module_that_changes_the_current_directory_changes_no_import_path(self, tmp_path, monkeypatch):
        """The current directory is on every file's path: one project's
        files still have one path where a module of theirs changes it, and
        the module is imported once."""
        (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
        for name in ("a", "b", "elsewhere", "helpers"):
            (tmp_path / name).mkdir()
        (tmp_path / "helpers" / f"{self.MODULE}.py").write_text(f"import os\n{self.ONCE}\n\nos.chdir({str(tmp_path / 'elsewhere')!r})\n")
        monkeypatch.chdir(tmp_path)
        assert self._deep_paths([tmp_path / "a", tmp_path / "b"], "check") == [[], []]

    def test_a_key_of_sys_modules_that_is_no_text_is_passed_over(self, tmp_path, request):
        """``sys.modules`` is a dict, and code may key it by anything."""
        projects = self._two_projects(tmp_path)
        with (tmp_path / "a" / "helpers" / f"{self.MODULE}.py").open("a") as module:
            module.write("\n\nsys.modules[42] = sys\n")
        request.addfinalizer(lambda: sys.modules.pop(42, None))
        assert self._deep_paths(projects, "in_a") == [[], [self._not_found("in_a")]]

    def test_a_module_the_process_held_before_the_run_stays(self, tmp_path, monkeypatch):
        """A host that imported a project's module before it validates is
        not made to import it a second time: it keeps the one it has."""
        projects = self._two_projects(tmp_path)
        monkeypatch.syspath_prepend(str(tmp_path / "a" / "helpers"))
        held = importlib.import_module(self.MODULE)
        self._deep_paths(projects, "in_a")
        assert sys.modules[self.MODULE] is held

    def test_a_package_the_process_held_keeps_what_the_run_imports_from_it(self, tmp_path, monkeypatch):
        """A submodule comes from the package held, whatever the path: it
        stays with it, where forgetting it would import the same file a
        second time for the next project's file."""
        files = self._packages(tmp_path, True, True)
        (tmp_path / "a" / "helpers" / self.MODULE / "checks.py").write_text(self.ONCE.replace("check", "in_a"))
        monkeypatch.syspath_prepend(str(tmp_path / "a" / "helpers"))
        importlib.import_module(self.MODULE)
        assert [result.diagnostics for _, result in validate_paths(files, deep=True)] == [[], []]

    def test_a_submodule_the_process_held_stays_where_its_parent_goes(self, tmp_path, monkeypatch):
        """Every module the process had before the run stays, one below a
        module that is forgotten too."""
        projects = self._two_projects(tmp_path)
        monkeypatch.setitem(sys.modules, f"{self.MODULE}.held", held := types.ModuleType(f"{self.MODULE}.held"))
        assert self._deep_paths(projects, "in_a") == [[], [self._not_found("in_a")]]
        assert sys.modules[f"{self.MODULE}.held"] is held

    def test_a_run_that_imports_nothing_has_no_import_path(self, tmp_path, monkeypatch):
        """Only a deep run imports, so only it reads the current directory
        for the path it imports from."""
        monkeypatch.setattr(validation_validate, "import_path", lambda syspaths: pytest.fail("a run that imports nothing needs no import path"))
        assert [result.diagnostics for _, result in validate_paths([_write(tmp_path, [_stage()])])] == [[]]

    def test_a_path_without_a_file_among_two_projects(self, tmp_path):
        """A directory without scenario files, or a path that is not there,
        imports nothing and comes between no files: each has its own finding
        in its place in the report."""
        projects = self._two_projects(tmp_path)
        (tmp_path / "a_b").mkdir()
        files = [_write(path, [_stage(response=[{"verify": {"user_functions": [f"{self.MODULE}:in_a"]}}])]) for path in projects]
        results = validate_paths([tmp_path / "missing.http.json", *files, tmp_path / "a_b"], deep=True)
        assert [(path, [d.code for d in result.diagnostics]) for path, result in results] == [
            (files[0], []),
            (tmp_path / "a_b", [C.NO_SCENARIO_FILES]),
            (files[1], [C.IMPORT_FAILED]),
            (tmp_path / "missing.http.json", [C.FILE_NOT_FOUND]),
        ]

    def test_a_pythonpath_pytest_refuses_stops_a_deep_run_only(self, tmp_path, monkeypatch):
        """Before any file is validated, as a depth pytest refuses does. A
        run that imports nothing does not read the setting."""
        (tmp_path / "pytest.toml").write_text('[pytest]\npythonpath = "helpers"\n')
        scenario = _write(tmp_path, [_stage()])
        assert [result.diagnostics for _, result in validate_paths([scenario])] == [[]]
        validated = []
        monkeypatch.setattr(validation_validate, "validate_scenario", lambda path, **_: validated.append(path))
        with pytest.raises(DiscoveryError, match=rf"^{re.escape(str(tmp_path / 'pytest.toml'))}: pythonpath must be a list of strings, not str: 'helpers'$"):
            validate_paths([scenario], deep=True)
        assert validated == []


@pytest.mark.parametrize(
    ("content", "message"),
    [
        # The decoder's RecursionError is not a ValueError.
        pytest.param(TOO_DEEP_TO_PARSE, "Schema file is not valid JSON: .*while decoding a JSON array", id="too-deep-to-parse"),
        pytest.param(b'{"items": ' * 1_000 + b"{}" + b"}" * 1_000, "not a valid JSON Schema", id="too-deep-to-check"),
        # The meta-check fails cleanly, but the error's str() pretty-prints the
        # deep `type` value, inside the except clause.
        pytest.param(b'{"type": ' + TOO_DEEP_TO_WALK + b"}", "not a valid JSON Schema: .* is not valid under any of the given schemas", id="too-deep-to-describe"),
    ],
)
def test_deep_schema_file_nested_too_deeply(tmp_path, content, message):
    """Generated, not a ``test_validation/`` fixture: the payloads are too big to commit."""
    (tmp_path / "schema.json").write_bytes(content)
    result = on_bounded_stack(validate_scenario, _write(tmp_path, [_stage(response=[{"verify": {"body": {"schema": "schema.json"}}}])]), deep=True)

    assert [(d.code, d.location) for d in result.diagnostics] == [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema")]
    assert re.search(message, result.diagnostics[0].message)


@pytest.mark.parametrize(
    ("root", "found"),
    [
        # The root the load held the scenario's own references to: the nearest
        # pytest config, as the runtime's is pytest's rootdir.
        pytest.param(None, True, id="resolved-root"),
        pytest.param("explicit", True, id="explicit-root"),
        pytest.param("wider", False, id="root-that-holds-it"),
    ],
)
def test_deep_schema_reference_outside_the_root(tmp_path, root, found):
    """Generated, not a ``test_validation/`` fixture: the file must sit outside
    the root, which a fixture directory copied as the root cannot hold."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "shared.json").write_text(json.dumps({"$defs": {"Id": {"type": "integer"}}}))
    scenario = _write(project, [_stage(response=[{"verify": {"body": {"schema": {"$ref": "../shared.json#/$defs/Id"}}}}])])
    root_path = {None: None, "explicit": project, "wider": tmp_path}[root]
    result = validate_scenario(scenario, root_path=root_path, deep=True)

    if not found:
        assert result.diagnostics == []
        return
    assert [(d.code, d.location) for d in result.diagnostics] == [(C.SCHEMA_FILE_INVALID, "stages[0].response[0].verify.body.schema")]
    assert result.diagnostics[0].message == (
        f"Inline body schema: $ref '../shared.json#/$defs/Id' names {tmp_path / 'shared.json'}, outside the reference root {project.resolve()}: "
        f"a schema's references must stay within it, as a scenario's $include must"
    )


def test_deep_schema_reference_depth_is_the_load_s(datadir):
    """``validate --ref-parent-traversal-depth`` bounds a body schema's
    references as it bounds the scenario's own."""
    fixture = datadir / "deep_inline_schema_ref_too_deep.json"
    assert "exceeds the maximum parent traversal depth" in validate_scenario(fixture, deep=True).diagnostics[0].message
    assert not any("exceeds" in d.message for d in validate_scenario(fixture, deep=True, ref_parent_traversal_depth=4).diagnostics)


def test_wrong_extension_warns(datadir):
    """A .jsonc file does not (`jsonc_ok.jsonc`): pytest collects both."""
    result = validate_scenario(datadir / "wrong_extension.txt")
    assert _codes(result) == [C.WRONG_EXTENSION]
    assert result.warnings == ["File has extension '.txt' but expected '.json' or '.jsonc'. Consider renaming to use one of these extensions."]
    assert result.valid is True


def test_directory_is_not_a_file(tmp_path):
    assert _codes(validate_scenario(tmp_path)) == [C.NOT_A_FILE]


def test_a_path_the_os_refuses_to_look_for_is_not_found(tmp_path):
    """A name longer than the system takes: up to Python 3.13 Path.exists()
    raises what the OS answers, and `validate` ended with a traceback. The
    file is not found, as Python 3.14's exists() reads that answer."""
    path = tmp_path / ("x" * 300 + ".http.json")
    assert [(d.code, d.message) for d in validate_scenario(path).diagnostics] == [(C.FILE_NOT_FOUND, f"File not found: {path}")]


class TestValidatePaths:
    """`validate_paths`, what `validate` runs on its paths: the files each one
    stands for, in what order, and the finding for a directory without any.
    (The search itself: test_discovery.py.)"""

    @staticmethod
    def _scenarios(root, *names):
        for name in names:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            _write((root / name).parent, [_stage()]).rename(root / name)

    def test_each_file_once_sorted_by_path(self, tmp_path):
        """Sorted by path, whatever order the arguments come in (a directory's
        files so in pytest's order), a file reached twice once, under the path
        first reached by. `other` holds a scenario, so it is no empty
        directory, though its one file was reached before it."""
        self._scenarios(tmp_path, "suite/test_b.http.json", "suite/api/test_a.http.json", "other/test_c.http.json")
        paths = [
            tmp_path / "suite" / "api",
            tmp_path / "suite",
            tmp_path / "other" / "test_c.http.json",
            tmp_path / "other",
            tmp_path / "suite" / ".." / "suite" / "api" / "test_a.http.json",
        ]
        results = validate_paths(paths, suffix="http")
        assert [path.relative_to(tmp_path).as_posix() for path, _ in results] == ["other/test_c.http.json", "suite/api/test_a.http.json", "suite/test_b.http.json"]
        assert all(result.diagnostics == [] for _, result in results)

    def test_a_path_that_is_no_directory_is_validated_as_a_file(self, tmp_path):
        """Whatever its name, or whether it exists: named, it is meant."""
        self._scenarios(tmp_path, "scenario.txt")
        results = validate_paths([tmp_path / "scenario.txt", tmp_path / "missing"], suffix="http")
        assert [(path.name, _codes(result)) for path, result in results] == [("missing", [C.FILE_NOT_FOUND]), ("scenario.txt", [C.WRONG_EXTENSION])]

    def test_a_path_the_os_refuses_to_look_for_is_a_file_not_found(self, tmp_path):
        """Up to Python 3.13 Path.is_dir() raises for a name longer than the
        system takes, so the run ended there and the other paths were never
        validated. It is no directory: a file named, and not found."""
        self._scenarios(tmp_path, "suite/test_a.http.json")
        refused = tmp_path / ("x" * 300 + ".http.json")
        results = validate_paths([refused, tmp_path / "suite"], suffix="http")
        assert [(path.name, _codes(result)) for path, result in results] == [("test_a.http.json", []), (refused.name, [C.FILE_NOT_FOUND])]

    def test_a_directory_without_scenario_files_is_one_finding(self, tmp_path):
        """Named by the suffix searched for; once, however often it is given."""
        self._scenarios(tmp_path, "suite/test_a.http.json")
        results = validate_paths([tmp_path / "suite", tmp_path, tmp_path / "suite"], suffix="api")
        assert [(path, _codes(result)) for path, result in results] == [(tmp_path, [C.NO_SCENARIO_FILES]), (tmp_path / "suite", [C.NO_SCENARIO_FILES])]
        assert results[1][1].errors == [f"No scenario files named test_<name>.api.json or test_<name>.api.jsonc in directory: {tmp_path / 'suite'}"]

    def test_reads_the_suffix_from_pytests_configuration_only_for_a_directory(self, tmp_path):
        """No directory, nothing to search: a configuration file pytest could
        not read does not fail a run over files."""
        self._scenarios(tmp_path, "suite/test_a.api.json")
        (tmp_path / "pytest.ini").write_text("[pytest]\nhttpchain_suffix = api\n")
        assert [path.name for path, _ in validate_paths([tmp_path / "suite"])] == ["test_a.api.json"]
        (tmp_path / "pytest.ini").write_text("  not ini")
        file = tmp_path / "suite" / "test_a.api.json"
        assert [path for path, _ in validate_paths([file])] == [file]
        assert [path for path, _ in validate_paths([tmp_path / "suite"], suffix="api")] == [file]
        with pytest.raises(DiscoveryError, match="^cannot read pytest configuration from "):
            validate_paths([tmp_path / "suite"])

    def test_searches_every_directory_before_validating_a_file(self, tmp_path, monkeypatch):
        """A run that cannot know its files does no work first."""
        self._scenarios(tmp_path, "test_a.http.json")
        (tmp_path / "pyproject.toml").write_text("[tool.pytest\n")
        validated = []
        monkeypatch.setattr(validation_validate, "validate_scenario", lambda path, **_: validated.append(path))
        with pytest.raises(DiscoveryError):
            validate_paths([tmp_path / "test_a.http.json", tmp_path])
        assert validated == []

    @staticmethod
    def _two_projects(tmp_path, b_depth):
        """Project ``a``, whose configuration sets no depth, and ``b``, whose
        sets ``b_depth``, with a scenario including a file four levels up:
        the run on both takes its root, and depth, from ``a``'s."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
        (tmp_path / "a" / "pytest.ini").write_text("[pytest]\n")
        (tmp_path / "b" / "pytest.ini").write_text(f"[pytest]\nhttpchain_ref_parent_traversal_depth = {b_depth}\n")
        (tmp_path / "b" / "common.json").write_text(json.dumps({"url": "http://server/x"}))
        (tmp_path / "b" / "1" / "2" / "3" / "4").mkdir(parents=True)
        return [_write(tmp_path / "a", [_stage()]), _write(tmp_path / "b" / "1" / "2" / "3" / "4", [_stage(request={"$include": "../../../../common.json"})])]

    @pytest.mark.parametrize(
        ("options", "b_depth", "alone", "beside"),
        [
            # b raises the depth, which b's file needs: it passes validated
            # alone, and beside a's file, as it is collected under pytest in b.
            pytest.param({}, 4, True, True, id="its-own-raised"),
            # b lowers it: refused beside a's file as alone.
            pytest.param({}, 2, False, False, id="its-own-lowered"),
            # The option is every file's depth.
            pytest.param({"ref_parent_traversal_depth": 3}, 4, False, False, id="option"),
            # A root given holds every file, held to the run's depth, a's.
            pytest.param({"root_path": True}, 4, True, False, id="root-path"),
        ],
    )
    def test_a_file_of_another_project_takes_its_own_depth(self, tmp_path, options, b_depth, alone, beside):
        """A file the run's root does not hold (a pre-commit hook passing
        the changed files of a monorepo) takes the depth, as it takes the
        root, pytest gives it alone, its own project's."""
        files = self._two_projects(tmp_path, b_depth)
        if "root_path" in options:
            options = {**options, "root_path": tmp_path}
        [(_, b_alone)] = validate_paths(files[1:], **options)
        results = validate_paths(files, **options)
        assert (b_alone.valid, [result.valid for _, result in results]) == (alone, [True, beside])
        if not beside:
            assert "exceeds maximum parent traversal depth" in results[1][1].errors[0]

    def test_reads_every_files_depth_before_validating_a_file(self, tmp_path, monkeypatch):
        """A depth pytest would refuse in the configuration of the project a
        file is its own root in stops the run, before the files of the
        run's own project, sorted first, are validated."""
        files = self._two_projects(tmp_path, -1)
        validated = []
        monkeypatch.setattr(validation_validate, "validate_scenario", lambda path, **_: validated.append(path))
        with pytest.raises(DiscoveryError, match=rf"^{re.escape(str(tmp_path / 'b' / 'pytest.ini'))}: httpchain_ref_parent_traversal_depth must be non-negative"):
            validate_paths(files)
        assert validated == []

    def test_a_path_that_is_no_file_reads_no_configuration_of_its_own(self, tmp_path, monkeypatch):
        """Reported as no file, its references never read: a configuration
        a run on it alone would read (the current directory's, a missing
        path standing for none) is not read, nor a depth there refused."""
        (tmp_path / "pytest.ini").write_text("[pytest]\nhttpchain_ref_parent_traversal_depth = -1\n")
        (tmp_path / "suite").mkdir()
        (tmp_path / "suite" / "pytest.ini").write_text("[pytest]\n")
        monkeypatch.chdir(tmp_path)
        results = validate_paths([Path("suite") / _write(tmp_path / "suite", [_stage()]).name, Path("missing.http.json")])
        assert [(path.as_posix(), _codes(result)) for path, result in results] == [("missing.http.json", [C.FILE_NOT_FOUND]), ("suite/test_x.http.json", [])]


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        # The decoder's RecursionError is not a ValueError.
        pytest.param(TOO_DEEP_TO_PARSE, r"\(.*while decoding a JSON array", id="too-deep-to-parse"),
        # Parses, but the resolver's own walk spends a frame per level.
        pytest.param(TOO_DEEP_TO_WALK, r"\(maximum recursion depth exceeded\)$", id="too-deep-to-walk"),
    ],
)
def test_file_nested_too_deeply_is_a_parse_error(tmp_path, content, reason):
    """Valid JSON, but deeper than the parser or the resolver can go: PARSE_ERROR,
    not INVALID_JSON. Generated, not a ``test_validation/`` fixture: the payloads
    are too big to commit."""
    path = tmp_path / "test_x.http.json"
    path.write_bytes(b'{"stages": ' + content + b"}")
    result = on_bounded_stack(validate_scenario, path)

    assert [(d.code, d.location) for d in result.diagnostics] == [(C.PARSE_ERROR, None)]
    assert re.search(f"^Failed to parse JSON file: nested too deeply {reason}", result.diagnostics[0].message)


@pytest.mark.parametrize(
    ("fixture", "step"),
    [
        ("inline_schema_standard_ref.json", lambda raw: raw["stages"][0]["response"][0]),
        # The name-keyed `response` form sits one level deeper in the raw JSON,
        # and the opacity check addresses raw paths: it must know both shapes, or
        # the resolver loads the schema's own `#/$defs/item` as a file.
        ("inline_schema_mapping_form_response.json", lambda raw: raw["stages"][0]["response"]["checks"][0]),
    ],
    ids=["list-form", "mapping-form"],
)
def test_inline_schema_reaches_the_model_untouched(datadir, fixture, step):
    _, raw = load_scenario(datadir / fixture)
    schema = step(raw)["verify"]["body"]["schema"]
    assert schema["$defs"] == {"item": {"type": "string"}}
    assert schema["properties"]["item"] == {"$ref": "#/$defs/item"}


class TestStatusListMerge:
    """A verify.status list holds alternatives, so a sibling list merged onto a
    fragment's is not concatenated, which would widen the check (a negative
    test's [404] beside a shared ["2xx"] passed on a 200): it merges as a
    scalar does, equal keeps and different is a merge conflict, in every shape
    a step can take."""

    OK = {"verify": {"status": ["2xx"]}}

    @pytest.fixture
    def write(self, tmp_path):
        (tmp_path / "common.json").write_text(json.dumps({"ok": self.OK, "stage": _stage(response={"checks": self.OK})}))
        return lambda stages: _write(tmp_path, stages)

    @pytest.mark.parametrize(
        ("stages", "where", "pointer"),
        [
            pytest.param([_stage(response=[{"$merge": "common.json#/ok", "verify": {"status": [404]}}])], "stages[0].response[0].verify.status", "/ok", id="list-form-response"),
            pytest.param(
                [_stage(response={"checks": {"$merge": "common.json#/ok", "verify": {"status": [404]}}})],
                "stages[0].response.checks.verify.status",
                "/ok",
                id="mapping-form-response",
            ),
            pytest.param(
                [_stage(response={"checks": [{"$merge": "common.json#/ok", "verify": {"status": [404]}}]})],
                "stages[0].response.checks[0].verify.status",
                "/ok",
                id="mapping-form-response-list",
            ),
            pytest.param(
                [_stage(response=[{"verify": {"$merge": "common.json#/ok/verify", "status": [404]}}])], "stages[0].response[0].verify.status", "/ok/verify", id="merge-into-verify"
            ),
            pytest.param(
                [{"$merge": "common.json#/stage", "response": {"checks": {"verify": {"status": [404]}}}}],
                "stages[0].response.checks.verify.status",
                "/stage",
                id="merge-into-stage",
            ),
            pytest.param(
                {"s": _stage(response=[{"$merge": "common.json#/ok", "verify": {"status": [404]}}])}, "stages.s.response[0].verify.status", "/ok", id="mapping-form-stages"
            ),
            pytest.param([_stage(response=[{"$merge": "common.json#/ok", "verify": {"status": 404}}])], "stages[0].response[0].verify.status", "/ok", id="scalar-sibling"),
        ],
    )
    def test_different_status_is_a_merge_conflict(self, write, stages, where, pointer):
        result = validate_scenario(write(stages))
        assert [(d.code, d.message) for d in result.diagnostics] == [(C.REF_ERROR, _merge_conflict(where, f"$merge 'common.json#{pointer}'"))]

    @pytest.mark.parametrize(
        ("step", "expected"),
        [
            pytest.param({"$merge": "common.json#/ok", "verify": {"status": ["2xx"]}}, {"status": ["2xx"]}, id="equal-list-keeps"),
            pytest.param({"$merge": "common.json#/ok", "verify": {"expressions": ["{{ true }}"]}}, {"status": ["2xx"], "expressions": ["{{ true }}"]}, id="other-keys-still-merge"),
            pytest.param({"verify": {"status": {"$include": "common.json#/ok/verify/status"}}}, {"status": ["2xx"]}, id="include-inside-status-resolves"),
        ],
    )
    def test_merges_that_do_not_widen(self, write, step, expected):
        scenario, raw = load_scenario(write([_stage(response=[step])]))
        assert raw["stages"][0]["response"][0]["verify"] == expected
        assert scenario.stages[0].response[0].verify.status == ["2xx"]

    def test_a_conflict_is_named_where_a_typo_in_the_same_step_is(self, tmp_path):
        """A stage written after the stages a `$merge` brings, its step after
        the steps an `$include` brings: the conflict is at the indices the two
        have in the scenario, which HTTPCHAIN000 names for a typo in that
        step. It was at the ones they are written at, another stage's."""
        (tmp_path / "base.json").write_text(json.dumps({"stages": [_stage(name="one"), _stage(name="two")]}))
        (tmp_path / "common.json").write_text(json.dumps({"ok": self.OK, "login": {"request": {"url": "http://server/login"}, "response": [{"verify": {"status": 200}}]}}))

        def found(step):
            path = tmp_path / "test_x.http.json"
            path.write_text(json.dumps({"$merge": "base.json", "stages": [{"name": "mine", "$include": "common.json#/login", "response": [step]}]}))
            return [(d.code, d.message) for d in validate_scenario(path).diagnostics]

        assert found({"$merge": "common.json#/ok", "verify": {"status": [404]}}) == [
            (C.REF_ERROR, _merge_conflict("stages[2].response[1].verify.status", "$merge 'common.json#/ok'")),
        ]
        assert found({"verify": {"staus": 404}}) == [
            (C.SCHEMA, "Schema validation failed: stages -> 2 -> response -> 1 -> verify -> verify -> staus: Extra inputs are not permitted; did you mean 'status'?"),
        ]


class TestRetryOnMerge:
    """A stage's retry.on lists alternatives too, any one kind of which makes
    another attempt: a sibling ["request"] written to narrow a shared
    ["verify"] was concatenated onto it, and the stage then resent a request
    that timed out. It merges as a scalar does, as verify.status does."""

    POLL = {"attempts": 10, "delay": 0.5, "on": ["verify"]}

    @pytest.fixture
    def write(self, tmp_path):
        (tmp_path / "common.json").write_text(json.dumps({"poll": self.POLL, "stage": _stage(retry=self.POLL)}))
        return lambda stages: _write(tmp_path, stages)

    @pytest.mark.parametrize(
        ("stages", "where", "pointer"),
        [
            pytest.param([_stage(retry={"$merge": "common.json#/poll", "on": ["request"]})], "stages[0].retry.on", "/poll", id="merge-into-retry"),
            pytest.param([{"$merge": "common.json#/stage", "retry": {"on": ["request"]}}], "stages[0].retry.on", "/stage", id="merge-into-stage"),
            pytest.param({"s": _stage(retry={"$merge": "common.json#/poll", "on": ["request"]})}, "stages.s.retry.on", "/poll", id="mapping-form-stages"),
            pytest.param([_stage(retry={"$merge": "common.json#/poll", "on": "request"})], "stages[0].retry.on", "/poll", id="one-kind-sibling"),
        ],
    )
    def test_different_on_is_a_merge_conflict(self, write, stages, where, pointer):
        result = validate_scenario(write(stages))
        assert [(d.code, d.message) for d in result.diagnostics] == [(C.REF_ERROR, _merge_conflict(where, f"$merge 'common.json#{pointer}'"))]

    def test_equal_on_keeps_and_other_keys_still_merge(self, write):
        scenario, raw = load_scenario(write([_stage(retry={"$merge": "common.json#/poll", "on": ["verify"], "backoff": 2})]))
        assert raw["stages"][0]["retry"] == {"attempts": 10, "delay": 0.5, "on": ["verify"], "backoff": 2}
        retry = scenario.stages[0].retry
        assert retry is not None
        assert retry.on == ["verify"]


class TestJmespathExpectationMerge:
    """What one verify.jmespath expression must be is one value: a sibling's
    array concatenated onto a fragment's asserted an array neither wrote, and
    two objects under eq blended into a third. An expectation merges as a
    scalar does, equal keeps and different is a merge conflict; different
    expressions still merge key by key."""

    CHECKS = {"verify": {"jmespath": {"tags": ["a"], "meta": {"eq": {"page": 1}}, "price": {"gt": 0}}}}

    @pytest.fixture
    def write(self, tmp_path):
        (tmp_path / "common.json").write_text(json.dumps({"checks": self.CHECKS}))
        return lambda step: _write(tmp_path, [_stage(response=[step])])

    @pytest.mark.parametrize(
        ("jmespath", "where"),
        [
            pytest.param({"tags": ["b"]}, "tags", id="array-not-concatenated"),
            pytest.param({"meta": {"eq": {"size": 2}}}, "meta", id="eq-object-not-blended"),
            # A matcher is one expectation too: keys of two are not combined.
            pytest.param({"price": {"lt": 100}}, "price", id="matcher-keys-not-combined"),
            pytest.param({"price": 5}, "price", id="value-beside-a-matcher"),
        ],
    )
    def test_different_expectation_is_a_merge_conflict(self, write, jmespath, where):
        result = validate_scenario(write({"$merge": "common.json#/checks", "verify": {"jmespath": jmespath}}))
        assert [(d.code, d.message) for d in result.diagnostics] == [
            (C.REF_ERROR, _merge_conflict(f"stages[0].response[0].verify.jmespath.{where}", "$merge 'common.json#/checks'"))
        ]

    @pytest.mark.parametrize(
        ("jmespath", "where"),
        [
            # JSON equality at any depth: Python's [True] == [1] kept the
            # fragment's and dropped the sibling's without a conflict.
            pytest.param({"flags": [1]}, "flags", id="bool-vs-int-in-array"),
            pytest.param({"meta": {"eq": {"active": 1}}}, "meta", id="bool-vs-int-in-object"),
        ],
    )
    def test_true_is_not_one_when_merging(self, tmp_path, jmespath, where):
        (tmp_path / "flags.json").write_text(json.dumps({"verify": {"jmespath": {"flags": [True], "meta": {"eq": {"active": True}}}}}))
        result = validate_scenario(_write(tmp_path, [_stage(response=[{"$merge": "flags.json", "verify": {"jmespath": jmespath}}])]))
        assert [(d.code, d.message) for d in result.diagnostics] == [(C.REF_ERROR, _merge_conflict(f"stages[0].response[0].verify.jmespath.{where}", "$merge 'flags.json'"))]

    @pytest.mark.parametrize(
        ("expectation", "merged"),
        [
            pytest.param({"$merge": "common.json#/checks/verify/jmespath/price", "lt": 100}, JMESPathMatcher(gt=0, lt=100), id="matcher"),
            pytest.param({"eq": {"$merge": "common.json#/checks/verify/jmespath/meta/eq", "size": 2}}, JMESPathMatcher(eq={"page": 1, "size": 2}), id="inside-eq"),
        ],
    )
    def test_merge_written_at_an_expectation_composes_it(self, write, expectation, merged):
        """A ``$merge`` written at the expectation itself is one value composed
        on purpose, not two written for it: its siblings merge key by key, as
        they do one level down, inside eq."""
        scenario, _ = load_scenario(write({"verify": {"jmespath": {"price": expectation}}}))
        assert scenario.stages[0].response[0].verify.jmespath["price"] == merged

    @pytest.mark.parametrize(
        ("fragment", "sibling"),
        [
            pytest.param({"gt": 0}, {"gt": 1}, id="number"),
            # Each operand is one value, as the expectation is: the arrays were
            # concatenated into eq [1, 2] and the objects blended into
            # {"page": 1, "size": 5}, which neither side wrote, without a conflict.
            pytest.param({"eq": [1]}, {"eq": [2]}, id="eq-array-not-concatenated"),
            pytest.param({"eq": {"page": 1}}, {"eq": {"size": 5}}, id="eq-object-not-blended"),
            pytest.param({"ne": [1]}, {"ne": [2]}, id="ne-array-not-concatenated"),
            pytest.param({"contains": ["a"]}, {"contains": ["b"]}, id="contains-element-not-concatenated"),
            pytest.param({"not_contains": {"a": 1}}, {"not_contains": {"b": 1}}, id="not-contains-element-not-blended"),
            pytest.param({"eq": [True]}, {"eq": [1]}, id="true-is-not-one"),
        ],
    )
    def test_an_operand_both_sides_give_must_agree_whole(self, tmp_path, fragment, sibling):
        """A ``$merge`` at the expectation composes the matcher key by key, but
        a key both sides give is one operand: equal keeps, different conflicts,
        an array or object as much as a number."""
        (tmp_path / "matcher.json").write_text(json.dumps(fragment))
        key = next(iter(sibling))
        result = validate_scenario(_write(tmp_path, [_stage(response=[{"verify": {"jmespath": {"x": {"$merge": "matcher.json", **sibling}}}}])]))
        assert [(d.code, d.message) for d in result.diagnostics] == [(C.REF_ERROR, _merge_conflict(f"stages[0].response[0].verify.jmespath.x.{key}", "$merge 'matcher.json'"))]

    @pytest.mark.parametrize(
        ("operand", "equal"),
        [
            pytest.param({"eq": {"page": 1, "tags": ["a"]}}, {"eq": {"page": 1.0, "tags": ["a"]}}, id="equal-object"),
            pytest.param({"contains": ["a"]}, {"contains": ["a"]}, id="equal-array"),
        ],
    )
    def test_an_equal_operand_keeps(self, tmp_path, operand, equal):
        (tmp_path / "matcher.json").write_text(json.dumps(operand))
        scenario, _ = load_scenario(_write(tmp_path, [_stage(response=[{"verify": {"jmespath": {"x": {"$merge": "matcher.json", "lt": 100, **equal}}}}])]))
        assert scenario.stages[0].response[0].verify.jmespath["x"] == JMESPathMatcher(lt=100, **operand)

    def test_equal_expectations_keep_and_other_expressions_merge(self, write):
        scenario, raw = load_scenario(write({"$merge": "common.json#/checks", "verify": {"jmespath": {"tags": ["a"], "count": 3}}}))
        assert raw["stages"][0]["response"][0]["verify"]["jmespath"] == {**self.CHECKS["verify"]["jmespath"], "count": 3}
        assert scenario.stages[0].response[0].verify.jmespath["tags"] == ["a"]

    def test_include_inside_an_expectation_resolves(self, write):
        scenario, _ = load_scenario(write({"verify": {"jmespath": {"meta": {"$include": "common.json#/checks/verify/jmespath/meta"}}}}))
        assert scenario.stages[0].response[0].verify.jmespath["meta"].eq == {"page": 1}

    @pytest.mark.parametrize(
        ("match", "where"),
        [
            pytest.param({"tags": ["b"]}, "tags", id="array-not-concatenated"),
            pytest.param({"price": {"lt": 100}}, "price", id="matcher-keys-not-combined"),
        ],
    )
    def test_connection_match_merges_as_expectations(self, tmp_path, match, where):
        """A connection's expect.match object is written as verify.jmespath
        is, and merges as it does."""
        (tmp_path / "common.json").write_text(json.dumps({"expect": {"match": self.CHECKS["verify"]["jmespath"]}}))
        stage = _connection_stage(expect={"$merge": "common.json#/expect", "match": match})
        result = validate_scenario(_write(tmp_path, [stage], **_DEV))
        assert [(d.code, d.message) for d in result.diagnostics] == [(C.REF_ERROR, _merge_conflict(f"stages[0].connection.expect.match.{where}", "$merge 'common.json#/expect'"))]

    def test_connection_match_other_expressions_merge(self, tmp_path):
        (tmp_path / "common.json").write_text(json.dumps({"expect": {"match": {"tags": ["a"]}}}))
        stage = _connection_stage(expect={"$merge": "common.json#/expect", "match": {"tags": ["a"], "id": 1}})
        scenario, _ = load_scenario(_write(tmp_path, [stage], **_DEV))
        assert scenario.stages[0].connection.expect.match == {"tags": ["a"], "id": 1}


@pytest.mark.parametrize(
    ("stages", "top", "expected"),
    [
        pytest.param(
            [
                _stage(
                    response=[
                        {"save": {"substitutions": [{"vars": {"req_id": "{{ response.headers['x-request-id'] }}"}}]}},
                        {"verify": {"expressions": ["{{ response.status == 200 }}"]}},
                    ]
                )
            ],
            {},
            [],
            id="response-namespace-in-response-steps",
        ),
        pytest.param([_stage(request={"url": "http://server/x", "headers": {"x": "{{ response.status }}"}})], {}, [C.UNDEFINED_VAR], id="response-namespace-in-request"),
        pytest.param([_stage(substitutions=[{"vars": {"response": "mine"}}])], {}, [C.RESERVED_NAME], id="user-name-shadowed-by-response-namespace"),
        pytest.param(
            [_stage(response=[{"verify": {"headers": {"x-h": {"contains": "a", "not_contains": "a"}}}}])], {}, [C.CONTAINS_CONTRADICTION], id="header-matcher-contradiction"
        ),
        # Unset not_matches used to be conflated with the empty pattern.
        pytest.param([_stage(response=[{"verify": {"headers": {"x-h": {"matches": ""}}}}])], {}, [], id="empty-matches-is-no-contradiction"),
        # `name` is optional; two stages omitting it are not duplicates.
        pytest.param([_stage(name=""), _stage(name="")], {}, [], id="unnamed-stages-not-duplicates"),
        # Only '::' is pytest's node-id separator.
        pytest.param([_stage(name="Users: list")], {}, [], id="single-colon-in-stage-name"),
        # A scenario-level group is inherited by every stage, so the chain stays together.
        pytest.param([_stage()], {"marks": ["xdist_group('db')"]}, [], id="scenario-level-xdist-group"),
        # xdist keeps one copy of each group name, so a stage repeating the
        # scenario's group is in the same group as its siblings.
        pytest.param([_stage(marks=["xdist_group(name='db')"])], {"marks": ["xdist_group('db')"]}, [], id="stage-repeats-scenario-xdist-group"),
        # ... but a second name of its own is a group apart.
        pytest.param([_stage(marks=["xdist_group('other')"])], {"marks": ["xdist_group('db')"]}, [C.STAGE_XDIST_GROUP], id="stage-adds-xdist-group"),
        # xdist reads the group back from after the node id's last '@'.
        pytest.param([_stage()], {"marks": ["xdist_group('db[1]@main')"]}, [], id="bracket-before-at-in-xdist-group"),
        # Loads fine, and the name at the bottom is still reported. The checks
        # walked it recursively and crashed with a RecursionError instead.
        pytest.param([_stage(substitutions=[{"vars": {"deep": nested("{{ nowhere }}", LOADABLE_BUT_DEEP)}}])], {}, [C.UNDEFINED_VAR], id="value-nested-hundreds-deep"),
        # Only values are substituted: a templated key reaches the wire verbatim.
        pytest.param(
            [_stage(request={"url": "http://server/x", "headers": {"{{ hname }}": "v"}})],
            {"substitutions": [{"vars": {"hname": "X-Trace"}}]},
            [C.TEMPLATE_IN_KEY],
            id="templated-dict-key",
        ),
        # An absolute-URI $ref is JSON Schema vocabulary the registry resolves.
        pytest.param(
            [
                _stage(
                    response=[
                        {
                            "verify": {
                                "body": {
                                    "schema": {
                                        "$id": "https://example.com/s",
                                        "type": "object",
                                        "properties": {"a": {"$ref": "https://example.com/s#/$defs/a"}},
                                        "$defs": {"a": {"type": "string"}},
                                    }
                                }
                            }
                        }
                    ]
                )
            ],
            {},
            [],
            id="absolute-uri-ref-in-inline-schema",
        ),
        # Each refused field is a finding of its own, and no 007 besides.
        pytest.param(
            [_connection_stage(expect={}, response=[{"verify": {"body": {"contains": ["a"], "not_contains": ["a"]}, "headers": {"x": "y"}}}])],
            _DEV,
            [C.CONNECTION_STAGE_UNSUPPORTED] * 3,
            id="connection-stage-text-matchers",
        ),
        # A `response` of the user's own is theirs to read on a connection
        # stage, and 027 does not fire where no HTTP stage has response steps.
        pytest.param(
            [_connection_stage(expect={}, response=[{"verify": {"expressions": ["{{ response == 'mine' }}"]}}])],
            {**_DEV, "substitutions": [{"vars": {"response": "mine"}}]},
            [],
            id="connection-stage-reads-users-response",
        ),
        pytest.param(
            [_stage(), _connection_stage(expect={}, response=[{"verify": {"expressions": ["{{ response == 'mine' }}"]}}])],
            {**_DEV, "substitutions": [{"vars": {"response": "mine"}}]},
            [C.RESERVED_NAME],
            id="reserved-response-with-an-http-stage",
        ),
        # `sent` is layered over the expect's match values too.
        pytest.param(
            [_connection_stage(send={"op": "ping"}, expect={"match": {"id": "{{ sent.id }}"}})],
            {**_DEV, "substitutions": [{"vars": {"sent": {"id": 1}}}]},
            [C.RESERVED_MESSAGE_NAME],
            id="reserved-sent-in-expect",
        ),
        # A stage that does not bind `message` shadows nothing.
        pytest.param(
            [_connection_stage(send={"op": "{{ message }}"}, response=[{"verify": {"expressions": ["{{ message == 'hi' }}"]}}])],
            {**_DEV, "substitutions": [{"vars": {"message": "hi"}}]},
            [],
            id="message-not-bound-not-shadowed",
        ),
        # `sent` exists only once the stage sends: not in send itself, nor in
        # a stage that does not send.
        pytest.param([_connection_stage(send={"id": "{{ sent }}"})], _DEV, [C.UNDEFINED_VAR], id="sent-in-send"),
        pytest.param([_connection_stage(expect={"match": {"id": "{{ sent.id }}"}})], _DEV, [C.UNDEFINED_VAR], id="sent-without-send"),
        # The match string is never rendered, nor the connection's name.
        pytest.param([_connection_stage(expect={"match": "id == `1`"})], _DEV, [], id="match-string-not-read"),
        # An always_run stage after the close fails too when the chain did not abort.
        pytest.param(
            [_connection_stage("bye", send={"op": "bye"}, close=True), {**_connection_stage("late", send={"op": "x"}), "always_run": True}],
            _DEV,
            [C.CONNECTION_NOT_OPEN],
            id="always-run-after-close",
        ),
        # A closer pytest never calls closes nothing.
        pytest.param(
            [_connection_stage("hello", open=True), {**_connection_stage("bye", close=True), "marks": ["skip"]}, _connection_stage("late", send={"op": "x"})],
            _DEV,
            [],
            id="never-called-closer",
        ),
        # A parametrized closer that reopens each instance is fine, and the
        # stage after it needs open: true.
        pytest.param(
            [{**_connection_stage("each", open=True, close=True), "parametrize": [{"individual": {"n": [1, 2]}}]}, _connection_stage("late", send={"op": "x"})],
            _DEV,
            [C.CONNECTION_NOT_OPEN],
            id="parametrized-reopening-closer",
        ),
        # A parametrize whose values are a template: one instance, or more, so no finding.
        pytest.param(
            [{**_connection_stage("each", send={"op": "x"}, close=True), "parametrize": [{"individual": {"n": "{{ ns }}"}}]}],
            {**_DEV, "substitutions": [{"vars": {"ns": [1]}}]},
            [C.PARAMETRIZE_COLLECTION_RESOLUTION],
            id="parametrized-closer-count-unknown",
        ),
        # A skipped implicit opener leaves the next stage to open it: params
        # are checked at both, and a save between them reaches only the second.
        pytest.param(
            [
                {**_connection_stage("maybe", send={"op": "x"}), "skip_if": "{{ true }}"},
                {"name": "login", "request": {"url": "http://server/x"}, "response": [{"verify": {"status": 200}}, {"save": {"jmespath": {"token": "t"}}}]},
                _connection_stage("then", send={"op": "y"}),
            ],
            {"connections": {"dev": {"adapter": "userfuncs:GoodAdapter", "params": {"token": "{{ token }}"}}}},
            [C.FORWARD_REF],
            id="params-at-every-possible-opener",
        ),
        # A connection no stage opens renders nothing.
        pytest.param([_stage()], {"connections": {"dev": {"adapter": "userfuncs:GoodAdapter", "params": {"x": "{{ nowhere }}"}}}}, [], id="params-never-rendered"),
        # 043 only for a step that reads the message; save.substitutions does not.
        pytest.param([_connection_stage(send={"op": "x"}, response=[{"save": {"substitutions": [{"vars": {"n": 1}}]}}])], _DEV, [], id="no-message-other-steps-run"),
        # An open: true without an expect has connect()'s result as its message.
        pytest.param([_connection_stage(open=True, response=[{"save": {"jmespath": {"g": "greeting"}}}])], _DEV, [], id="explicit-open-message"),
    ],
)
def test_inline_scenario_diagnostics(tmp_path, stages, top, expected):
    assert _codes(validate_scenario(_write(tmp_path, stages, **top))) == expected


class TestAmbiguousRef:
    """HTTPCHAIN026: a $ref matching files under both lookup bases (scenario
    dir and root path) is a warning diagnostic, not a bare Python warning."""

    @pytest.fixture
    def suite(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("")
        (tmp_path / "fragment.json").write_text(json.dumps({"url": "http://server/root"}))
        suite = tmp_path / "suite"
        suite.mkdir()
        (suite / "fragment.json").write_text(json.dumps({"url": "http://server/local"}))
        return suite

    def test_reported_as_warning(self, suite):
        result = validate_scenario(_write(suite, [_stage(request={"$ref": "fragment.json"})]))
        assert _codes(result) == [C.AMBIGUOUS_REF]
        assert "file-relative wins" in result.warnings[0]

    def test_survives_a_later_load_failure(self, suite):
        result = validate_scenario(_write(suite, [_stage(request={"$ref": "fragment.json"}, response=[{"verify": {"$ref": "missing.json"}}])]))
        assert sorted(_codes(result)) == [C.REF_ERROR, C.AMBIGUOUS_REF]


class TestFileContent:
    """Scenario files and the files they pull in are UTF-8, with or without the
    byte-order mark editors on Windows write. Content the reader cannot parse
    is invalid JSON naming the file, not HTTPCHAIN015's catch-all "Failed to
    parse"."""

    @pytest.mark.parametrize("include", [False, True], ids=["scenario", "included-file"])
    @pytest.mark.parametrize(
        ("content", "message"),
        [
            pytest.param('{"name": "café"}'.encode("latin-1"), "is not valid UTF-8", id="not-utf8"),
            # As Windows PowerShell's `>` writes a file: named for what it is.
            pytest.param(
                '{"name": "a"}'.encode("utf-16"),
                "is not valid UTF-8: it starts with a UTF-16 byte-order mark, so it is UTF-16 text, which Windows PowerShell's '>' writes; save it as UTF-8",
                id="utf-16",
            ),
            # Well-formed JSON past CPython's default int-string conversion limit (4300 digits).
            pytest.param(b'{"timeout": ' + b"1" * 5000 + b"}", "cannot be parsed: Exceeds the limit", id="int-too-long"),
        ],
    )
    def test_unreadable_file_is_invalid_json(self, tmp_path, include, content, message):
        # Reading fails before model validation, so the content need not be a scenario.
        bad = tmp_path / ("stage.json" if include else "test_x.http.json")
        bad.write_bytes(content)
        scenario = _write(tmp_path, [{"$include": "stage.json"}]) if include else bad

        result = validate_scenario(scenario)

        assert _codes(result) == [C.INVALID_JSON]
        assert f"{bad.name} {message}" in result.errors[0]

    @pytest.mark.parametrize("include", [False, True], ids=["scenario", "included-file"])
    @pytest.mark.parametrize(
        ("content", "code", "message"),
        [
            # A comment never closed, at its opening: line 3 of the file it is in.
            pytest.param(b'{\n  "a": 1,\n  /* never closed\n', C.INVALID_JSON, "Invalid JSON syntax{in_file}: Unterminated comment: line 3 column 3 (char 14)", id="syntax"),
            pytest.param(b'{"a": ' + TOO_DEEP_TO_PARSE + b"}", C.PARSE_ERROR, "Failed to parse JSON file{file}: nested too deeply (", id="too-deep"),
            # A word json.loads reads as a number, though JSON has no such
            # number: the file is no JSON file.
            pytest.param(b'{\n  "timeout": NaN\n}', C.INVALID_JSON, "Invalid JSON syntax{in_file}: NaN is not valid JSON: line 2 column 14 (char 15)", id="nan"),
        ],
    )
    def test_error_in_an_included_file_names_it(self, tmp_path, include, content, code, message):
        """The diagnostic is the scenario's, so a line and column in a file it
        pulls in read as the scenario's own: it said `Invalid JSON syntax:
        Unterminated comment: line 3 column 3 (char 14)`, with no file name.
        The scenario's own error needs none."""
        bad = tmp_path / ("part.jsonc" if include else "test_x.http.json")
        bad.write_bytes(content)
        scenario = _write(tmp_path, [{"$include": "part.jsonc"}]) if include else bad

        result = on_bounded_stack(validate_scenario, scenario)

        assert _codes(result) == [code]
        named = str(bad.resolve()) if include else None
        expected = message.format(in_file=f" in {named}" if named else "", file=f" {named}" if named else "")
        assert result.diagnostics[0].message.startswith(expected), result.diagnostics[0].message

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows' non-strict realpath passes such a path through, so it is reported as not found")
    def test_reference_path_the_os_rejects_is_a_ref_error(self, tmp_path):
        """A path the OS path call rejects (a lone surrogate) fell through to
        HTTPCHAIN015, not naming the reference."""
        result = validate_scenario(_write(tmp_path, [{"$include": "\ud800.json"}]))
        assert _codes(result) == [C.REF_ERROR]
        assert r"Reference path '\ud800.json' is not a valid file path" in result.errors[0]

    def test_byte_order_mark_is_accepted(self, tmp_path):
        scenario = _write(tmp_path, [_stage()])
        scenario.write_text("\ufeff" + scenario.read_text(), encoding="utf-8")
        assert validate_scenario(scenario).diagnostics == []

    def test_schema_file_with_byte_order_mark_passes_deep_checks(self, tmp_path):
        (tmp_path / "schema.json").write_text("\ufeff" + json.dumps({"type": "object"}), encoding="utf-8")
        scenario = _write(tmp_path, [_stage(response=[{"verify": {"body": {"schema": "schema.json"}}}])])
        assert validate_scenario(scenario, deep=True).diagnostics == []


class TestRootPathDefault:
    """The CLI's default $ref root (resolve_root_path) is the rootdir pytest
    would determine for a run on the file from the current directory, which
    collection holds references to: the directory of the configuration file
    pytest reads, else of the nearest setup.py, else the common ancestor of
    the current directory and the file's."""

    @staticmethod
    def _scenario_in(directory):
        directory.mkdir(parents=True, exist_ok=True)
        scenario = directory / "test_x.http.json"
        scenario.write_text("{}")
        return scenario

    def test_finds_project_marker(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text("")
        assert resolve_root_path(self._scenario_in(tmp_path / "suites" / "api")) == tmp_path

    def test_setup_py_is_a_rootdir(self, tmp_path):
        (tmp_path / "setup.py").write_text("")
        assert resolve_root_path(self._scenario_in(tmp_path / "suites" / "api")) == tmp_path

    def test_without_a_configuration_the_current_directory_counts(self, tmp_path, monkeypatch):
        """pytest's rootdir is then the common ancestor of the current
        directory and the file's, as a run from the project's directory has."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        scenario = self._scenario_in(tmp_path / "a" / "b")
        monkeypatch.chdir(tmp_path)
        assert resolve_root_path(scenario) == tmp_path

    def test_without_a_configuration_from_elsewhere_the_file_parent(self, tmp_path, monkeypatch):
        """A common ancestor that is the root of the file system is no
        rootdir: the file's own directory is."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        scenario = self._scenario_in(tmp_path / "a" / "b")
        monkeypatch.chdir(tmp_path.anchor)
        assert resolve_root_path(scenario) == tmp_path / "a" / "b"

    def test_on_another_drive_than_the_current_directory_the_file_parent(self, tmp_path, monkeypatch):
        """On Windows a path on another drive than the current directory has no
        common ancestor with it, and pytest keeps the current directory as its
        rootdir then, which holds none of the paths (a CI runner's checkout on
        D:, its temporary directory on C:). The paths' own is taken instead, as
        for a common ancestor that is the root of the file system."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        scenario = self._scenario_in(tmp_path / "a" / "b")

        def on_other_drives(paths):
            raise ValueError("Paths don't have the same drive")

        monkeypatch.setattr(discovery.os.path, "commonpath", on_other_drives)
        assert resolve_root_path(scenario) == tmp_path / "a" / "b"

    def test_bare_marker_used_when_no_pytest_config_anywhere(self, tmp_path):
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "solo"\n')
        assert resolve_root_path(self._scenario_in(tmp_path)) == tmp_path

    def test_ref_above_scenario_dir_resolves_within_project_root(self, tmp_path, monkeypatch):
        """A $ref reaching above the scenario's own tree but inside the
        project resolves by default, run from the project's directory, as
        pytest collection accepts it."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        (tmp_path / "shared").mkdir()
        (tmp_path / "shared" / "common.json").write_text(json.dumps({"url": "http://server/x", "method": "GET"}))
        suite = tmp_path / "tests" / "api"
        suite.mkdir(parents=True)
        monkeypatch.chdir(tmp_path)

        result = validate_scenario(_write(suite, [_stage(request={"$ref": "../../shared/common.json"})]))

        assert result.diagnostics == []

    @pytest.mark.parametrize(
        ("filename", "content"),
        [
            ("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'),
            ("pyproject.toml", '[tool.pytest]\ntestpaths = ["tests"]\n'),
            # pytest.ini and pytest.toml count unconditionally — they exist
            # only for pytest, so they need no section to prove intent.
            ("pytest.ini", "[pytest]\n"),
            ("pytest.ini", ""),
            (".pytest.ini", ""),
            ("pytest.toml", "[pytest]\n"),
            ("pytest.toml", ""),
            (".pytest.toml", ""),
            ("tox.ini", "[pytest]\ntestpaths = tests\n"),
            ("setup.cfg", "[tool:pytest]\ntestpaths = tests\n"),
        ],
        ids=[
            "pyproject.toml",
            "pyproject.toml-native",
            "pytest.ini",
            "pytest.ini-empty",
            ".pytest.ini",
            "pytest.toml",
            "pytest.toml-empty",
            ".pytest.toml",
            "tox.ini",
            "setup.cfg",
        ],
    )
    def test_pytest_config_beats_a_nearer_bare_marker(self, tmp_path, filename, content):
        """A sub-package's plain pyproject.toml is not a pytest rootdir.
        Preferring it would shrink the CLI's root below pytest's, so `validate`
        would reject $ref targets that collection resolves fine — for every
        file pytest accepts as a configuration file, not just pyproject.toml."""
        (tmp_path / filename).write_text(content)
        package = tmp_path / "packages" / "api"
        package.mkdir(parents=True)
        (package / "pyproject.toml").write_text('[project]\nname = "api"\n')

        assert resolve_root_path(self._scenario_in(package)) == tmp_path

    @pytest.mark.parametrize(
        ("filename", "content"),
        [
            ("tox.ini", "[tox]\nenvlist = py313\n"),
            ("setup.cfg", "[metadata]\nname = api\n"),
            ("tox.ini", "this is not ini syntax at all\x00"),
            ("pyproject.toml", "this is not [ valid toml"),
        ],
        ids=["tox-without-pytest-section", "setup.cfg-without-pytest-section", "unparseable-ini", "unparseable-toml"],
    )
    def test_shared_inifile_without_a_pytest_section_is_not_a_rootdir(self, tmp_path, filename, content):
        """pyproject.toml, tox.ini and setup.cfg belong to other tools too.
        Treating one as a pytest rootdir on sight — or crashing on a file the
        parser cannot read — would move the root for projects that never
        configured pytest there, so all of it degrades to the bare-marker
        fallback."""
        (tmp_path / filename).write_text(content)
        package = tmp_path / "packages" / "api"
        package.mkdir(parents=True)
        (package / "pyproject.toml").write_text('[project]\nname = "api"\n')

        assert resolve_root_path(self._scenario_in(package)) == package

    def test_a_file_outside_the_runs_root_has_its_own(self, tmp_path, monkeypatch):
        """Files of two projects in one run (a pre-commit hook passing the
        changed files of a monorepo): pytest's rootdir for the run is the
        first project's, which holds none of the second's files, so every
        reference of theirs would fail. A file the run's root does not hold
        gets the root pytest gives it alone, its own project's."""
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            (tmp_path / name / "pyproject.toml").write_text(f'[project]\nname = "{name}"\n')
            (tmp_path / name / "common.json").write_text(json.dumps({"url": "http://server/x"}))
            (tmp_path / name / "sub").mkdir()
            _write(tmp_path / name / "sub", [_stage(request={"$include": "../common.json"})])
        monkeypatch.chdir(tmp_path)

        results = validate_paths([Path("a/sub/test_x.http.json"), Path("b/sub/test_x.http.json")])

        assert [result.diagnostics for _, result in results] == [[], []]

    @pytest.mark.parametrize(
        "content",
        ["this is not [ valid toml", '[tool.pytest]\nx = 1\n[tool.pytest.ini_options]\ny = "2"\n'],
        ids=["unparseable", "both-tables"],
    )
    def test_a_pyproject_pytest_would_refuse_is_still_a_bare_marker(self, tmp_path, monkeypatch, content):
        """Passed over as one holding no pytest configuration is: its
        directory is still the root when nothing else sets one, as 0.16.0
        had it, not narrowed to the current directory."""
        (tmp_path / "pyproject.toml").write_text(content)
        scenario = self._scenario_in(tmp_path / "tests" / "api")
        monkeypatch.chdir(tmp_path / "tests" / "api")
        assert resolve_root_path(scenario) == tmp_path

    def test_files_of_one_run_share_its_root(self, tmp_path, monkeypatch):
        """`validate a b` holds both files to the rootdir `pytest a b` has,
        the common ancestor here, where a root for each file alone was its
        own directory, and a reference to a file beside the two failed."""
        _skip_if_ancestors_set_a_rootdir(tmp_path)
        (tmp_path / "shared.json").write_text(json.dumps({"url": "http://server/x"}))
        for name in ("a", "b"):
            (tmp_path / name).mkdir()
            _write(tmp_path / name, [_stage(request={"$include": "../shared.json"})])
        monkeypatch.chdir(tmp_path.anchor)

        results = validate_paths([tmp_path / "a", tmp_path / "b"])

        assert [result.diagnostics for _, result in results] == [[], []]


class TestDiagnosticRegistry:
    """README promises stable HTTPCHAINxxx codes: the docs page, SEVERITY and
    DiagnosticCode must not drift apart in any direction."""

    def test_every_code_declares_a_severity(self):
        """`diag()` looks the severity up by code, so a newly appended code must
        fail here rather than at its first call site."""
        assert set(SEVERITY) == set(DiagnosticCode)

    def test_docs_table_matches_registry(self):
        documented = dict(re.findall(r"^\| `(HTTPCHAIN\d{3})` \| (\w+) \|", DOCS_PAGE.read_text(encoding="utf-8"), re.MULTILINE))
        assert documented == {str(code): SEVERITY[code] for code in DiagnosticCode}

    def test_docs_mention_only_known_codes(self):
        assert set(re.findall(r"HTTPCHAIN\d{3}", DOCS_PAGE.read_text(encoding="utf-8"))) <= {str(code) for code in DiagnosticCode}

    def test_deep_findings_are_warnings(self):
        """The docs page's promise: deep validation never fails a scenario."""
        deep = (C.REFERENCED_FILE_NOT_FOUND, C.SCHEMA_FILE_INVALID, C.IMPORT_FAILED, C.UNKNOWN_ARG, C.MISSING_ARG, C.ADAPTER_INVALID)
        assert {SEVERITY[code] for code in deep} == {"warning"}


class TestAdapterMethodProblems:
    """How `validate --deep` judges one adapter method (HTTPCHAIN046), for
    the declarations no fixture adapter uses."""

    def test_an_attribute_that_is_no_method(self):
        assert _method_problem(type("A", (), {"close": 3}), "close", ()) == "has a close that is no method (int)"

    def test_a_callable_object_binds_no_instance(self):
        class Callable:
            def __call__(self, timeout):
                return None

        assert _method_problem(type("A", (), {"receive": Callable()}), "receive", ("timeout",)) is None
        assert "cannot be called as close()" in str(_method_problem(type("A", (), {"close": Callable()}), "close", ()))
