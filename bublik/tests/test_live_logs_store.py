# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""The chunk stores: the same tests for the local one and for S3.

The S3 tests need an S3 storage at ``S3_ENDPOINT_URL`` (the bundled
SeaweedFS, for one: ``weed server -s3``); without one they are skipped,
saying so. The whole live logs suite runs against S3 with
``LIVE_LOGS_STORAGE=s3`` in the environment of the settings.
"""

from contextlib import suppress
from functools import lru_cache
import gzip
import os
import shutil
import tempfile
from unittest import mock
import urllib.request

from django.conf import settings
from django.test import SimpleTestCase
from django.test.utils import override_settings
from rest_framework import status

from bublik.core.live_logs import store
from bublik.core.live_logs.spool import (
    BadChunkError,
    LiveLogsError,
    NoDirectUploadError,
    OffsetMismatchError,
    Spool,
    StoreUnavailableError,
)
from bublik.tests import live_logs_fixtures as fx
from bublik.tests.test_live_logs_api import LIVE_URL, LiveApiTestCase


SUBPATH = 'suite/2026/12/08/cfg-12:00:00'
OTHER_SUBPATH = 'suite/2026/12/08/cfg-13:00:00'


@lru_cache(maxsize=1)
def s3_reachable() -> bool:
    """Whether the S3 storage of the settings answers."""
    import boto3  # noqa: PLC0415
    from botocore.client import Config  # noqa: PLC0415

    client = boto3.client(
        's3',
        endpoint_url=settings.S3_ENDPOINT_URL,
        aws_access_key_id=settings.S3_ACCESS_KEY,
        aws_secret_access_key=settings.S3_SECRET_KEY,
        region_name=settings.S3_REGION,
        config=Config(connect_timeout=1, read_timeout=2, retries={'max_attempts': 0}),
    )
    try:
        client.list_buckets()
    except Exception:
        return False
    return True


def put_to(url: str, data: bytes) -> int:
    """PUT ``data`` to a signed URL, as publishers do with curl; the status."""
    request = urllib.request.Request(url, data=data, method='PUT')
    with urllib.request.urlopen(request, timeout=10) as answer:
        return answer.status


class StoreTests:
    """The contract of a store, through a spool; mixed into a test case per store."""

    storage = ''

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = override_settings(LIVE_LOGS_DIR=self.root, LIVE_LOGS_STORAGE=self.storage)
        patcher.enable()
        self.addCleanup(patcher.disable)
        store.chunk_cache.clear()
        self.addCleanup(store.chunk_cache.clear)
        self.log, self.steps = fx.run_log()
        self.spool = Spool(SUBPATH)
        self.spool.create({'version': 1, 'metas': []})
        self.addCleanup(self.delete_quietly, self.spool)

    @staticmethod
    def delete_quietly(spool):
        with suppress(LiveLogsError):
            spool.delete()

    def append(self, start, end):
        with self.spool.lock():
            return self.spool.append(start, self.log[start:end])

    def test_the_log_is_its_chunks_end_to_end(self):
        third = len(self.log) // 3
        self.append(0, third)
        self.append(third, 2 * third)
        self.assertEqual(self.append(2 * third, len(self.log)), len(self.log))
        self.assertEqual([chunk.offset for chunk in self.spool.chunks()], [0, third, 2 * third])
        self.assertEqual(self.spool.raw_size(), len(self.log))
        self.assertEqual(self.spool.read_raw(0, len(self.log) + 10), self.log)
        # A read across chunks, and one from inside a chunk.
        self.assertEqual(self.spool.read_raw(third - 5, 10), self.log[third - 5 : third + 5])
        self.assertEqual(self.spool.read_raw(third + 3, 4), self.log[third + 3 : third + 7])
        self.assertEqual(self.spool.read_raw(len(self.log), 10), b'')

    def test_chunks_are_kept_compressed(self):
        self.append(0, len(self.log))
        chunk = self.spool.chunks()[0]
        stored = self.spool.store().get(self.spool, 0)
        self.assertEqual(len(stored), chunk.stored)
        self.assertEqual(gzip.decompress(stored), self.log)
        self.assertLess(chunk.stored, chunk.size)

    def test_a_chunk_read_once_is_not_fetched_again(self):
        self.append(0, len(self.log))
        self.spool.read_raw(0, 10)
        with mock.patch.object(
            self.spool.store(), 'get', side_effect=AssertionError('fetched')
        ):
            self.assertEqual(self.spool.read_raw(5, 10), self.log[5:15])

    def test_a_wrong_offset_is_refused_with_the_right_one(self):
        self.append(0, 100)
        with self.assertRaises(OffsetMismatchError) as caught, self.spool.lock():
            self.spool.append(90, self.log[90:200])
        self.assertEqual(caught.exception.offset, 100)

    def test_a_chunk_that_is_not_what_the_table_says_stops_the_scan(self):
        self.append(0, len(self.log))
        with open(self.spool.path('chunks'), 'r+b') as table:
            # The table says the chunk holds one byte more than it does.
            table.seek(8)
            table.write((len(self.log) + 1).to_bytes(4, 'big'))
        store.chunk_cache.clear()
        with self.assertRaises(BadChunkError):
            self.spool.read_raw(0, 10)
        state = self.spool.read_state()
        with self.spool.import_lock():
            self.spool.scan(state)
        self.assertIn('bytes of log', state.scan_error)

    def test_delete_takes_the_chunks(self):
        self.append(0, len(self.log))
        self.spool.delete()
        self.assertIsNone(self.spool.store().stored_size(self.spool, 0))
        self.assertFalse(os.path.exists(self.spool.dir))

    def test_a_run_made_again_does_not_see_the_old_chunks(self):
        self.append(0, len(self.log))
        old = Spool(SUBPATH)
        old.store_id()
        shutil.rmtree(self.spool.dir)
        again = Spool(SUBPATH)
        again.create({'version': 1, 'metas': []})
        self.addCleanup(self.delete_quietly, again)
        self.assertNotEqual(again.store_id(), old.store_id())
        self.assertEqual(again.raw_size(), 0)
        self.assertIsNone(again.store().stored_size(again, 0))

    def test_a_failing_store_asks_the_publisher_to_wait(self):
        failing = mock.patch.object(self.spool.store(), 'put', side_effect=OSError('down'))
        with failing, self.assertRaises(StoreUnavailableError) as caught, self.spool.lock():
            self.spool.append(0, self.log)
        self.assertEqual(caught.exception.status_code, 503)
        self.assertEqual(self.spool.raw_size(), 0)

    def test_a_store_failing_to_give_a_chunk_is_not_a_bad_chunk(self):
        self.append(0, len(self.log))
        store.chunk_cache.clear()
        failing = mock.patch.object(self.spool.store(), 'get', side_effect=OSError('down'))
        with failing, self.assertRaises(StoreUnavailableError):
            self.spool.read_raw(0, 10)
        # An import is to be done again, rather than the log taken for spoiled.
        state = self.spool.read_state()
        with failing, self.assertRaises(StoreUnavailableError), self.spool.import_lock():
            self.spool.scan(state)
        self.assertIsNone(self.spool.read_state().scan_error)
        self.assertEqual(self.spool.read_raw(0, 10), self.log[:10])

    def test_a_run_keeps_its_store_when_the_setting_changes(self):
        half = len(self.log) // 2
        self.append(0, half)
        other = 'local' if self.storage == 's3' else 's3'
        with override_settings(LIVE_LOGS_STORAGE=other):
            self.spool = Spool(SUBPATH)
            self.assertEqual(self.spool.store().name, self.storage)
            self.append(half, len(self.log))
            self.assertEqual(self.spool.read_raw(0, len(self.log) + 1), self.log)
        for chunk in self.spool.chunks():
            self.assertEqual(
                self.spool.store().stored_size(self.spool, chunk.offset), chunk.stored
            )

    def test_a_run_whose_location_is_spoiled_can_still_be_deleted(self):
        with open(self.spool.path('store'), 'w') as location:
            location.write('{"storage": "tape"}')
        spool = Spool(SUBPATH)
        with self.assertRaises(store.StoreError):
            spool.store()
        spool.delete()
        self.assertFalse(os.path.exists(spool.dir))


class LocalStoreTest(StoreTests, SimpleTestCase):
    storage = 'local'

    def test_chunks_are_files_of_the_run(self):
        self.append(0, 100)
        self.append(100, len(self.log))
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.spool.dir, 'log'))),
            ['0000000000000000.gz', '0000000000000064.gz'],
        )
        stored = sum(chunk.stored for chunk in self.spool.chunks())
        self.assertGreaterEqual(self.spool.disk_size(), stored)

    def test_no_uploads_but_through_bublik(self):
        with self.assertRaises(NoDirectUploadError) as caught, self.spool.lock():
            self.spool.upload_url(0, 100)
        self.assertIn('only through Bublik', caught.exception.message)
        self.assertEqual(caught.exception.status_code, 422)


class S3StoreTestCase(SimpleTestCase):
    def setUp(self):
        if not s3_reachable():
            self.skipTest(f'no S3 storage at {settings.S3_ENDPOINT_URL}')
        super().setUp()


@override_settings(LIVE_LOGS_S3_UPLOAD_ENDPOINT='')
class S3StoreTest(StoreTests, S3StoreTestCase):
    storage = 's3'

    def test_nothing_of_the_log_is_on_the_spool_disk(self):
        self.append(0, len(self.log))
        self.assertFalse(os.path.exists(os.path.join(self.spool.dir, 'log')))
        self.assertEqual(self.spool.store().disk_bytes(self.spool), 0)
        key = self.spool.store().key(self.spool, 0)
        self.assertEqual(key, f'{SUBPATH}/{self.spool.store_id()}/0000000000000000.gz')

    def other_run(self):
        spool = Spool(OTHER_SUBPATH)
        spool.create({'version': 1, 'metas': []})
        self.addCleanup(self.delete_quietly, spool)
        return spool

    def test_the_prefix_goes_first(self):
        with override_settings(LIVE_LOGS_S3_PREFIX='live'):
            spool = self.other_run()
        self.assertTrue(spool.store().key(spool, 0).startswith(f'live/{OTHER_SUBPATH}/'))

    def test_a_run_keeps_its_bucket_and_prefix(self):
        with override_settings(
            LIVE_LOGS_S3_BUCKET='bublik-live-logs-other', LIVE_LOGS_S3_PREFIX='x'
        ):
            spool = self.other_run()
        with spool.lock():
            spool.append(0, self.log)
        location = Spool(OTHER_SUBPATH).location()
        self.assertEqual(location.bucket, 'bublik-live-logs-other')
        self.assertTrue(location.prefix.startswith(f'x/{OTHER_SUBPATH}/'))
        self.assertEqual(Spool(OTHER_SUBPATH).read_raw(0, len(self.log) + 1), self.log)

    @override_settings(LIVE_LOGS_MIN_FREE=1000)
    def test_a_chunk_in_s3_takes_no_room_on_the_disk(self):
        usage = mock.Mock(free=1000)
        with mock.patch('bublik.core.live_logs.spool.shutil.disk_usage', return_value=usage):
            self.append(0, len(self.log))


class S3DirectUploadTest(S3StoreTestCase):
    """A publisher puts chunks in S3 itself and commits them."""

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = override_settings(
            LIVE_LOGS_DIR=self.root,
            LIVE_LOGS_STORAGE='s3',
            LIVE_LOGS_S3_UPLOAD_ENDPOINT=settings.S3_ENDPOINT_URL,
        )
        patcher.enable()
        self.addCleanup(patcher.disable)
        self.log, self.steps = fx.run_log()
        self.spool = Spool(SUBPATH)
        self.spool.create({'version': 1, 'metas': []})
        self.addCleanup(StoreTests.delete_quietly, self.spool)

    def put_chunk(self, start, end):
        """Put a chunk at its upload URL; return its stored size."""
        with self.spool.lock():
            url = self.spool.upload_url(start, end - start)
        stored = gzip.compress(self.log[start:end])
        self.assertEqual(put_to(url.url, stored), 200)
        return len(stored)

    def test_put_then_commit(self):
        half = len(self.log) // 2
        stored = self.put_chunk(0, half)
        with self.spool.lock():
            self.assertEqual(self.spool.commit(0, half, stored), half)
        stored = self.put_chunk(half, len(self.log))
        with self.spool.lock():
            self.spool.commit(half, len(self.log) - half, stored)
        self.assertEqual(self.spool.read_raw(0, len(self.log) + 1), self.log)

    def test_a_url_is_for_the_next_chunk_only(self):
        with self.assertRaises(OffsetMismatchError), self.spool.lock():
            self.spool.upload_url(10, 100)

    def test_a_chunk_not_put_is_not_committed(self):
        with self.assertRaises(LiveLogsError) as caught, self.spool.lock():
            self.spool.commit(0, 100, 50)
        self.assertIn('no chunk', caught.exception.message)
        self.assertEqual(self.spool.raw_size(), 0)

    def test_a_chunk_of_another_size_is_not_committed(self):
        stored = self.put_chunk(0, 100)
        with self.assertRaises(LiveLogsError) as caught, self.spool.lock():
            self.spool.commit(0, 100, stored + 1)
        self.assertIn(f'a chunk of {stored} bytes', caught.exception.message)

    def test_the_first_chunk_must_be_a_raw_log(self):
        with self.spool.lock():
            url = self.spool.upload_url(0, 5)
        stored = gzip.compress(b'\x07junk')
        put_to(url.url, stored)
        with self.assertRaises(LiveLogsError), self.spool.lock():
            self.spool.commit(0, 5, len(stored))


class S3DirectUploadApiTest(LiveApiTestCase):
    """The upload-url and commit calls, as publishers straight to S3 make them."""

    def setUp(self):
        if not s3_reachable():
            self.skipTest(f'no S3 storage at {settings.S3_ENDPOINT_URL}')
        super().setUp()
        patcher = override_settings(
            LIVE_LOGS_STORAGE='s3',
            LIVE_LOGS_S3_UPLOAD_ENDPOINT=settings.S3_ENDPOINT_URL,
        )
        patcher.enable()
        self.addCleanup(patcher.disable)

    def test_a_run_uploaded_straight_to_s3(self):
        key = self.start().data['key']
        offset = 0
        for end in (self.steps['versions'], self.steps['first_end'], len(self.log)):
            answer = self.client.post(
                f'{LIVE_URL}{key}/upload-url/?offset={offset}&size={end - offset}'
            )
            self.assertEqual(answer.status_code, status.HTTP_200_OK, answer.data)
            stored = gzip.compress(self.log[offset:end])
            self.assertEqual(put_to(answer.data['url'], stored), 200)
            query = f'offset={offset}&size={end - offset}&stored={len(stored)}'
            answer = self.client.post(f'{LIVE_URL}{key}/commit/?{query}')
            self.assertEqual(answer.status_code, status.HTTP_200_OK, answer.data)
            self.assertEqual(answer.data['offset'], end)
            offset = end
        spool = Spool.from_key(key)
        self.assertEqual(spool.read_raw(0, len(self.log) + 1), self.log)
        state = spool.read_state()
        self.assertEqual(state.records, len(self.steps))
        self.assertIsNotNone(state.run_id)

    def test_a_wrong_offset_is_409_with_the_right_one(self):
        key = self.start().data['key']
        answer = self.client.post(f'{LIVE_URL}{key}/upload-url/?offset=7&size=10')
        self.assertEqual(answer.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(answer.data['offset'], 0)

    def test_a_chunk_over_the_cap_is_413(self):
        key = self.start().data['key']
        with override_settings(LIVE_LOGS_CHUNK_MAX=10):
            answer = self.client.post(f'{LIVE_URL}{key}/upload-url/?offset=0&size=11')
        self.assertEqual(answer.status_code, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

    def test_numbers_are_numbers(self):
        key = self.start().data['key']
        answer = self.client.post(f'{LIVE_URL}{key}/commit/?offset=0&size=x&stored=1')
        self.assertEqual(answer.status_code, status.HTTP_400_BAD_REQUEST)

    def test_through_bublik_still_works(self):
        key = self.start().data['key']
        self.upload(key, len(self.log))
        self.assertEqual(Spool.from_key(key).read_raw(0, len(self.log) + 1), self.log)

    @override_settings(LIVE_LOGS_S3_UPLOAD_ENDPOINT='')
    def test_no_upload_url_without_an_upload_endpoint(self):
        key = self.start().data['key']
        answer = self.client.post(f'{LIVE_URL}{key}/upload-url/?offset=0&size=10')
        self.assertEqual(answer.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)

    def test_no_upload_url_for_a_run_kept_locally(self):
        with override_settings(LIVE_LOGS_STORAGE='local'):
            key = self.start().data['key']
        answer = self.client.post(f'{LIVE_URL}{key}/upload-url/?offset=0&size=10')
        self.assertEqual(answer.status_code, status.HTTP_422_UNPROCESSABLE_ENTITY)
        self.assertIn('only through Bublik', answer.data['message'])
