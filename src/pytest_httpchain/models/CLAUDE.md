# pytest_httpchain.models

Pydantic models for pytest-httpchain HTTP test scenarios.

## Purpose

This subpackage provides strongly-typed Pydantic models for defining HTTP test scenarios, including:
- Request/response structure validation
- Multiple body types (JSON, XML, Form, GraphQL, etc.)
- Variable substitutions and user functions
- Response verification and data extraction
- Test parameterization and parallel execution

## Public API

`parametrize_values_contain_template(parametrize)` — True when any parametrize
VALUE (not `ids`) contains a `{{ }}` template. Single source of truth shared by
the factory (decides whether scenario substitutions must resolve at collection
time) and the validator (reports that as the `HTTPCHAIN025` info diagnostic).

`is_relative_url(url)` — True when a URL has no scheme, i.e. it is a relative
reference that the scenario's `client.base_url` completes. Shared by the
request-URL type (`HttpUrlReferenceStr`, which checks an absolute and a relative
URL differently), the request builder (fails a stage whose rendered URL is
relative without a base_url) and the validator (`HTTPCHAIN034`).

`is_status_class(value)` — True for a status class (`"2xx"`), the pattern the
`StatusClass` type validates. `verify.status` holds codes, classes (kept
lowercase), a list of them, or template text a template rendered to, which the
field's template branch accepts; `response_steps` tells them apart with it and
refuses the last.

`regex_group(pattern, group)` — the group of a compiled pattern a `save.regex`
entry saves: `group` when set, else group 1 when the pattern has groups and the
whole match (0) when it has none; a ValueError names a group the pattern does
not have. Shared by `RegexCapture`, which checks a literal pattern's group at
load (a pattern or group holding a template is checked once rendered), and
`response_steps.process_save`, which checks the pattern a template rendered to
template text, so both refuse the same groups in the same words.

