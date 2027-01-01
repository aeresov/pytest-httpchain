"""Collection-time semantic validation: the plugin runs the shared validator
during pytest collection, failing on semantic errors and warning on issues —
so a plain `pytest` run (even `--collect-only`) is the canonical validation gate.
"""

import json
from xml.etree import ElementTree

import pytest

from tests.integration.helpers import stage


def _write(pytester, name: str, data: dict) -> None:
    (pytester.path / name).write_text(json.dumps(data))


def _stage(name: str, url: str) -> dict:
    return {"name": name, "request": {"url": url}, "response": [{"verify": {"status": 200}}]}


def test_duplicate_stage_names_fail_collection(pytester):
    _write(
        pytester,
        "test_dup.http.json",
        {"stages": [_stage("s", "https://x.test/a"), _stage("s", "https://x.test/b")]},
    )
    result = pytester.runpytest("--collect-only")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*Duplicate stage names*"])


def test_fixture_var_conflict_fails_collection(pytester):
    _write(
        pytester,
        "test_conflict.http.json",
        {
            "substitutions": [{"vars": {"token": "abc"}}],
            "stages": [{"name": "s", "fixtures": ["token"], "request": {"url": "https://x.test/a"}, "response": [{"verify": {"status": 200}}]}],
        },
    )
    result = pytester.runpytest("--collect-only")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*Conflicting fixtures and vars*"])


def test_relative_url_without_base_url_fails_collection(pytester):
    """HTTPCHAIN034 is an error: without client.base_url the request has
    nowhere to go, and the stage would fail every run."""
    _write(pytester, "test_relative.http.json", {"stages": [_stage("s", "/users/1")]})
    result = pytester.runpytest("--collect-only")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*HTTPCHAIN034*'/users/1' is relative, but the scenario sets no client.base_url*"])


def test_undefined_variable_warns_at_collection(pytester):
    _write(
        pytester,
        "test_undef.http.json",
        {"stages": [{"name": "s", "request": {"url": "https://x.test/{{ ghost }}"}, "response": [{"verify": {"status": 200}}]}]},
    )
    result = pytester.runpytest("--collect-only")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*ghost*"])


def test_a_warning_is_attributed_to_its_scenario_file(pytester):
    """pytest's warnings summary says where each warning was raised: in the
    scenario file, not on the line of pytest's own code that collects it. On
    no line of the file, which pytest would quote: here that is all of it."""
    _write(
        pytester,
        "test_undef.http.json",
        {"stages": [{"name": "s", "request": {"url": "https://x.test/{{ ghost }}"}, "response": [{"verify": {"status": 200}}]}]},
    )
    result = pytester.runpytest("--collect-only")
    assert result.ret == 0
    path = pytester.path / "test_undef.http.json"
    result.stdout.fnmatch_lines(["test_undef.http.json:0", f"  {path}:0: ScenarioValidationWarning: {path}: [[]HTTPCHAIN003[]] Stage 's': *ghost*", ""], consecutive=True)
    result.stdout.no_fnmatch_line("*runner.py*")
    result.stdout.no_fnmatch_line('*"stages"*')


def test_toplevel_schema_key_collects_clean(pytester):
    # The documented editor-integration key is stripped by the loader.
    _write(
        pytester,
        "test_schema_key.http.json",
        {
            "$schema": "https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json",
            "stages": [_stage("s", "https://x.test/a")],
        },
    )
    result = pytester.runpytest("--collect-only", "-q")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*test_schema_key*"])


def test_fragment_schema_key_collects_clean(pytester):
    # A fragment's own "$schema" must not leak into the stage dict when the
    # fragment is pulled in via $include.
    _write(
        pytester,
        "stage_fragment.json",
        {
            "$schema": "https://aeresov.github.io/pytest-httpchain/schema/scenario.schema.json",
            "name": "s",
            "request": {"url": "https://x.test/a"},
            "response": [{"verify": {"status": 200}}],
        },
    )
    _write(pytester, "test_fragment.http.json", {"stages": [{"$include": "stage_fragment.json"}]})
    result = pytester.runpytest("--collect-only", "-q")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*test_fragment*"])


