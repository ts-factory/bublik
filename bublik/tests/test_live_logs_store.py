# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""The chunk stores: the contract of one, and the local one."""

from contextlib import suppress
import gzip
import os
import shutil
import tempfile
from unittest import mock

from django.test import SimpleTestCase
from django.test.utils import override_settings

from bublik.core.live_logs import store
from bublik.core.live_logs.spool import (
    BadChunkError,
    LiveLogsError,
    OffsetMismatchError,
    Spool,
    StoreUnavailableError,
)
from bublik.tests import live_logs_fixtures as fx


SUBPATH = 'suite/2026/12/08/cfg-12:00:00'


class StoreTests:
    """The contract of a store, through a spool; mixed into a test case per store."""

    def setUp(self):
        super().setUp()
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = override_settings(LIVE_LOGS_DIR=self.root)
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

    def test_a_run_whose_location_is_spoiled_can_still_be_deleted(self):
        with open(self.spool.path('store'), 'w') as location:
            location.write('{"storage": "tape"}')
        spool = Spool(SUBPATH)
        with self.assertRaises(store.StoreError):
            spool.store()
        spool.delete()
        self.assertFalse(os.path.exists(spool.dir))


class LocalStoreTest(StoreTests, SimpleTestCase):
    def test_chunks_are_files_of_the_run(self):
        self.append(0, 100)
        self.append(100, len(self.log))
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.spool.dir, 'log'))),
            ['0000000000000000.gz', '0000000000000064.gz'],
        )
        stored = sum(chunk.stored for chunk in self.spool.chunks())
        self.assertGreaterEqual(self.spool.disk_size(), stored)
