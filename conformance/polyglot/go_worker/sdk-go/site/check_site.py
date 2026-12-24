#!/usr/bin/env python3
"""Check a built go.durable-workflow.com site before it is published.

    check_site.py SITE_DIR [--require-token]

The check resolves URLs the way GitHub Pages serves them: a directory needs a
trailing slash and an index.html, and any other missing path gets 404.html with
a 404 status. Every page, including 404.html, must carry the single go-import
line for the repository root, because `go get` reads it from whatever page
answers https://go.durable-workflow.com/<path>?go-get=1. Nested modules such as
go.durable-workflow.com/sdk/workflowtest resolve through that same root line:
the go command refuses a page where more than one go-import prefix matches.
"""
from __future__ import annotations

import argparse
from html.parser import HTMLParser
from http import HTTPStatus
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urljoin, urlsplit

HOST = 'go.durable-workflow.com'
HOME = f'{HOST}/sdk'
GO_IMPORT = f'{HOME} git https://github.com/durable-workflow/sdk-go'
GO_SOURCE = (f'{HOME} https://github.com/durable-workflow/sdk-go '
             'https://github.com/durable-workflow/sdk-go/tree/main{/dir} '
             'https://github.com/durable-workflow/sdk-go/blob/main{/dir}/{file}#L{line}')
MISSING_PATH = f'{HOME}/no/such/package'
SDK_LINKS = (
    ('Go', '/'),
    ('PHP', 'https://php.durable-workflow.com/'),
    ('Python', 'https://python.durable-workflow.com/'),
    ('Rust', 'https://rust.durable-workflow.com/'),
    ('TypeScript', 'https://typescript.durable-workflow.com/'),
)
STATUS_WORDING = re.compile(r'\b(prototype|preview|beta|not yet released)\b', re.IGNORECASE)
TOKEN_PLACEHOLDER = '__CLOUDFLARE_WEB_ANALYTICS_TOKEN__'
INDEX = 'index.html'
NOT_FOUND = '404.html'


class PageParser(HTMLParser):
    """Collect the metadata, scripts, links and headings of one page."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta: dict[str, list[str]] = {}
        self.scripts: list[dict[str, str]] = []
        self.links: list[str] = []
        self.ids: set[str] = set()
        self.h1 = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {name: value or '' for name, value in attrs}
        if 'id' in attributes:
            self.ids.add(attributes['id'])
        if tag == 'meta' and 'name' in attributes:
            self.meta.setdefault(attributes['name'], []).append(attributes.get('content', ''))
        elif tag == 'script':
            self.scripts.append(attributes)
        elif tag == 'h1':
            self.h1 += 1
        for name in ('href', 'src'):
            if name in attributes and tag in ('a', 'link', 'script', 'img'):
                self.links.append(attributes[name])


def parse(html: str) -> PageParser:
    parser = PageParser()
    parser.feed(html)
    parser.close()
    return parser


def resolve(root: Path, url_path: str) -> tuple[int, Path | str]:
    """Return (status, file) as GitHub Pages serves url_path, or (301, location)."""
    parts = [part for part in unquote(url_path).split('/') if part]
    if any(part in ('.', '..') or '\\' in part for part in parts):
        return HTTPStatus.NOT_FOUND, root / NOT_FOUND
    target = root.joinpath(*parts)
    if target.is_dir():
        if not url_path.endswith('/'):
            return HTTPStatus.MOVED_PERMANENTLY, url_path + '/'
        if (target / INDEX).is_file():
            return HTTPStatus.OK, target / INDEX
    elif target.is_file():
        return HTTPStatus.OK, target
    return HTTPStatus.NOT_FOUND, root / NOT_FOUND


def go_get_page(root: Path, import_path: str) -> tuple[int, Path]:
    """Follow redirects for https://<import_path>?go-get=1 like the go command."""
    url_path = '/' + import_path.removeprefix(HOST).lstrip('/')
    for _ in range(5):
        status, target = resolve(root, url_path)
        if status != HTTPStatus.MOVED_PERMANENTLY:
            return status, Path(target)
        url_path = str(target)
    raise ValueError(f'redirect loop for {import_path}')


def matching_go_imports(html: str, import_path: str) -> list[str]:
    prefixes = []
    for content in parse(html).meta.get('go-import', []):
        fields = content.split()
        if fields and (import_path == fields[0] or import_path.startswith(fields[0] + '/')):
            prefixes.append(content)
    return prefixes


def check_vanity(root: Path, import_path: str) -> list[str]:
    """Check what `go get <import_path>` would read from the site."""
    status, page = go_get_page(root, import_path)
    if not page.is_file():
        return [f'{import_path}: no page answers (status {status})']
    matches = matching_go_imports(page.read_text(encoding='utf-8'), import_path)
    if matches != [GO_IMPORT]:
        return [f'{import_path}: {page.relative_to(root)} matches go-import {matches}, expected [{GO_IMPORT!r}]']
    return []


def chrome_region(html: str, name: str) -> str | None:
    start, end = f'<!-- dw:{name}:start -->', f'<!-- dw:{name}:end -->'
    if html.count(start) != 1 or html.count(end) != 1:
        return None
    return html.split(start, 1)[1].split(end, 1)[0]