def test_valid_scenario_collects_without_warning(pytester):
    _write(
        pytester,
        "test_ok.http.json",
        {
            "substitutions": [{"vars": {"base": "https://x.test"}}],
            "stages": [{"name": "s", "request": {"url": "{{ base }}/a"}, "response": [{"verify": {"status": 200}}]}],
        },
    )
    result = pytester.runpytest("--collect-only", "-q")
    assert result.ret == 0
    assert "ghost" not in result.stdout.str()
    result.stdout.fnmatch_lines(["*test_ok*"])


@pytest.fixture
def ambiguous_ref(pytester):
    """A scenario whose $ref target exists under both lookup bases (scenario
    dir and root path)."""
    _write(pytester, "fragment.json", {"url": "http://server/root"})
    pytester.mkdir("sub")
    _write(pytester, "sub/fragment.json", {"url": "http://server/local"})
    _write(pytester, "sub/test_amb.http.json", {"stages": [{"name": "s", "request": {"$ref": "fragment.json"}, "response": [{"verify": {"status": 200}}]}]})


@pytest.mark.usefixtures("ambiguous_ref")
def test_ambiguous_ref_warns_at_collection(pytester):
    result = pytester.runpytest("--collect-only")
    assert result.ret == 0
    result.stdout.fnmatch_lines(["*HTTPCHAIN026*"])


@pytest.mark.usefixtures("ambiguous_ref")
def test_ambiguous_ref_keeps_its_diagnostic_under_filterwarnings_error(pytester):
    """Escalated to an error, the [HTTPCHAIN026] warning must surface as that
    accurate message — not be swallowed into the misleading 'Failed to parse
    JSON file' collection error."""
    pytester.makeini("[pytest]\nfilterwarnings = error\n")
    result = pytester.runpytest("--collect-only")
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*HTTPCHAIN026*"])
    result.stdout.no_fnmatch_line("*Failed to parse JSON file*")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        # One trailing comma is accepted (JSON with comments), a second is not.
        pytest.param(b'{"stages": {"s": {"request": {"url": "http://x"}},,}}', "Expecting property name enclosed in double quotes: line 1 column 51", id="syntax"),
        pytest.param(b'{"stages": {}}\n/* never closed', "Unterminated comment: line 2 column 1", id="unterminated-comment"),
        # Not UTF-8: fell through to HTTPCHAIN015's catch-all, not naming the problem.
        pytest.param('{"stages": {"café": {"request": {"url": "http://x"}}}}'.encode("latin-1"), "is not valid UTF-8", id="not-utf8"),
    ],
)
@pytest.mark.parametrize("include", [False, True], ids=["scenario", "included-file"])
def test_load_failures_are_coded_the_same_way_as_the_cli(pytester, content, message, include):
    """Collection and `validate` share one load-failure taxonomy.

    They used to have two: the same malformed file produced
    `[HTTPCHAIN014] Invalid JSON syntax` from the CLI and an uncoded
    "Cannot load JSON file" from pytest, contradicting docs/diagnostics.md,
    which carves out only 020-024 as CLI-only. In a file the scenario
    includes, both name that file: a line and column alone read as the
    scenario's.
    """
    from pytest_httpchain.validation import validate_scenario

    path = pytester.path / "test_broken.http.json"
    bad = pytester.path / "part.json" if include else path
    bad.write_bytes(content)
    if include:
        path.write_text('{"$include": "part.json"}')

    cli = validate_scenario(path)
    assert [d.code for d in cli.diagnostics] == ["HTTPCHAIN014"], cli.diagnostics
    assert message in cli.diagnostics[0].message
    assert ("part.json" in cli.diagnostics[0].message) is include

    result = pytester.runpytest("--collect-only")

    assert result.ret != 0
    # The same code AND the same wording, not merely "some error either way".
    result.stdout.fnmatch_lines([f"*[[]HTTPCHAIN014[]]*{'part.json*' if include else ''}{message}*"])


def test_unknown_key_fails_collection_with_code(pytester):
    """Models forbid extra keys: a misspelled field is a collection error
    naming the key and its location, not a silently wrong request — coded
    HTTPCHAIN000, as in the CLI."""
    _write(pytester, "test_typo.http.json", {"stages": [{"name": "s", "request": {"url": "https://x.test/a", "headerz": {"X": "1"}}, "response": [{"verify": {"status": 200}}]}]})

    result = pytester.runpytest("--collect-only")

    assert result.ret != 0
    result.stdout.fnmatch_lines(["*HTTPCHAIN000*headerz*Extra inputs are not permitted; did you mean 'headers'[?]*"])


