from collections import ChainMap

import httpx
import pytest

import pytest_httpchain.templates.substitution as substitution_module
from pytest_httpchain.errors import StageExecutionError
from pytest_httpchain.models import FunctionsSubstitution, UserFunctionKwargs, UserFunctionName, VarsNamespace, VarsSubstitution
from pytest_httpchain.templates import TemplatesError
from pytest_httpchain.utils import (
    describe_exception,
    exception_text,
    make_marker,
    parse_marker,
    path_segment,
    process_substitutions,
    request_content,
    seconds_text,
    xdist_group_names,
)
from tests.unit.helpers import RecordingLayer, strict_markers

# The functions these tests import live in a module of their own; see its
# docstring for why they are not defined here.
HELPERS = "tests.unit.utils_test_helpers"


class TestProcessSubstitutions:
    @pytest.mark.parametrize(
        ("substitutions", "expected"),
        [
            pytest.param([], {}, id="empty"),
            pytest.param([VarsSubstitution(vars={"name": "Alice", "items": [1, 2, 3]})], {"name": "Alice", "items": [1, 2, 3]}, id="literals"),
            pytest.param(
                [VarsSubstitution(vars={"first": 1}), VarsSubstitution(vars={"second": "{{ first + 1 }}"}), VarsSubstitution(vars={"third": "{{ second + 1 }}"})],
                {"first": 1, "second": 2, "third": 3},
                id="later-steps-see-earlier",
            ),
            pytest.param([VarsSubstitution(vars={"key": "first"}), VarsSubstitution(vars={"key": "second"})], {"key": "second"}, id="later-step-overrides"),
            # A value with nothing but an escape is rendered too: only rendering
            # removes it. What an earlier value rendered to is final: `echo`
            # gets `first`'s backslash, not another pass.
            pytest.param(
                [VarsSubstitution(vars={"text": r"\{{name}}", "obj": {"t": r"\{{name}}"}, "first": r"\\\{{name}}"}), VarsSubstitution(vars={"echo": "{{ first }}"})],
                {"text": "{{name}}", "obj": VarsNamespace(t="{{name}}"), "first": r"\{{name}}", "echo": r"\{{name}}"},
                id="escapes",
            ),
        ],
    )
    def test_vars_steps(self, substitutions, expected):
        assert process_substitutions(substitutions) == expected

    def test_step_sees_prior_steps_over_context(self):
        """Each step reads the incoming context through the names seeded so far,
        which shadow it; what comes back is a plain dict of only this call's own
        names, whatever the layering underneath."""
        context = {"name": "outer", "other": "kept"}
        substitutions = [
            VarsSubstitution(vars={"name": "inner"}),
            VarsSubstitution(vars={"echo": "{{ name }}", "passthrough": "{{ other }}"}),
        ]
        result = process_substitutions(substitutions, context)

        assert type(result) is dict
        assert result == {"name": "inner", "echo": "inner", "passthrough": "kept"}

    def test_layered_context_is_read_layer_by_layer(self):
        """The runtime's context is a ChainMap of a layer per passed stage.
        Each step's snapshot of it takes the layers as they are, the first to
        hold a name winning: copied as a mapping, every name was looked up in
        each layer above the one holding it, once per step."""
        missed: list[str] = []
        context = ChainMap(RecordingLayer(missed, name="top"), ChainMap(RecordingLayer(missed, name="shadowed", other="kept"), RecordingLayer(missed, base=1)))
        substitutions = [
            VarsSubstitution(vars={"echo": "{{ name }}"}),
            FunctionsSubstitution(functions={"add": UserFunctionName("{{ module }}:add_numbers")}),
            VarsSubstitution(vars={"seen": "{{ [echo, other, base] }}"}),
        ]
        result = process_substitutions(substitutions, ChainMap({"module": HELPERS}, context))

        assert (result["echo"], result["seen"], result["add"](1, 2)) == ("top", ["top", "kept", 1], 3)
        assert missed == []

    def test_step_does_not_see_its_own_names(self):
        """A step sees PRIOR steps only — the boundary `scoping` validates
        against, which a single mutating context layer would erase."""
        with pytest.raises(TemplatesError, match="Undefined variable"):
            process_substitutions([VarsSubstitution(vars={"first": 1, "second": "{{ first + 1 }}"})])

    def test_vars_step_builds_one_evaluator(self, monkeypatch):
        """A vars step renders all its values through one evaluator. Walking
        each value on its own built one per value, and each build is a full
        pass over the context. The evaluator is built at the step's first
        template, so a step without templates builds none. Each build sees the
        context as it stood before the step, so `plain`, seeded before that
        first template, is not in it. A template-free value is stored as it
        is, even once the step's evaluator exists."""
        contexts: list[list[str]] = []
        build = substitution_module._build_evaluator

        def counting_build(context):
            contexts.append(sorted(context))
            return build(context)

        monkeypatch.setattr(substitution_module, "_build_evaluator", counting_build)
        substitutions = [
            VarsSubstitution(vars={"plain": 0, "a": "{{ x }}", "b": "{{ x + 1 }}", "c": ["{{ x + 2 }}"], "fixed": [1, 2]}),
            VarsSubstitution(vars={"literal": "no template", "number": 5}),
            VarsSubstitution(vars={"total": "{{ a + b + c[0] }}", "label": "a={{ a }}"}),
        ]
        result = process_substitutions(substitutions, {"x": 1})

        assert result == {"plain": 0, "a": 1, "b": 2, "c": [3], "fixed": [1, 2], "literal": "no template", "number": 5, "total": 6, "label": "a=1"}
        assert result["fixed"] is substitutions[0].vars["fixed"]
        assert contexts == [["x"], ["a", "b", "c", "fixed", "literal", "number", "plain", "x"]]

    @pytest.mark.parametrize(
        ("function", "args", "expected"),
        [
            pytest.param(UserFunctionName(f"{HELPERS}:add_numbers"), (3, 4), 7, id="name"),
            pytest.param(UserFunctionKwargs(name=UserFunctionName(f"{HELPERS}:func_with_args"), kwargs={"a": 1, "b": 2}), (), {"a": 1, "b": 2, "c": None}, id="declared-kwargs"),
            # The form the model advertises ('module.{{ submodule }}:fn'): it
            # resolves against the context at seed time, since nothing
            # downstream ever sees a context.
            pytest.param(UserFunctionName("{{ mod }}:add_numbers"), (3, 4), 7, id="templated-name"),
            pytest.param(
                UserFunctionKwargs(name=UserFunctionName("{{ mod }}:func_with_args"), kwargs={"a": 1, "b": 2}), (), {"a": 1, "b": 2, "c": None}, id="templated-name-with-kwargs"
            ),
            # Declared kwargs are passed through unrendered — the runtime half of
            # HTTPCHAIN030, which reports a template there as dead text.
            pytest.param(
                UserFunctionKwargs(name=UserFunctionName(f"{HELPERS}:func_with_args"), kwargs={"a": "{{ mod }}", "b": 2}),
                (),
                {"a": "{{ mod }}", "b": 2, "c": None},
                id="kwargs-not-rendered",
            ),
        ],
    )
    def test_functions_step_binds_a_callable(self, function, args, expected):
        result = process_substitutions([FunctionsSubstitution(functions={"fn": function})], {"mod": HELPERS})
        assert result["fn"](*args) == expected

    def test_templated_name_resolving_to_non_string_is_rejected(self):
        """A complete `{{ }}` import name preserves the value's type, so it can
        come back as something that is not a name at all. That must be a clean
        StageExecutionError naming the type, not a confusing failure deeper in
        the importer.
        """
        substitutions = [
            VarsSubstitution(vars={"ref": [1, 2]}),
            FunctionsSubstitution(functions={"my_func": UserFunctionName("{{ ref }}")}),
        ]
        with pytest.raises(StageExecutionError, match="must resolve to a string, got list"):
            process_substitutions(substitutions)


