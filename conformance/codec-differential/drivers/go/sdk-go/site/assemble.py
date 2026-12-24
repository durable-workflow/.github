#!/usr/bin/env python3
"""Assemble go.durable-workflow.com from doc2go fragments and the shared chrome.

doc2go -embed writes one HTML fragment per package with front matter from
site/frontmatter.tmpl. This script wraps every fragment in the shared Durable
Workflow header and footer, adds the vanity import metadata, and writes the
landing page, the 404 page and the static assets next to the reference.

site/build.sh runs it in its build directory, which holds reference/ (the
fragments), modules.tsv, go-version.txt and highlight.css. It writes site/.
"""
from __future__ import annotations

from dataclasses import dataclass
from html import escape
import json
import os
import re
import shutil
from pathlib import Path
from string import Template

from asset_versions import version_assets
from example_excerpt import excerpt, render as render_code

SITE = Path(__file__).resolve().parent
ORIGIN = 'https://go.durable-workflow.com'
HOST = 'go.durable-workflow.com'
HOME = f'{HOST}/sdk'
REPOSITORY = 'https://github.com/durable-workflow/sdk-go'
SITE_NAME = 'Durable Workflow for Go'
TOKEN_PLACEHOLDER = '__CLOUDFLARE_WEB_ANALYTICS_TOKEN__'
EXAMPLE = SITE.parent / 'examples' / 'order' / 'order.go'
INDEX = 'index.html'
FRONT_MATTER_KEYS = ('path', 'name', 'synopsis')


@dataclass(frozen=True)
class Module:
    path: str
    directory: str
    version: str
    commit: str

    @property
    def tag(self) -> str:
        return f'{self.directory}/{self.version}' if self.directory else self.version


@dataclass(frozen=True)
class Page:
    relative: str
    name: str
    synopsis: str
    body: str

    @property
    def import_path(self) -> str:
        return f'{HOME}/{self.relative}' if self.relative else HOME

    @property
    def url(self) -> str:
        return f'/sdk/{self.relative}/' if self.relative else '/sdk/'


def template(name: str) -> Template:
    return Template((SITE / 'templates' / name).read_text(encoding='utf-8'))


def region(name: str, content: str) -> str:
    return f'<!-- dw:{name}:start -->\n{content.strip()}\n<!-- dw:{name}:end -->'


def parse_fragment(relative: str, text: str) -> Page:
    front, separator, body = text.partition('\n\n')
    if not separator:
        raise ValueError(f'{relative or "root"}: fragment has no front matter')
    meta = {}
    for line in front.splitlines():
        key, colon, value = line.partition(':')
        if not colon or key not in FRONT_MATTER_KEYS or key in meta:
            raise ValueError(f'{relative or "root"}: unexpected front matter line {line!r}')
        meta[key] = value.strip()
    if tuple(meta) != FRONT_MATTER_KEYS:
        raise ValueError(f'{relative or "root"}: incomplete front matter')
    expected = f'{HOME}/{relative}' if relative else HOME
    if meta['path'] != expected:
        raise ValueError(f'{relative or "root"}: front matter names {meta["path"]!r}, expected {expected!r}')
    return Page(relative, meta['name'], meta['synopsis'], body.strip('\n'))


def read_modules(path: Path) -> list[Module]:
    modules = []
    for line in path.read_text(encoding='utf-8').splitlines():
        module = Module(*line.split('\t'))
        expected = f'{HOME}/{module.directory}' if module.directory else HOME
        if module.path != expected or not re.fullmatch(r'v\d+\.\d+\.\d+', module.version):
            raise ValueError(f'invalid module record {line!r}')
        if not re.fullmatch(r'[0-9a-f]{40}', module.commit):
            raise ValueError(f'invalid module commit {line!r}')
        modules.append(module)
    if not modules or modules[0].path != HOME:
        raise ValueError('the root module must come first')
    return [modules[0], *sorted(modules[1:], key=lambda module: module.path)]


