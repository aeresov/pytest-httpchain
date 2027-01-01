"""The validator's entry points: `validate_scenario` loads one scenario file
and reports everything found, `validate_paths` does so for every file a
command line's paths stand for, directories searched."""

import os
import sys
import types
from collections.abc import Collection, Iterator, Sequence
from importlib.machinery import ModuleSpec, PathFinder
from pathlib import Path
from typing import NamedTuple

from pytest_httpchain.body_schema import ReferenceBounds
from pytest_httpchain.constants import DEFAULT_REF_PARENT_TRAVERSAL_DEPTH, SCENARIO_FILE_EXTENSIONS
from pytest_httpchain.scenario_files import find_scenario_files
from pytest_httpchain.validation.deep import check_scenario_deep, import_path
from pytest_httpchain.validation.diagnostics import Diagnostic, DiagnosticCode, ValidateResult, diag, result
from pytest_httpchain.validation.discovery import absolute, configured_depth, configured_pythonpath, configured_suffix, pytest_rootdir
from pytest_httpchain.validation.loader import load_with_diagnostics, resolve_root_path
from pytest_httpchain.validation.semantic import check_scenario, describe_scenario


class _Bounds(NamedTuple):
    """The root and the parent traversal depth a file's references are held
    to, and the ``pythonpath`` directories its deep checks import from."""

    root: Path
    depth: int
    pythonpath: list[Path]


def validate_scenario(
    path: Path,
    ref_parent_traversal_depth: int = DEFAULT_REF_PARENT_TRAVERSAL_DEPTH,
    root_path: Path | None = None,
    deep: bool = False,
    syspaths: list[Path] | None = None,
) -> ValidateResult:
    """Validate a scenario file: existence, JSON, ``$ref``, schema, then the
    semantic checks — and with ``deep``, the opt-in import/file checks.

    References are held to ``root_path``, by default pytest's rootdir for a
    run on the file (`resolve_root_path`)."""
    diagnostics: list[Diagnostic] = []

    # By os.path, here and in `validate_paths`: a path the system refuses to
    # look for (a name too long, a directory that may not be searched) is
    # not there, where Path's own tests raise up to Python 3.13.
    if not os.path.exists(path):
        return result([diag(DiagnosticCode.FILE_NOT_FOUND, f"File not found: {path}")])

    if not os.path.isfile(path):
        return result([diag(DiagnosticCode.NOT_A_FILE, f"Path is not a file: {path}")])

    if path.suffix.lower() not in SCENARIO_FILE_EXTENSIONS:
        expected = " or ".join(f"'{extension}'" for extension in SCENARIO_FILE_EXTENSIONS)
        diagnostics.append(
            diag(
                DiagnosticCode.WRONG_EXTENSION,
                f"File has extension '{path.suffix}' but expected {expected}. Consider renaming to use one of these extensions.",
                location=str(path),
            )
        )

    if root_path is None:
        root_path = resolve_root_path(path)

    # Load diagnostics are collected rather than returned early, so ambiguity
    # warnings earned by earlier references are still reported.
    loaded, load_diagnostics = load_with_diagnostics(path, root_path=root_path, ref_parent_traversal_depth=ref_parent_traversal_depth)
    diagnostics.extend(load_diagnostics)
    if loaded is None:
        return result(diagnostics)

    scenario, test_data = loaded
    diagnostics.extend(check_scenario(scenario, test_data))

    if deep:
        # The bounds the load held the scenario's references to, for its body schemas'.
        ref_bounds = ReferenceBounds(root_path, ref_parent_traversal_depth)
        diagnostics.extend(check_scenario_deep(scenario, syspaths=syspaths, scenario_dir=path.parent, ref_bounds=ref_bounds))

    return result(diagnostics, describe_scenario(scenario, test_data))


