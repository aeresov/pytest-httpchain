"""Unit tests for the pytest-httpchain CLI."""

import importlib.metadata
import io
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import typer
import typer.rich_utils
from typer.testing import CliRunner

import pytest_httpchain.cli as cli_module
from pytest_httpchain.cli import _output_option, _read_stdin, app
from pytest_httpchain.schema import build_schema
from tests.unit.helpers import TOO_DEEP_TO_PARSE, TOO_DEEP_TO_WALK, on_bounded_stack

# rich draws typer's help and error boxes as wide as it is told: by
# TERMINAL_WIDTH, which typer reads when it is imported (see
# _width_from_columns), else COLUMNS, else the real terminal behind the test
# run. Narrow, it wraps the words the tests look for, so every invocation
# gets this width, wide enough for every help row and message here.
runner = CliRunner(env={"COLUMNS": "200"})
# typer renders usage errors through rich, which colours them whenever
# GITHUB_ACTIONS (or FORCE_COLOR) is set and splits `--output` across styles.
_ANSI = re.compile(r"\x1b\[[0-9;]*m")

USERFUNCS_DIR = Path(__file__).parent / "test_validation_userfuncs"


@pytest.fixture(autouse=True)
def _width_from_columns(monkeypatch):
    """The runner's COLUMNS, not a TERMINAL_WIDTH in the environment: typer
    reads that once, on import, and hands it to rich over COLUMNS."""
    monkeypatch.setattr(typer.rich_utils, "MAX_WIDTH", None, raising=False)


def _write(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data))
    return path


def _stage(name: str, url: str, **fields) -> dict:
    return {"name": name, "request": {"url": url}, "response": [{"verify": {"status": 200}}], **fields}


@pytest.fixture
def project(tmp_path) -> Path:
    """A project root: its pytest.ini ends the search for the configured suffix."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    return tmp_path


@pytest.fixture
def imported_anew():
    """Names a module `validate --deep` imports in the test: not in
    ``sys.modules`` as the test starts, and none left there after it."""
    names: list[str] = []

    def anew(name: str) -> None:
        names.append(name)
        sys.modules.pop(name, None)

    yield anew
    for name in names:
        sys.modules.pop(name, None)


# The scenarios below are named as pytest collects one: `validate` notes a
# named file it would not collect.
@pytest.fixture
def ok_scenario(tmp_path) -> Path:
    return _write(tmp_path / "test_ok.http.json", {"stages": [_stage("s", "https://x.test/a")]})


@pytest.fixture
def dup_scenario(tmp_path) -> Path:
    return _write(tmp_path / "test_bad.http.json", {"stages": [_stage("dup", "https://x.test/a"), _stage("dup", "https://x.test/b")]})


@pytest.fixture
def warn_scenario(tmp_path) -> Path:
    return _write(tmp_path / "test_warn.http.json", {"stages": [_stage("s", "https://x.test/{{ ghost }}")]})


@pytest.fixture
def include_scenario(tmp_path) -> Path:
    _write(tmp_path / "common.json", {"url": "https://x.test/shared"})
    return _write(tmp_path / "test_x.http.json", {"stages": [{"name": "s", "request": {"$include": "common.json"}, "response": [{"verify": {"status": 200}}]}]})


@pytest.fixture
def chain_scenario(tmp_path) -> Path:
    return _write(
        tmp_path / "test_chain.http.json",
        {
            "stages": [
                {
                    "name": "create",
                    "request": {"url": "https://x.test/u", "method": "POST"},
                    "response": [{"save": {"jmespath": {"user_id": "id"}}}, {"verify": {"status": 201}}],
                },
                _stage("get", "https://x.test/u/{{ user_id }}"),
            ]
        },
    )


@pytest.fixture
def meta_scenario(tmp_path) -> Path:
    return _write(
        tmp_path / "test_meta.http.json",
        {
            "fixtures": ["server", "db"],
            "substitutions": [{"vars": {"base_url": "https://x.test", "api_key": "k"}}],
            "stages": [_stage("s", "{{ base_url }}/u")],
        },
    )


def test_version_prints_installed_version():
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.output == importlib.metadata.version("pytest-httpchain") + "\n"


@pytest.mark.parametrize("command", ["schema", "resolve"])
@pytest.mark.parametrize("flag", ["--output", "-o"])
def test_no_output_option(command, flag):
    """The CLI follows the UNIX convention: data goes to stdout and the user
    redirects. The --output/-o option (and its 'Wrote ... to' chatter) is gone."""
    result = runner.invoke(app, [command, flag, "x.json"])
    assert result.exit_code == 2, result.output
    assert f"No such option: {flag}" in _ANSI.sub("", result.stderr)


# Every command and group, and the flags its --help lists: its own, and the
# ones typer adds (--help to each, the completion options to the app).
HELP_FLAGS = {
    (): {"--version", "--install-completion", "--show-completion", "--help"},
    ("validate",): {"--deep", "--strict", "--help"},
    ("schema",): {"--help"},
    ("resolve",): {"--help"},
    ("show",): {"--help"},
    ("graph",): {"--help"},
    ("import",): {"--help"},
    ("import", "har"): {"--force", "--all", "--help"},
    ("import", "curl"): {"--force", "--help"},
}

# An option's row in --help, from its first name on: in the table typer draws
# with rich, and in the plain list it writes without (TYPER_USE_RICH=0). Two
# or more spaces part the table's cells; in the list they part an option from
# its help, and a value type follows the name after one. A help text that
# wraps goes on in rows that start with no name.
_OPTION_ROW = re.compile(r"^(?:│ |  )(--\S+)\s{2,}(.*?)\s*│?$", re.MULTILINE)


def _command_paths(command, path: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    return [path, *(found for name, sub in getattr(command, "commands", {}).items() for found in _command_paths(sub, (*path, name)))]


def test_help_flags_names_every_command():
    """A command made without the CLI's command class (another app, or a
    ``cls=`` of typer's own) lists its flags as the installed typer does,
    value type and all: one added later gets its row in HELP_FLAGS, so the
    test below holds it to the same."""
    assert set(HELP_FLAGS) == set(_command_paths(typer.main.get_command(app)))


def _listed_without_a_value_type(output: str) -> set[str]:
    """The options a help lists with nothing but their help beside them.

    What each row holds after the option's first name: a short name and a
    value type, where the table shows them, then its help."""
    listed = {name: re.split(r"\s{2,}", rest) for name, rest in _OPTION_ROW.findall(_ANSI.sub("", output))}
    return {name for name, cells in listed.items() if len(cells) == 1}


@pytest.mark.parametrize(("command", "flags"), [pytest.param(command, flags, id="-".join(command) or "app") for command, flags in HELP_FLAGS.items()])
def test_help_lists_a_value_type_for_every_option_but_a_flag(command, flags):
    """A flag takes no value (`--force true` reads `true` as the next
    argument), so --help shows none beside it, typer's own flags included:
    typer 0.29 lists `--force <bool>` and `--help <bool>`. An option that
    takes a value keeps its type."""
    result = runner.invoke(app, [*command, "--help"])
    assert result.exit_code == 0, result.output
    assert _listed_without_a_value_type(result.output) == flags, result.output


@pytest.mark.parametrize("command", [pytest.param((), id="app"), pytest.param(("import",), id="import")])
def test_help_without_a_command_lists_no_value_type_for_a_flag(command):
    """A group given no command shows its help as a usage error, which typer
    draws apart from --help, by the same class."""
    result = runner.invoke(app, list(command))
    assert result.exit_code == 2, result.output
    assert _listed_without_a_value_type(result.output) == HELP_FLAGS[command], result.output


# --- option values, read alike on every supported typer ---

DEPTH_COMMANDS = ["validate", "resolve", "show", "graph"]


def _unspaced(text: str) -> str:
    """``text`` without colour, rich's box border and any whitespace: rich
    wraps an error in its box, a word too long for a line across lines."""
    return "".join(_ANSI.sub("", text).replace("│", "").split())


@pytest.fixture
def far_include(tmp_path) -> Path:
    """A scenario including a file eleven directories up: past every depth
    below, so each command's error names the depth it read."""
    return _write(tmp_path / "test_x.http.json", {"stages": [{"name": "s", "request": {"$include": "../" * 11 + "common.json"}}]})


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
def test_every_command_refuses_a_float_depth(far_include, command):
    """Each command reads --ref-parent-traversal-depth through the one
    declaration (RefParentTraversalDepth), so `3.0`, which typer 0.29 took as
    3, is refused by each; the tables below hold what that declaration reads."""
    result = runner.invoke(app, [command, "--ref-parent-traversal-depth", "3.0", str(far_include)])
    assert result.exit_code == 2, result.output
    assert _unspaced("Invalid value for '--ref-parent-traversal-depth': '3.0' is not a valid integer.") in _unspaced(result.stderr)


@pytest.mark.parametrize(
    ("word", "depth"),
    [
        pytest.param(None, 3, id="default"),
        pytest.param("3", 3, id="plain"),
        # What Python's int() reads, as typer did up to 0.28.
        pytest.param(" +03\n", 3, id="sign-zeros-whitespace"),
        pytest.param("1_0", 10, id="underscore"),
        # Any Unicode decimal digit, which typer 0.29 refused.
        pytest.param("\uff13", 3, id="fullwidth"),
        pytest.param("\u0661\u0660", 10, id="arabic-indic"),
        # No parent directory at all; minus zero is zero.
        pytest.param("0", 0, id="zero"),
        pytest.param("-0", 0, id="minus-zero"),
    ],
)
def test_ref_parent_traversal_depth_reads_as_int_does(far_include, word, depth):
    args = [] if word is None else ["--ref-parent-traversal-depth", word]
    result = runner.invoke(app, ["resolve", *args, str(far_include)])
    assert result.exit_code == 1, result.output
    assert result.output.endswith(f"exceeds maximum parent traversal depth of {depth}\n")


@pytest.mark.parametrize(
    "word",
    [
        # A float's spelling, even of a whole number, which typer 0.29 took.
        pytest.param("3.0", id="float"),
        pytest.param("-3.0", id="negative-float"),
        pytest.param("3.5", id="fraction"),
        pytest.param("3e0", id="exponent"),
        pytest.param("1_000.0", id="float-with-underscore"),
        pytest.param("0x3", id="hex"),
        pytest.param("", id="empty"),
        pytest.param("true", id="bool"),
        # More digits than int() reads (4300 by default), zeros or not, which
        # typer 0.29 took as 3.
        pytest.param("0" * 4300 + "3", id="past-the-digit-limit"),
    ],
)
def test_ref_parent_traversal_depth_refuses_what_int_does(far_include, word):
    """A usage error in the CLI's own words, whichever typer is installed."""
    result = runner.invoke(app, ["resolve", "--ref-parent-traversal-depth", word, str(far_include)])
    assert result.exit_code == 2, result.output
    assert _unspaced(f"Invalid value for '--ref-parent-traversal-depth': {word!r} is not a valid integer.") in _unspaced(result.stderr)


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
@pytest.mark.parametrize("word", ["-1", "-3"])
def test_ref_parent_traversal_depth_refuses_a_negative_depth(far_include, command, word):
    """As the httpchain_ref_parent_traversal_depth ini option does: with a
    negative depth the resolver refused every file reference, even one
    beside the scenario."""
    result = runner.invoke(app, [command, "--ref-parent-traversal-depth", word, str(far_include)])
    assert result.exit_code == 2, result.output
    assert _unspaced(f"Invalid value for '--ref-parent-traversal-depth': {word!r} must be non-negative.") in _unspaced(result.stderr)


def test_ref_parent_traversal_depth_help_names_an_int():
    """typer up to 0.28 names a parser's type after its function: INT on 0.26, <int> after."""
    result = runner.invoke(app, ["resolve", "--help"])
    assert result.exit_code == 0, result.output
    assert re.search(r"\s(<int>|INT)\s+Maximum \$ref parent", _ANSI.sub("", result.output)), result.output


# --- the depth pytest's configuration sets, without --ref-parent-traversal-depth ---

DEPTH_INI = "httpchain_ref_parent_traversal_depth"

# The depth in each form pytest reads an int option in: text, a TOML integer
# in a table that keeps TOML's types, and a TOML integer the string-based
# table turns into text.
DEPTH_CONFIGURATIONS = [
    pytest.param("pytest.ini", "[pytest]\n" + DEPTH_INI + " = {}\n", id="ini-text"),
    pytest.param("pyproject.toml", "[tool.pytest]\n" + DEPTH_INI + " = {}\n", id="toml-integer"),
    pytest.param("pyproject.toml", "[tool.pytest.ini_options]\n" + DEPTH_INI + " = {}\n", id="pyproject-ini_options"),
]