def module_for(import_path: str, modules: list[Module]) -> Module:
    owners = [m for m in modules if import_path == m.path or import_path.startswith(m.path + '/')]
    return max(owners, key=lambda module: len(module.path))


def read_pages(fragments: Path) -> list[Page]:
    pages = []
    for path in fragments.rglob(INDEX):
        relative = path.parent.relative_to(fragments).as_posix()
        pages.append(parse_fragment('' if relative == '.' else relative, path.read_text(encoding='utf-8')))
    pages.sort(key=lambda page: page.relative)
    if not pages or pages[0].relative != '':
        raise ValueError('doc2go produced no root page')
    return pages


def display_path(import_path: str) -> str:
    return import_path.removeprefix(HOST + '/')


def package_navigation(pages: list[Page], modules: list[Module], current: Page) -> str:
    groups = []
    for module in modules:
        items = []
        for page in pages:
            if not page.name or module_for(page.import_path, modules) != module:
                continue
            state = ' aria-current="page"' if page == current else ''
            label = module.path.rsplit('/', 1)[-1] + page.import_path.removeprefix(module.path)
            label = escape(label).replace('/', '/<wbr>')
            items.append(f'<li><a href="{page.url}"{state}>{label}</a></li>')
        if items:
            groups.append(f'    <h2>{escape(display_path(module.path))} {module.version}</h2>\n'
                          f'    <ul>{"".join(items)}</ul>')
    return '\n'.join(groups)


def breadcrumbs(page: Page) -> str:
    segments = ['sdk', *(page.relative.split('/') if page.relative else [])]
    crumbs = [f'<li>{HOST}</li>']
    for index, segment in enumerate(segments):
        if index == len(segments) - 1:
            crumbs.append(f'<li aria-current="page">{escape(segment)}</li>')
        else:
            crumbs.append(f'<li><a href="/{"/".join(segments[:index + 1])}/">{escape(segment)}</a></li>')
    return ''.join(crumbs)


def reference_content(page: Page) -> str:
    """Give each page one h1 and add table headers to directory listings."""
    body = re.sub(r'<(/?)h([2-6])\b', lambda match: f'<{match[1]}h{int(match[2]) - 1}', page.body)
    headings = len(re.findall(r'<h1\b', body))
    if headings == 0:
        body = f'<h1>{escape(display_path(page.import_path))}</h1>\n{body}'
    elif headings > 1:
        raise ValueError(f'{page.import_path}: more than one top-level heading')
    header = ('<thead><tr><th scope="col">Path</th><th scope="col">Synopsis</th></tr></thead>')
    return re.sub(r'<table>(\s*)<tbody>', lambda match: f'<table>{match[1]}{header}{match[1]}<tbody>', body)


def page_title(page: Page) -> str:
    if page.name == 'main':
        return f'{page.relative.rsplit("/", 1)[-1]} command - {page.import_path} - {SITE_NAME}'
    if page.name:
        return f'{page.name} package - {page.import_path} - {SITE_NAME}'
    return f'{page.import_path} - {SITE_NAME}'


def render(chrome: dict[str, str], *, title: str, description: str, body: str, body_class: str,
           canonical: str | None = None) -> str:
    head_extra = (f'  <link rel="canonical" href="{canonical}">\n' if canonical
                  else '  <meta name="robots" content="noindex">\n')
    if canonical:
        head_extra += template('share.html').substitute(
            title=escape(title, quote=True), description=escape(description, quote=True), url=canonical)
    return template('page.html').substitute(
        title=escape(title), description=escape(description, quote=True), head_extra=head_extra,
        body_class=body_class, body=body.strip('\n'), **chrome)


def reference_page(page: Page, pages: list[Page], modules: list[Module], chrome: dict[str, str]) -> str:
    module = module_for(page.import_path, modules)
    directory = page.import_path.removeprefix(HOME).lstrip('/')
    body = template('reference.html').substitute(
        module_path=escape(display_path(module.path)), module_version=module.version,
        source_url=f'{REPOSITORY}/tree/{module.tag}/{directory}'.rstrip('/'),
        breadcrumbs=breadcrumbs(page), content=reference_content(page),
        packages=package_navigation(pages, modules, page))
    description = page.synopsis or f'Go API reference for {page.import_path}.'
    return render(chrome, title=page_title(page), description=description, body=body,
                  body_class='dw-reference', canonical=f'{ORIGIN}{page.url}')