def validate_paths(
    paths: Sequence[Path],
    suffix: str | None = None,
    ref_parent_traversal_depth: int | None = None,
    root_path: Path | None = None,
    deep: bool = False,
    syspaths: list[Path] | None = None,
) -> list[tuple[Path, ValidateResult]]:
    """Validate what each of ``paths`` stands for, sorted by path.

    A directory stands for the scenario files under it (`find_scenario_files`),
    named by ``suffix``, or when that is None by the suffix pytest's
    configuration sets for these paths (`configured_suffix`, read at the first
    directory); anything else for itself, a file validated whatever its name
    (`validate_scenario`). A file reached twice, as ``tests tests/api`` reach
    ``tests/api``'s, is validated once, under the path it was first reached
    by. A directory holding no scenario file is a result of its own, an
    ``HTTPCHAIN039`` error: a mistyped path, or a suffix that names no file,
    must not pass as a clean run.

    The results are sorted by their paths, compared name by name
    (`Path.parts`), whatever order ``paths`` come in: a report that does not
    depend on how a shell or ``find`` listed the arguments. Within a directory
    that is the order pytest collects in (`find_scenario_files`).

    Every directory is searched, and every file's depth read, before any
    file is validated, so the `DiscoveryError` of a directory that cannot be
    searched (or of a configuration file that cannot be read, or a depth it
    sets that pytest would refuse) stops the run before it has done any
    work.

    References are held to ``root_path``, by default to the rootdir pytest
    would determine for a run on ``paths`` (`pytest_rootdir`): one root for
    every file, as a pytest run has, where a root derived for each file
    alone could be narrower than the run's and reject a reference it
    resolves. They climb at most ``ref_parent_traversal_depth`` parent
    directories, when that is None the depth pytest's configuration sets for
    these paths (`configured_depth`). A file the run's root does not hold
    (files of two projects in one run, the run's root the first one's),
    unless ``root_path`` is given, is held to the root, and the depth, pytest
    gives it alone, its own project's: the run's root would fail every
    reference it makes, and the run's depth is the other project's.

    With ``deep``, user modules are imported from ``syspaths``, then from
    the ``pythonpath`` directories pytest's configuration names for these
    paths (`configured_pythonpath`), where a run finds them: for a file the
    run's root does not hold, its own project's, as its depth is, and what
    the files before it imported that its own import path finds elsewhere
    is forgotten first (`_forget_modules_found_elsewhere`), so that a
    module both projects name alike is its own. The setting is read, and
    one pytest would refuse stops the run, only with ``deep``: nothing else
    imports.
    """
    run_root = root_path if root_path is not None else pytest_rootdir(paths)
    run_depth = ref_parent_traversal_depth if ref_parent_traversal_depth is not None else configured_depth(paths)
    run_pythonpath = configured_pythonpath(paths) if deep else []

    def bounds(path: Path) -> _Bounds:
        """The root and the depth ``path``'s references are held to, and
        the ``pythonpath`` of its project. A path that is no file is
        reported as such before any is used: it takes the run's, and no
        configuration is read for it."""
        if root_path is not None or not os.path.isfile(path) or absolute(path).is_relative_to(run_root):
            return _Bounds(run_root, run_depth, run_pythonpath)
        depth = ref_parent_traversal_depth if ref_parent_traversal_depth is not None else configured_depth([path])
        return _Bounds(pytest_rootdir([path]), depth, configured_pythonpath([path]) if deep else [])

    # Each path's result, a directory's found in the search, or the root and
    # the depth the file is to be validated with.
    targets: list[tuple[Path, ValidateResult | _Bounds]] = []
    seen: set[str] = set()

    def add(path: Path, found: ValidateResult | None = None) -> None:
        # Compared as pytest compares arguments (`absolute`), and as text: a
        # Path compares case-insensitively on Windows.
        key = str(absolute(path))
        if key not in seen:
            seen.add(key)
            # A file's bounds are read here, before the first file is
            # validated: a depth pytest would refuse in its own project's
            # configuration stops the run before it has done any work too.
            targets.append((path, found if found is not None else bounds(path)))

    for path in paths:
        if not os.path.isdir(path):
            add(path)
            continue
        if suffix is None:
            suffix = configured_suffix(paths)
        files = list(find_scenario_files(path, suffix))
        if not files:
            names = " or ".join(f"test_<name>.{suffix}{extension}" for extension in SCENARIO_FILE_EXTENSIONS)
            add(path, result([diag(DiagnosticCode.NO_SCENARIO_FILES, f"No scenario files named {names} in directory: {path}")]))
        for file in files:
            add(file)

    targets.sort(key=lambda target: target[0].parts)
    results: list[tuple[Path, ValidateResult]] = []
    # The modules the process held before the run, and the import path
    # (`import_path`) the file validated last imported its own under.
    held = set(sys.modules)
    imported_under: list[str] = []
    for path, target in targets:
        if isinstance(target, ValidateResult):
            results.append((path, target))
            continue
        file_syspaths = [*(syspaths or []), *target.pythonpath]
        if deep and (searched := import_path(file_syspaths)) != imported_under:
            _forget_modules_found_elsewhere(searched, imported_under, held)
            imported_under = searched
        found = validate_scenario(path, ref_parent_traversal_depth=target.depth, root_path=target.root, deep=deep, syspaths=file_syspaths)
        results.append((path, found))
    return results


