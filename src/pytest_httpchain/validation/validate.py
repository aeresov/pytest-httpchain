"""The validator's entry points: `validate_scenario` loads one scenario file
and reports everything found, `validate_paths` does so for every file a
command line's paths stand for, directories searched."""

import builtins
import os
import sys
import types
from collections.abc import Collection, Generator, Iterator, Sequence
from contextlib import contextmanager
from importlib.machinery import ModuleSpec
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
    what the files checked so far imported that the next path finds
    elsewhere is forgotten (`_forget_modules_found_elsewhere`), so that a
    module both projects name alike is its own. The setting is read, and
    one pytest would refuse stops the run, only with ``deep``: nothing else
    imports.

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
    # named by an absolute and by a relative path, which sort apart) had its
    # own modules forgotten for the files between, and imported them a
    # second time.
    order = list(range(len(targets)))
    if deep:
        first: dict[tuple[str, ...], int] = {}

        def path_first_at(index: int) -> int:
            target = targets[index][1]
            if isinstance(target, ValidateResult):
                return index
            return first.setdefault(tuple(import_path([*(syspaths or []), *target.pythonpath])), index)

        order.sort(key=path_first_at)
    results: dict[int, ValidateResult] = {}
    # The modules the process held before the run, what the ones the run
    # imported have imported themselves, and the import path (`import_path`)
    # the file validated last imported its own under: None before the first.
    held = set(sys.modules)
    imports = _Imports(held)
    imported_under: list[str] | None = None
    for index in order:
        path, target = targets[index]
        if isinstance(target, ValidateResult):
            results[index] = target
            continue
        file_syspaths = [*(syspaths or []), *target.pythonpath]
        if not deep:
            results[index] = validate_scenario(path, ref_parent_traversal_depth=target.depth, root_path=target.root, syspaths=file_syspaths)
            continue
        searched = import_path(file_syspaths)
        if imported_under is not None and searched != imported_under:
            _forget_modules_found_elsewhere(searched, imported_under, held, imports.by)
        imported_under = searched
        with imports.recorded():
            results[index] = validate_scenario(path, ref_parent_traversal_depth=target.depth, root_path=target.root, deep=True, syspaths=file_syspaths)
    return [(path, results[index]) for index, (path, _) in enumerate(targets)]


class _Imports:
    """What each module a deep run imported has imported itself: the names,
    as ``sys.modules`` keys them, whether or not the import found a module.
    A module that stays for the next file (`_forget_modules_found_elsewhere`)
    holds what it imported, so it is that file's own only while those are.

    Recorded while a file is checked (`recorded`) by a function put in
    place of ``builtins.__import__``, which every ``import`` statement
    calls. What a module imports by other means (``importlib.import_module``)
    is not seen. The modules the process held before the run (``held``)
    stay whatever happens: neither what they import is kept here, nor that
    one of them was imported."""

    def __init__(self, held: Collection[str]) -> None:
        self.held = held
        self.by: dict[str, set[str]] = {}

    @contextmanager
    def recorded(self) -> Generator[None]:
        """While this is entered, every import is recorded once it is made."""
        original = builtins.__import__

        def record(name: Any, globals: Any = None, locals: Any = None, fromlist: Any = (), level: Any = 0) -> Any:
            try:
                return original(name, globals, locals, fromlist, level)
            finally:
                self._record(name, globals, fromlist, level)

        builtins.__import__ = record  # ty: ignore[invalid-assignment]
        try:
            yield
        finally:
            # A function a module checked put round this one is left: that
            # module relies on it, and it still reaches the original.
            if builtins.__import__ is record:
                builtins.__import__ = original

    def _record(self, name: Any, globals: Any, fromlist: Any, level: Any) -> None:
        """One call of ``__import__``, as the statement ``import name`` or
        ``from name import fromlist`` makes it in a module whose namespace
        is ``globals``; ``level`` counts the dots of a relative import,
        whose ``name`` is taken from the module's package as the import
        system takes it. A name of ``fromlist`` is recorded where it is a
        module: what ``from package import module`` imported."""
        try:
            importer = globals["__name__"]
            if importer in self.held:
                return
            if level:
                package = importer if "__path__" in globals else importer.rpartition(".")[0]
                above = package.rsplit(".", level - 1)[0]
                name = f"{above}.{name}" if name else above
            names = [name, *(module for item in fromlist or () if (module := f"{name}.{item}") in sys.modules)]
            self.by.setdefault(importer, set()).update(name for name in names if name not in self.held)
        except Exception:
            # Whatever the call was given, the import system has answered
            # it: what cannot be read as an import statement's is none.
            return