@pytest.fixture
def four_up(tmp_path) -> Path:
    """A scenario including a file four directories up, one more than the
    default depth allows, below the project root its test writes a
    configuration file in."""
    _write(tmp_path / "common.json", {"url": "https://x.test/shared"})
    directory = tmp_path / "a" / "b" / "c" / "d"
    directory.mkdir(parents=True)
    return _write(directory / "test_x.http.json", {"stages": [{"name": "s", "request": {"$include": "../../../../common.json"}, "response": [{"verify": {"status": 200}}]}]})


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
@pytest.mark.parametrize(("filename", "content"), DEPTH_CONFIGURATIONS)
def test_every_command_reads_the_depth_the_configuration_sets(tmp_path, four_up, command, filename, content):
    """A project that raises the depth has collection resolve an `$include`
    four levels up, and each command resolves it too; one that lowers it
    fails each at the depth it sets."""
    (tmp_path / filename).write_text(content.format(4))
    result = runner.invoke(app, [command, str(four_up)])
    assert result.exit_code == 0, result.output
    (tmp_path / filename).write_text(content.format(2))
    result = runner.invoke(app, [command, str(four_up)])
    assert result.exit_code == 1, result.output
    assert "exceeds maximum parent traversal depth of 2" in result.output


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
@pytest.mark.parametrize(
    ("configured", "given", "exit_code"),
    [
        pytest.param("4", "3", 1, id="lower"),
        pytest.param("2", "4", 0, id="higher"),
        # The configuration is not read, so a value pytest would refuse there
        # stops nothing.
        pytest.param("-1", "4", 0, id="over-a-refused-value"),
    ],
)
def test_the_option_wins_over_the_configured_depth(tmp_path, four_up, command, configured, given, exit_code):
    (tmp_path / "pytest.ini").write_text(f"[pytest]\n{DEPTH_INI} = {configured}\n")
    result = runner.invoke(app, [command, "--ref-parent-traversal-depth", given, str(four_up)])
    assert result.exit_code == exit_code, result.output
    if exit_code:
        assert f"exceeds maximum parent traversal depth of {given}" in result.output


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
@pytest.mark.parametrize(
    ("filename", "content", "message"),
    [
        pytest.param("pytest.ini", f"[pytest]\n{DEPTH_INI} = 3.0\n", "must be an integer, not '3.0'", id="ini-text"),
        pytest.param("pyproject.toml", f'[tool.pytest]\n{DEPTH_INI} = "4"\n', "must be an integer, not str: '4'", id="toml-text"),
        pytest.param("pyproject.toml", f"[tool.pytest.ini_options]\n{DEPTH_INI} = true\n", "must be an integer, not 'True'", id="pyproject-ini_options-bool"),
        pytest.param("pytest.ini", f"[pytest]\n{DEPTH_INI} = -1\n", "must be non-negative, not '-1'", id="negative"),
    ],
)
def test_every_command_exits_one_on_a_configured_depth_pytest_refuses(tmp_path, four_up, command, filename, content, message):
    """One `error:` line naming the file, before anything is read, as for a
    configured suffix pytest refuses: pytest would not run either."""
    (tmp_path / filename).write_text(content)
    result = runner.invoke(app, [command, str(four_up)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"error: {tmp_path / filename}: {DEPTH_INI} {message}\n"


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
@pytest.mark.parametrize("past", ["4", "-1"], ids=["past-sets-a-depth", "past-sets-a-refused-depth"])
@pytest.mark.parametrize(
    "broken",
    [
        # Nearer the scenario: pytest stops on it before it reaches the
        # pytest.ini past it.
        pytest.param("a/pyproject.toml", id="nearer"),
        # Beside the pytest.ini, after it in pytest's order: pytest finds the
        # pytest.ini, then stops on the file it reads beside it.
        pytest.param("pyproject.toml", id="beside"),
    ],
)
def test_every_command_takes_the_default_depth_over_a_configuration_that_cannot_be_read(tmp_path, four_up, command, past, broken):
    """pytest stops on such a file before it applies a value, from it, from
    the file past it or from the one it found before it: no depth applies
    but the default, so a command over a file still runs on a project whose
    configuration is mid-edit, holding references to 3 levels, as before the
    depth was read. The pytest.ini is not read for the depth: neither its
    depth nor its refusal counts. `validate` over a directory reports the
    file pytest stops on, needing the suffix from it."""
    (tmp_path / "pytest.ini").write_text(f"[pytest]\n{DEPTH_INI} = {past}\n")
    (tmp_path / broken).write_text("[tool.pytest\n")
    result = runner.invoke(app, [command, str(four_up)])
    assert result.exit_code == 1, result.output
    assert "exceeds maximum parent traversal depth of 3" in result.output
    assert "error: cannot read" not in result.output
    assert "must be non-negative" not in result.output
    if command == "validate":
        result = runner.invoke(app, [command, str(four_up.parent)])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert result.stderr.startswith(f"error: cannot read pytest configuration from {tmp_path / broken}: ")


@pytest.mark.parametrize("command", DEPTH_COMMANDS)
def test_ref_parent_traversal_depth_help_names_the_configured_default(command):
    result = runner.invoke(app, [command, "--help"])
    assert result.exit_code == 0, result.output
    assert _unspaced("(default: the httpchain_ref_parent_traversal_depth set in the configuration file pytest would read, else 3)") in _unspaced(result.output)


@pytest.mark.parametrize(
    ("args", "message"),
    [
        # A value exactly as declared, in the same words on every typer:
        # typer 0.29 put "Value error, " before them.
        pytest.param(["validate", "--format", "JSON"], "Invalid value for '--format': 'JSON' is not one of 'text', 'json'.", id="other-case"),
        pytest.param(["show", "--format", " json"], "Invalid value for '--format': ' json' is not one of 'text', 'json'.", id="whitespace"),
        pytest.param(["validate", "--format", ""], "Invalid value for '--format': '' is not one of 'text', 'json'.", id="empty"),
        pytest.param(["validate", "--format", "OutputFormat.json"], "Invalid value for '--format': 'OutputFormat.json' is not one of 'text', 'json'.", id="qualified-name"),
        pytest.param(["graph", "--direction", "lr"], "Invalid value for '--direction': 'lr' is not one of 'TD', 'LR'.", id="direction-other-case"),
    ],
)
def test_choice_options_refuse_any_other_value(ok_scenario, args, message):
    result = runner.invoke(app, [*args, str(ok_scenario)])
    assert result.exit_code == 2, result.output
    assert message in " ".join(_ANSI.sub("", result.stderr).replace("│", "").split())
    assert "Value error" not in result.stderr


# --- validate ---


def test_validate_ok(ok_scenario):
    result = runner.invoke(app, ["validate", str(ok_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == f"{ok_scenario}: OK\n"


def test_validate_invalid(dup_scenario):
    result = runner.invoke(app, ["validate", str(dup_scenario)])
    assert result.exit_code == 1, result.output
    assert result.output == f"{dup_scenario}: INVALID\n  error [HTTPCHAIN001]: Duplicate stage names found: ['dup'] (at stages)\n"


@pytest.mark.parametrize(
    ("args", "exit_code", "status"),
    [
        pytest.param([], 0, "OK with warnings", id="default"),
        pytest.param(["--strict"], 1, "FAILED (warnings)", id="strict"),
    ],
)
def test_validate_warnings(warn_scenario, args, exit_code, status):
    """Warnings alone pass the gate unless --strict, and the status line says which."""
    result = runner.invoke(app, ["validate", *args, str(warn_scenario)])
    assert result.exit_code == exit_code, result.output
    assert result.output == (
        f"{warn_scenario}: {status}\n  warning [HTTPCHAIN003]: Stage 's': request references potentially undefined variable(s): ['ghost'] (at stages[0].request)\n"
    )


@pytest.mark.parametrize(
    ("top", "stage_url", "exit_code", "line"),
    [
        # A stage's: the stages before it run, so a warning.
        pytest.param(
            {},
            "https://x.test/{{ 'a\ud800' }}",
            0,
            "  warning [HTTPCHAIN037]: Stage 's': request has an invalid expression '{{ 'a\\ud800' }}', and rendering it fails the stage: "
            "the expression holds '\\ud800', which is not valid text (surrogates not allowed) (at stages[0].request)\n",
            id="stage-level-lone-surrogate",
        ),
        # A scenario-level one fails every stage, and fails the gate.
        pytest.param(
            {"substitutions": [{"vars": {"token": "{{ t = 'x' }}"}}]},
            "https://x.test/",
            1,
            "  error [HTTPCHAIN038]: Scenario-level 'substitutions' has an invalid expression '{{ t = 'x' }}', and rendering it crashes scenario initialization: "
            "a template holds one expression, not an assignment; to compare two values, write '=='\n",
            id="scenario-level",
        ),
    ],
)
def test_validate_invalid_expression(tmp_path, top, stage_url, exit_code, line):
    """A lone surrogate is printed escaped: the parser's UnicodeEncodeError
    crashed validation, and the character itself crashed printing."""
    scenario = _write(tmp_path / "test_x.http.json", {**top, "stages": [_stage("s", stage_url)]})
    result = runner.invoke(app, ["validate", str(scenario)])
    assert result.exit_code == exit_code, result.output
    assert result.output.splitlines(keepends=True)[1:] == [line]


def test_validate_multiple_files_one_bad_exits_one(ok_scenario, dup_scenario):
    """Sorted by path (test_bad before test_ok), not in the order given, and a
    summary closing a run over more than one file."""
    result = runner.invoke(app, ["validate", str(ok_scenario), str(dup_scenario)])
    assert result.exit_code == 1, result.output
    assert result.output == (
        f"{dup_scenario}: INVALID\n  error [HTTPCHAIN001]: Duplicate stage names found: ['dup'] (at stages)\n{ok_scenario}: OK\n2 files checked, 1 with errors, 0 with warnings\n"
    )


def test_validate_json_format_ok(ok_scenario):
    result = runner.invoke(app, ["validate", "--format", "json", str(ok_scenario)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["valid"] is True
    assert data["files"][0]["path"] == str(ok_scenario)
    assert data["files"][0]["result"]["valid"] is True


def test_validate_json_format_reports_codes(dup_scenario):
    result = runner.invoke(app, ["validate", "--format", "json", str(dup_scenario)])
    assert result.exit_code == 1, result.output
    data = json.loads(result.output)
    assert data["valid"] is False
    assert [d["code"] for d in data["files"][0]["result"]["diagnostics"]] == ["HTTPCHAIN001"]


@pytest.mark.parametrize(("args", "exit_code"), [pytest.param([], 0, id="default"), pytest.param(["--strict"], 1, id="strict")])
def test_validate_json_payload_reports_strictness(warn_scenario, args, exit_code):
    """The top-level `valid` reflects the gate (including --strict), while each
    file's `result.valid` is pure validity — the payload must say which gate
    was applied so consumers can tell the two apart."""
    result = runner.invoke(app, ["validate", *args, "--format", "json", str(warn_scenario)])
    assert result.exit_code == exit_code, result.output
    payload = json.loads(result.output)
    assert payload["strict"] is bool(args)
    assert payload["valid"] is (exit_code == 0)
    assert payload["files"][0]["result"]["valid"] is True


@pytest.mark.parametrize("given", ["file", "directory"])
@pytest.mark.parametrize(
    ("args", "exit_code", "reports_import"),
    [
        pytest.param([], 0, False, id="without-deep-never-imports"),
        # Deep findings are warnings, so they pass the gate unless --strict.
        pytest.param(["--deep"], 0, True, id="deep"),
        pytest.param(["--deep", "--strict"], 1, True, id="deep-strict"),
    ],
)
def test_validate_deep(project, args, exit_code, reports_import, given):
    f = _write(
        project / "test_deep.http.json",
        {"stages": [{"name": "s", "request": {"url": "https://x.test/a"}, "response": [{"verify": {"status": 200, "user_functions": ["userfuncs:does_not_exist"]}}]}]},
    )
    result = runner.invoke(app, ["validate", *args, "--syspath", str(USERFUNCS_DIR), str(f if given == "file" else project)])
    assert result.exit_code == exit_code, result.output
    assert result.output.startswith(f"{f}: ")
    assert ("does_not_exist" in result.output) is reports_import


@pytest.mark.skipif(sys.platform == "win32", reason="making a symbolic link takes a privilege there")
def test_validate_deep_with_a_syspath_that_leads_to_itself(project):
    f = _write(project / "test_deep.http.json", OK)
    (project / "loop").symlink_to(project / "loop")
    result = runner.invoke(app, ["validate", "--deep", "--syspath", str(project / "loop"), str(f)])
    assert (result.exit_code, result.output) == (0, f"{f}: OK\n")


def _calls(function: str) -> dict:
    return {"stages": [_stage("s", "https://x.test/a", response=[{"verify": {"status": 200, "user_functions": [function]}}])]}


def test_validate_deep_imports_from_the_pythonpath_pytest_reads(project, imported_anew):
    """A module in a directory the project's `pythonpath` names is found as a
    run finds it, with no `--syspath` naming the directory again: it was
    HTTPCHAIN022, "No module named", failing `--strict` on a suite that
    passes."""
    imported_anew("deep_pythonpath_cli_probe")
    (project / "pytest.ini").write_text("[pytest]\npythonpath = helpers\n")
    (project / "helpers").mkdir()
    (project / "helpers" / "deep_pythonpath_cli_probe.py").write_text("def check(response):\n    return True\n")
    f = _write(project / "test_deep.http.json", _calls("deep_pythonpath_cli_probe:check"))
    result = runner.invoke(app, ["validate", "--deep", "--strict", str(f)])
    assert (result.exit_code, result.output) == (0, f"{f}: OK\n")


def test_validate_deep_stops_on_a_pythonpath_pytest_would_refuse(project):
    """Before anything is checked, as on a depth it would refuse; a run that
    imports nothing does not read the setting."""
    (project / "pytest.ini").unlink()
    (project / "pytest.toml").write_text('[pytest]\npythonpath = "helpers"\n')
    f = _write(project / "test_deep.http.json", OK)
    assert runner.invoke(app, ["validate", str(f)]).output == f"{f}: OK\n"
    result = runner.invoke(app, ["validate", "--deep", str(f)])
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", f"error: {project / 'pytest.toml'}: pythonpath must be a list of strings, not str: 'helpers'\n")


# --- validate over directories ---


def _tree(root: Path, scenarios: dict[str, dict]) -> None:
    """Scenario files under ``root``, keyed by their path relative to it."""
    for name, data in scenarios.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        _write(root / name, data)


OK = {"stages": [_stage("s", "https://x.test/a")]}
WARNS = {"stages": [_stage("s", "https://x.test/{{ ghost }}")]}
DUPLICATE = {"stages": [_stage("dup", "https://x.test/a"), _stage("dup", "https://x.test/b")]}


def test_validate_directory_checks_the_files_pytest_collects(project):
    """In pytest's order, each file as when named alone, then the summary: a
    file with errors counted once, under errors. `build/` is a directory
    pytest skips, and `notes.json` no scenario name."""
    tests = project / "tests"
    _tree(
        tests,
        {"test_a.http.json": OK, "api/test_b.http.jsonc": WARNS, "api/test_c.http.json": DUPLICATE, "build/test_d.http.json": DUPLICATE, "notes.json": DUPLICATE},
    )
    result = runner.invoke(app, ["validate", str(tests)])
    assert result.exit_code == 1, result.output
    assert result.output == (
        f"{tests / 'api' / 'test_b.http.jsonc'}: OK with warnings\n"
        "  warning [HTTPCHAIN003]: Stage 's': request references potentially undefined variable(s): ['ghost'] (at stages[0].request)\n"
        f"{tests / 'api' / 'test_c.http.json'}: INVALID\n"
        "  error [HTTPCHAIN001]: Duplicate stage names found: ['dup'] (at stages)\n"
        f"{tests / 'test_a.http.json'}: OK\n"
        "3 files checked, 1 with errors, 1 with warnings\n"
    )


@pytest.mark.parametrize(("args", "exit_code"), [pytest.param([], 0, id="default"), pytest.param(["--strict"], 1, id="strict")])
def test_validate_directory_passes_on_warnings_unless_strict(project, args, exit_code):
    _tree(project, {"test_a.http.json": OK, "test_b.http.json": WARNS})
    result = runner.invoke(app, ["validate", *args, str(project)])
    assert result.exit_code == exit_code, result.output
    assert result.output.endswith("\n2 files checked, 0 with errors, 1 with warnings\n")


def test_validate_file_reached_twice_is_checked_once(project):
    """Once, where first reached; one file, so no summary."""
    _tree(project, {"test_a.http.json": OK})
    result = runner.invoke(app, ["validate", str(project), str(project / "test_a.http.json"), str(project)])
    assert result.exit_code == 0, result.output
    assert result.output == f"{project / 'test_a.http.json'}: OK\n"


@pytest.mark.parametrize(
    "scenarios",
    [
        pytest.param({}, id="empty"),
        # Only a name pytest does not collect, and a file in a directory it skips.
        pytest.param({"login.http.json": OK, "build/test_a.http.json": OK}, id="nothing-pytest-collects"),
    ],
)
def test_validate_directory_without_scenario_files_fails(project, scenarios):
    """A typo'd path must not pass CI as an empty run: a missing path is
    HTTPCHAIN010 as before, and a directory holding nothing to check is
    HTTPCHAIN039, whatever else it holds."""
    suite = project / "suite"
    suite.mkdir()
    _tree(suite, scenarios)
    result = runner.invoke(app, ["validate", str(suite), str(project / "suiet")])
    assert result.exit_code == 1, result.output
    assert result.output == (
        f"{project / 'suiet'}: INVALID\n"
        f"  error [HTTPCHAIN010]: File not found: {project / 'suiet'}\n"
        f"{suite}: INVALID\n"
        f"  error [HTTPCHAIN039]: No scenario files named test_<name>.http.json or test_<name>.http.jsonc in directory: {suite}\n"
    )


@pytest.mark.parametrize(
    ("extra", "counted_apart"),
    [
        pytest.param(["empty"], ", 1 directory without scenario files", id="empty-directory"),
        pytest.param(["missing"], ", 1 path not found", id="missing-path"),
        pytest.param(
            ["missing", "empty", "gone", "void"],
            ", 2 paths not found, 2 directories without scenario files",
            id="several",
        ),
    ],
)
def test_validate_summary_counts_paths_without_a_file_to_check_apart(project, extra, counted_apart):
    """A path that names nothing to check is no file checked: the count is of
    the files there are, and the rest is named for what it is."""
    _tree(project, {"suite/test_a.http.json": OK, "suite/test_b.http.json": OK})
    (project / "empty").mkdir()
    (project / "void").mkdir()
    result = runner.invoke(app, ["validate", str(project / "suite"), *(str(project / name) for name in extra)])
    assert result.exit_code == 1, result.output
    assert result.output.splitlines()[-1] == f"2 files checked, 0 with errors, 0 with warnings{counted_apart}"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a FIFO")
def test_validate_summary_counts_a_path_that_is_not_a_file_apart(project):
    _tree(project, {"test_a.http.json": OK, "test_b.http.json": OK})
    os.mkfifo(project / "pipe")
    result = runner.invoke(app, ["validate", str(project / "test_a.http.json"), str(project / "test_b.http.json"), str(project / "pipe")])
    assert result.exit_code == 1, result.output
    assert result.output.splitlines()[-1] == "2 files checked, 0 with errors, 0 with warnings, 1 path that is not a file"


def test_validate_summary_needs_two_files_checked(project):
    """One file checked and a mistyped path: no summary, the two lines say it all."""
    _tree(project, {"test_a.http.json": OK})
    result = runner.invoke(app, ["validate", str(project / "test_a.http.json"), str(project / "test_b.http.json")])
    assert result.exit_code == 1, result.output
    assert result.output == (
        f"{project / 'test_a.http.json'}: OK\n{project / 'test_b.http.json'}: INVALID\n  error [HTTPCHAIN010]: File not found: {project / 'test_b.http.json'}\n"
    )


def test_validate_sorts_the_files_of_every_argument_together(project):
    """By path, name by name, whatever order the arguments come in: the report
    does not depend on how a shell or `find` listed them. Within a directory
    that is pytest's order."""
    _tree(project, {"c/test_c.http.json": OK, "a/b/test_b.http.json": OK, "a/test_a.http.jsonc": OK, "test_z.http.json": OK})
    result = runner.invoke(app, ["validate", str(project / "test_z.http.json"), str(project / "c"), str(project / "a")])
    assert result.exit_code == 0, result.output
    assert result.output == (
        f"{project / 'a' / 'b' / 'test_b.http.json'}: OK\n"
        f"{project / 'a' / 'test_a.http.jsonc'}: OK\n"
        f"{project / 'c' / 'test_c.http.json'}: OK\n"
        f"{project / 'test_z.http.json'}: OK\n"
        "4 files checked, 0 with errors, 0 with warnings\n"
    )


def test_validate_json_lists_the_files_found_and_the_empty_directory(project):
    """The payload's shape is unchanged: one entry per path reported."""
    _tree(project, {"suite/test_a.http.json": OK, "suite/test_b.http.json": DUPLICATE})
    (project / "empty").mkdir()
    result = runner.invoke(app, ["validate", "--format", "json", str(project / "suite"), str(project / "empty")])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.output)
    assert payload["valid"] is False
    assert [(entry["path"], [d["code"] for d in entry["result"]["diagnostics"]]) for entry in payload["files"]] == [
        (str(project / "empty"), ["HTTPCHAIN039"]),
        (str(project / "suite" / "test_a.http.json"), []),
        (str(project / "suite" / "test_b.http.json"), ["HTTPCHAIN001"]),
    ]


def test_validate_deep_check_that_raises_is_a_finding_of_its_file(project, imported_anew):
    """What a deep check raises for one file (here reading a function from a
    module that makes its attributes on demand, with code that raises) is
    that file's finding: the JSON report is still one, and the files after it
    are still checked. It ended the run with a traceback."""
    imported_anew("deep_lazy_cli_probe")
    (project / "deep_lazy_cli_probe.py").write_text("def __getattr__(name):\n    raise RuntimeError('lazy loader is not configured')\n")
    calls = _stage("s", "https://x.test/a", response=[{"verify": {"status": 200, "user_functions": ["deep_lazy_cli_probe:check"]}}])
    _tree(project, {"test_a.http.json": {"stages": [calls]}, "test_b.http.json": WARNS})
    result = runner.invoke(app, ["validate", "--deep", "--syspath", str(project), "--format", "json", str(project)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert [(entry["path"], [(d["code"], d["message"]) for d in entry["result"]["diagnostics"]]) for entry in payload["files"]] == [
        (str(project / "test_a.http.json"), [("HTTPCHAIN022", "Cannot finish checking the user functions: RuntimeError: lazy loader is not configured")]),
        (str(project / "test_b.http.json"), [("HTTPCHAIN003", "Stage 's': request references potentially undefined variable(s): ['ghost']")]),
    ]


@pytest.mark.parametrize(
    ("ini", "args", "found"),
    [
        pytest.param("[pytest]\n", [], "test_a.http.json", id="default"),
        # The suffix pytest's configuration sets, as pytest would find it.
        pytest.param("[pytest]\nhttpchain_suffix = api\n", [], "test_b.api.json", id="configured"),
        pytest.param("[pytest]\n", ["--suffix", "api"], "test_b.api.json", id="option"),
        pytest.param("[pytest]\nhttpchain_suffix = api\n", ["--suffix", "http"], "test_a.http.json", id="option-over-configured"),
    ],
)
def test_validate_directory_by_suffix(tmp_path, ini, args, found):
    (tmp_path / "pytest.ini").write_text(ini)
    _tree(tmp_path, {"test_a.http.json": OK, "test_b.api.json": OK})
    result = runner.invoke(app, ["validate", *args, str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output == f"{tmp_path / found}: OK\n"


@pytest.mark.parametrize("suffix", ["a.b", "", "a" * 33])
def test_validate_rejects_a_suffix_pytest_would(suffix):
    result = runner.invoke(app, ["validate", "--suffix", suffix, "."])
    assert result.exit_code == 2, result.output
    assert "Invalid value for '--suffix': must contain only alphanumeric characters, underscores, hyphens, and be ≤32 chars" in " ".join(
        _ANSI.sub("", result.stderr).replace("│", "").split()
    )


def test_validate_directory_with_a_configuration_pytest_rejects_exits_one(tmp_path):
    """Before any file is checked, one `error:` line: pytest would not run
    either. Files named alone need no suffix, and do not read it."""
    (tmp_path / "pytest.ini").write_text("[pytest]\nhttpchain_suffix = a.b\n")
    _tree(tmp_path, {"test_a.http.json": OK})
    result = runner.invoke(app, ["validate", str(tmp_path / "test_a.http.json"), str(tmp_path)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"error: {tmp_path / 'pytest.ini'}: httpchain_suffix must contain only alphanumeric characters, underscores, hyphens, and be ≤32 chars\n"
    assert runner.invoke(app, ["validate", str(tmp_path / "test_a.http.json")]).exit_code == 0


# --- validate: a file named that pytest would not collect ---


def _not_collected(suffix: str = "http") -> str:
    return f"  note: pytest would not collect this file: it is not named test_<name>.{suffix}.json or test_<name>.{suffix}.jsonc\n"


@pytest.mark.parametrize(
    ("ini", "args", "name", "suffix"),
    [
        pytest.param("[pytest]\n", [], "test_login.http.json", None, id="collected"),
        pytest.param("[pytest]\n", [], "test_login.http.jsonc", None, id="collected-jsonc"),
        pytest.param("[pytest]\n", [], "login.http.json", "http", id="no-test-prefix"),
        pytest.param("[pytest]\n", [], "test_login.json", "http", id="no-suffix"),
        pytest.param("[pytest]\n", [], "test_.http.json", "http", id="no-name"),
        # By the suffix pytest's configuration sets for the paths, or --suffix.
        pytest.param("[pytest]\nhttpchain_suffix = api\n", [], "test_login.http.json", "api", id="not-the-configured-suffix"),
        pytest.param("[pytest]\nhttpchain_suffix = api\n", [], "test_login.api.json", None, id="configured-suffix"),
        pytest.param("[pytest]\n", ["--suffix", "api"], "test_login.http.json", "api", id="not-the-suffix-given"),
        pytest.param("[pytest]\nhttpchain_suffix = api\n", ["--suffix", "http"], "test_login.http.json", None, id="suffix-given-over-configured"),
    ],
)
def test_validate_notes_a_file_pytest_would_not_collect(tmp_path, ini, args, name, suffix):
    """A file named is validated whatever its name, and passed as `OK` though
    `pytest` runs nothing from it: a note says so, naming the name pytest
    collects by. No finding: the exit code is the same, under --strict too."""
    (tmp_path / "pytest.ini").write_text(ini)
    f = _write(tmp_path / name, OK)
    result = runner.invoke(app, ["validate", "--strict", *args, str(f)])
    assert (result.exit_code, result.output) == (0, f"{f}: OK\n" + (_not_collected(suffix) if suffix else ""))


def test_validate_notes_it_after_the_findings_and_for_a_named_file_only(project):
    """After the file's findings, the extension's HTTPCHAIN013 among them,
    before the summary. A file a directory search found is collected, and a
    path that names nothing to check is no file."""
    _tree(project, {"suite/test_a.http.json": OK, "notes.txt": WARNS, "login.http.json": DUPLICATE})
    (project / "empty").mkdir()
    result = runner.invoke(app, ["validate", *(str(project / name) for name in ("suite", "notes.txt", "login.http.json", "empty", "missing.json"))])
    assert result.exit_code == 1, result.output
    assert result.output == (
        f"{project / 'empty'}: INVALID\n"
        f"  error [HTTPCHAIN039]: No scenario files named test_<name>.http.json or test_<name>.http.jsonc in directory: {project / 'empty'}\n"
        f"{project / 'login.http.json'}: INVALID\n"
        "  error [HTTPCHAIN001]: Duplicate stage names found: ['dup'] (at stages)\n"
        f"{_not_collected()}"
        f"{project / 'missing.json'}: INVALID\n"
        f"  error [HTTPCHAIN010]: File not found: {project / 'missing.json'}\n"
        f"{project / 'notes.txt'}: OK with warnings\n"
        f"  warning [HTTPCHAIN013]: File has extension '.txt' but expected '.json' or '.jsonc'. Consider renaming to use one of these extensions. (at {project / 'notes.txt'})\n"
        "  warning [HTTPCHAIN003]: Stage 's': request references potentially undefined variable(s): ['ghost'] (at stages[0].request)\n"
        f"{_not_collected()}"
        f"{project / 'suite' / 'test_a.http.json'}: OK\n"
        "3 files checked, 1 with errors, 1 with warnings, 1 path not found, 1 directory without scenario files\n"
    )


def _two_projects(tmp_path: Path) -> dict[str, Path]:
    """Projects ``a`` and ``b`` side by side, ``b`` collecting by the suffix
    ``api``: the scenario each one's pytest collects, by its project."""
    for directory in tmp_path.parents:
        if any((directory / name).is_file() for name in ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg", "setup.py")):
            pytest.skip(f"{directory} holds a configuration file or a setup.py")
    files = {}
    for project, suffix in (("a", "http"), ("b", "api")):
        (tmp_path / project).mkdir()
        (tmp_path / project / "pytest.ini").write_text(f"[pytest]\nhttpchain_suffix = {suffix}\n")
        files[project] = _write(tmp_path / project / f"test_x.{suffix}.json", OK)
    return files


@pytest.mark.parametrize("order", ["ab", "ba"])
def test_validate_notes_a_file_of_another_project_by_its_own_suffix(tmp_path, order):
    """Files of two projects in one run: each is judged by the suffix its
    own project's configuration sets, as its references are held to that
    project's root. By the run's, the first project's, the other one's file
    was noted as one pytest would not collect, which a run in its project
    does, and which of the two was noted turned on the order given."""
    files = _two_projects(tmp_path)
    stray = _write(tmp_path / "b" / "test_y.http.json", OK)
    result = runner.invoke(app, ["validate", *(str(files[project]) for project in order), str(stray)])
    assert (result.exit_code, result.output) == (0, f"{files['a']}: OK\n{files['b']}: OK\n{stray}: OK\n{_not_collected('api')}3 files checked, 0 with errors, 0 with warnings\n")


@pytest.mark.parametrize(
    "option",
    [
        # One suffix for the run, as `-o httpchain_suffix=` is for pytest's.
        pytest.param(lambda root: ["--suffix", "http"], id="suffix-given"),
        # One root for every file, whether or not it holds the file, so one
        # configuration: the first path's.
        pytest.param(lambda root: ["--root-path", str(root / "a")], id="root-given"),
    ],
)
def test_validate_notes_every_file_by_the_runs_suffix_where_an_option_sets_one(tmp_path, option):
    """An option that says what the run is holds for every file, the other
    project's too, as it does for the root and the depth of its references."""
    files = _two_projects(tmp_path)
    result = runner.invoke(app, ["validate", *option(tmp_path), str(files["a"]), str(files["b"])])
    assert (result.exit_code, result.output) == (0, f"{files['a']}: OK\n{files['b']}: OK\n{_not_collected('http')}2 files checked, 0 with errors, 0 with warnings\n")


def test_validate_notes_a_project_inside_the_runs_root_by_the_roots_suffix(project):
    """A service with its own configuration inside a root that has one: one
    pytest run on these paths reads the root's alone and collects by its
    suffix, so the service's file, which a run in the service collects, is
    noted. Alone, it is judged by its own project's."""
    _tree(project, {"tests/test_x.http.json": OK, "services/x/test_x.api.json": OK})
    (project / "services" / "x" / "pytest.ini").write_text("[pytest]\nhttpchain_suffix = api\n")
    outer, inner = project / "tests" / "test_x.http.json", project / "services" / "x" / "test_x.api.json"
    result = runner.invoke(app, ["validate", str(outer), str(inner)])
    assert (result.exit_code, result.output) == (0, f"{inner}: OK\n{_not_collected('http')}{outer}: OK\n2 files checked, 0 with errors, 0 with warnings\n")
    assert runner.invoke(app, ["validate", str(inner)]).output == f"{inner}: OK\n"


def test_validate_json_payload_holds_no_note(project):
    """The payload has findings only, and its shape is unchanged."""
    f = _write(project / "login.http.json", OK)
    result = runner.invoke(app, ["validate", "--format", "json", str(f)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert (list(payload), list(payload["files"][0]), payload["files"][0]["result"]["diagnostics"]) == (["valid", "strict", "files"], ["path", "result"], [])
    assert "would not collect" not in result.output


def test_validate_notes_nothing_when_the_suffix_cannot_be_read(tmp_path):
    """Files named alone need no suffix: a configuration pytest could not
    read, or a suffix it would refuse, does not stop the run, which cannot
    say what pytest would collect."""
    (tmp_path / "pytest.ini").write_text("[pytest]\nhttpchain_suffix = a.b\n")
    f = _write(tmp_path / "login.http.json", OK)
    result = runner.invoke(app, ["validate", str(f)])
    assert (result.exit_code, result.output) == (0, f"{f}: OK\n")


def test_validate_notes_nothing_when_the_current_directory_cannot_be_read(project, monkeypatch):
    """The same where what cannot be read is the directory the command runs
    in (deleted under it), which the suffix's configuration is looked for
    from where the paths have none: a run whose options left it nothing to
    read there ended in the note's FileNotFoundError."""
    f = _write(project / "login.http.json", OK)

    def deleted(paths):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(cli_module, "configured_suffix", deleted)
    result = runner.invoke(app, ["validate", "--root-path", str(project), "--ref-parent-traversal-depth", "3", str(f)])
    assert (result.exit_code, result.output) == (0, f"{f}: OK\n")


# --- schema / resolve ---


def test_schema_emits_build_schema():
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == build_schema()


def test_resolve_inlines_include(include_scenario):
    result = runner.invoke(app, ["resolve", str(include_scenario)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["stages"][0]["request"] == {"url": "https://x.test/shared"}


def test_resolve_missing_ref_exits_one(include_scenario, tmp_path):
    (tmp_path / "common.json").unlink()
    result = runner.invoke(app, ["resolve", str(include_scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.startswith("error: Reference path 'common.json' not found.")


@pytest.mark.parametrize(
    ("shared", "sibling", "where"),
    [
        pytest.param({"status": ["2xx"]}, {"status": [404]}, "stages[0].response[0].verify.status", id="status"),
        pytest.param({"jmespath": {"tags": ["a"]}}, {"jmespath": {"tags": ["b"]}}, "stages[0].response[0].verify.jmespath.tags", id="jmespath-expectation"),
    ],
)
def test_resolve_merges_whole_values_as_collection_does(tmp_path, shared, sibling, where):
    """A sibling status list is not concatenated onto a fragment's (which would
    widen the check), nor a jmespath expectation onto one (which would assert
    what neither wrote), in the printed document as at collection."""
    _write(tmp_path / "common.json", {"ok": {"verify": shared}})
    step = {"$merge": "common.json#/ok", "verify": sibling}
    scenario = _write(tmp_path / "test_x.http.json", {"stages": [{**_stage("s", "https://x.test/a"), "response": [step]}]})
    result = runner.invoke(app, ["resolve", str(scenario)])
    assert result.exit_code == 1
    assert result.stderr == f"error: Merge conflict at {where} between $merge 'common.json#/ok' and the keys beside it: a reference adds and never overrides\n"


@pytest.mark.parametrize("command", ["resolve", "show", "graph"])
@pytest.mark.parametrize(
    ("content", "message"),
    [
        pytest.param('{"url": "https://x.test/café"}'.encode("latin-1"), "common.json is not valid UTF-8", id="not-utf8"),
        pytest.param(b'{"timeout": ' + b"1" * 5000 + b"}", "common.json cannot be parsed", id="int-too-long"),
    ],
)
def test_unreadable_include_exits_one_naming_the_file(include_scenario, tmp_path, command, content, message):
    """Undecodable bytes and an int past the conversion limit raise plain
    ValueErrors, outside the load errors these catch, so the fragment printed a
    raw traceback."""
    (tmp_path / "common.json").write_bytes(content)
    result = runner.invoke(app, [command, str(include_scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert message in result.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="Windows' non-strict realpath passes such a path through, so it is reported as not found")
@pytest.mark.parametrize("command", ["resolve", "show", "graph"])
def test_include_path_the_os_rejects_exits_one(tmp_path, command):
    """The OS path call's ValueError on a lone surrogate escaped as a raw traceback."""
    scenario = _write(tmp_path / "test_x.http.json", {"stages": [{"name": "s", "$include": "\ud800.json"}]})
    result = runner.invoke(app, [command, str(scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert r"Reference path '\ud800.json' is not a valid file path" in result.stderr


JSONC_SCENARIO = """// Comments and trailing commas, here and in the file included.
{
    "stages": [
        {
            "name": "s", /* the only stage */
            "request": { "$include": "request.jsonc" },
            "response": [{ "verify": { "status": 200 } },],
        },
    ],
}
"""


@pytest.fixture
def jsonc_scenario(tmp_path) -> Path:
    (tmp_path / "request.jsonc").write_text('{\n  "url": "https://x.test/a", // shared\n}\n')
    scenario = tmp_path / "test_x.http.jsonc"
    scenario.write_text(JSONC_SCENARIO)
    return scenario


def test_resolve_prints_strict_json(jsonc_scenario):
    """The comments are gone from the printed document, and so are the trailing commas."""
    result = runner.invoke(app, ["resolve", str(jsonc_scenario)])
    assert result.exit_code == 0, result.output
    expected = {"stages": [{"name": "s", "request": {"url": "https://x.test/a"}, "response": [{"verify": {"status": 200}}]}]}
    assert result.output == json.dumps(expected, indent=2) + "\n"


def test_resolve_refuses_numbers_json_cannot_write(tmp_path):
    """``NaN`` and ``Infinity``, which ``json.loads`` reads, are no JSON: a
    file holding one fails to load rather than print them as strict JSON."""
    scenario = tmp_path / "test_x.http.json"
    scenario.write_text('{"stages": [{"name": "s", "request": {"url": "https://x.test/a", "timeout": Infinity}}]}')
    result = runner.invoke(app, ["resolve", str(scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Infinity is not valid JSON: line 1 column 77 (char 76)" in result.stderr


@pytest.mark.parametrize(("command", "line"), [("validate", "test_x.http.jsonc: OK"), ("show", "1 · s    GET https://x.test/a"), ("graph", 'S0["1 · s"]')])
def test_every_command_reads_jsonc(jsonc_scenario, command, line):
    result = runner.invoke(app, [command, str(jsonc_scenario)])
    assert result.exit_code == 0, result.output
    assert line in result.output


@pytest.mark.parametrize("command", ["resolve", "show", "graph"])
def test_unterminated_comment_exits_one(jsonc_scenario, command):
    (jsonc_scenario.parent / "request.jsonc").write_text('{"url": "https://x.test/a"}\n/* never closed')
    result = runner.invoke(app, [command, str(jsonc_scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.endswith("Failed to load external reference request.jsonc: Unterminated comment: line 2 column 1 (char 28)\n")


# --- show / graph ---


def test_show_text_reports_dataflow(chain_scenario):
    result = runner.invoke(app, ["show", str(chain_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == (
        "test_chain.http.json\n"
        "2 stage(s)\n"
        "\n"
        "1 · create    POST https://x.test/u\n"
        "    saves:    user_id\n"
        "2 · get    GET https://x.test/u/{{ user_id }}\n"
        "    consumes: user_id (from #1 create)\n"
    )


def test_show_text_reports_marks(tmp_path):
    scenario = _write(tmp_path / "test_marks.http.json", {"stages": [_stage("only", "https://x.test/a", marks=["skip", 'xfail(reason="flaky")'])]})
    result = runner.invoke(app, ["show", str(scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == 'test_marks.http.json\n1 stage(s)\n\n1 · only    GET https://x.test/a\n    marks:    skip, xfail(reason="flaky")\n'


@pytest.fixture
def skipping_scenario(tmp_path) -> Path:
    """The chain scenario with a skip_if on its producer, and a stage skipped outright."""
    create = {
        "name": "create",
        "skip_if": " {{ exists('user_id') }} ",
        "request": {"url": "https://x.test/u", "method": "POST"},
        "response": [{"save": {"jmespath": {"user_id": "id"}}}, {"verify": {"status": 201}}],
    }
    return _write(tmp_path / "test_skip.http.json", {"stages": [create, _stage("get", "https://x.test/u/{{ get('user_id') }}", skip_if=True)]})


def test_show_text_reports_skip_if(skipping_scenario):
    result = runner.invoke(app, ["show", str(skipping_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == (
        "test_skip.http.json\n"
        "2 stage(s)\n"
        "\n"
        "1 · create    POST https://x.test/u\n"
        "    skip_if:  {{ exists('user_id') }}\n"
        "    saves:    user_id\n"
        "2 · get    GET https://x.test/u/{{ get('user_id') }}\n"
        "    skip_if:  true\n"
    )


def test_show_text_reports_scenario_fixtures_and_vars(meta_scenario):
    """The rendered form, not just the names: `show` exists to be read, so the
    summary joins these rather than printing the Python list repr."""
    result = runner.invoke(app, ["show", str(meta_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == "test_meta.http.json\n1 stage(s) · fixtures: db, server · vars: api_key, base_url\n\n1 · s    GET {{ base_url }}/u\n"


def test_show_json_exposes_edges(chain_scenario):
    result = runner.invoke(app, ["show", "--format", "json", str(chain_scenario)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["edges"] == [{"producer": 0, "consumer": 1, "vars": ["user_id"]}]


def test_show_json_reports_scenario_fixtures_and_vars(meta_scenario):
    result = runner.invoke(app, ["show", "--format", "json", str(meta_scenario)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert (data["scenario_fixtures"], data["scenario_vars"]) == (["db", "server"], ["api_key", "base_url"])


@pytest.mark.parametrize("command", ["show", "graph"])
def test_inspection_of_unloadable_file_exits_one(tmp_path, command):
    missing = tmp_path / "missing.json"
    result = runner.invoke(app, [command, str(missing)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr.startswith(f"error: cannot load {missing}: ")


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        pytest.param(b'{"stages": ' + TOO_DEEP_TO_PARSE + b"}", "nested too deeply (", id="too-deep-to-parse"),
        pytest.param(b'{"stages": ' + TOO_DEEP_TO_WALK + b"}", "nested too deeply (", id="too-deep-to-walk"),
    ],
)
@pytest.mark.parametrize("command", ["resolve", "show", "graph"])
def test_file_nested_too_deeply_exits_one_with_an_error_line(tmp_path, command, content, reason):
    """One `error:` line, not a traceback: a RecursionError is not even a
    ValueError. (A file that is not UTF-8: `test_unreadable_include_exits_one_naming_the_file`.)"""
    scenario = tmp_path / "test_x.http.json"
    scenario.write_bytes(content)
    result = on_bounded_stack(runner.invoke, app, [command, str(scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    prefix = "error: " if command == "resolve" else f"error: cannot load {scenario}: "
    assert result.stderr.startswith(f"{prefix}Failed to load JSON from {scenario}: {reason}")
    assert result.stderr.count("\n") == 1


def test_show_invalid_scenario_exits_one(tmp_path):
    scenario = _write(tmp_path / "bad.json", {"stages": [{"name": "s", "request": {}}]})
    result = runner.invoke(app, ["show", str(scenario)])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"error: {scenario} is not a valid scenario — run `pytest-httpchain validate {scenario}` for details\n"


@pytest.mark.parametrize(("args", "direction"), [pytest.param([], "TD", id="default"), pytest.param(["--direction", "LR"], "LR", id="LR")])
def test_graph_emits_mermaid(chain_scenario, args, direction):
    result = runner.invoke(app, ["graph", *args, str(chain_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == f'flowchart {direction}\n    S0["1 · create"]\n    S1["2 · get"]\n    S0 -->|user_id| S1\n'


MAY_SKIP = [
    pytest.param({"skip_if": "{{ flag }}"}, id="skip-if"),
    pytest.param({"marks": ["skip"]}, id="skip-mark"),
    pytest.param({"marks": ["xfail"]}, id="xfail-mark"),
]


@pytest.mark.parametrize("may_skip", MAY_SKIP)
def test_graph_dots_the_edges_out_of_a_stage_that_may_skip(tmp_path, may_skip):
    """Its saves may never be made: the edge is drawn dotted."""
    maybe = {**_stage("maybe", "https://x.test/a", **may_skip), "response": [{"save": {"jmespath": {"x": "x"}}}]}
    sure = {**_stage("sure", "https://x.test/b"), "response": [{"save": {"jmespath": {"y": "y"}}}]}
    scenario = _write(tmp_path / "test_x.http.json", {"stages": [maybe, sure, _stage("reader", "https://x.test/{{ x }}/{{ y }}")]})
    result = runner.invoke(app, ["graph", str(scenario)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-2:] == ["    S0 -.->|x| S2", "    S1 -->|y| S2"]


@pytest.fixture(params=[{"skip_if": "{{ not stale }}"}, {"marks": ["xfail"]}], ids=["skip-if", "xfail-mark"])
def refresh_scenario(tmp_path, request) -> Path:
    """A token saved by `login`, re-saved by a `refresh` that may skip, read by `use`."""
    saves_token = [{"save": {"jmespath": {"token": "t"}}}]
    stages = [
        {**_stage("login", "https://x.test/login"), "response": saves_token},
        {**_stage("refresh", "https://x.test/refresh", **request.param), "response": saves_token},
        _stage("use", "https://x.test/{{ token }}"),
    ]
    return _write(tmp_path / "test_refresh.http.json", {"substitutions": [{"vars": {"stale": False}}], "stages": stages})


def test_show_text_lists_every_stage_a_name_may_come_from(refresh_scenario):
    """When `refresh` skips, `use` runs on the login's token: `show` names
    both, nearest first."""
    result = runner.invoke(app, ["show", str(refresh_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-1] == "    consumes: token (from #2 refresh, else #1 login)"


def test_show_json_says_which_stages_may_skip(refresh_scenario):
    result = runner.invoke(app, ["show", "--format", "json", str(refresh_scenario)])
    assert result.exit_code == 0, result.output
    assert [stage["may_skip"] for stage in json.loads(result.output)["stages"]] == [False, True, False]


def test_graph_draws_an_edge_from_the_producer_a_skipped_stage_falls_back_to(refresh_scenario):
    """The login's edge is solid, the refresh's dotted: dropping the login's
    drew `use` as depending on a stage that did not run."""
    result = runner.invoke(app, ["graph", str(refresh_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-2:] == ["    S0 -->|token| S2", "    S1 -.->|token| S2"]


@pytest.fixture
def connection_scenario(tmp_path) -> Path:
    """A login whose token the connection's params read, then three stages on the connection."""
    stages = [
        {**_stage("login", "https://x.test/login"), "response": [{"save": {"jmespath": {"token": "t"}}}]},
        {"name": "hello", "connection": {"name": "dev", "open": True}},
        {"name": "ping", "connection": {"name": "dev", "send": {"op": "ping"}, "expect": {}}},
        {"name": "bye", "connection": {"name": "dev", "drain": True, "close": True}},
    ]
    return _write(tmp_path / "test_conn.http.json", {"connections": {"dev": {"adapter": "m:A", "params": {"token": "{{ token }}"}}}, "stages": stages})


def test_show_text_reports_connection_stages(connection_scenario):
    """A connection stage shows its connection and the actions it sets; the
    stage that opens the connection consumes what its params read."""
    result = runner.invoke(app, ["show", str(connection_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[3:] == [
        "1 · login    GET https://x.test/login",
        "    saves:    token",
        "2 · hello    CONNECTION dev open",
        "    consumes: token (from #1 login)",
        "3 · ping    CONNECTION dev send·expect",
        "4 · bye    CONNECTION dev drain·close",
    ]


def test_show_json_reports_connection_stages(connection_scenario):
    result = runner.invoke(app, ["show", "--format", "json", str(connection_scenario)])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [(s["kind"], s["connection"], s["method"], s["url"]) for s in data["stages"]][1] == ("connection", "dev", "CONNECTION", "dev")
    assert data["connection_edges"] == [{"opener": 1, "user": 2, "connection": "dev"}, {"opener": 1, "user": 3, "connection": "dev"}]


def test_graph_draws_dashed_connection_edges_from_the_opener(connection_scenario):
    result = runner.invoke(app, ["graph", str(connection_scenario)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-3:] == ["    S0 -->|token| S1", '    S1 -.->|"connection: dev"| S2', '    S1 -.->|"connection: dev"| S3']


def test_graph_of_a_stageless_scenario_is_still_valid_mermaid(tmp_path):
    """An empty `stages` list has no nodes; the output must stay a parseable
    flowchart with a comment rather than a bare header or a crash."""
    scenario = _write(tmp_path / "test_empty.http.json", {"stages": []})
    result = runner.invoke(app, ["graph", str(scenario)])
    assert result.exit_code == 0, result.output
    assert result.output == "flowchart TD\n    %% (no stages)\n"


# --- import ---

HAR_EXAMPLE = Path(__file__).parent / "importers" / "example.har"


def _imported(result) -> dict:
    """The scenario an import printed, checked to be what ``validate`` passes."""
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def test_import_curl_prints_the_scenario_and_its_placeholders():
    result = runner.invoke(app, ["import", "curl", "curl -H 'Authorization: Bearer s3cret' 'https://api.test/v1/me?page=2'"])
    assert _imported(result) == {
        "description": "Imported from a curl command",
        "substitutions": [{"vars": {"api_token": "{{ env('API_TOKEN') }}"}}],
        "client": {"base_url": "https://api.test", "follow_redirects": False},
        "stages": [
            {
                "name": "get_v1_me",
                "request": {"url": "/v1/me", "params": {"page": "2"}, "auth": {"bearer": "{{ api_token }}"}},
                "response": [{"verify": {"status": "2xx"}}],
            }
        ],
    }
    assert result.stderr == ("note: secrets were left out of the scenario, which reads them from these environment variables:\n  API_TOKEN  the bearer token (stage get_v1_me)\n")


def test_import_curl_takes_the_words_a_shell_split():
    """Several arguments are the command's words; everything from the first
    on is the command's, its own -o included, which a warning names, since
    it may have been meant as the import's."""
    result = runner.invoke(app, ["import", "curl", "curl", "-o", "response.json", "-X", "POST", "https://api.test/items", "--json", '{"name": "a b"}'])
    stage = _imported(result)["stages"][0]
    assert stage["request"] == {"method": "POST", "url": "/items", "headers": {"Accept": "application/json"}, "body": {"json": {"name": "a b"}}}
    assert result.stderr == ("warning: Ignored -o 'response.json', the file curl writes its answer to: to write the scenario to a file, give import's -o before the command\n")


@pytest.mark.parametrize("first", ["-sSL", "-k", "--compressed"])
def test_import_curl_options_end_at_the_commands_first_word(first, tmp_path, monkeypatch):
    """The command's words may start with a curl flag the import does not
    have: a curl -o after it is still the command's, never the import's, so
    the scenario is not written where curl was to write its answer."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["import", "curl", first, "-o", "page.html", "https://api.test/a"])
    assert _imported(result)["stages"][0]["request"] == {"url": "/a"}
    assert "warning: Ignored -o 'page.html', the file curl writes its answer to" in result.stderr
    assert not (tmp_path / "page.html").exists()
    # The import's own, given first, are its own.
    result = runner.invoke(app, ["import", "curl", "--force", "-o", "out.json", first, "-o", "page.html", "https://api.test/a"])
    assert result.exit_code == 0
    assert json.loads((tmp_path / "out.json").read_text())["stages"][0]["request"] == {"url": "/a"}


def test_import_curl_options_go_before_a_whole_command():
    """A whole command in one argument, then more: the rest is refused, saying
    where it goes, rather than the command's words read as a URL."""
    result = runner.invoke(app, ["import", "curl", "curl https://api.test/a", "-o", "x.json"])
    assert result.exit_code == 2
    assert "the first argument holds a whole command, so nothing may follow it; give '-o x.json' before it, or the command as its words" in re.sub(
        r"[\s│]+", " ", _ANSI.sub("", result.stderr)
    )


def test_import_curl_reads_data_files_where_it_runs(tmp_path, monkeypatch):
    """curl reads a -d @file from the directory it runs in, and strips its
    line breaks: so does the import."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "form.txt").write_text("a=1&b=2\n")
    result = runner.invoke(app, ["import", "curl", "curl https://api.test/a -d @form.txt"])
    assert _imported(result)["stages"][0]["request"]["body"] == {"form": {"a": "1", "b": "2"}}
    assert result.stderr == ""


def test_import_writes_what_passes_validate_as_a_file(tmp_path):
    """What the import checks is the file as written, read back as
    ``validate`` and collection read it: a recorded body with a ``$ref``
    member, which the file's loader would resolve in a json body, passes
    ``validate`` (it is text), and the placeholders it needs are listed."""
    output = tmp_path / "test_schema.http.json"
    body = '{"properties": {"a": {"$ref": "#/definitions/a"}}, "definitions": {"a": {"type": "string"}}, "token": "s3cret"}'
    result = runner.invoke(app, ["import", "curl", "-o", str(output), f"curl https://api.test/schemas --json '{body}'"])
    assert result.exit_code == 0, result.output
    assert "note: Stage 'post_schemas': its JSON body is written as text: a json body could not hold its member '$ref'" in result.stderr
    assert "  TOKEN  JSON body member 'token' (stage post_schemas)\n" in result.stderr
    assert "s3cret" not in output.read_text()
    assert runner.invoke(app, ["validate", "--strict", str(output)]).output == f"{output}: OK\n"


@pytest.mark.parametrize(
    ("args", "stdin"),
    [
        pytest.param(["curl", "curl -d $'bad \\ud800' https://api.test/a"], None, id="curl"),
        pytest.param(
            ["har", "-"],
            '{"log": {"entries": [{"request": {"method": "POST", "url": "https://a.test/x", "postData": {"mimeType": "text/plain", "text": "bad \\ud800"}},'
            ' "response": {"status": 200}}]}}',
            id="har",
        ),
    ],
)
def test_import_of_a_lone_surrogate_exits_one(tmp_path, args, stdin):
    """A lone surrogate is no text, which no request sends and no UTF-8 file
    holds: a clean error, and no file."""
    output = tmp_path / "test_x.http.json"
    result = runner.invoke(app, ["import", args[0], "-o", str(output), *args[1:]], input=stdin)
    assert result.exit_code == 1
    assert re.search(r"error: What was recorded holds '\\ud800', a lone surrogate, which is no text \(line \d+ of the scenario\)\n$", result.stderr), result.stderr
    assert not output.exists()


def test_import_curl_lists_the_files_the_scenario_reads():
    result = runner.invoke(app, ["import", "curl", "curl -F 'doc=@report.pdf' --data-binary @body.bin https://api.test/a"])
    assert _imported(result)["stages"][0]["request"]["body"] == {"multipart": {"files": {"doc": "report.pdf"}}}
    assert result.stderr.endswith("note: the scenario reads these files, a relative path from the scenario's own directory: report.pdf\n")


def test_import_curl_reads_stdin():
    result = runner.invoke(app, ["import", "curl", "-"], input="curl https://api.test/a \\\n  -H 'X-Trace: 1'\ncurl https://api.test/b\n")
    scenario = _imported(result)
    assert scenario["description"] == "Imported from 2 curl requests"
    assert [stage["name"] for stage in scenario["stages"]] == ["get_a", "get_b"]


def test_import_curl_options_go_before_stdin():
    """Everything from the command's first word on is the command's, so an
    option after ``-`` would be a curl word: refused, saying where it goes."""
    result = runner.invoke(app, ["import", "curl", "-", "-o", "x.json"], input="curl https://api.test/a")
    assert result.exit_code == 2
    # typer boxes a usage error, wrapping its lines inside the box's borders.
    assert "'-' reads the command from stdin, so nothing may follow it; give '-o x.json' before it" in re.sub(r"[\s│]+", " ", _ANSI.sub("", result.stderr))


def test_import_curl_takes_the_curl_command_of_a_pipeline(tmp_path, monkeypatch):
    """A command piped into curl is not taken for URLs: a plain cat's file is
    what -d @- reads, and what curl's output goes to is named."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "order.json").write_text('{"sku": "A-1"}\n')
    command = "cat order.json | curl -X POST https://api.test/orders -H 'Content-Type: application/json' -d @- | jq .id"
    result = runner.invoke(app, ["import", "curl", command])
    assert _imported(result)["stages"][0]["request"] == {"method": "POST", "url": "/orders", "body": {"json": {"sku": "A-1"}}}
    assert result.stderr == "warning: Ignored what curl's output is piped to: jq .id\n"


def test_import_curl_warns_of_what_it_does_not_map():
    result = runner.invoke(app, ["import", "curl", "curl --retry 3 --frobnicate https://api.test/a"])
    _imported(result)
    assert result.stderr == "warning: Ignored the curl options the import does not map: --retry\nwarning: Ignored what is not a curl option: --frobnicate\n"


def test_import_reports_the_validators_warnings():
    """The scenario is validated as written; a warning is reported, and the
    scenario still written."""
    result = runner.invoke(app, ["import", "curl", """curl -H 'Content-Type: application/json' -d '{"{{k}}": 1}' https://api.test/a"""])
    _imported(result)
    assert "warning [HTTPCHAIN029]: " in result.stderr


@pytest.mark.parametrize(
    ("args", "error"),
    [
        pytest.param(["curl -sS"], "error: The curl command has no URL\n", id="no-url"),
        pytest.param(["curl 'https://api.test/a"], "error: The curl command has a single quote (') that is never closed\n", id="unclosed-quote"),
        pytest.param(["curl", "ftp://x.test/"], "error: The curl command's URL 'ftp://x.test/' is not http or https\n", id="not-http"),
        # Another program's command, whose words would be taken for URLs.
        pytest.param(["wget https://x.test/a"], "error: The command is not a curl command: 'wget https://x.test/a'\n", id="not-curl"),
        pytest.param(["wget", "https://x.test/a"], "error: The command is not a curl command: 'wget https://x.test/a'\n", id="not-curl-words"),
        # What no URL parser reads, and a file no file name can be.
        pytest.param(["curl -g 'http://[::1/x'"], "error: The curl command's URL 'http://[::1/x' is no URL: Invalid IPv6 URL\n", id="malformed-url"),
        pytest.param(
            ["curl 'http://[::1/x'"],
            "error: curl refuses the URL 'http://[::1/x' ([ is no range): curl reads {a,b} and [1-3] in a URL as sets and ranges, and -g sends the URL as written\n",
            id="malformed-glob",
        ),
        pytest.param(
            ["curl -d $'@a\\x00b' https://x.test/"],
            "error: The curl command reads the file 'a\\x00b', which cannot be: no file name holds a NUL character\n",
            id="nul-in-file-name",
        ),
        # A "Copy as cURL (cmd)" with plain quotes, pasted after the command
        # in a POSIX shell: its first line arrives, the ^ that ended it a
        # word. It was imported as the URL http://^ for validation to refuse.
        pytest.param(
            ["curl", "https://x.test/a", "^"],
            """error: The command looks like a curl command for Windows' cmd.exe (a browser's "Copy as cURL (cmd)"), not a curl command for a POSIX shell such as bash, """
            """which is what the import reads: copy the request as "cURL (bash)" (read as one for a POSIX shell: The curl command's URL '^' is no URL)\n""",
            id="cmd-copy-words",
        ),
        # A command for bash whose data starts with a ^ is no such copy.
        pytest.param(["curl", "-d", "^ERROR", "ws://x.test/grep"], "error: The curl command's URL 'ws://x.test/grep' is not http or https\n", id="caret-in-bash-words"),
        # The first line of a curl.exe command for PowerShell, its ` a word
        # where curl takes a URL. It was imported, the ` as a second stage's
        # URL http://`, and the scenario passed validate.
        pytest.param(
            ["curl.exe", "https://x.test/a", "`"],
            """error: The command looks like a PowerShell command (a browser's "Copy as PowerShell"), not a curl command for a POSIX shell such as bash, """
            """which is what the import reads: copy the request as "cURL (bash)" (read as one for a POSIX shell: The curl command's URL '`' is no URL)\n""",
            id="powershell-curl-words",
        ),
        # A command for bash whose last word is a `, a value, is no such
        # line: it was named one, whatever it was refused for.
        pytest.param(["curl", "-d", "`"], "error: The curl command has no URL\n", id="backtick-in-bash-words"),
        # A URL curl refuses for a tab in it. A URL parser reads it without
        # the tab, so its :// was not seen: it was imported with exit 0 as
        # the URL http://https://alice:s3cr3tpw@x.test/a, password and all.
        pytest.param(
            ["curl", "--ntlm", "https:/\t/alice:s3cr3tpw@x.test/a"],
            "error: The curl command's URL holds a control character ('\\t'), which curl refuses\n",
            id="tab-in-the-url",
        ),
    ],
)
def test_import_curl_of_what_is_no_command_exits_one(args, error):
    result = runner.invoke(app, ["import", "curl", *args])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == error


def test_import_curl_of_a_cmd_copy_shows_nothing_of_its_url():
    """An older "Copy as cURL (cmd)" given as text is refused at its first
    line, for the ``^`` ending it. The error quoted that line, the request's
    URL, and with it a key the import writes a placeholder for."""
    copy = 'curl "https://x.test/v1/orders?api_key=s3cr3t-k3y-0123456789" ^\n  -H "accept: application/json" ^\n  -H "authorization: Bearer hdr-t0ken-abcdefgh" ^\n  --compressed\n'
    result = runner.invoke(app, ["import", "curl", "-"], input=copy)
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == (
        """error: The text looks like a curl command for Windows' cmd.exe (a browser's "Copy as cURL (cmd)"), not a curl command for a POSIX shell such as bash, """
        """which is what the import reads: copy the request as "cURL (bash)" (read as one for a POSIX shell: Command 1: The curl command's URL '^' is no URL)\n"""
    )


_MALFORMED_HOST = "The curl command's URL is no URL: its host, or the credentials before it, are malformed"


@pytest.mark.parametrize(
    ("url", "message"),
    [
        pytest.param("https://alice:PW-S3CRET@x.test/a b?api_key=KEY-S3CRET", "The curl command's URL holds a space, which curl refuses: write it as %20", id="space"),
        pytest.param(
            "https://alice:PW-S3CRET@x.test/a\tb?api_key=KEY-S3CRET", "The curl command's URL holds a control character ('\\t'), which curl refuses", id="control-character"
        ),
        pytest.param(
            "https:////alice:PW-S3CRET@x.test/a?api_key=KEY-S3CRET", "The curl command's URL has more than three slashes after its scheme, which curl refuses", id="four-slashes"
        ),
        # A user and a password that starts with a slash, in which curl reads
        # a scheme, and a scheme written twice.
        pytest.param("alice:/PW-S3CRET@x.test/a?api_key=KEY-S3CRET", "The curl command's URL is not http or https: what comes before its :/ is neither", id="another-scheme"),
        pytest.param(
            "https:https://alice:PW-S3CRET@x.test/a?api_key=KEY-S3CRET", "The curl command's URL is not http or https: what comes before its :/ is neither", id="scheme-twice"
        ),
        # What no URL parser reads, whose own words can quote the host and
        # what is before it.
        pytest.param("https:/alice:PW-S3CRET[@x.test/a?api_key=KEY-S3CRET", _MALFORMED_HOST, id="malformed-after-one-slash"),
        pytest.param("https:///alice:PW-S3CRET\u2100@x.test/a?api_key=KEY-S3CRET", _MALFORMED_HOST, id="malformed-after-three-slashes"),
        pytest.param("https:alice:PW-S3CRET[@x.test/a?api_key=KEY-S3CRET&next=https://b", _MALFORMED_HOST, id="malformed-after-no-slash"),
    ],
)
def test_import_curl_refuses_a_url_without_showing_it(url, message):
    """A URL refused for what the import read past before (a space it
    imported, the password a placeholder) is refused without being quoted
    and, among several commands, without its command: the refusal showed
    the URL's password and its query's key, and a ``-u`` before it."""
    words = ["curl", "-g", "-u", "bob:USER-S3CRET", url]
    one = shlex.join(words)
    several = f"curl https://x.test/first\n{one}"
    for args, stdin, error in (
        (words, None, message),
        ([one], None, message),
        (["-"], one, message),
        ([several], None, f"Command 2: {message}"),
        (["-"], several, f"Command 2: {message}"),
    ):
        result = runner.invoke(app, ["import", "curl", *args], input=stdin)
        assert (result.exit_code, result.stdout, result.stderr) == (1, "", f"error: {error}\n")


def test_import_curl_reads_one_slash_after_the_scheme_as_curl_does():
    """curl requests ``https:/host`` as ``https://host``. The import took the
    word for a host named ``https:``, and wrote the URL's password into the
    stage's ``url`` and name."""
    result = runner.invoke(app, ["import", "curl", "curl", "https:/alice:S3CRET@x.test/a"])
    scenario = _imported(result)
    assert (scenario["client"]["base_url"], scenario["stages"]) == (
        "https://x.test",
        [{"name": "get_a", "request": {"url": "/a", "auth": {"basic": {"username": "alice", "password": "{{ api_password }}"}}}, "response": [{"verify": {"status": "2xx"}}]}],
    )
    assert "S3CRET" not in result.output


def test_import_curl_reads_a_url_in_the_query_of_a_url_without_a_scheme():
    """curl puts ``http://`` before a word that starts with no scheme, a
    ``://`` in its query or not. The import refused such a word as ``not
    http or https``."""
    result = runner.invoke(app, ["import", "curl", "curl", "x.test/login?next=https://y.test/home"])
    scenario = _imported(result)
    assert (scenario["client"]["base_url"], scenario["stages"][0]["request"]) == ("http://x.test", {"url": "/login", "params": {"next": "https://y.test/home"}})
    assert result.stderr == ""


def test_import_of_what_would_not_validate_writes_nothing(tmp_path):
    """A scenario the validator refuses is not written, and the command
    fails saying why."""
    output = tmp_path / "test_x.http.json"
    result = runner.invoke(app, ["import", "curl", "-o", str(output), "curl -X 'NOT A TOKEN' https://api.test/a"])
    assert result.exit_code == 1
    assert "error [HTTPCHAIN000]: Schema validation failed: stages -> 0 -> request -> method" in result.stderr
    assert result.stderr.endswith("error: the imported scenario would not pass validate, so it was not written\n")
    assert not output.exists()


def test_import_writes_the_output_file(tmp_path):
    output = tmp_path / "test_imported.http.json"
    result = runner.invoke(app, ["import", "curl", "--output", str(output), "curl https://api.test/a"])
    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert runner.invoke(app, ["validate", "--strict", str(output)]).output == f"{output}: OK\n"


@pytest.mark.parametrize(("args", "exit_code", "content"), [pytest.param([], 1, "keep", id="refused"), pytest.param(["--force"], 0, None, id="forced")])
def test_import_overwrites_only_with_force(tmp_path, args, exit_code, content):
    output = tmp_path / "test_imported.http.json"
    output.write_text("keep")
    result = runner.invoke(app, ["import", "curl", "-o", str(output), *args, "curl https://api.test/a"])
    assert result.exit_code == exit_code, result.output
    if content is None:
        assert json.loads(output.read_text())["stages"][0]["name"] == "get_a"
    else:
        assert output.read_text() == content
        assert result.stderr == f"error: {output} exists; pass --force to overwrite it\n"


@pytest.mark.parametrize("output", [pytest.param("", id="empty"), pytest.param(".", id="current-directory")])
@pytest.mark.parametrize("source", [pytest.param(["curl", "curl https://api.test/a"], id="curl"), pytest.param(["har", str(HAR_EXAMPLE)], id="har")])
def test_import_refuses_an_output_path_naming_no_file(tmp_path, monkeypatch, source, output):
    """A usage error, whichever typer is installed: up to 0.28 an empty one
    reached the import as the directory ``.``, to fail there (with --force,
    writing to it)."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["import", source[0], "-o", output, "--force", *source[1:]])
    assert result.exit_code == 2, result.output
    assert "Invalid value for '--output' / '-o'" in " ".join(_ANSI.sub("", result.stderr).replace("│", "").split())


def test_output_option_refuses_the_path_an_empty_word_becomes():
    """What typer up to 0.28 hands the callback for ``-o ''``, ``Path('')``
    (that is, ``.``), is refused; called here, as typer 0.29, the locked one,
    refuses the empty word before the callback would run."""
    with pytest.raises(typer.BadParameter, match="an empty path names no file"):
        _output_option(Path(""))


def test_import_into_a_missing_directory_exits_one(tmp_path):
    output = tmp_path / "missing" / "test_x.http.json"
    result = runner.invoke(app, ["import", "curl", "-o", str(output), "curl https://api.test/a"])
    assert result.exit_code == 1
    assert result.stderr.startswith(f"error: cannot write {output}: ")


def test_import_har():
    result = runner.invoke(app, ["import", "har", str(HAR_EXAMPLE)])
    scenario = _imported(result)
    assert scenario["description"] == "Imported from example.har"
    assert len(scenario["stages"]) == 7
    assert "note: Skipped 5 static assets: images, stylesheets, fonts and scripts the page loaded (--all keeps them)\n" in result.stderr
    assert "  COOKIE     the cookies prefs (stage get_root)\n" in result.stderr


def test_import_har_filters():
    result = runner.invoke(app, ["import", "har", "--all", "--include", "/api/", "--include", "static", "--exclude", r"\.png$", str(HAR_EXAMPLE)])
    assert [stage["name"] for stage in _imported(result)["stages"]] == [
        "get_static_app_css",
        "get_static_app_js",
        "get_static_vendor_js",
        "post_api_login",
        "get_api_me",
        "get_api_avatar_1",
        "post_api_search",
        "post_api_photos",
    ]


def test_import_har_reads_stdin():
    result = runner.invoke(app, ["import", "har", "-"], input=HAR_EXAMPLE.read_text())
    assert _imported(result)["description"] == "Imported from a HAR file"


def test_import_har_reads_stdin_with_a_byte_order_mark():
    """As a file may start with one, so may what stdin reads."""
    result = runner.invoke(app, ["import", "har", "-"], input=b"\xef\xbb\xbf" + HAR_EXAMPLE.read_bytes())
    assert _imported(result)["description"] == "Imported from a HAR file"


@pytest.mark.parametrize("argument", ["stdin", "./stdin"])
def test_import_har_of_a_file_named_stdin_is_described_by_its_name(tmp_path, monkeypatch, argument):
    """Only - reads standard input. A file named stdin was read as a file,
    but described as what standard input gives, since the description asked
    whether the source's name was "stdin"."""
    (tmp_path / "stdin").write_bytes(HAR_EXAMPLE.read_bytes())
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["import", "har", argument])
    assert _imported(result)["description"] == "Imported from stdin"


@pytest.mark.parametrize("option", ["--include", "--exclude"])
def test_import_har_refuses_a_pattern_that_is_no_regex(option):
    result = runner.invoke(app, ["import", "har", option, "(", str(HAR_EXAMPLE)])
    assert result.exit_code == 2
    assert "'(' is not a regular expression" in _ANSI.sub("", result.stderr)


@pytest.mark.parametrize(
    ("content", "error"),
    [
        pytest.param(b"{}", "error: {path} is not a HAR file: it has no log.entries list\n", id="not-a-har"),
        pytest.param(b"\xff\xfe", "error: cannot read {path}: ", id="not-utf8"),
        pytest.param(
            b'{"log": {"entries": [{"request": {"method": "GET", "url": "http://[::1/x"}, "response": {"status": 200}}]}}',
            "error: {path} is not a HAR file: its entry 1 has the URL 'http://[::1/x', which is no URL (Invalid IPv6 URL)\n",
            id="malformed-url",
        ),
    ],
)
def test_import_har_of_what_is_no_har_exits_one(tmp_path, content, error):
    path = tmp_path / "x.har"
    path.write_bytes(content)
    result = runner.invoke(app, ["import", "har", str(path)])
    assert result.exit_code == 1
    assert result.stderr.startswith(error.format(path=path))


def test_import_har_of_a_missing_file_exits_one(tmp_path):
    result = runner.invoke(app, ["import", "har", str(tmp_path / "missing.har")])
    assert result.exit_code == 1
    assert result.stderr.startswith(f"error: cannot read {tmp_path / 'missing.har'}: ")


# --- the encoding of the standard streams ---

# What Python gives a pipe or a file on Windows, up to 3.14, is the ANSI code
# page, and on any system what the locale or PYTHONIOENCODING names: here as
# the runner's charset. cp1252 has no Cyrillic; cp932 has, and lacks `é`
# and the `·` of `show`.
NAMED = {"stages": [_stage("создать", "https://x.test/{{ ghost }}"), _stage("café", "https://x.test/{{ ghost }}")]}
ACCENTED = 'curl https://api.test/a -H \'Content-Type: application/json\' -d \'{"name": "José", "city": "日本"}\''


def _runner(charset: str) -> CliRunner:
    return CliRunner(charset=charset, env={"COLUMNS": "200"})


@pytest.mark.parametrize("charset", ["cp1252", "cp932"])
@pytest.mark.parametrize("command", ["validate", "show"])
def test_a_report_escapes_what_the_stream_cannot_encode(tmp_path, charset, command):
    """A report for a reader keeps the stream's encoding, and writes a
    character it lacks as an escape: a stage named in another script, or the
    `·` of `show`, ended the command in a UnicodeEncodeError, a valid file
    failing the gate."""
    scenario = tmp_path / "test_named.http.json"
    scenario.write_text(json.dumps(NAMED, ensure_ascii=False), encoding="utf-8")
    expected = runner.invoke(app, [command, str(scenario)])
    result = _runner(charset).invoke(app, [command, str(scenario)])
    assert (result.exit_code, result.exception) == (0, None)
    assert result.stdout == expected.stdout.encode(charset, "backslashreplace").decode(charset)
    assert "создать" in expected.stdout
    assert "café" in expected.stdout
    assert ("\\u0441" in result.stdout, "caf\\xe9" in result.stdout) == (charset == "cp1252", charset == "cp932")


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["schema"], id="schema"),
        pytest.param(["resolve", "{scenario}"], id="resolve"),
        pytest.param(["graph", "{scenario}"], id="graph"),
        pytest.param(["validate", "--format", "json", "{scenario}"], id="validate-json"),
        pytest.param(["show", "--format", "json", "{scenario}"], id="show-json"),
        pytest.param(["import", "curl", ACCENTED], id="import-curl"),
        pytest.param(["import", "har", str(HAR_EXAMPLE)], id="import-har"),
    ],
)
def test_a_file_in_waiting_is_written_as_utf8_whatever_the_streams_encoding(tmp_path, args):
    """What a command prints to be kept as a file, a redirection away, is
    UTF-8, as every file the plugin reads is: here on a stream no byte of
    whose encoding is UTF-8's."""
    scenario = tmp_path / "test_named.http.json"
    scenario.write_text(json.dumps(NAMED, ensure_ascii=False), encoding="utf-8")
    args = [arg.format(scenario=scenario) if arg == "{scenario}" else arg for arg in args]
    expected = runner.invoke(app, args)
    result = _runner("utf-16").invoke(app, args)
    assert (result.exit_code, result.exception) == (expected.exit_code, None) == (0, None)
    assert result.stdout_bytes.decode("utf-8").replace("\r\n", "\n") == expected.stdout


@pytest.mark.parametrize("charset", ["cp1252", "cp932"])
def test_import_curl_writes_a_file_validate_reads_whatever_the_streams_encoding(tmp_path, charset):
    """`import ... > file` wrote the file in the code page: one `validate`
    then refused as not UTF-8, or none at all for a character it lacks."""
    result = _runner(charset).invoke(app, ["import", "curl", ACCENTED])
    assert (result.exit_code, result.exception) == (0, None)
    redirected = tmp_path / "test_c.http.json"
    redirected.write_bytes(result.stdout_bytes)
    assert runner.invoke(app, ["validate", "--strict", str(redirected)]).output == f"{redirected}: OK\n"
    assert json.loads(result.stdout_bytes)["stages"][0]["request"]["body"] == {"json": {"name": "José", "city": "日本"}}


@pytest.mark.parametrize("charset", ["cp1252", "cp932"])
@pytest.mark.parametrize(
    ("source", "given", "body"),
    [
        pytest.param("curl", ACCENTED, {"json": {"name": "José", "city": "日本"}}, id="curl"),
        pytest.param(
            "har",
            json.dumps(
                {
                    "log": {
                        "entries": [
                            {"request": {"method": "POST", "url": "https://a.test/x", "postData": {"mimeType": "text/plain", "text": "José 日本"}}, "response": {"status": 200}}
                        ]
                    }
                },
                ensure_ascii=False,
            ),
            {"text": "José 日本"},
            id="har",
        ),
    ],
)
def test_import_reads_stdin_as_utf8_whatever_the_streams_encoding(tmp_path, charset, source, given, body):
    """What stdin gives is a file's bytes, and a file is UTF-8: read in the
    code page, `José` became `JosÃ©` in a scenario that passed `validate`."""
    output = tmp_path / "test_b.http.json"
    result = _runner(charset).invoke(app, ["import", source, "-o", str(output), "-"], input=given.encode("utf-8"))
    assert (result.exit_code, result.exception) == (0, None), result.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["stages"][0]["request"]["body"] == body


@pytest.mark.parametrize("source", ["curl", "har"])
def test_import_of_stdin_that_is_not_utf8_exits_one(tmp_path, source):
    """Whatever the stream's encoding would have made of the bytes: here
    Latin-1 text, which cp1252 reads."""
    output = tmp_path / "test_b.http.json"
    result = _runner("cp1252").invoke(app, ["import", source, "-o", str(output), "-"], input="curl https://api.test/a -d 'name=José'".encode("latin-1"))
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "error: cannot read stdin: 'utf-8' codec can't decode byte 0xe9 in position 36: invalid continuation byte\n"
    assert not output.exists()


class _StdinClosed:
    """``sys`` as a process started with its standard input closed has it
    (``<&-``, a service manager, ``pythonw``): no stream at all."""

    stdin = None

    def __getattr__(self, name):
        return getattr(sys, name)


@pytest.mark.parametrize("source", ["curl", "har"])
def test_import_of_stdin_that_is_closed_exits_one(monkeypatch, source):
    """Python has no ``sys.stdin`` then, and reading it ended the command in
    an AttributeError's traceback: it is a stdin that cannot be read."""
    monkeypatch.setattr(cli_module, "sys", _StdinClosed())
    result = runner.invoke(app, ["import", source, "-"])
    assert (result.exit_code, result.stdout, result.stderr) == (1, "", "error: cannot read stdin: it is closed\n")


@pytest.mark.slow
@pytest.mark.skipif(sys.platform == "win32", reason="closes the standard input with a POSIX shell's <&-")
def test_a_process_whose_stdin_is_closed():
    """The same in a process of its own, started by a shell with ``<&-``."""
    command = [sys.executable, "-m", "pytest_httpchain.cli", "import", "curl", "-"]
    result = subprocess.run(["sh", "-c", 'exec "$@" <&-', "sh", *command], capture_output=True, env={**os.environ, "COLUMNS": "200"}, check=False)
    assert (result.returncode, result.stdout, result.stderr) == (1, b"", b"error: cannot read stdin: it is closed\n")


NO_CURRENT_DIRECTORY = (1, "", "error: cannot read the current directory: No such file or directory\n")
# What a command reads nothing from the current directory for: the scenario
# by its whole path, in a project whose pytest.ini sets the root.
SHOWN = "test_a.http.json\n1 stage(s)\n\n1 · s    GET https://x.test/a\n"


@pytest.mark.slow
@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not delete a directory a process is in")
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        # Its rootdir is where its pytest.ini is, and nothing is imported.
        pytest.param(["validate", "{scenario}"], (0, "{scenario}: OK\n", ""), id="validate-that-reads-nothing-from-it"),
        pytest.param(["validate", "--deep", "{scenario}"], NO_CURRENT_DIRECTORY, id="validate-the-deep-import-path"),
        pytest.param(["validate", "test_a.http.json"], NO_CURRENT_DIRECTORY, id="validate-a-relative-path"),
        pytest.param(["show", "{scenario}"], (0, SHOWN, ""), id="show-that-reads-nothing-from-it"),
        # The configuration that sets the depth is looked for from the path.
        pytest.param(["show", "test_a.http.json"], NO_CURRENT_DIRECTORY, id="show-a-relative-path"),
        pytest.param(["resolve", "test_a.http.json"], NO_CURRENT_DIRECTORY, id="resolve-a-relative-path"),
        pytest.param(["graph", "test_a.http.json"], NO_CURRENT_DIRECTORY, id="graph-a-relative-path"),
        # With the depth given, the load is what reads the path.
        pytest.param(["show", "--ref-parent-traversal-depth", "3", "test_a.http.json"], NO_CURRENT_DIRECTORY, id="show-loading-a-relative-path"),
        pytest.param(["resolve", "--ref-parent-traversal-depth", "3", "test_a.http.json"], NO_CURRENT_DIRECTORY, id="resolve-loading-a-relative-path"),
        # curl reads a -d @file from the directory it runs in.
        pytest.param(["import", "curl", "curl https://x.test/a"], NO_CURRENT_DIRECTORY, id="import-curl"),
    ],
)
def test_a_command_from_a_directory_that_was_deleted(project, tmp_path_factory, args, expected):
    """`validate` checks what a pytest run from the current directory would
    collect, and reads from it a relative path, the root where no
    configuration file sets it, and the `--deep` import path; `show`,
    `resolve` and `graph` read a path and its configuration from it, and
    `import curl` the files a command names. Deleted under the command (a
    build directory cleaned in another terminal), it ended such a run in a
    FileNotFoundError's traceback, or in an error that blamed the scenario:
    the run says what it could not read, and one that reads nothing from it
    goes on."""
    scenario = _write(project / "test_a.http.json", OK)
    gone = tmp_path_factory.mktemp("gone")
    command = [sys.executable, "-m", "pytest_httpchain.cli", *(arg.format(scenario=scenario) for arg in args)]
    result = subprocess.run(
        ["sh", "-c", 'cd "$0" && rmdir "$0" && exec "$@"', str(gone), *command], capture_output=True, encoding="utf-8", env={**os.environ, "COLUMNS": "200"}, check=False
    )
    assert (result.returncode, result.stdout, result.stderr) == tuple(part.format(scenario=scenario) if isinstance(part, str) else part for part in expected)


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["validate", "--deep", "{scenario}"], id="validate-the-deep-import-path"),
        pytest.param(["show", "test_a.http.json"], id="show-a-relative-path"),
        pytest.param(["resolve", "test_a.http.json"], id="resolve-a-relative-path"),
        pytest.param(["graph", "test_a.http.json"], id="graph-a-relative-path"),
        pytest.param(["graph", "--ref-parent-traversal-depth", "3", "test_a.http.json"], id="graph-loading-a-relative-path"),
        pytest.param(["resolve", "--ref-parent-traversal-depth", "3", "test_a.http.json"], id="resolve-loading-a-relative-path"),
        pytest.param(["import", "curl", "curl https://x.test/a"], id="import-curl"),
    ],
)
def test_a_command_without_a_current_directory_exits_one(project, monkeypatch, args):
    """Rows of the test above, in this process: the system call that reads
    the current directory fails as it does for one deleted. Windows makes a
    path absolute by a call of its own, which reads that directory too, and
    would find the one this process is really in."""
    scenario = _write(project / "test_a.http.json", OK)
    monkeypatch.chdir(project)
    absolute = os.path.abspath

    def deleted():
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(os, "getcwd", deleted)
    monkeypatch.setattr(os.path, "abspath", lambda path: absolute(path) if os.path.isabs(path) else deleted())
    result = runner.invoke(app, [arg.format(scenario=scenario) for arg in args])
    assert (result.exit_code, result.stdout, result.stderr) == NO_CURRENT_DIRECTORY


def test_validate_blames_the_current_directory_only_where_it_cannot_be_read(project, monkeypatch):
    """Any other error of the system's is raised as it was: it is no
    account of the current directory, which can be read."""
    refusal = PermissionError(13, "Permission denied")

    def refused(*args, **kwargs):
        raise refusal

    monkeypatch.setattr(cli_module, "validate_paths", refused)
    assert runner.invoke(app, ["validate", str(project)]).exception is refusal


def test_a_stream_that_takes_no_encoding_is_read_as_it_is(monkeypatch):
    """A standard stream a host replaced with its own, which cannot be told
    how to decode, gives the text it gives."""
    monkeypatch.setattr(sys, "stdin", io.StringIO("\ufeffcurl https://api.test/a"))
    assert _read_stdin() == "curl https://api.test/a"


def _cli(args: list[str], encoding: str, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    """The command in a process of its own, its standard streams pipes in
    ``encoding``, as PYTHONIOENCODING sets it over any locale or UTF-8 mode."""
    env = {**os.environ, "PYTHONIOENCODING": encoding, "COLUMNS": "200"}
    return subprocess.run([sys.executable, "-m", "pytest_httpchain.cli", *args], input=stdin, capture_output=True, env=env, check=False)


@pytest.mark.slow
@pytest.mark.parametrize("encoding", ["cp1252", "cp932"])
def test_a_process_whose_streams_are_in_a_code_page(tmp_path, encoding):
    """The commands of the tests above, run as a Windows CI runner runs
    them, stdout a pipe in the code page: none ends in a traceback, a report
    keeps the encoding, and what is a file in waiting is UTF-8."""
    scenario = tmp_path / "test_named.http.json"
    scenario.write_text(json.dumps(NAMED, ensure_ascii=False), encoding="utf-8")

    def text(args: list[str]) -> str:
        return runner.invoke(app, args).stdout

    for command in ("validate", "show"):
        done = _cli([command, str(scenario)], encoding)
        assert done.returncode == 0, done.stderr
        assert done.stdout.decode(encoding).replace("\r\n", "\n") == text([command, str(scenario)]).encode(encoding, "backslashreplace").decode(encoding)

    done = _cli(["graph", str(scenario)], encoding)
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode("utf-8").replace("\r\n", "\n") == text(["graph", str(scenario)])

    done = _cli(["import", "curl", ACCENTED], encoding)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["stages"][0]["request"]["body"] == {"json": {"name": "José", "city": "日本"}}

    output = tmp_path / "test_b.http.json"
    done = _cli(["import", "curl", "-o", str(output), "-"], encoding, stdin=ACCENTED.encode("utf-8"))
    assert done.returncode == 0, done.stderr
    assert json.loads(output.read_text(encoding="utf-8"))["stages"][0]["request"]["body"] == {"json": {"name": "José", "city": "日本"}}