def _forget_modules_found_elsewhere(searched: Sequence[str], before: Collection[str], held: Collection[str]) -> None:
    """Drops from ``sys.modules`` what a file whose import path is
    ``searched`` would not import itself, before it is checked: the modules
    the files ahead of it imported, under the path ``before``, that
    ``searched`` finds in another file, or in none. Kept, such a module
    stands in for the file's own project's module of the same name
    (``helpers``, ``checks``), or for one that project lacks, and the file
    is checked against another project's code.

    A module goes with its submodules. One ``searched`` finds in the file
    it was imported from stays: a directory both projects list, the
    standard library, a third-party package, which may not import twice.
    One it does not find stays too unless a directory of ``before`` held
    it: what a project's code found by its own means (a directory it put on
    ``sys.path`` itself, a file it loaded by its path) no import path of
    the run accounts for. So does what is no module found in a file, and
    every module in ``held``, the ones the process had before the run.

    A package without an ``__init__.py`` holds no code of its own, and its
    directories follow ``sys.path``: found as such a package again, it
    stays, and its submodules are held to the directories ``searched``
    finds for it, each as a module of its own."""
    submodules: dict[str, list[str]] = {}
    for name in sys.modules:
        submodules.setdefault(name.rpartition(".")[0], []).append(name)
    stale: list[str] = []

    def judge(name: str, path: Sequence[str]) -> None:
        """Whether ``name`` is stale, looked for in ``path``: the import
        path, or for a submodule the directories of the package holding
        it."""
        module = sys.modules[name]
        spec = module.__dict__.get("__spec__") if isinstance(module, types.ModuleType) else None
        if not isinstance(spec, ModuleSpec):
            return
        namespace = _is_namespace(spec)
        # A built-in module's origin is no file; a module held is looked
        # for only to get to the submodules of one without a file.
        if not namespace and (name in held or not spec.has_location):
            return
        found = PathFinder.find_spec(name, path)
        if namespace and found is not None and _is_namespace(found):
            for submodule in submodules.get(name, ()):
                judge(submodule, list(found.submodule_search_locations or ()))
        elif found is None:
            if any(directory in before for directory in _found_in(name, spec)):
                stale.append(name)
        elif spec.origin is None or found.origin is None or os.path.realpath(spec.origin) != os.path.realpath(found.origin):
            stale.append(name)

    for name in submodules.get("", ()):
        judge(name, searched)
    for name in list(sys.modules):
        if name not in held and any(name == root or name.startswith(f"{root}.") for root in stale):
            del sys.modules[name]


def _is_namespace(spec: ModuleSpec) -> bool:
    """Whether ``spec`` is that of a package without an ``__init__.py``,
    which has directories and no file."""
    return spec.origin is None and spec.submodule_search_locations is not None


def _found_in(name: str, spec: ModuleSpec) -> Iterator[str]:
    """The directories of an import path that the module ``name`` was found
    in: the one its file is in, or its directory for a package (each of
    them, for one without an ``__init__.py``), and for a submodule the one
    as many levels above as packages hold it."""
    locations = spec.submodule_search_locations
    for place in locations if locations is not None else [spec.origin or ""]:
        for _ in range(name.count(".") + 1):
            place = os.path.dirname(place)
        yield place