def _forget_modules_found_elsewhere(searched: Sequence[str], before: Sequence[str], held: Collection[str], imports: dict[str, set[str]]) -> None:
    """Drops from ``sys.modules`` what a file whose import path is
    ``searched`` would not import itself, before it is checked: the modules
    the files ahead of it imported, under the path ``before``, that an
    import under ``searched`` finds in another file, or in none. Kept, such
    a module stands in for the file's own project's module of the same name
    (``helpers``, ``checks``), or for one that project lacks, and the file
    is checked against another project's code.

    What an import finds is asked of the finders on ``sys.meta_path``
    (`_find`), as the import system asks them, with ``sys.path`` set to
    ``searched`` meanwhile: the one that looks in its directories, and one
    an editable install put there, which finds its package wherever the
    path leads.

    A module goes with its submodules. One found in the file it was
    imported from stays: a directory both projects list, the standard
    library, a third-party package, which may not import twice. One that is
    not found stays too unless a directory of ``before`` held it: what a
    project's code found by its own means (a directory it put on
    ``sys.path`` itself, a file it loaded by its path) no import path of
    the run accounts for. What is no module found in a file (a ``None``, a
    stand-in the project's code made) stays likewise where nothing is found
    under its name, and goes where something is: the file's own run imports
    that. Every module in ``held``, the ones the process had before the
    run, stays.

    A package without an ``__init__.py`` holds no code of its own, and its
    directories follow ``sys.path``: found as such a package again, it
    stays, and its submodules are held to the directories found for it,
    each as a module of its own.

    Then what imported a module that went goes too (``imports``, what each
    module imported: `_Imports`), and so on until nothing more does: a
    shared module that imported its ``settings`` from the project has the
    first project's bound in it. So does what made an import that left no
    module (one it does without where the module is missing) and that
    finds another now than under ``before``.

    Nothing here ends the run: a module that cannot be told of, because a
    finder raises for its name, is left alone. None is read but for where
    it came from, and that past its own attribute access (`_namespace`),
    which loads a module whose import was put off."""
    names = [name for name in list(sys.modules) if isinstance(name, str)]
    submodules: dict[str, list[str]] = {}
    for name in names:
        submodules.setdefault(name.rpartition(".")[0], []).append(name)
    stale: list[str] = []

    def judge(name: str, path: Sequence[str] | None) -> None:
        """Whether ``name`` is stale, looked for in ``path``: for a
        submodule the directories of the package holding it, else None,
        the import path."""
        try:
            spec = _spec(sys.modules[name])
            namespace = spec is not None and _is_namespace(spec)
            # A module held is looked for only to get to the submodules of
            # one without a file.
            if name in held and not namespace:
                return
            found = _find(name, path)
            if namespace and found is not None and _is_namespace(found):
                for submodule in submodules.get(name, ()):
                    judge(submodule, list(found.submodule_search_locations or ()))
            elif found is None:
                if spec is not None and (spec.has_location or namespace) and any(directory in before for directory in _found_in(name, spec)):
                    stale.append(name)
            elif spec is None or not _same_module(spec, found):
                stale.append(name)
        except Exception:
            # What cannot be told of (a finder that raises for the name) is
            # left alone: the rule ends no run.
            return

    gone: set[str] = set()

    def forget(root: str) -> None:
        """``root`` goes, with its submodules, but for those the process
        held. So does the attribute a package that stays has for a module
        that goes: ``from package import module`` takes it where there is
        one, and imports nothing."""
        for name in names:
            if name not in held and (name == root or name.startswith(f"{root}.")):
                module = sys.modules.pop(name, None)
                imports.pop(name, None)
                gone.add(name)
                package, _, attribute = name.rpartition(".")
                attributes = _namespace(sys.modules.get(package))
                if module is not None and attributes.get(attribute) is module:
                    del attributes[attribute]

    found_another: dict[str, bool] = {}

    def otherwise(name: str) -> bool:
        """Whether an import of ``name`` no longer gives what the module
        that made it has: the module imported went, or the import left
        none, and finds another now than it did."""
        if name in sys.modules:
            return False
        if name not in gone and name not in found_another:
            try:
                now = _import_finds(name)
                with _sys_path(before):
                    was = _import_finds(name)
                found_another[name] = (was is None) != (now is None) or (was is not None and now is not None and not _same_module(was, now))
            except Exception:
                found_another[name] = False
        return name in gone or found_another[name]

    with _sys_path(searched):
        for name in submodules.get("", ()):
            judge(name, None)
        for root in stale:
            forget(root)
        while importers := [importer for importer, imported in list(imports.items()) if importer in sys.modules and any(otherwise(name) for name in imported)]:
            for importer in importers:
                forget(importer)
                # Whatever became of it, it is judged once.
                imports.pop(importer, None)


