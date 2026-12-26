"""The import setting pytest started with, put back for what the plugin loads
later (`tests/integration/test_startup.py` has the runs that need it)."""

import sys
from types import ModuleType
from unittest.mock import MagicMock

import httpx
import pytest

from pytest_httpchain import startup
from pytest_httpchain.startup import as_at_startup


@pytest.fixture
def imported(monkeypatch):
    """Has the project's code import modules, by name."""

    def _import(**modules):
        for name, module in modules.items():
            monkeypatch.setitem(sys.modules, name.replace("__", "."), module)

    return _import


def test_the_import_path_is_the_one_pytest_started_with(monkeypatch):
    """No entry of the project's either: a library may look for an optional
    one, not installed, of which the project has a directory of the name."""
    monkeypatch.syspath_prepend("/project/tests")
    before = sys.path[:]
    with as_at_startup():
        assert sys.path == list(startup._PATH)
    assert sys.path == before
    with pytest.raises(ImportError), as_at_startup():
        raise ImportError
    assert sys.path == before


@pytest.mark.parametrize(
    "module",
    [
        pytest.param(MagicMock(), id="mock"),
        pytest.param(ModuleType("graphql"), id="made-by-hand"),
        pytest.param(None, id="blocked"),
    ],
)
def test_a_module_in_a_librarys_place_is_set_aside(imported, module):
    imported(graphql=module)
    with as_at_startup():
        assert "graphql" not in sys.modules
    assert sys.modules["graphql"] is module
    with pytest.raises(ImportError), as_at_startup():
        raise ImportError
    assert sys.modules["graphql"] is module


def test_a_directory_in_a_librarys_place_is_set_aside_whole(imported, tmp_path):
    """As ``--import-mode=importlib`` names one: ``graphql/`` and its tests."""
    package, conftest = ModuleType("graphql"), ModuleType("graphql.conftest")
    package.__path__ = [str(tmp_path)]
    imported(graphql=package, graphql__conftest=conftest)
    with as_at_startup():
        assert not {"graphql", "graphql.conftest"} & sys.modules.keys()
    assert (sys.modules["graphql"], sys.modules["graphql.conftest"]) == (package, conftest)


def test_the_projects_other_modules_are_set_aside_too(imported):
    """``brotli.py`` is no library's place where none is installed."""
    module = ModuleType("a_module_of_the_projects")
    imported(a_module_of_the_projects=module)
    with as_at_startup():
        assert "a_module_of_the_projects" not in sys.modules
    assert sys.modules["a_module_of_the_projects"] is module


def test_a_library_the_project_has_imported_stays():
    """Its classes are to be the plugin's: a user function returns an `httpx.Auth`."""
    with as_at_startup():
        assert sys.modules["httpx"] is httpx
        assert sys.modules["httpx._models"].Response is httpx.Response


def test_warnings_of_the_imported_are_not_shown(recwarn):
    import warnings

    warnings.simplefilter("error")
    with as_at_startup():
        warnings.warn("old", DeprecationWarning, stacklevel=1)
    assert not recwarn
    with pytest.raises(DeprecationWarning):
        warnings.warn("old", DeprecationWarning, stacklevel=1)


def test_a_finder_without_find_spec_is_passed_over(monkeypatch, imported):
    """As Python's own import does."""
    module = ModuleType("somewhere_else")
    imported(somewhere_else=module)
    monkeypatch.setattr(sys, "meta_path", [object(), *sys.meta_path])
    with as_at_startup():
        assert "somewhere_else" not in sys.modules
    assert sys.modules["somewhere_else"] is module