`without_template_hints(errors, *, rendered=False)` (`validation_errors`) — a
`ValidationError`'s errors less each template branch's "Must contain at least
one template expression" (`types.NO_TEMPLATE`) where another member of the
same union refused the value. A field that takes a literal or a template
(`GraphQLQuery | PartialTemplateStr`, ...) otherwise reports a literal it
refuses twice, and the hint invites templating it, which escapes the check.
Keyed on pydantic's error structure: a template branch is told by its member
tag, last in its location (built from `validate_partial_template_str`'s and
`validate_unquoted_partial_template_str`'s names), so the field is the
location before it, and another error there plus one element is a member of
the same union, never a sibling field (whose location shares only the
parent) and never a dict entry's `[key]`. As the scenario loads, only a
member that refused the value itself counts (a `value_error`, or pydantic's
check of a URL's text), and the hint is kept where it helps: beside a type
refusal (a string where an object goes may have been meant as a template),
where the template branch's complaint is another (an empty `{{ }}`), and
where the value holds a `{{` no escape covers and no template reads (an
unclosed `{{ id }`, read off the engine's `TEMPLATE_PATTERN` tokens: an
escaped `\{{` is text). `rendered` judges a value a template rendered: its
text is final and the author wrote a template there, so the hint goes beside
any other member's error, a type refusal included, whatever braces the text
holds. The loader (`HTTPCHAIN000`) applies it as the scenario loads. The
rendered validators, `validate_rendered` (with which the factory also
re-validates a template-form parametrize step's rendered values),
`validate_rendered_verify`, `validate_rendered_scenario_auth` and
`validate_rendered_expectations`, raise their error as `reported(e,
hide_input=..., rendered=True)` leaves it, rebuilt with
`validation_error(title, errors, hide_input=...)` only when an error goes,
hiding the input as the outermost validator does (`hide_input_in_errors`,
which a rebuilt error does not inherit). `validation_error` also rebuilds
every report of a rendered model (`rendering._refused`).

`model_at(model, loc)` (`validation_errors`) — the model an error's location
leads to, found by walking the model's core schema; None where a union leaves
several or the location leads to no model. The loader reads an unknown key
against that model's fields, for the field it misspells.

A JMESPath literal's refusal (`types._invalid_jmespath`) carries the first
line of jmespath's own parse error where the text is the scenario's own: what
the parser says and the token it quotes are each cut at 200 characters
(`types._cut`, the bound `failure_text._SHOWN_MAX` has, kept local since models
import no plugin module), the column between them kept. An
expression a template rendered gets the bare `Invalid JMESPath expression`:
the parser's reason quotes the token it stopped at, which is then a value's
text.

`parse_schema_file_ref(ref)` — a `verify.body.schema` file reference taken
apart (`SchemaFileRef`): the file path and, after the first `#`, an RFC 6901
JSON pointer in URI fragment form (percent-decoded, then split at `/`, then
`~1`/`~0` unescaped), or a ValueError for a URI (`http:`, `https:`, `file:`,
or a scheme with `//`: remote schemas are never fetched; any other colon is the
path's) or a fragment that is not a pointer. Shared by `SchemaFileRefStr`,
the field's type, which keeps the reference as written (a `Path` would fold the
pointer's `//` and trailing `/`, both meaningful), `body_schema`, which reads
the file and follows the pointer at runtime, and `validate --deep`, so all
three take a reference apart the same way.

## URL types

URLs are validated but passed to httpx as written, never normalized:
`HttpUrlReferenceStr` (a request URL: absolute http(s), or relative),
`BaseUrlStr` (`client.base_url`: absolute, no query or fragment) and
`ProxyUrlStr` (`client.proxy`: http, https, socks5 or socks5h). Each refuses a
string containing a `{{ }}` so the `PartialTemplateStr` branch beside it takes
it, and refuses what httpx would send differently from what is written.

`BaseUrlStr` and `ProxyUrlStr` never quote the URL they refuse, and their
template branch is `UnquotedPartialTemplateStr`, which does not either: the
userinfo is credentials, usually rendered from the environment when the
scenario initializes. `ClientConfig` sets `hide_input_in_errors` for the same
reason, which keeps pydantic's `input_value` out of its errors.

Only the outermost validator's `hide_input_in_errors` counts, so it sits on
each one the carrier validates on its own once rendered and that can carry a
credential: `ClientConfig`, `Request` (a request's auth and headers),
`ConnectionStep`, the adapter behind `validate_rendered_scenario_auth` (a
scenario's `auth`), and those whose template as readily renders what the chain
saved (`_RENDERED_BLOCK`): `SSLConfig`, `ParallelConfigBase`, `RetryConfig`,
`Verify` and the save members `JMESPathSave`, `RegexSave` and
`UserFunctionsSave`. `SubstitutionsSave` is not validated again, so it has
none. Above the report of a save, a verify step, `parallel`, `retry` and `ssl`
the carrier names each template whose value is refused, as declared
(`rendering._refused`).

`hide_input_in_errors` keeps out only pydantic's `input_value`, not a
validator's own message. Once rendered, `rendering._refused` puts a fixed
sentence in place of that, unless the validator raised it as `UnquotedRefusal`
(`types`), which says that it quotes nothing of the value beyond true or false,
a kind or a count. A new validator needs nothing to be safe: raise
`UnquotedRefusal` only where the words hold nothing of the value and help once
rendered. Text a message quotes other than by its repr goes through
`_printable`: pydantic cannot encode a lone surrogate, and the
`UnicodeEncodeError` is no validation error.

A whole `auth` written as one template renders a
token as readily as a function name (`"auth": "{{ token }}"`), and the name's
validators quote what they refuse, so both auth unions refuse a string that is
neither a `module:function` name nor a template ahead of their members, in one
unquoted message (`_refuse_auth_string_unquoted`). A rendered string that is a
valid name passes, and basic credentials written as one (`"user:password"`)
are: the model cannot tell them apart, so `request_builder.build_auth`, given
the auth as declared, does not quote a user function name a template rendered
when importing or calling it fails (`userfunc.import_function(quoted=False)`).

## Common Patterns

### Discriminated Unions
Body types, substitutions, and save types use Pydantic discriminators based on field presence for automatic type detection.

`auth` does too: a string is a user function's `module:function` name, an object is told by its key (`name` for a user function with kwargs, `basic`, `digest` or `bearer` for a built-in), and several keys are resolved as everywhere (the first by name wins, the rest are its extras). `_create_discriminator`'s `extra` tells a `str` by the `module:function` tag, and its `value_to_tag` maps `False` (by identity: not `0`, not `true`) to the `false` tag, which only a request's union (`RequestAuth`) has; a scenario's (`ScenarioAuth`) refuses `false` ahead of it with a message saying where it belongs. A member that is no class (`Literal[False]`) has its tag in `value_to_tag`, or building the discriminator fails as the module imports.

A union told by key writes its members once, as a plain union of tagged models (`_RequestBodyMember`: `Annotated[JsonBody, Tag("json")] | ...`) that the discriminated union is built from: `_create_discriminator` reads from their `Tag` metadata the tag a model instance is told by its class, so no map beside the union repeats the pairs. Unions that share members are built from one plain union, as a discriminated union cannot take another one as a member: `Auth` from `_AuthMember`, `RequestAuth` from `_RequestAuthMember` (`_AuthMember` and `false`), and both multipart-file unions from `_FileMember` (the second adding the list form).

`TOLD_BY_A_KEY` lists the body and parameter models whose union tag is also the name of one of their fields, so that `rendering._declared_at` does not read the tag in an error's location as that field. Within a JSON value pydantic puts the tag `dict` ahead of each object's key; the models with a field that is one (`JsonBody`, `JMESPathMatcher`) are named in `_declared_at`, and a new one is added there. The sweep in `tests/unit/test_rendering.py` (`BLOCKS`) has keys named as tags, which shows a misreading.

A scenario's `auth` is rendered on its own, not as part of `Scenario`, so the carrier re-validates it with `validate_rendered_scenario_auth` against the whole union: declared as one template, it is a `UserFunctionName` until it renders, and may render any member (`"{{ creds }}"` a built-in). A request's is re-validated as part of `Request`, so it gets the union anyway.

`verify.jmespath` values are told apart by type, not by key (`_jmespath_expectation_tag`): an object is always a `JMESPathMatcher`, whatever its keys, so a literal object meant for equality fails with a hint to put it under `eq` instead of being compared; anything else is a value compared by JSON equality. The hint comes alone for a key no matcher has, and beside the matcher's own errors for an object whose keys are all a matcher's (`{"type": "admin"}`): `_object_is_a_matcher` is a wrap validator defined after `_checks_something`, so it sees that check's errors too (pydantic applies a model's validators in definition order, each around the last). A matcher key counts as set by `model_fields_set`, not by being non-None: `eq`, `ne`, `contains` and `not_contains` take `null` as an operand (`JMESPathMatcher.NULL_OPERANDS`), and the other keys refuse an explicit `null`. The carrier's rendered-away guard still refuses a template there that renders to None, with a message saying to write `null` instead.

What was declared decides the kind once rendered, not what a template rendered to: re-validation alone would read an object a value's template rendered (`"meta": "{{ saved }}"`) as a matcher, and one whose keys happen to be a matcher's (`{"type": "object"}`) would be checked as that matcher. So the carrier's renderer re-validates a rendered `Verify` (`rendering._validated_verify`) with `validate_rendered_verify(declared, value)`, which wraps each expectation declared as a value in `_DeclaredValue` (the discriminator tags it a value, the value branch unwraps it) and passes the `RENDERED` validation context, under which the matcher skips its authoring hint: a matcher declared as one can only fail by a rendered operand. A matcher is therefore never rendered whole from one template, unlike a header matcher.

A `save.regex` entry is told apart by type too (`_regex_entry_tag`): an object is a `RegexCapture`, anything else a pattern. Unlike a `verify.jmespath` value, a pattern written as one template that renders an object is a capture then, as a header matcher can be rendered whole: an object where a pattern goes can mean nothing else, and `rendering._rendered_whole_away` covers its fields.

A multipart file (a `body.files` or `body.multipart.files` entry, `FileEntries`) is told apart by type as well (`_file_entry_tag`): an object is a `FileSpec`, a list several files sent under one name, anything else a path. A template renders any of them, a list of file objects included, whose fields `rendering._rendered_whole_away` checks item by item. A null is refused ahead of the union (`_refuse_null_file`), which would otherwise refuse it twice, as a path and as template text. A `FileSpec` sets exactly one of `path`, `content` and `base64`, counted by value (an explicit null is not set), as a `HeaderMatcher` counts its checks; `rendering._rendered_whole_away` agrees (`_none_is_not_set`), so a file object a template rendered with a null source is sent as the same object written out. A `body.multipart.fields` value (`MultipartFieldValue`) is one validator, not a union of strict types, so a value none would take is refused in one sentence rather than one per member.

### Strict Validation
All models derive from `StrictModel` (`extra="forbid"` + a before-validator): unknown keys are rejected, so typos fail at validation instead of silently changing behavior. The one exception is `"$schema"` (editor metadata), which `StrictModel` drops from any dict a model consumes; `"$schema"` inside plain dict *values* (e.g. an inline response-body JSON Schema) is preserved.

### Input normalization
Substitutions, Responses, and Stages accept either a list OR a name-keyed mapping. `normalize_list_input` flattens a dict's values into a list (list values are extended in, scalars are appended); it is exported because `scoping` indexes raw-JSON entries positionally against the validated models and must flatten them identically. `_normalize_stages_input` turns a dict into a list where each KEY overrides/becomes the stage's `name` field.

### Namespace conversion
`VarsSubstitution.vars` values are converted dict->`VarsNamespace` at every depth (`convert_dict_to_namespace`), a `SimpleNamespace` subclass, so templates read a `vars` object by attribute (`{{ var.attr }}`) and as a mapping, as a dict saved from a response is read: `{{ var['Content-Type'] }}`, `in`, `len()`, iteration over the keys, `keys()`/`values()`/`items()`/`get()`. Its methods read the instance's dict, never an attribute: a key named like a method (`items`) is data by subscript, and by attribute too, where it shadows the method (`var.items()` calls the data; so do `dict(var)` and `{**var}` for a key named `keys`, which they call). Its repr is SimpleNamespace's text, `namespace(...)`, written by `_namespace_repr` with an explicit stack over namespaces and the plain lists, tuples and dicts between them, so an object nested as deep as the loader accepts interpolates into text as the C repr wrote it (a recursive Python repr spent three frames a level and overflowed). `_walk` rebuilds a namespace as its own type, and the carrier builds the `response` metadata as one. It is registered as a `collections.abc.Mapping`, which pydantic's lax `list` refuses: iterable over its keys, one rendered where a list goes (a parameter's values) was otherwise validated as that list; where an object goes, pydantic takes it as a dict, shallowly. Every conversion below takes it as the SimpleNamespace it is. `JsonBody.json` and GraphQL `variables` convert `SimpleNamespace`->dict for JSON serialization (`NamespaceOrDict`), and so do `ResponseBody.schema` (a schema is plain JSON), each `Verify.headers` value (a namespace there is a `HeaderMatcher`), each `save.regex` entry (a `RegexCapture`, likewise), each multipart files entry (a `FileSpec`, or a list of them; each item of a list converts its own too, since a tuple a template renders is taken as the list and the conversion walks lists only), each `Verify.jmespath` value (a namespace there is the object it stands for: a `JMESPathMatcher` as it stands, the value to compare with when a template rendered it where a value was declared, see `validate_rendered_verify`) and a `JMESPathMatcher`'s JSON operands: a whole-value template over `vars` renders a namespace, which walk()'s re-validation would otherwise refuse. The headers, jmespath, regex and files conversions wrap their field's whole union, so its member tags in pydantic's error locations stay as they were. So does `auth`, but only for a namespace at its top (`"auth": "{{ creds }}"`), which it converts all the way down, a user function's kwargs included, as the object was written; inside an auth written as an object a namespace is one rendered value, which a user function's kwargs hand on as it is and a built-in's credentials take as the object. `CombinationsParameter.combinations` converts the `SimpleNamespace` items of any sequence pydantic takes as its list (a rendered tuple too) to dicts, one level only: a template over `vars` renders the combinations as namespaces, which stand for the dicts, while the values inside keep their attribute access. Stage `parametrize` (factory) and `parallel.foreach` (carrier) both get it from re-validating the rendered value.

### Two-phase validation
Models validate twice. First with `{{ }}` template strings treated as opaque (`TemplateExpression` / `PartialTemplateStr` / `Any`), then again after the templates engine renders them at runtime, just before consumption — so the rendered concrete value is validated against the real type.

A GraphQL query holding templates is the exception: as it loads, its stand-in (`types._graphql_stand_in`) is held to the rules of a query written out, where it parses — by the query field's `validate_templated_graphql_query` (the query's rules, one error at `query`) and `GraphQL`'s model validator through `check_templated_graphql_operation` (the `operation_name` rules, written-out name or none, skipped where an operation's name holds a template). The stand-in writes each template (`find_templates`) as a name of its own, `<marker><n><marker>` with a marker the query does not hold, renders the escapes as `as_rendered` does, and fills each empty `{}` with a `<marker>: <marker>` field counted empty, so that every supported graphql-core parses it alike. A template is taken to render a name, a value or a string's text, what its stand-in name parses as, so an error of the stand-in is one the rendered query cannot escape. A stand-in that does not parse tells nothing and is let through, whatever made it no GraphQL: a template rendering structure, or a syntax error of the query's own text (type-system syntax only graphql-core 3.3 parses is a syntax error to 3.2, so judged by 3.3 alone); so is a stand-in nested past the limit (3.2.14 and 3.3.2 do not parse one). Not in the `RENDERED` context: rendered text is final.

The second validation passes the `RENDERED` context (`validate_rendered(model, value)`, and `validate_rendered_verify` / `validate_rendered_scenario_auth`): the text is final then, so what only the scenario's own text means is not read in it. That is the matcher's authoring hint, and the template escape (`\{{`, see the templates package's Literal braces). A string holding only an escaped `\{{` is no template, so a template type (`PartialTemplateStr`, `TemplateExpression*`) refuses it and a literal type takes it, judged as the text it renders to (`as_rendered`: `validate_graphql_query`, `create_string_validator`'s JMESPath, regex, XML and base64 checks, the request URL, a regex capture's group) and kept as written, for the carrier's one rendering to unescape. A value a template rendered (`RENDERED`) is judged as it is. A path field (`SerializablePath`) keeps text rendering changes, a template or an escape, as written (`_path_or_text`), and is a `Path` once its text is final: as written, or as rendered. Where the field's union has a template branch too (`SerializablePath | PartialTemplateStr`: a `binary` body, a `files` or multipart entry, a `FileSpec.path`, `ssl.cert`), rendered text that still holds a template's syntax (braces an escape left, `data/{{name}}.bin`, or a value's) is valid in both branches, and pydantic's smart union keeps the `str`, the input's own type: so a rendered path is a `Path` or a `str`, and the code reading one takes either (`utils.resolve_scenario_path`, `Path(spec.path).name`), never `isinstance(..., Path)`. `ssl.verify` has no such branch, so it is always a `Path`. A `Path` dumps to its text, which the carrier renders, so a `Path` holding a `{{` an escape was removed from would be rendered a second time, as a template, and on Windows a `Path` folds `a/\{{x}}` into `a\{{x}}`, whose separator then escapes the braces. `client.base_url`, `client.proxy` and a `body.schema` file reference refuse a backslash before `{{` in the scenario's text (`refuse_escaped_braces`): rendered, it would leave literal braces, which the checks of a rendered value there (`request_builder._client_url`, `response_steps._verify_body_schema`) take for a template that rendered to template text.

### Stage kinds
A stage is exactly one kind: an HTTP `request`, or a `connection` step (`ConnectionStep`) on one of the scenario's `connections` (`ConnectionConfig`: a protocol adapter named `module:Class` by the user-function grammar, `AdapterImportName`, and its constructor `params`, keyed by `KeywordArgName`, which allows soft keywords, as a user function's `kwargs` are keyed: keyword arguments, never template variables). `Stage._one_kind` counts the kinds by value, as `FileSpec._one_source` counts its sources: a kind left null is not set, so a stage dumped whole (`model_dump()` writes the kind it is not as None) validates again as the stage it was. The schema says the same: each field keeps its null branch, as every optional field has one, and each `oneOf` branch is a kind that is set and not null (`_is_the_kind`), so the model and an editor agree on every stage. A connection step's `open`/`drain`/`close` are plain booleans, never templated: the validator reasons about a connection's lifecycle from them. `ConnectionExpect.match` is told apart by type: a string is a static JMESPath expression (`MatchExpression`, which refuses any `{{`: it is never rendered), an object is `verify.jmespath`-style expectations, whose values are rendered. `send` (`ConnectionMessage`) is an object of JSON values or bytes at any depth, as `_allow_nested_bytes` admits them, or a template rendering one; `ConnectionStep` hides its input in errors, since the carrier re-validates the rendered `send`.