def landing_page(pages: list[Page], modules: list[Module], go_version: str, chrome: dict[str, str]) -> str:
    by_path = {page.import_path: page for page in pages}
    items = []
    for module in modules:
        page = by_path.get(module.path)
        if page is None:
            raise ValueError(f'no reference page for module {module.path}')
        synopsis = f'<p>{escape(page.synopsis)}</p>' if page.synopsis else ''
        items.append(f'      <li><a href="{page.url}">{escape(module.path)}</a>{synopsis}'
                     f'<p>{module.version}</p></li>')
    body = template('landing.html').substitute(
        example=render_code(excerpt(EXAMPLE.read_text(encoding='utf-8'))),
        version_number=modules[0].version.removeprefix('v'), sdk_version=modules[0].version,
        go_version=escape(go_version), modules='\n'.join(items))
    return render(chrome, title=SITE_NAME, body=body, body_class='dw-landing', canonical=f'{ORIGIN}/',
                  description='Write a process with many steps as ordinary Go code. After a crash or a '
                              'deploy, it carries on where it stopped.')


def not_found_page(chrome: dict[str, str]) -> str:
    return render(chrome, title=f'Page not found - {SITE_NAME}', body=template('not-found.html').template,
                  body_class='dw-landing', description='This page does not exist on go.durable-workflow.com.')


def write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding='utf-8')


def assemble(fragments: Path, modules: list[Module], go_version: str, highlight_css: str, output: Path,
             token: str | None = None) -> list[Page]:
    if not re.fullmatch(r'\d+\.\d+(\.\d+)?', go_version):
        raise ValueError(f'invalid Go version {go_version!r}')
    if output.exists() and any(output.iterdir()):
        raise ValueError(f'{output} is not empty')
    pages = read_pages(fragments)
    chrome = {
        'header': region('header', (SITE / 'templates' / 'header.html').read_text(encoding='utf-8')),
        'footer': region('footer', (SITE / 'templates' / 'footer.html').read_text(encoding='utf-8')),
    }
    shutil.copytree(SITE / 'static', output, dirs_exist_ok=True)
    write(output / 'assets' / 'highlight.css', highlight_css)
    if token is not None:
        if not re.fullmatch(r'[a-f0-9]{32}', token):
            raise ValueError('the analytics site token must be 32 lowercase hexadecimal characters')
        analytics = output / 'analytics' / 'analytics.js'
        analytics.write_text(analytics.read_text(encoding='utf-8').replace(TOKEN_PLACEHOLDER, token),
                             encoding='utf-8')
    write(output / INDEX, landing_page(pages, modules, go_version, chrome))
    write(output / '404.html', not_found_page(chrome))
    for page in pages:
        write(output / page.url.strip('/') / INDEX, reference_page(page, pages, modules, chrome))
    version_assets(output)
    build = {
        'site': HOST,
        'go': go_version,
        'modules': [{'path': m.path, 'version': m.version, 'commit': m.commit} for m in modules],
        'pages': [{'import_path': p.import_path, 'url': p.url, 'name': p.name} for p in pages],
    }
    write(output / 'build.json', json.dumps(build, indent=2) + '\n')
    return pages


def main() -> None:
    build = Path.cwd()
    token = os.environ.get('CLOUDFLARE_WEB_ANALYTICS_TOKEN') or None
    pages = assemble(build / 'reference', read_modules(build / 'modules.tsv'),
                     (build / 'go-version.txt').read_text(encoding='utf-8').strip(),
                     (build / 'highlight.css').read_text(encoding='utf-8'), build / 'site', token)
    print(f'Assembled {len(pages)} reference pages, the landing page and 404.html.')


if __name__ == '__main__':
    main()