@pytest.mark.parametrize(
    ("mark_str", "expected"),
    [
        ("slow", ("slow", (), {})),
        ('skip(reason="flaky upstream")', ("skip", (), {"reason": "flaky upstream"})),
        ('xfail(True, reason="known")', ("xfail", (True,), {"reason": "known"})),
    ],
)
def test_make_marker(mark_str, expected):
    mark = make_marker(mark_str).mark
    assert (mark.name, mark.args, mark.kwargs) == expected


@pytest.mark.parametrize(
    ("mark_str", "error"),
    [
        ("foo.bar", ValueError),  # attribute access is not a marker expression
        ("skip(reason=some_name)", ValueError),  # only literal arguments
        # Unpacking is rejected either way; `**` used to be silently dropped,
        # turning a strict xfail into a non-strict one.
        ('skip(*["x"])', ValueError),
        ('xfail(**{"strict": True})', ValueError),
        ("skip(", SyntaxError),
    ],
)
def test_make_marker_rejects_non_literal_expressions(mark_str, error):
    with pytest.raises(error):
        make_marker(mark_str)


@pytest.mark.parametrize(
    ("mark_str", "argument"),
    [
        # A condition written as in Python, where a mark takes it as a string.
        pytest.param("skipif(sys.platform == 'win32', reason='posix only')", "sys.platform == 'win32'", id="condition"),
        pytest.param("skip(reason=some_name)", "some_name", id="keyword-value"),
        pytest.param('skip(*["x"])', '*["x"]', id="unpacked"),
        # As written: its quotes and its spacing, which Python's own
        # rendering of the expression would change.
        pytest.param('skipif(sys.platform=="win32", reason="posix only")', 'sys.platform=="win32"', id="as-written"),
    ],
)
def test_make_marker_names_the_argument_that_is_no_literal(mark_str, argument):
    """As the scenario wrote it. The error was ast.literal_eval's own, which
    names the node as Python prints it, `<ast.Compare object at 0x7f...>`: no
    word of the mark, and an address that made `validate` and a collection
    error read differently on every run."""
    with pytest.raises(ValueError) as excinfo:  # noqa: PT011 - the message is compared whole, below
        make_marker(mark_str)
    assert str(excinfo.value) == f"unsupported marker expression: {mark_str} ({argument} is no literal: a mark's arguments are literals, a condition written as a string)"


