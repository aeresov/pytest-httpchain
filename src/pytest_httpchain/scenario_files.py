"""The scenario files a directory holds, found as pytest's collection does.

``validate`` checks those of a directory it is given, and the plugin asks
whether a run has any before it loads what runs them (`plugin`): this module is
imported as every pytest run starts, so it imports nothing that takes long.
"""

import errno
import fnmatch
import os
from collections.abc import Iterator, Sequence
from pathlib import Path

from pytest_httpchain.constants import scenario_file_pattern

# pytest's default ``norecursedirs``, matched against a directory's name, as
# pytest matches a pattern without a path separator (``fnmatch``, which ignores
# case on Windows only). `validate` does not read a project's own: it often
# hides scenarios pytest must not collect directly but that are still meant to
# be valid (fixtures a test runs through pytester), and the other ways to leave
# files out of a run (``--ignore``, a conftest's ``collect_ignore``) cannot be
# read without running pytest.
DEFAULT_NORECURSEDIRS = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")

# The errors pytest's collection passes over when it looks at a directory's
# entry: the entry is gone, is under something that is not a directory, is a
# link to itself or a link loop (ELOOP; on Windows, error 1921), or its drive is
# not ready (Windows error 21). Any other error stops the search.
_IGNORED_ERRNOS = (errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP)
_IGNORED_WINERRORS = (21, 1921)


class DiscoveryError(Exception):
    """A directory cannot be searched, or the configured suffix, depth or
    ``pythonpath`` cannot be read: the command exits with the message before
    it checks anything."""


def find_scenario_files(directory: Path, suffix: str, norecursedirs: Sequence[str] = DEFAULT_NORECURSEDIRS) -> Iterator[Path]:
    """Every scenario file under ``directory`` (named by
    ``constants.scenario_file_pattern``), in the order pytest collects them:
    depth first, each directory's entries by name, files and subdirectories
    interleaved.

    A subdirectory pytest's collection skips, by ``norecursedirs`` or else
    (`_skipped`), is not entered, nor one that is a symlink or a Windows
    junction, so a link back up the tree cannot loop the search. ``directory``
    itself is searched whatever its name, and followed when it is a link, as
    pytest collects a directory it is given. A symlink to a file is found as the file is: pytest collects it.
    An entry pytest passes over when looking at it fails (`_IGNORED_ERRNOS`: a
    link to itself, one gone since the listing) is passed over too, as is a
    subdirectory gone before it is listed.

    Raises `DiscoveryError` when a directory cannot be listed, or an entry
    named like a scenario cannot be looked at for another reason, such as a
    permission error, which pytest stops on too.
    """
    pattern = scenario_file_pattern(suffix)
    stack = [_entries(directory)]
    while stack:
        entry = next(stack[-1], None)
        if entry is None:
            stack.pop()
            continue
        try:
            if entry.is_dir(follow_symlinks=False) and not entry.is_junction():
                if not _skipped(entry, norecursedirs):
                    stack.append(_entries(Path(entry.path)))
                continue
            # The name first: only an entry named like a scenario is stat()ed.
            found = pattern.fullmatch(entry.name) is not None and entry.is_file()
        except OSError as e:
            if _ignored(e):
                continue
            raise DiscoveryError(f"cannot look at {entry.path}: {e.strerror or e}") from e
        if found:
            yield Path(entry.path)


def _ignored(error: OSError) -> bool:
    """Whether pytest's collection passes over an entry looking at which raised ``error``."""
    return error.errno in _IGNORED_ERRNOS or getattr(error, "winerror", None) in _IGNORED_WINERRORS


def _entries(directory: Path) -> Iterator[os.DirEntry[str]]:
    """``directory``'s entries in name order, as pytest's collection lists
    them; none when it is gone, as pytest finds none."""
    try:
        with os.scandir(directory) as entries:
            return iter(sorted(entries, key=lambda entry: entry.name))
    except FileNotFoundError:
        return iter(())
    except OSError as e:
        raise DiscoveryError(f"cannot search directory {directory}: {e.strerror or e}") from e


def _skipped(entry: os.DirEntry[str], norecursedirs: Sequence[str]) -> bool:
    """Whether pytest's collection passes over a directory: a
    ``norecursedirs`` pattern matches its name, it is ``__pycache__``,
    or it is a virtual environment (``--collect-in-virtualenv`` is off by
    default), known as pytest knows one: it holds a ``pyvenv.cfg``, or a
    ``conda-meta/history`` (a conda environment, which may have no
    ``pyvenv.cfg``)."""
    return (
        entry.name == "__pycache__"
        or any(fnmatch.fnmatch(entry.name, pattern) for pattern in norecursedirs)
        or os.path.isfile(os.path.join(entry.path, "pyvenv.cfg"))
        or os.path.isfile(os.path.join(entry.path, "conda-meta", "history"))
    )