@contextmanager
def _sys_path(path: Sequence[str]) -> Generator[None]:
    """``sys.path`` holding ``path`` meanwhile, for what is looked for there."""
    saved = list(sys.path)
    sys.path[:] = path
    try:
        yield
    finally:
        sys.path[:] = saved


def _namespace(module: object) -> dict[str, Any]:
    """The attributes of a module, read without the module's own attribute
    access: a module whose import was put off (`importlib.util.LazyLoader`)
    loads when one is read the usual way, ``__dict__`` too. What is no
    module has none."""
    return types.ModuleType.__getattribute__(module, "__dict__") if isinstance(module, types.ModuleType) else {}


def _spec(module: object) -> ModuleSpec | None:
    """Where the import system found ``module``, None for what it did not
    find: what a project's code put in ``sys.modules`` itself."""
    spec = _namespace(module).get("__spec__")
    return spec if isinstance(spec, ModuleSpec) else None


def _find(name: str, path: Sequence[str] | None) -> ModuleSpec | None:
    """What an import of ``name`` finds now: the first answer of the
    finders on ``sys.meta_path``, each asked as the import system asks it,
    with ``path`` the directories of the package holding a submodule, and
    None for a module of no package, which they look for on ``sys.path``."""
    for finder in list(sys.meta_path):
        find_spec = getattr(finder, "find_spec", None)
        if find_spec is not None and (found := find_spec(name, path, None)) is not None:
            return found
    return None


def _import_finds(name: str) -> ModuleSpec | None:
    """What an import of ``name``, which ``sys.modules`` does not hold,
    comes to first: the outermost of its packages that is not imported, or
    the module itself, looked for where the import system looks; None
    where it finds none, or a module above it is no package."""
    path: Sequence[str] | None = None
    reached = ""
    for part in name.split("."):
        reached = f"{reached}.{part}" if reached else part
        if reached not in sys.modules:
            return _find(reached, path)
        path = _namespace(sys.modules[reached]).get("__path__")
        if path is None:
            break
    return None


def _is_namespace(spec: ModuleSpec) -> bool:
    """Whether ``spec`` is that of a package without an ``__init__.py``,
    which has directories and no file."""
    return spec.origin is None and spec.submodule_search_locations is not None


def _same_module(spec: ModuleSpec, found: ModuleSpec) -> bool:
    """Whether ``found`` is the module ``spec`` is of: both of one origin,
    which for a module in a file is that file, under any of its names."""
    if spec.origin is None or found.origin is None or spec.has_location != found.has_location:
        return False
    return spec.origin == found.origin or (spec.has_location and os.path.realpath(spec.origin) == os.path.realpath(found.origin))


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