@pytest.mark.parametrize("mark_str", ["_config", "_markers", "__class__", "__doc__", "__dict__", "_config()", "__init__()"])
def test_make_marker_refuses_a_name_that_is_pytest_marks_own(mark_str, monkeypatch):
    """In pytest's words for a name it refuses to make a mark of (``_foo``).
    pytest.mark holds attributes of its own under such names, and a getattr
    gave one back in a mark's place: ``_config`` read as None, ``__class__``
    as a type, and ``__init__()`` ran, which reset the generator, so that
    strict markers were checked no more."""
    # Whatever a call does to the generator is undone after the test.
    monkeypatch.setattr(pytest.mark, "_config", pytest.mark._config)
    monkeypatch.setattr(pytest.mark, "_markers", pytest.mark._markers)
    with pytest.raises(AttributeError, match="^Marker name must NOT start with underscore$"):
        make_marker(mark_str)


@pytest.mark.parametrize(
    ("mark_str", "raised"),
    [
        ("skip(", SyntaxError),
        ("_foo", AttributeError),
        ('xfail(**{"strict": True})', ValueError),
    ],
)
def test_parse_marker_returns_what_parsing_raised(mark_str, raised):
    assert isinstance(parse_marker(mark_str), raised)


@pytest.mark.parametrize(
    ("mark_str", "refused"),
    [
        ("slwo", "'slwo' not found in `markers` configuration option"),
        ("parameterize('id', [1])", "Unknown 'parameterize' mark, did you mean 'parametrize'?"),
    ],
    ids=["unregistered-under-strict-markers", "misspelt-parametrize"],
)
def test_parse_marker_returns_what_pytest_refuses_a_mark_with(mark_str, refused):
    """Where pytest has a session's config (collection) it refuses these
    marks with Failed, which is no Exception: returned too, never raised."""
    with strict_markers():
        error = parse_marker(mark_str)
        registered = parse_marker("skip(reason='x')")
    assert isinstance(error, pytest.fail.Exception)
    assert str(error) == refused
    assert not isinstance(registered, BaseException)
    assert (registered.mark.name, registered.mark.kwargs) == ("skip", {"reason": "x"})


