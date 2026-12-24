#!/usr/bin/env python3
"""Tests for the go.durable-workflow.com assembler and site checks."""
from __future__ import annotations

from hashlib import sha256
from html import unescape
import importlib.util
from pathlib import Path
import re
import sys
import tempfile
import unittest

SITE = Path(__file__).resolve().parent
sys.path.insert(0, str(SITE))


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, SITE / f'{name}.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


assemble = load('assemble')
check_site = load('check_site')

COMMIT = 'a' * 40
FRAGMENTS = {
    '': ('durableworkflow', 'Package durableworkflow is the Go SDK for Durable Workflow.',
         '<h2 id="pkg-overview">package durableworkflow</h2>\n<h3 id="pkg-index">Index</h3>\n'
         '<h3 id="pkg-directories">Directories</h3>\n<table>\n  <tbody>\n'
         '<tr><td><a href="workflow/">workflow</a></td><td></td></tr>\n  </tbody>\n</table>'),
    'workflow': ('workflow', 'Package workflow provides replay-safe types.',
                 '<h2 id="pkg-overview">package workflow</h2>\n<h3 id="Context">type Context</h3>\n'
                 '<p>See <a href="../#pkg-index">the root index</a>.</p>'),
    'workflowtest': ('workflowtest', '',
                     '<h2 id="pkg-overview">package workflowtest</h2>\n'
                     '<pre class="chroma">func Run(<a href="../workflow/#Context">workflow.Context</a>)</pre>'),
    'client': ('client', 'Package client starts runs.', '<h2 id="pkg-overview">package client</h2>'),
    'worker': ('worker', 'Package worker runs tasks.', '<h2 id="pkg-overview">package worker</h2>'
               '<h3 id="RunWorkflowInProcess">func RunWorkflowInProcess</h3>'),
    'examples': ('', '', '<h3 id="pkg-directories">Directories</h3>\n<table>\n  <tbody>\n  </tbody>\n</table>'),
}
MODULES = [
    assemble.Module('go.durable-workflow.com/sdk', '', 'v1.17.1', COMMIT),
    assemble.Module('go.durable-workflow.com/sdk/workflowtest', 'workflowtest', 'v1.19.2', COMMIT),
]


