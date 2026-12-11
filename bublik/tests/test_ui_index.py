# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.urls import reverse


_LOCMEM = {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}
_DUMMY = {'BACKEND': 'django.core.cache.backends.dummy.DummyCache'}


@override_settings(CACHES={'default': _DUMMY, 'run': _LOCMEM, 'project': _LOCMEM})
class UiIndexTest(TestCase):
    def get(self, url, html='<html></html>'):
        with mock.patch(
            'bublik.interfaces.api_v2.index.render',
            return_value=HttpResponse(html),
        ):
            return self.client.get(url)

    def test_index_is_revalidated(self):
        response = self.get(reverse('ui-v2-index'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-cache')

    def test_nested_route_is_revalidated(self):
        response = self.get(reverse('ui-v2-index') + 'runs/12')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-cache')

    def test_index_of_a_build_for_any_prefix_gets_the_root_path(self):
        response = self.get(reverse('ui-v2-index'), '<head><base href="/v2/" /></head>')

        self.assertEqual(response.content, b'<head><base href="/v2/" /></head>')

    @override_settings(URL_PREFIX='bublik/test')
    def test_index_of_a_build_for_any_prefix_gets_the_prefix(self):
        response = self.get('/v2/', '<head><base href="/v2/" /></head>')

        self.assertEqual(response.content, b'<head><base href="/bublik/test/v2/" /></head>')

    @override_settings(URL_PREFIX='bublik')
    def test_index_of_a_build_for_one_path_is_kept(self):
        html = '<head><base href="/" /><script src="/bublik/v2/assets/i.js"></script></head>'
        response = self.get('/v2/', html)

        self.assertEqual(response.content, html.encode())
