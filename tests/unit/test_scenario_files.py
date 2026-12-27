"""The scenario files under a directory (`find_scenario_files`). That they are
the ones a real pytest run collects is pinned in
tests/integration/test_validate_directories.py."""

import errno
import os
import re
import sys
from pathlib import Path

import pytest

from pytest_httpchain.scenario_files import DiscoveryError, find_scenario_files

symlinks = pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink takes a privilege a Windows runner may not have")


def _touch(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")


def _found(directory: Path, suffix: str = "http", **options) -> list[str]:
    return [path.relative_to(directory).as_posix() for path in find_scenario_files(directory, suffix, **options)]


def _re(path: Path) -> str:
    return re.escape(str(path))


@pytest.mark.parametrize(
    ("name", "found"),
    [
        ("test_login.http.json", True),
        ("test_login.http.jsonc", True),
        # The name between `test_` and the suffix may hold dots.
        ("test_login.v2.http.json", True),
        ("login.http.json", False),
        ("test_login.json", False),
        ("test_login.api.json", False),
        ("test_login.http.json.bak", False),
        # Case counts, in the name as in pytest's collection, on Windows too.
        ("test_login.http.JSON", False),
        ("Test_login.http.json", False),
        ("test_.http.json", False),
    ],
)
def test_finds_the_names_pytest_collects(tmp_path, name, found):
    _touch(tmp_path, name)
    assert _found(tmp_path) == ([name] if found else [])


def test_suffix_names_the_files(tmp_path):
    _touch(tmp_path, "test_a.api.json", "test_b.http.json", "test_c.api.jsonc")
    assert _found(tmp_path, "api") == ["test_a.api.json", "test_c.api.jsonc"]


def test_order_is_the_one_pytest_collects_in(tmp_path):
    """Depth first, each directory's entries by name, files and directories
    interleaved: not the order the filesystem lists them in."""
    _touch(tmp_path, "z/test_a.http.json", "test_m.http.json", "b/test_z.http.json", "b/c/test_b.http.json", "a/test_y.http.json", "b/test_a.http.json")
    assert _found(tmp_path) == [
        "a/test_y.http.json",
        "b/c/test_b.http.json",
        "b/test_a.http.json",
        "b/test_z.http.json",
        "test_m.http.json",
        "z/test_a.http.json",
    ]


@pytest.mark.parametrize("skipped", ["pkg.egg", ".git", ".venv", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}", "__pycache__"])
def test_skips_the_directories_pytest_skips(tmp_path, skipped):
    """pytest's default `norecursedirs`, and `__pycache__`, at any depth."""
    _touch(tmp_path, f"{skipped}/test_a.http.json", f"suite/{skipped}/test_b.http.json", "suite/test_c.http.json")
    assert _found(tmp_path) == ["suite/test_c.http.json"]


@pytest.mark.parametrize(
    "marker",
    [
        "pyvenv.cfg",
        # A conda environment, which may have no pyvenv.cfg (`conda create -p ./env`).
        "conda-meta/history",
    ],
)
def test_skips_a_virtual_environment_whatever_its_name(tmp_path, marker):
    """pytest knows one by either file (unless --collect-in-virtualenv), and
    only by the file: a conda-meta directory is not enough."""
    _touch(tmp_path, f"env/{marker}", "env/lib/test_a.http.json", "envy/test_b.http.json", "other/conda-meta/test_c.http.json")
    assert _found(tmp_path) == ["envy/test_b.http.json", "other/conda-meta/test_c.http.json"]


@pytest.mark.parametrize("given", ["build", ".hidden", "env", ".ci/suite"])
def test_searches_a_directory_given_whatever_its_name(tmp_path, given):
    """As pytest collects a directory named on its command line: the
    skipping is for what the search meets, not for where it starts."""
    _touch(tmp_path, f"{given}/test_a.http.json", "env/pyvenv.cfg")
    assert _found(tmp_path / given) == ["test_a.http.json"]


@symlinks
def test_does_not_follow_a_directory_symlink(tmp_path):
    """A link back up the tree would loop the search; a link across it would
    find a file twice."""
    _touch(tmp_path, "real/test_a.http.json")
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / "real" / "loop").symlink_to(tmp_path, target_is_directory=True)
    assert _found(tmp_path) == ["real/test_a.http.json"]


@symlinks
def test_follows_a_file_symlink_and_a_directory_given_as_one(tmp_path):
    """pytest collects both; only the links the search meets on its way down
    are directories it does not enter."""
    _touch(tmp_path, "shared/test_a.http.json")
    (tmp_path / "suite").mkdir()
    (tmp_path / "suite" / "test_b.http.json").symlink_to(tmp_path / "shared" / "test_a.http.json")
    (tmp_path / "given").symlink_to(tmp_path / "suite", target_is_directory=True)
    assert _found(tmp_path / "given") == ["test_b.http.json"]


@symlinks
def test_passes_over_a_broken_symlink(tmp_path):
    """It is no file, and pytest passes it over too."""
    (tmp_path / "test_a.http.json").symlink_to(tmp_path / "missing.json")
    assert _found(tmp_path) == []


@symlinks
def test_passes_over_a_symlink_to_itself(tmp_path):
    """Looking at it fails (ELOOP), and pytest passes it over, named like a
    scenario or not; the rest of the tree is still searched."""
    _touch(tmp_path, "test_b.http.json")
    (tmp_path / "loop").symlink_to("loop")
    (tmp_path / "test_a.http.json").symlink_to("test_a.http.json")
    assert _found(tmp_path) == ["test_b.http.json"]


class _Unreadable:
    """A directory entry named like a scenario that cannot be looked at."""

    def __init__(self, entry: os.DirEntry[str], error: OSError) -> None:
        self.name, self.path, self._entry, self._error = entry.name, entry.path, entry, error

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        return self._entry.is_dir(follow_symlinks=follow_symlinks)

    def is_junction(self) -> bool:
        return self._entry.is_junction()

    def is_file(self) -> bool:
        raise self._error


@pytest.mark.parametrize(
    ("error", "passed_over"),
    [
        # The errors pytest's collection passes over an entry for: gone since
        # the listing, under something that is no directory, a stale
        # descriptor, a link loop.
        pytest.param(FileNotFoundError(errno.ENOENT, "No such file or directory"), True, id="ENOENT"),
        pytest.param(NotADirectoryError(errno.ENOTDIR, "Not a directory"), True, id="ENOTDIR"),
        pytest.param(OSError(errno.EBADF, "Bad file descriptor"), True, id="EBADF"),
        pytest.param(OSError(errno.ELOOP, "Too many levels of symbolic links"), True, id="ELOOP"),
        # Any other stops pytest, and the search: the file would go unchecked.
        pytest.param(PermissionError(errno.EACCES, "Permission denied"), False, id="EACCES"),
    ],
)
def test_an_entry_that_cannot_be_looked_at(tmp_path, monkeypatch, error, passed_over):
    """Passed over when pytest passes it over, else an error. (Simulated: most
    of these cannot be made to happen on demand.)"""
    _touch(tmp_path, "test_a.http.json", "test_b.http.json")
    real_scandir = os.scandir

    class Listing:
        def __init__(self, path):
            self._entries = real_scandir(path)

        def __enter__(self):
            return (_Unreadable(entry, error) if entry.name == "test_a.http.json" else entry for entry in self._entries.__enter__())

        def __exit__(self, *exc):
            return self._entries.__exit__(*exc)

    monkeypatch.setattr(os, "scandir", Listing)
    if passed_over:
        assert _found(tmp_path) == ["test_b.http.json"]
    else:
        with pytest.raises(DiscoveryError, match=rf"^cannot look at {_re(tmp_path / 'test_a.http.json')}: Permission denied$"):
            _found(tmp_path)


@pytest.mark.parametrize(
    ("error", "passed_over"),
    [
        # Gone since its parent was listed: pytest finds nothing in it.
        pytest.param(FileNotFoundError(errno.ENOENT, "No such file or directory"), True, id="gone"),
        # Not passed over: the files in it would go unchecked, and the gate pass.
        pytest.param(PermissionError(errno.EACCES, "Permission denied"), False, id="EACCES"),
    ],
)
def test_a_directory_that_cannot_be_listed(tmp_path, monkeypatch, error, passed_over):
    """(Simulated: a test run as root can list any directory.)"""
    _touch(tmp_path, "open/test_a.http.json", "locked/test_b.http.json")
    real_scandir = os.scandir

    def scandir(path):
        if Path(path).name == "locked":
            raise error
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    if passed_over:
        assert _found(tmp_path) == ["open/test_a.http.json"]
    else:
        with pytest.raises(DiscoveryError, match=rf"^cannot search directory {_re(tmp_path / 'locked')}: Permission denied$"):
            _found(tmp_path)


def test_skips_the_directories_given_in_place_of_the_default(tmp_path):
    _touch(tmp_path, "build/test_a.http.json", "slow/test_b.http.json", "slower/test_c.http.json")
    assert _found(tmp_path, norecursedirs=["slow", "*er"]) == ["build/test_a.http.json"]
