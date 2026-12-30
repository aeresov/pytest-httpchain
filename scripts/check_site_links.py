"""Fail when a page of the built documentation links to a file the site does not have.

Run with: uv run python scripts/check_site_links.py, after `zensical build`.

`zensical build --strict` fails on a Markdown link to a `.md` page or an anchor
that does not exist, and on a Markdown image without its file. It lets through a
`nav` entry of mkdocs.yml whose page does not exist, which puts a dead link in the
menu of every page, and a link to any other missing file, such as a copy of the
JSON schema. They show in the built pages, so those are what is read here: every
`href` and `src`, the menus' included. A link's anchor is left to the build, and a
link to another site is not followed.
"""

import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import override
from urllib.parse import unquote, urljoin, urlsplit

SITE = Path(__file__).resolve().parents[1] / "site"
# mkdocs.yml's site_url: the pages are read as published there, so a link that
# starts from the host (the 404 page's do) or with this address is checked too.
SITE_URL = "https://aeresov.github.io/pytest-httpchain/"


class _Links(HTMLParser):
    """Collects what a page links to, each link once and in the page's order."""

    def __init__(self) -> None:
        super().__init__()
        self.found: dict[str, None] = {}

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.found |= {value: None for name, value in attrs if name in ("href", "src") and value}


def _leads_somewhere(link: str, page_url: str) -> bool:
    try:
        target = urlsplit(urljoin(page_url, link))._replace(query="", fragment="").geturl()
    except ValueError:  # not an address, such as `https://[your-host]/`
        return False
    if not target.startswith(SITE_URL):
        # Another site's, unless a relative link climbed out of this one.
        return bool(urlsplit(link).scheme or urlsplit(link).netloc)
    path = SITE / unquote(target.removeprefix(SITE_URL))
    return (path / "index.html" if target.endswith("/") or path.is_dir() else path).is_file()


def main() -> int:
    pages = sorted(SITE.rglob("*.html"))
    if not pages:
        print(f"{SITE}: no pages to check; build them with `uv run zensical build --strict`")
        return 1
    broken = False
    for page in pages:
        name = page.relative_to(SITE).as_posix()
        links = _Links()
        links.feed(page.read_text(encoding="utf-8"))
        for link in links.found:
            if not _leads_somewhere(link, SITE_URL + name):
                print(f"{name}: broken link: {link}")
                broken = True
    return int(broken)


if __name__ == "__main__":
    sys.exit(main())