@pytest.mark.parametrize(
    ("mark", "refused"),
    [
        pytest.param("slwo", "'slwo' not found in `markers` configuration option", id="unregistered-under-strict-markers"),
        pytest.param("parameterize('id', [1])", "Unknown 'parameterize' mark, did you mean 'parametrize'?", id="misspelt-parametrize"),
    ],
)
def test_mark_pytest_refuses_fails_collection_with_its_code(pytester, mark, refused):
    """pytest refuses these marks at collection with its Failed, which is no
    Exception and went past the validator: the file failed with pytest's own
    message, uncoded, and lost its other diagnostics (HTTPCHAIN034 here)."""
    _write(pytester, "test_marks.http.json", {"stages": [{**_stage("s", "/users/1"), "marks": [mark]}]})

    result = pytester.runpytest("--collect-only", "--strict-markers")

    assert result.ret != 0
    output = result.stdout.str()
    assert "  - [HTTPCHAIN034] Stage 's': request URL '/users/1' is relative" in output
    assert f"  - [HTTPCHAIN019] Invalid marker {mark!r}: {refused}" in output


def test_stages_collected_under_narrowed_python_functions(pytester, run_scenario):
    """Stage methods are named "test NN - <stage>", which satisfies pytest's
    default python_functions only via its bare "test" prefix rule — the space
    defeats every glob. Without __test__ = True a narrowed (and very common)
    `python_functions = test_*` collected ZERO stages and left CI green."""
    pytester.makeini("[pytest]\npython_functions = test_*\n")

    result = run_scenario("save/test_save_jmespath.http.json", args=("--collect-only", "-q"))

    result.stdout.fnmatch_lines(["*test_save_jmespath*"])
    assert "no tests ran" not in result.stdout.str()


def test_a_stage_is_located_in_its_scenario_file(pytester, run_scenario):
    """Where pytest says a test is: after ``<-`` on a ``-vv`` line, when that
    is not the file its node id names, and in a JUnit testcase's ``file`` and
    ``line`` (``junit_family=xunit1``). A stage is in its scenario file, on no
    line of it that is known, not in the plugin's source."""
    result = run_scenario({"stages": [stage("a"), stage("b")]}, args=("-vv", "--junitxml=report.xml", "-o", "junit_family=xunit1"))
    result.assert_outcomes(passed=2)
    result.stdout.fnmatch_lines(["test_inline.http.json::inline::test 0 - a PASSED*", "test_inline.http.json::inline::test 1 - b PASSED*"])
    testcases = ElementTree.parse(pytester.path / "report.xml").iter("testcase")
    assert [(case.get("name"), case.get("file"), case.get("line")) for case in testcases] == [(name, "test_inline.http.json", "0") for name in ("test 0 - a", "test 1 - b")]


def test_a_warning_on_a_stage_quotes_no_line_of_its_scenario(run_scenario):
    """A warning pytest raises on a test, as its ``record_property`` does under
    ``--junitxml`` with the default ``junit_family``, is shown with the line of
    the file it says the test is on. A stage is on no line of its scenario
    file, so none is quoted: the first may be all of it, as it is here, with
    the credential that the report of the same run hides."""
    recorded = stage(
        "recorded",
        fixtures=["server", "record_property"],
        request={"headers": {"Authorization": "Bearer s3cret-token"}},
        response=[{"verify": {"status": 200, "expressions": ["{{ record_property('order', 7) is None }}"]}}],
    )
    # -W: this suite's own runs make a warning an error, the run under test too.
    result = run_scenario({"stages": [recorded]}, args=("-rA", "--junitxml=report.xml", "-W", "default"))
    result.assert_outcomes(passed=1, warnings=1)
    warning = "PytestWarning: record_property is incompatible with junit_family 'xunit2' (use 'legacy' or 'xunit1')"
    result.stdout.fnmatch_lines(["test_inline.http.json::inline::test 0 - recorded", f"  test_inline.http.json:0: {warning}", ""], consecutive=True)
    result.stdout.fnmatch_lines(["authorization: [[]REDACTED[]]"])
    assert "s3cret" not in result.stdout.str()