def sdk_link_errors(chrome: str) -> list[str]:
    """Report missing or reordered SDK links in one chrome region."""
    positions = []
    for label, href in SDK_LINKS:
        current = ' aria-current="page"' if label == 'Go' else ''
        match = re.search(rf'<a href="{re.escape(href)}"{current}>{label}\b', chrome)
        positions.append(match.start() if match else -1)
    missing = [label for (label, _), position in zip(SDK_LINKS, positions) if position == -1]
    if missing:
        return [f'lacks SDK links {missing}']
    if positions != sorted(positions):
        return ['SDK links are out of order']
    if chrome.count('aria-current="page"') != 1:
        return ['must mark only Go as current']
    return []


def check_identity(html: str) -> list[str]:
    """The shared header and footer list the SDKs in order, with Go current."""
    errors = []
    for name in ('header', 'footer'):
        chrome = chrome_region(html, name)
        if chrome is None:
            errors.append(f'needs exactly one shared {name}')
        else:
            errors.extend(f'shared {name} {error}' for error in sdk_link_errors(chrome))
    return errors


def check_page(root: Path, path: Path) -> list[str]:
    html = path.read_text(encoding='utf-8')
    page = parse(html)
    name = path.relative_to(root).as_posix()
    errors = [f'{name}: {error}' for error in check_identity(html)]
    if page.meta.get('go-import') != [GO_IMPORT]:
        errors.append(f'{name}: go-import is {page.meta.get("go-import")}, expected [{GO_IMPORT!r}]')
    if page.meta.get('go-source') != [GO_SOURCE]:
        errors.append(f'{name}: go-source is {page.meta.get("go-source")}')
    for script in ('/analytics/analytics.js', '/navigation.js'):
        tags = [s for s in page.scripts if re.fullmatch(re.escape(script) + r'\?v=[0-9a-f]{10}', s.get('src', ''))]
        if len(tags) != 1 or tags[0].get('type') != 'module':
            errors.append(f'{name}: must load {script} once as a module')
    if page.h1 != 1:
        errors.append(f'{name}: has {page.h1} h1 headings')
    errors.extend(f'{name}: {error}' for error in check_links(root, path, page))
    return errors


def check_links(root: Path, path: Path, page: PageParser) -> list[str]:
    errors = []
    base = '/' + path.relative_to(root).as_posix()
    for link in page.links:
        parsed = urlsplit(link)
        if parsed.scheme or parsed.netloc or link.startswith(('#', 'mailto:')):
            continue
        url = urlsplit(urljoin(base, link))
        status, target = resolve(root, url.path)
        if status == HTTPStatus.MOVED_PERMANENTLY:
            status, target = resolve(root, str(target))
        if status != HTTPStatus.OK:
            errors.append(f'broken link {link}')
        elif url.fragment and Path(target).suffix == '.html' and url.fragment not in parse(
                Path(target).read_text(encoding='utf-8')).ids:
            errors.append(f'broken anchor {link}')
    return errors


def check_wording(root: Path) -> list[str]:
    errors = []
    for name in (INDEX, NOT_FOUND):
        text = re.sub(r'<[^>]+>', ' ', (root / name).read_text(encoding='utf-8'))
        for match in STATUS_WORDING.finditer(text):
            errors.append(f'{name}: status wording {match[0]!r}')
    return errors


def check_analytics(root: Path, require_token: bool) -> list[str]:
    runtime = (root / 'analytics' / 'analytics.js').read_text(encoding='utf-8')
    errors = []
    if f"'{HOST}'" not in runtime:
        errors.append(f'analytics.js must list {HOST} as a public host')
    if require_token and (TOKEN_PLACEHOLDER in runtime or not re.search(r"'[a-f0-9]{32}'", runtime)):
        errors.append('analytics.js has no site token')
    return errors


def check_site(root: Path, require_token: bool = False) -> list[str]:
    build = json.loads((root / 'build.json').read_text(encoding='utf-8'))
    errors = []
    required = [INDEX, NOT_FOUND, *(page['url'].strip('/') + '/index.html' for page in build['pages'])]
    errors.extend(f'missing {name}' for name in required if not (root / name).is_file())
    for path in sorted(root.rglob('*.html')):
        errors.extend(check_page(root, path))
    import_paths = [HOME, MISSING_PATH, *(page['import_path'] for page in build['pages']),
                    *(module['path'] for module in build['modules'])]
    for import_path in dict.fromkeys(import_paths):
        errors.extend(check_vanity(root, import_path))
    status, page = go_get_page(root, MISSING_PATH)
    if status != HTTPStatus.NOT_FOUND or page.name != NOT_FOUND:
        errors.append(f'{MISSING_PATH} must be answered by 404.html')
    errors.extend(check_wording(root))
    errors.extend(check_analytics(root, require_token))
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('site', type=Path)
    parser.add_argument('--require-token', action='store_true', help='require the analytics site token')
    arguments = parser.parse_args()
    root = arguments.site.resolve(strict=True)
    errors = check_site(root, arguments.require_token)
    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        raise SystemExit(f'{len(errors)} problems in the built site')
    pages = len(list(root.rglob('*.html')))
    print(f'Checked {pages} pages: go-import, go-source, shared identity, analytics and links.')


if __name__ == '__main__':
    main()