class Portal(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.fragments = self.root / 'fragments'
        for relative, (name, synopsis, body) in FRAGMENTS.items():
            path = self.fragments / relative / 'index.html'
            path.parent.mkdir(parents=True, exist_ok=True)
            import_path = 'go.durable-workflow.com/sdk' + (f'/{relative}' if relative else '')
            path.write_text(f'path: {import_path}\nname: {name}\nsynopsis: {synopsis}\n\n{body}\n')
        self.site = self.root / 'site'

    def build(self, token: str | None = None) -> None:
        assemble.assemble(self.fragments, MODULES, '1.26', '.chroma { color: #fff; }', self.site, token)

    def pages(self) -> list[Path]:
        return [self.site / 'index.html', self.site / '404.html', self.site / 'sdk' / 'index.html',
                self.site / 'sdk' / 'workflow' / 'index.html', self.site / 'sdk' / 'workflowtest' / 'index.html']

    def test_built_site_passes_every_check(self) -> None:
        self.build()
        self.assertEqual(check_site.check_site(self.site), [])

    def test_sdk_links_in_shared_order_with_go_current(self) -> None:
        self.build()
        links = [
            'href="/" aria-current="page">Go',
            'href="https://php.durable-workflow.com/">PHP<',
            'href="https://python.durable-workflow.com/">Python<',
            'href="https://rust.durable-workflow.com/">Rust<',
            'href="https://typescript.durable-workflow.com/">TypeScript<',
        ]
        for page in self.pages():
            html = page.read_text()
            for region in ('header', 'footer'):
                with self.subTest(page=page.relative_to(self.site).as_posix(), region=region):
                    chrome = check_site.chrome_region(html, region)
                    self.assertIsNotNone(chrome)
                    positions = [chrome.find(link) for link in links]
                    self.assertNotIn(-1, positions)
                    self.assertEqual(positions, sorted(positions))
                    self.assertEqual(chrome.count('aria-current="page"'), 1)

    def test_identity_check_refuses_reordered_or_missing_sdks(self) -> None:
        self.build()
        html = (self.site / 'sdk' / 'workflow' / 'index.html').read_text()
        php = '<a href="https://php.durable-workflow.com/">PHP</a>'
        rust = '<a href="https://rust.durable-workflow.com/">Rust</a>'
        swapped = html.replace(php, '\0').replace(rust, php).replace('\0', rust)
        self.assertIn('shared header SDK links are out of order', check_site.check_identity(swapped))
        self.assertIn("shared footer lacks SDK links ['PHP']", check_site.check_identity(html.replace(php, '')))

    def test_every_page_carries_vanity_metadata(self) -> None:
        self.build()
        for path in self.site.rglob('*.html'):
            with self.subTest(page=path.relative_to(self.site).as_posix()):
                meta = check_site.parse(path.read_text()).meta
                self.assertEqual(meta['go-import'], [check_site.GO_IMPORT])
                self.assertEqual(meta['go-source'], [check_site.GO_SOURCE])

    def test_root_package_nested_module_and_missing_path_resolve_to_root_import(self) -> None:
        self.build()
        expectations = {
            'go.durable-workflow.com/sdk': 'sdk/index.html',
            'go.durable-workflow.com/sdk/workflow': 'sdk/workflow/index.html',
            'go.durable-workflow.com/sdk/workflowtest': 'sdk/workflowtest/index.html',
            'go.durable-workflow.com/sdk/workflowtest/internal/x': '404.html',
            check_site.MISSING_PATH: '404.html',
        }
        for import_path, page in expectations.items():
            with self.subTest(import_path=import_path):
                status, served = check_site.go_get_page(self.site, import_path)
                self.assertEqual(served.relative_to(self.site).as_posix(), page)
                self.assertEqual(status, 404 if page == '404.html' else 200)
                self.assertEqual(check_site.check_vanity(self.site, import_path), [])

    def test_vanity_check_refuses_missing_or_ambiguous_go_import(self) -> None:
        self.build()
        page = self.site / 'sdk' / 'workflowtest' / 'index.html'
        line = f'<meta name="go-import" content="{check_site.GO_IMPORT}">'
        nested = '<meta name="go-import" content="go.durable-workflow.com/sdk/workflowtest git ' \
                 'https://github.com/durable-workflow/sdk-go">'
        page.write_text(page.read_text().replace(line, line + nested))
        self.assertTrue(check_site.check_vanity(self.site, 'go.durable-workflow.com/sdk/workflowtest'))
        not_found = self.site / '404.html'
        not_found.write_text(not_found.read_text().replace(line, ''))
        self.assertTrue(check_site.check_vanity(self.site, check_site.MISSING_PATH))
        self.assertEqual(len([e for e in check_site.check_site(self.site) if 'go-import' in e]), 4)

    def test_pages_have_one_heading_and_reference_navigation(self) -> None:
        self.build()
        html = (self.site / 'sdk' / 'workflow' / 'index.html').read_text()
        self.assertIn('<h1 id="pkg-overview">package workflow</h1>', html)
        self.assertIn('<h2 id="Context">type Context</h2>', html)
        self.assertIn('<a href="/sdk/workflow/" aria-current="page">sdk/<wbr>workflow</a>', html)
        self.assertIn('<a href="/sdk/workflowtest/">workflowtest</a>', html)
        self.assertIn('<h2>sdk/workflowtest v1.19.2</h2>', html)
        self.assertIn('https://github.com/durable-workflow/sdk-go/tree/v1.17.1/workflow"', html)
        nested = (self.site / 'sdk' / 'workflowtest' / 'index.html').read_text()
        self.assertIn('sdk/workflowtest v1.19.2</span>', nested)
        self.assertIn('/tree/workflowtest/v1.19.2/workflowtest"', nested)
        directory = (self.site / 'sdk' / 'examples' / 'index.html').read_text()
        self.assertIn('<h1>sdk/examples</h1>', directory)
        self.assertIn('<th scope="col">Path</th>', (self.site / 'sdk' / 'index.html').read_text())

    def test_landing_links_into_the_reference(self) -> None:
        self.build()
        html = (self.site / 'index.html').read_text()
        self.assertIn('href="/sdk/">API reference', html)
        self.assertIn('<a href="/sdk/workflowtest/">go.durable-workflow.com/sdk/workflowtest</a>', html)
        self.assertIn('go get go.durable-workflow.com/sdk@latest', html)
        self.assertIn('Go SDK 1.17.1 · Go 1.26 or newer', html)
        self.assertEqual(check_site.check_wording(self.site), [])

    def test_landing_shows_the_marked_lines_of_the_example(self) -> None:
        self.build()
        code = assemble.excerpt(assemble.EXAMPLE.read_text())
        self.assertTrue(12 <= len(code.splitlines()) <= 18, code)
        self.assertLessEqual(max(map(len, code.splitlines())), 70)
        shown = (self.site / 'index.html').read_text().split('<code id="dw-example-code">')[1].split('</code>')[0]
        self.assertEqual(unescape(re.sub(r'<[^>]+>', '', shown)), code + '\n')
        with self.assertRaisesRegex(ValueError, 'homepage:start'):
            assemble.excerpt('package main')

    def test_analytics_token_is_validated_and_required_when_publishing(self) -> None:
        self.build()
        self.assertEqual(check_site.check_analytics(self.site, require_token=True), ['analytics.js has no site token'])
        with self.assertRaisesRegex(ValueError, 'site token'):
            assemble.assemble(self.fragments, MODULES, '1.26', '', self.root / 'other', 'not-a-token')
        token = '0123456789abcdef0123456789abcdef'
        assemble.assemble(self.fragments, MODULES, '1.26', '', self.root / 'published', token)
        self.assertEqual(check_site.check_analytics(self.root / 'published', require_token=True), [])

    def test_broken_links_are_reported(self) -> None:
        self.build()
        page = self.site / 'sdk' / 'workflowtest' / 'index.html'
        page.write_text(page.read_text().replace('../workflow/#Context', '../workflow/#Missing'))
        errors = check_site.check_site(self.site)
        self.assertEqual(errors, ['sdk/workflowtest/index.html: broken anchor ../workflow/#Missing'])

    def test_assembler_refuses_inconsistent_input(self) -> None:
        with self.assertRaisesRegex(ValueError, 'front matter names'):
            assemble.parse_fragment('workflow', 'path: go.durable-workflow.com/sdk\nname: x\nsynopsis: \n\nbody')
        with self.assertRaisesRegex(ValueError, 'no front matter'):
            assemble.parse_fragment('', '<h2>body</h2>')
        self.build()
        with self.assertRaisesRegex(ValueError, 'not empty'):
            self.build()

    def test_github_pages_resolution(self) -> None:
        self.build()
        self.assertEqual(check_site.resolve(self.site, '/sdk/workflow'), (301, '/sdk/workflow/'))
        self.assertEqual(check_site.resolve(self.site, '/sdk/../index.html')[0], 404)
        self.assertEqual(check_site.resolve(self.site, '/layout.css')[0], 200)

    def test_a_page_asks_for_the_stylesheet_by_its_content(self) -> None:
        self.build()
        version = sha256((self.site / 'layout.css').read_bytes()).hexdigest()[:10]
        for page in self.site.rglob('*.html'):
            self.assertIn(f'href="/layout.css?v={version}"', page.read_text(encoding='utf-8'), page)


if __name__ == '__main__':
    unittest.main()
