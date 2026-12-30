"""Unit tests for scripts/check_site_links.py: which links of a built page count
as broken, and what the script says and returns.

Each test builds a small site of its own under the address the documentation is
published at; nothing here runs the documentation build.
"""

from pathlib import Path

import pytest

from scripts import check_site_links

SITE_URL = check_site_links.SITE_URL


@pytest.fixture
def site(tmp_path, monkeypatch) -> Path:
    """A built site: a home page, a page, a hosted file and a directory without a page."""
    root = tmp_path / "site"
    for name in ("index.html", "usage/requests/index.html", "schema/v1/a b.json"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    monkeypatch.setattr(check_site_links, "SITE", root)
    return root


def _check(capsys) -> tuple[int, str]:
    code = check_site_links.main()
    return code, capsys.readouterr().out


@pytest.mark.parametrize(
    "link",
    [
        pytest.param("../../", id="directory"),
        pytest.param(".", id="its-own-directory"),
        pytest.param("../../index.html", id="page"),
        pytest.param("../../schema/v1/a%20b.json", id="file-with-an-escaped-name"),
        pytest.param("../../?h=retry#thresholds", id="query-and-fragment"),
        pytest.param("#thresholds", id="fragment-only"),
        # As the 404 page writes its links: it is served from any address.
        pytest.param("/pytest-httpchain/usage/requests/", id="path-from-the-host"),
        pytest.param(f"{SITE_URL}usage/requests/", id="the-sites-own-address"),
        pytest.param("https://example.test/none.html", id="another-site"),
        pytest.param("//example.test/none.html", id="another-site-without-scheme"),
        pytest.param("mailto:someone@example.test", id="mail"),
    ],
)
def test_a_link_that_leads_somewhere_passes(site, capsys, link):
    (site / "usage/requests/index.html").write_text(f'<a href="{link}">x</a>', encoding="utf-8")

    assert _check(capsys) == (0, "")


@pytest.mark.parametrize(
    "tag",
    [
        # What `zensical build --strict` publishes for a nav entry without a page.
        pytest.param('<a href="../../clii.md">x</a>', id="menu-entry-without-a-page"),
        pytest.param('<a href="../../schema/v2/a.json">x</a>', id="file"),
        pytest.param('<a href="../requests.html#body">x</a>', id="page-by-its-html-name"),
        pytest.param('<a href="../../schema/">x</a>', id="directory-without-a-page"),
        # A web server looks for a directory of that name, whatever file is there.
        pytest.param('<a href="../../index.html/">x</a>', id="file-as-a-directory"),
        pytest.param('<a href="../../../usage/requests/">x</a>', id="out-of-the-site"),
        pytest.param(f'<a href="{SITE_URL}none/">x</a>', id="the-sites-own-address"),
        pytest.param('<img src="none.png">', id="image"),
        pytest.param('<img src="none.png"/>', id="self-closed-tag"),
        pytest.param('<link href="none.css" rel="stylesheet">', id="stylesheet"),
        # Python's URL functions raise on it.
        pytest.param('<a href="https://[your-host]/api">x</a>', id="malformed-address"),
    ],
)
def test_a_link_to_what_the_site_does_not_have_fails(site, capsys, tag):
    """The message names the page and the link as the page has it."""
    (site / "usage/requests/index.html").write_text(tag, encoding="utf-8")

    link = tag.split('"')[1]
    assert _check(capsys) == (1, f"usage/requests/index.html: broken link: {link}\n")


def test_each_page_names_a_broken_link_once(site, capsys):
    """A menu repeats its links within a page, and every page has the menu."""
    (site / "index.html").write_text('<a href="none/">x</a><a href="none/">x</a>', encoding="utf-8")
    (site / "usage/requests/index.html").write_text('<a href="../../none/">x</a>', encoding="utf-8")

    assert _check(capsys) == (
        1,
        "index.html: broken link: none/\nusage/requests/index.html: broken link: ../../none/\n",
    )


def test_the_404_page_is_read_too(site, capsys):
    """Its links start from the host: the page is served from any address."""
    (site / "404.html").write_text('<a href="/pytest-httpchain/">x</a><a href="/pytest-httpchain/none/">x</a>', encoding="utf-8")

    assert _check(capsys) == (1, "404.html: broken link: /pytest-httpchain/none/\n")


def test_the_address_is_the_one_the_site_is_built_for():
    """With another one, the links that start from the host or name the site in
    full would pass as another site's."""
    mkdocs_yml = Path(__file__).resolve().parents[2] / "mkdocs.yml"

    assert f"site_url: {SITE_URL}" in mkdocs_yml.read_text(encoding="utf-8").splitlines()


def test_a_site_that_is_not_built_fails(site, capsys, monkeypatch):
    """Nothing to check is not a pass: the build may have written elsewhere."""
    monkeypatch.setattr(check_site_links, "SITE", site / "none")

    code, out = _check(capsys)

    assert code == 1
    assert "no pages" in out
    assert "zensical build" in out
