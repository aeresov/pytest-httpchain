"""The validator's entry points: `validate_scenario` loads one scenario file
and reports everything found, `validate_paths` does so for every file a
command line's paths stand for, directories searched."""

import os
import sys
import sysconfig
import types
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any, NamedTuple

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
    run's root does not hold, its own project's, as its depth is. The files
    of one import path are checked together, and before those of the next
    the projects' modules the run has imported are forgotten
    (`_forget_projects_modules`), so that a module both projects name alike
    is its own. The setting is read, and one pytest would refuse stops the
    run, only with ``deep``: nothing else imports.

    One process makes one deep call, as the command line does: what a deep
    call imported stays in ``sys.modules``, and a later call takes it for
    the process's own, which it never forgets.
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
    # The order the files are checked in: the report's, but for a deep run,
    # which checks the files of one import path together, the paths in the
    # order their first files come in. A path the run came back to (three
    # projects, the first and the third sharing their helpers; one project
    # named by an absolute and by a relative path, which sort apart) would
    # have its own modules imported a second time. The paths are compared as
    # they are here, before a module can change the current directory.
    order = list(range(len(targets)))
    import_paths: dict[int, list[str]] = {}
    if deep:
        import_paths = {index: import_path([*(syspaths or []), *target.pythonpath]) for index, (_, target) in enumerate(targets) if isinstance(target, _Bounds)}
        first: dict[tuple[str, ...], int] = {}
        order.sort(key=lambda index: first.setdefault(tuple(import_paths[index]), index) if index in import_paths else index)
    results: dict[int, ValidateResult] = {}
    # The modules the process held before the run, and the import path of the
    # file validated last: None before the first.
    held = set(sys.modules)
    imported_under: list[str] | None = None
    for index in order:
        path, target = targets[index]
        if isinstance(target, ValidateResult):
            results[index] = target
            continue
        if deep:
            if import_paths[index] != imported_under:
                _forget_projects_modules(held)
            imported_under = import_paths[index]
        file_syspaths = [*(syspaths or []), *target.pythonpath]
        results[index] = validate_scenario(path, ref_parent_traversal_depth=target.depth, root_path=target.root, deep=deep, syspaths=file_syspaths)
    return [(path, results[index]) for index, (path, _) in enumerate(targets)]


def _forget_projects_modules(held: Collection[str]) -> None:
    """Drops from ``sys.modules`` the modules the run has imported (those
    not in ``held``, the names the process had before the run), but for the
    standard library's and the installed packages': the files of the next
    import path are checked against the modules their own run imports, not
    against those another project's code left under the same names.

    A module goes or stays with all the run imported of its top-level
    package, by where that package is (`_is_installed`). One without an
    ``__init__.py`` is where the modules imported of it are: it stays only
    if all of them are installed. One the process held finds its modules in
    its own directories, whatever the import path, and keeps them, but for
    one without an ``__init__.py``, whose directories follow ``sys.path``.

    The limits. A module that two projects find in one directory is
    imported once for each, as is one of an editable install, or of an
    installed package the earlier project adds modules to, so its
    import-time code runs again in this process, where a module that may be
    imported once fails. An installed package stays as an earlier project's
    code left it: with the settings it read, a metric registered in it,
    another name it was given in ``sys.modules``. It stays, too, for a
    project that has a module of its own under its name."""
    imported: dict[str, list[str]] = {}
    for name in list(sys.modules):
        if isinstance(name, str) and name not in held:
            imported.setdefault(name.partition(".")[0], []).append(name)
    for package, names in imported.items():
        stays = _is_installed(sys.modules.get(package))
        if stays is None:
            found = [_is_installed(sys.modules[name]) for name in names]
            stays = True in found and False not in found
        elif package in held:
            stays = True
        for name in names if not stays else ():
            del sys.modules[name]
            # A package that is held has it as an attribute too, which `from
            # package import module` takes, and imports nothing.
            above, _, attribute = name.rpartition(".")
            _attributes(sys.modules.get(above)).pop(attribute, None)


def _is_installed(module: object) -> bool | None:
    """Whether ``module`` is of the standard library or an installed
    package: built in or frozen, or with its file, and for a package every
    directory it looks for its modules in, below the standard library or a
    directory named as installers name theirs. So neither is an installed
    package extended into a project's directory (`pkgutil.extend_path`),
    nor a stand-in a project's code made, which is in no file. None for a
    package without an ``__init__.py``, which has no place of its own."""
    attributes = _attributes(module)
    file, directories = attributes.get("__file__"), attributes.get("__path__")
    try:
        if file is None:
            if getattr(attributes.get("__spec__"), "origin", None) in ("built-in", "frozen"):
                return True
            return None if directories is not None else False
        # By its real path: the interpreter may reach a part of it by a link.
        library = os.path.realpath(sysconfig.get_path("stdlib"))
        return all(
            not {"site-packages", "dist-packages"}.isdisjoint(Path(place).parts) or Path(os.path.realpath(place)).is_relative_to(library)
            for place in (os.path.dirname(file), *(directories or ()))
        )
    except Exception:
        # A stand-in may hold anything for its place: one that cannot be
        # read is no installed package's.
        return False


def _attributes(module: object) -> dict[str, Any]:
    """The attributes of a module, read past the module's own attribute
    access, which loads one whose import was put off
    (`importlib.util.LazyLoader`). What is no module has none."""
    return types.ModuleType.__getattribute__(module, "__dict__") if issubclass(type(module), types.ModuleType) else {}