def test_xdist_group_names_reads_names_as_xdist_does():
    """First argument, else ``name``, else "default", as a string; other marks ignored."""
    marks = ["xdist_group('db')", "xdist_group(name='cache')", "xdist_group()", "xdist_group(7)", "slow", "skip(reason='db')"]
    assert xdist_group_names(make_marker(mark) for mark in marks) == {"db", "cache", "default", "7"}


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        pytest.param(httpx.Request("POST", "http://t/", content=b"body"), b"body", id="buffered"),
        # httpx builds a follow-up that keeps the method with stream= and never
        # reads it: a 307/308 re-sends the original's ByteStream, a redirected
        # GET its own empty one. Plain bytes, so they are recovered.
        pytest.param(httpx.Request("POST", "http://t/", stream=httpx.ByteStream(b"body")), b"body", id="redirect-replayed-body"),
        pytest.param(httpx.Request("GET", "http://t/", stream=httpx.ByteStream(b"")), b"", id="redirect-empty-body"),
        # No other stream is iterated again: an iterator may be spent, and a
        # multipart body is not told apart from a file-backed one, even when it
        # is built from bytes, as the plugin builds it.
        pytest.param(httpx.Request("POST", "http://t/", content=iter([b"chunk"])), None, id="iterator-stream"),
        pytest.param(httpx.Request("POST", "http://t/", files={"f": ("f.txt", b"x")}), None, id="multipart-stream"),
    ],
)
def test_request_content(request_, expected):
    assert request_content(request_) == expected


@pytest.mark.parametrize(
    ("key", "segment"),
    [
        pytest.param(0, "[0]", id="index"),
        pytest.param("status", ".status", id="name"),
        pytest.param("X-Custom-Header", ".X-Custom-Header", id="header-name"),
        # A JMESPath expression as a key: dotted, it would read as two steps.
        pytest.param("data.id", '["data.id"]', id="dotted"),
        pytest.param("items[0]", '["items[0]"]', id="brackets"),
        pytest.param('a"b', '["a\\"b"]', id="quote"),
    ],
)
def test_path_segment(key, segment):
    assert path_segment(key) == segment


class _Unprintable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no text")


@pytest.mark.parametrize(
    ("error", "described"),
    [
        (ValueError("bad frame"), "ValueError: bad frame"),
        # One without a message is its type alone, not "EOFError: ".
        (EOFError(), "EOFError"),
        (_Unprintable(), "_Unprintable: <exception str() failed>"),
    ],
    ids=["message", "no-message", "str-raises"],
)
def test_describe_exception(error, described):
    """One description of an exception user code raised, for the carrier's
    exits and a connection's adapter alike."""
    assert describe_exception(error) == described


@pytest.mark.parametrize(
    ("error", "text"),
    [
        (ValueError("bad frame"), "bad frame"),
        (EOFError(), ""),
        (_Unprintable(), "<exception str() failed>"),
    ],
    ids=["message", "no-message", "str-raises"],
)
def test_exception_text(error, text):
    """An exception's text, a placeholder where its str() raises: the
    message `describe_exception` shows, and a closed connection's detail."""
    assert exception_text(error) == text


@pytest.mark.parametrize(
    ("seconds", "written"),
    [
        pytest.param(30, "30", id="whole"),
        # What the models make of a whole number.
        pytest.param(30.0, "30", id="whole-float"),
        pytest.param(0.25, "0.25", id="fraction"),
        pytest.param(0.00001, "1e-05", id="python-s-own-form-of-a-small-one"),
        # Six digits were all ``:g`` wrote: 1e+06, 100000 and 0.123457.
        pytest.param(1000000, "1000000", id="a-million"),
        pytest.param(1000000.0, "1000000", id="a-million-as-a-float"),
        pytest.param(100000.5, "100000.5", id="seven-digits"),
        pytest.param(0.1234567, "0.1234567", id="seven-decimals"),
        # From 1e16 up Python writes a float by its exponent, the shortest
        # text that reads back as it. The float's own digits are not the
        # scenario's number: those of 1e23 are 99999999999999991611392.
        pytest.param(9999999999999998.0, "9999999999999998", id="the-last-in-digits"),
        pytest.param(1e16, "1e+16", id="ten-to-the-sixteenth"),
        pytest.param(1e23, "1e+23", id="a-power-of-ten-meant-as-for-ever"),
    ],
)
def test_seconds_are_written_as_the_scenario_writes_them(seconds, written):
    """The seconds of a timeout, as a failure or a report section quotes
    them: an HTTP request's, a connection stage's wait."""
    assert seconds_text(seconds) == written


def test_seconds_of_up_to_six_digits_read_as_g_wrote_them():
    """The messages wrote them with ``:g`` before, which is exact up to six
    significant digits below a million: for those nothing reads otherwise."""
    digits = [*range(1, 1000), *range(100000, 1000000, 4999), 999999]
    values = [float(f"{n}e{exponent}") for n in digits for exponent in range(-9, 1)]
    assert [seconds_text(value) for value in values] == [f"{value:g}" for value in values]
