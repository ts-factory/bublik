# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""Serving the documentation built once for every URL prefix."""

from pathlib import Path
import tempfile

from django.test import TestCase, override_settings

from bublik.mcp import docs


PAGE = '<a href="/__bublik_url_prefix__/docs/blog">Blog</a>'
SCRIPT = 'r.p="/__bublik_url_prefix__/docs/"'
MARKDOWN = '# Runs\n\n![Runs](/__bublik_url_prefix__/docs/user-guide/img/runs.webp)\n'
IMAGE = b'RIFF /__bublik_url_prefix__ WEBP'

_LOCMEM = {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}
_DUMMY = {'BACKEND': 'django.core.cache.backends.dummy.DummyCache'}


@override_settings(CACHES={'default': _DUMMY, 'run': _LOCMEM, 'project': _LOCMEM})
class DocsSiteTest(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.docs_dir = Path(tmp.name)
        (self.docs_dir / 'user-guide/img').mkdir(parents=True)
        (self.docs_dir / 'assets').mkdir()
        (self.docs_dir / 'index.html').write_text(PAGE, encoding='utf-8')
        (self.docs_dir / 'user-guide/runs.html').write_text(PAGE, encoding='utf-8')
        (self.docs_dir / 'user-guide/runs.md').write_text(MARKDOWN, encoding='utf-8')
        (self.docs_dir / 'assets/main.js').write_text(SCRIPT, encoding='utf-8')
        (self.docs_dir / 'user-guide/img/runs.webp').write_bytes(IMAGE)
        settings = override_settings(BUBLIK_DOCS_STATIC=str(self.docs_dir))
        settings.enable()
        self.addCleanup(settings.disable)
        docs.reset_index_cache()
        self.addCleanup(docs.reset_index_cache)

    def content(self, response):
        if response.streaming:
            return b''.join(response.streaming_content)
        return response.content

    @override_settings(URL_PREFIX='')
    def test_pages_at_the_site_root(self):
        response = self.client.get('/docs/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Content-Type'], 'text/html')
        self.assertEqual(self.content(response), b'<a href="/docs/blog">Blog</a>')

    @override_settings(URL_PREFIX='bublik/test')
    def test_pages_under_a_prefix(self):
        for url in ('/docs/', '/docs/user-guide/runs', '/docs/user-guide/runs.html'):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    self.content(response),
                    b'<a href="/bublik/test/docs/blog">Blog</a>',
                )

    @override_settings(URL_PREFIX='bublik')
    def test_scripts_under_a_prefix(self):
        response = self.client.get('/docs/assets/main.js')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.content(response), b'r.p="/bublik/docs/"')

    @override_settings(URL_PREFIX='bublik')
    def test_binary_files_are_served_as_they_are(self):
        response = self.client.get('/docs/user-guide/img/runs.webp')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.content(response), IMAGE)

    @override_settings(URL_PREFIX='bublik')
    def test_unchanged_page_is_not_sent_again(self):
        first = self.client.get('/docs/user-guide/runs')
        again = self.client.get(
            '/docs/user-guide/runs',
            headers={'If-Modified-Since': first.headers['Last-Modified']},
        )

        self.assertEqual(again.status_code, 304)

    def test_missing_page(self):
        self.assertEqual(self.client.get('/docs/user-guide/missing').status_code, 404)

    @override_settings(URL_PREFIX='bublik')
    def test_markdown_read_by_the_docs_tools_gets_the_prefix(self):
        markdown = docs.get_doc('user-guide/runs')['markdown']

        self.assertIn('](/bublik/docs/user-guide/img/runs.webp)', markdown)
        self.assertNotIn('__bublik_url_prefix__', markdown)
