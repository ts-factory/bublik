# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import gzip
import shutil
import tempfile
from unittest import mock

from django.test.utils import override_settings
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from bublik.core.live_logs import imports
from bublik.core.live_logs import spool as spool_module
from bublik.core.live_logs.spool import Spool
from bublik.data.models import Project, User, UserRoles, UserToken
from bublik.interfaces.api_v2.importruns import views
from bublik.interfaces.celery import app
from bublik.tests import live_logs_fixtures as fx


LIVE_URL = '/api/v2/importruns/live/'
METAS = {
    'CAMPAIGN_DATE': '2026-12-08',
    'TS_NAME': 'suite',
    'CFG': 'cfg',
    'START_TIMESTAMP': '2026-12-08T12:00:00+00:00',
    'PROJECT': 'live-project',
    'RUN_STATUS': 'RUNNING',
}
RUN_PATH = 'suite/2026/12/08/cfg-12:00:00'


def meta_data(**changes):
    metas = {**METAS, **changes}
    return {
        'version': 1,
        'metas': [{'name': k, 'value': v} for k, v in metas.items() if v is not None],
    }


class LiveApiTestCase(APITestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        settings = override_settings(LIVE_LOGS_ENABLED=True, LIVE_LOGS_DIR=self.root)
        settings.enable()
        self.addCleanup(settings.disable)
        # Requests start a sweep in the background, on a database connection
        # that does not see the test's data; the tests sweep themselves.
        for module in ('services', 'sweep', 'tail'):
            no_sweep = mock.patch(f'bublik.core.live_logs.{module}.maybe_sweep')
            no_sweep.start()
            self.addCleanup(no_sweep.stop)
        fx.eager_imports(self)
        self.project = Project.objects.create(name='live-project')
        self.admin = User.objects.create_user(
            email='admin@example.com',
            password='pw12345!',
            roles=UserRoles.ADMIN,
        )
        self.user = User.objects.create_user(email='user@example.com', password='pw12345!')
        self.login(self.admin)
        self.log, self.steps = fx.run_log()

    def login(self, user):
        self.client.cookies['access_token'] = str(AccessToken.for_user(user))

    def start(self, **body):
        body.setdefault('meta_data', meta_data())
        return self.client.post(LIVE_URL, body, format='json')

    def put(self, key, offset, data, **headers):
        return self.client.generic(
            'PUT',
            f'{LIVE_URL}{key}/?offset={offset}',
            data,
            content_type='application/octet-stream',
            **headers,
        )

    def upload(self, key, end):
        offset = Spool.from_key(key).raw_size()
        response = self.put(key, offset, self.log[offset:end])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response


class LiveUploadApiTest(LiveApiTestCase):
    @override_settings(LIVE_LOGS_STORAGE='local')
    def test_capabilities(self):
        response = self.client.get(LIVE_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                'enabled': True,
                'chunk_max': 64 * 1024**2,
                'interval': 3,
                'encodings': ['gzip'],
                'storage': 'local',
                'uploads': ['bublik'],
            },
        )

    def test_capabilities_say_whether_chunks_may_go_straight_to_s3(self):
        with override_settings(LIVE_LOGS_STORAGE='s3', LIVE_LOGS_S3_UPLOAD_ENDPOINT=''):
            data = self.client.get(LIVE_URL).data
        self.assertEqual((data['storage'], data['uploads']), ('s3', ['bublik']))
        with override_settings(
            LIVE_LOGS_STORAGE='s3', LIVE_LOGS_S3_UPLOAD_ENDPOINT='http://s3.example'
        ):
            data = self.client.get(LIVE_URL).data
        self.assertEqual((data['storage'], data['uploads']), ('s3', ['bublik', 's3']))

    def test_start_answers_the_key_and_offset(self):
        response = self.start()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['offset'], 0)
        self.assertEqual(response.data['run_path'], RUN_PATH)
        self.assertRegex(response.data['key'], r'^[A-Za-z0-9_-]+$')
        spool = Spool.from_key(response.data['key'])
        self.assertEqual(spool.meta_data(), meta_data())

    def test_start_again_answers_the_same_key_and_the_current_offset(self):
        key = self.start().data['key']
        self.upload(key, 100)
        response = self.start()
        self.assertEqual(
            response.data,
            {'key': key, 'offset': 100, 'run_path': RUN_PATH, 'run_id': None},
        )

    def test_start_with_a_project(self):
        Project.objects.create(name='other')
        response = self.start(meta_data=meta_data(PROJECT=None), project='other')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        metas = Spool.from_key(response.data['key']).meta_data()['metas']
        self.assertIn({'name': 'PROJECT', 'type': 'label', 'value': 'other'}, metas)

    def test_start_refuses_what_cannot_name_a_run(self):
        cases = [
            {'meta_data': {'version': 2, 'metas': []}},
            {'meta_data': 'not an object'},
            {'meta_data': meta_data(START_TIMESTAMP=None)},
            {'meta_data': meta_data(CFG='../etc')},
            {'meta_data': meta_data(PROJECT=None)},
            {'meta_data': meta_data(PROJECT='nonexistent')},
        ]
        for body in cases:
            with self.subTest(body=body):
                response = self.client.post(LIVE_URL, body, format='json')
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertTrue(response.data['message'])

    def test_append(self):
        key = self.start().data['key']
        response = self.put(key, 0, self.log[:100])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data['offset'], 100)
        response = self.put(key, 100, self.log[100:])
        self.assertEqual(response.data['offset'], len(self.log))
        state = Spool.from_key(key).read_state()
        self.assertEqual(state.records, len(self.steps))

    def test_append_gzip(self):
        key = self.start().data['key']
        response = self.put(key, 0, gzip.compress(self.log), HTTP_CONTENT_ENCODING='gzip')
        self.assertEqual(response.data['offset'], len(self.log))
        spool = Spool.from_key(key)
        self.assertEqual(spool.read_raw(0, len(self.log) + 1), self.log)
        # The body is the chunk: it is kept as it came.
        self.assertEqual(spool.chunks()[0].stored, len(gzip.compress(self.log)))

    def test_bad_gzip(self):
        key = self.start().data['key']
        response = self.put(key, 0, b'not gzip', HTTP_CONTENT_ENCODING='gzip')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.put(key, 0, b'x', HTTP_CONTENT_ENCODING='br')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_wrong_offset_answers_409_with_the_right_one(self):
        key = self.start().data['key']
        self.upload(key, 100)
        response = self.put(key, 50, self.log[50:200])
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data, {'offset': 100})
        self.assertEqual(Spool.from_key(key).raw_size(), 100)

    @override_settings(LIVE_LOGS_CHUNK_MAX=10)
    def test_chunk_over_the_limit_is_413(self):
        key = self.start().data['key']
        response = self.put(key, 0, self.log[:11])
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        response = self.put(key, 0, gzip.compress(self.log[:11]), HTTP_CONTENT_ENCODING='gzip')
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        self.assertEqual(Spool.from_key(key).raw_size(), 0)

    @override_settings(LIVE_LOGS_CHUNK_MAX=1000)
    def test_gzip_inflating_over_the_limit_is_413(self):
        key = self.start().data['key']
        body = gzip.compress(b'\x01' + bytes(100_000))
        self.assertLess(len(body), 1000)
        response = self.put(key, 0, body, HTTP_CONTENT_ENCODING='gzip')
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        # Each member on its own is under the limit.
        body = gzip.compress(self.log[:600]) + gzip.compress(self.log[600:1200])
        response = self.put(key, 0, body, HTTP_CONTENT_ENCODING='gzip')
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        self.assertEqual(Spool.from_key(key).raw_size(), 0)

    def test_append_gzip_of_several_members(self):
        key = self.start().data['key']
        body = gzip.compress(self.log[:100]) + gzip.compress(self.log[100:])
        response = self.put(key, 0, body, HTTP_CONTENT_ENCODING='gzip')
        self.assertEqual(response.data['offset'], len(self.log))
        self.assertEqual(Spool.from_key(key).read_raw(0, len(self.log) + 1), self.log)

    def test_gzip_with_trailing_garbage_is_400(self):
        key = self.start().data['key']
        for body in (
            gzip.compress(self.log[:100]) + b'garbage',
            gzip.compress(self.log[:100]) + gzip.compress(self.log[100:200])[:-4],
        ):
            response = self.put(key, 0, body, HTTP_CONTENT_ENCODING='gzip')
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(Spool.from_key(key).raw_size(), 0)

    @override_settings(LIVE_LOGS_MAX_RUN_SIZE=100)
    def test_run_over_its_cap_is_413(self):
        key = self.start().data['key']
        self.upload(key, 100)
        response = self.put(key, 100, self.log[100:101])
        self.assertEqual(response.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        self.assertTrue(response.data['message'])

    @override_settings(LIVE_LOGS_MAX_TOTAL_SIZE=100)
    def test_a_full_spool_is_507_with_retry_after(self):
        key = self.start().data['key']
        self.upload(key, 100)
        response = self.put(key, 100, self.log[100:101])
        self.assertEqual(response.status_code, status.HTTP_507_INSUFFICIENT_STORAGE)
        self.assertEqual(response['Retry-After'], str(views.LIVE_NO_ROOM_RETRY_AFTER))

    def test_an_upload_is_answered_before_its_import(self):
        key = self.start().data['key']
        # Restored by fx.eager_imports.
        app.conf.task_always_eager = False
        with mock.patch.object(imports, 'enqueue') as enqueue:
            response = self.upload(key, self.steps['first_end'])
        answer = {'offset': self.steps['first_end'], 'run_id': None}
        self.assertEqual(dict(response.data), answer)
        enqueue.assert_called_once()
        self.assertEqual(Spool.from_key(key).read_state().scanned, 0)

    def test_busy_run_is_503_with_retry_after(self):
        key = self.start().data['key']
        spool = Spool.from_key(key)
        with spool.lock(), mock.patch.object(spool_module, 'LOCK_TIMEOUT', 0.1):
            response = self.put(key, 0, self.log[:10])
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response['Retry-After'], '3')

    def test_unknown_key_is_404(self):
        response = self.put('c3VpdGUvMjAyNi8xMi8wOC9jZmctMTM6MDA6MDA', 0, self.log[:10])
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.post(f'{LIVE_URL}nonsense/abort/')
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_abort(self):
        key = self.start().data['key']
        self.upload(key, 100)
        response = self.client.post(f'{LIVE_URL}{key}/abort/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {})
        state = Spool.from_key(key).read_state()
        self.assertTrue(state.aborted)
        self.assertTrue(state.finished)

    def test_personal_access_token(self):
        self.client.cookies.clear()
        _, raw_token = UserToken.objects.issue(self.admin, 'engine')
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {raw_token}')
        key = self.start().data['key']
        self.assertEqual(self.put(key, 0, self.log[:10]).status_code, status.HTTP_200_OK)

    def test_anonymous_and_non_admin_callers_are_refused(self):
        key = self.start().data['key']
        for user in (None, self.user):
            self.client.cookies.clear()
            if user:
                self.login(user)
            with self.subTest(user=user):
                for response in (
                    self.client.get(LIVE_URL),
                    self.start(),
                    self.put(key, 0, self.log[:10]),
                    self.client.post(f'{LIVE_URL}{key}/abort/'),
                ):
                    self.assertIn(
                        response.status_code,
                        (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
                    )
        self.assertEqual(Spool.from_key(key).raw_size(), 0)


class LiveUploadApiOffTest(LiveApiTestCase):
    def setUp(self):
        super().setUp()
        off = override_settings(LIVE_LOGS_ENABLED=False)
        off.enable()
        self.addCleanup(off.disable)

    def test_capabilities_say_off(self):
        response = self.client.get(LIVE_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {'enabled': False})

    def test_every_other_call_is_404(self):
        self.assertEqual(self.start().status_code, status.HTTP_404_NOT_FOUND)
        key = 'c3VpdGUvMjAyNi8xMi8wOC9jZmctMTI6MDA6MDA'
        self.assertEqual(self.put(key, 0, b'\x01').status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.post(f'{LIVE_URL}{key}/abort/')
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
