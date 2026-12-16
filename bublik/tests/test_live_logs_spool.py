# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import os
import shutil
import tempfile
import threading
import time
from unittest import mock

from django.test import SimpleTestCase
from django.test.utils import override_settings

from bublik.core.live_logs import rawlog, spool, store
from bublik.core.live_logs.spool import (
    ChunkTooLargeError,
    LiveLogsError,
    NoRoomError,
    OffsetMismatchError,
    RunTooLargeError,
    Spool,
    SpoolBusyError,
    SpoolNotFoundError,
    key_of,
    run_subpath,
    subpath_of,
)
from bublik.tests import live_logs_fixtures as fx


SUBPATH = 'suite/2026/12/08/cfg-12:00:00'


class ScanTest(SimpleTestCase):
    def setUp(self):
        self.log, self.steps = fx.run_log()

    def test_finds_every_record_with_its_header(self):
        records, end = rawlog.scan(self.log, 1)
        self.assertEqual(end, len(self.log))
        self.assertEqual(len(records), len(self.steps))
        ends = [record.end for record in records]
        self.assertEqual(ends, list(self.steps.values()))
        row = records[list(self.steps).index('first_row1')]
        self.assertEqual((row.sec, row.usec, row.level, row.log_id), (102, 100000, 4, 2))
        self.assertIsNone(row.fields)

    def test_a_record_cut_off_waits(self):
        cut = self.steps['first_row1'] - 3
        records, end = rawlog.scan(self.log[:cut], 1)
        self.assertEqual(end, self.steps['first_start'])
        self.assertEqual(records[-1].end, self.steps['first_start'])
        # The rest arrives: scanning on from there finds the cut record once.
        more, end = rawlog.scan(self.log, end)
        self.assertEqual(more[0].offset, self.steps['first_start'])
        self.assertEqual(end, len(self.log))

    def test_offsets_are_file_offsets(self):
        start = self.steps['first_start']
        records, _ = rawlog.scan(self.log[start:], 0, base=start)
        self.assertEqual(records[0].offset, start)

    def test_mi_messages_are_read(self):
        records, _ = rawlog.scan(self.log, 1)
        plan = records[list(self.steps).index('plan')]
        self.assertTrue(plan.is_mi)
        self.assertEqual(plan.mi_message()['plan'], fx.PLAN)
        self.assertEqual(plan.user, b'Execution Plan')
        row = records[list(self.steps).index('first_row1')]
        self.assertIsNone(row.mi_message())

    def test_garbage_is_not_records(self):
        with self.assertRaises(rawlog.RawLogError):
            rawlog.scan(b'\x07' + self.log[1:], 0)
        with self.assertRaises(rawlog.RawLogError):
            rawlog.check_header(b'\x02rest')


class KeyTest(SimpleTestCase):
    def test_key_round_trip(self):
        key = key_of(SUBPATH)
        self.assertRegex(key, r'^[A-Za-z0-9_-]+$')
        self.assertEqual(subpath_of(key), SUBPATH)

    def test_keys_of_other_paths_are_refused(self):
        for subpath in ('../../etc/passwd', 'a/b', 'a/../b/c/d/e', ''):
            self.assertIsNone(subpath_of(key_of(subpath)))
        self.assertIsNone(subpath_of('!!!'))


RUN_METAS = {
    'CAMPAIGN_DATE': '2026-12-08',
    'TS_NAME': 'suite',
    'CFG': 'cfg',
    'START_TIMESTAMP': '2026-12-08T12:00:00+03:00',
}


class RunSubpathTest(SimpleTestCase):
    def test_the_path_a_log_server_gives(self):
        self.assertEqual(run_subpath(RUN_METAS), SUBPATH)
        self.assertEqual(
            run_subpath({**RUN_METAS, 'USER': 'bob'}),
            'suite/2026/12/08/cfg-bob-12:00:00',
        )

    def test_missing_and_invalid_metas(self):
        for metas in (
            {k: v for k, v in RUN_METAS.items() if k != 'CFG'},
            {**RUN_METAS, 'TS_NAME': 'a/b'},
            {**RUN_METAS, 'CAMPAIGN_DATE': '2026-13-01'},
            {**RUN_METAS, 'USER': 'a b'},
            {**RUN_METAS, 'START_TIMESTAMP': 'noon'},
        ):
            with self.assertRaises(LiveLogsError):
                run_subpath(metas)


class SpoolTestCase(SimpleTestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        patcher = override_settings(LIVE_LOGS_DIR=self.root)
        patcher.enable()
        self.addCleanup(patcher.disable)
        self.log, self.steps = fx.run_log()
        self.spool = Spool(SUBPATH)
        self.spool.create({'version': 1, 'metas': []})

    def upload(self, end, start=None):
        """Append the log's bytes up to ``end`` and scan them, as an upload does."""
        start = self.spool.raw_size() if start is None else start
        with self.spool.lock():
            state = self.spool.read_state()
            size = self.spool.append(start, self.log[start:end])
            result = self.spool.scan(state)
            self.spool.write_state(state)
        return size, result


class SpoolTest(SpoolTestCase):
    def test_layout(self):
        self.assertEqual(self.spool.dir, os.path.join(self.root, *SUBPATH.split('/')))
        for name in ('meta_data.json', 'store', 'chunks', 'index', 'nodes', 'state'):
            self.assertTrue(os.path.isfile(self.spool.path(name)), name)
        self.assertEqual(Spool.from_key(self.spool.key).dir, self.spool.dir)
        self.assertEqual([s.subpath for s in Spool.all()], [SUBPATH])

    def test_create_again_keeps_what_is_there(self):
        self.upload(100)
        state = Spool(SUBPATH).create({'version': 1, 'metas': [{'name': 'other'}]})
        self.assertEqual(self.spool.raw_size(), 100)
        self.assertEqual(state.scanned, self.spool.read_state().scanned)
        self.assertEqual(self.spool.meta_data()['metas'], [])

    def test_append_at_the_size(self):
        size, _ = self.upload(50)
        self.assertEqual(size, 50)
        size, _ = self.upload(len(self.log))
        self.assertEqual(size, len(self.log))
        self.assertEqual(self.spool.read_raw(0, len(self.log) + 1), self.log)
        self.assertEqual([chunk.offset for chunk in self.spool.chunks()], [0, 50])

    def test_a_scan_with_a_limit_stops_there_and_says_there_is_more(self):
        whole = Spool(SUBPATH.replace('cfg', 'whole'))
        whole.create({'version': 1, 'metas': []})
        with whole.lock():
            whole.append(0, self.log)
            whole_state = whole.read_state()
            whole.scan(whole_state)
        self.upload(0)
        with self.spool.lock():
            self.spool.append(0, self.log)
        state = self.spool.read_state()
        passes = []
        while True:
            result = self.spool.scan(state, limit=100)
            passes.append(result)
            if not result.more:
                break
        self.assertGreater(len(passes), 2)
        self.assertEqual(state.scanned, len(self.log))
        self.assertEqual(state.records, whole_state.records)
        self.assertEqual(
            self.spool.index_entries(0, state.records),
            whole.index_entries(0, whole_state.records),
        )

    def test_another_offset_is_refused_with_the_size(self):
        self.upload(50)
        for offset in (0, 49, 51):
            with self.assertRaises(OffsetMismatchError) as caught:
                self.spool.append(offset, b'x')
            self.assertEqual(caught.exception.offset, 50)
            self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(self.spool.raw_size(), 50)

    def test_a_log_must_start_with_its_version(self):
        with self.assertRaises(LiveLogsError):
            self.spool.append(0, b'\x05nonsense')
        self.assertEqual(self.spool.raw_size(), 0)

    def test_records_split_across_uploads_are_indexed_once(self):
        cut = self.steps['first_row1'] - 5
        _, result = self.upload(cut)
        self.assertEqual(result.records[-1].end, self.steps['first_start'])
        _, result = self.upload(len(self.log))
        self.assertEqual(result.records[0].offset, self.steps['first_start'])
        state = self.spool.read_state()
        self.assertEqual(state.records, len(self.steps))
        self.assertEqual(state.scanned, len(self.log))
        entries = self.spool.index_entries(0, state.records)
        self.assertEqual([e.end for e in entries], list(self.steps.values()))

    def test_every_byte_in_its_own_upload(self):
        for end in range(1, len(self.log) + 1):
            self.upload(end)
        state = self.spool.read_state()
        self.assertEqual(state.records, len(self.steps))
        self.assertEqual(state.scanned, len(self.log))

    def test_records_are_filed_under_their_nodes(self):
        self.upload(len(self.log))
        entries = self.spool.index_entries(0, len(self.steps))
        filed = dict(zip(self.steps, (entry.node for entry in entries)))
        self.assertEqual(filed['engine'], 0)
        self.assertEqual(filed['first_start'], 0)
        self.assertEqual(filed['first_row1'], 2)
        # No test ID: filed under the innermost node open at its time.
        self.assertEqual(filed['first_agent'], 2)
        # Logged after first's end, but timed before it: first's.
        self.assertEqual(filed['first_late'], 2)
        self.assertEqual(filed['second_artifact'], 3)
        self.assertEqual(filed['suite_end'], 0)

    def test_late_message_in_a_later_upload(self):
        self.upload(self.steps['first_end'])
        self.upload(len(self.log))
        entries = self.spool.index_entries(0, len(self.steps))
        self.assertEqual(entries[list(self.steps).index('first_late')].node, 2)

    def test_node_table(self):
        self.upload(self.steps['first_row2'])
        names = list(self.steps)
        first = self.spool.node(2)
        self.assertEqual(first.first, names.index('first_start'))
        self.assertEqual(first.last, names.index('first_row2'))
        self.assertIsNone(first.end_ts)
        self.assertEqual(self.spool.read_state().open, [[1, 101.0], [2, 102.0]])
        self.upload(len(self.log))
        first = self.spool.node(2)
        self.assertEqual(first.last, names.index('first_late'))
        self.assertEqual(first.end_ts, 103.0)
        self.assertIsNone(self.spool.node(4))
        state = self.spool.read_state()
        self.assertEqual(state.open, [])
        self.assertEqual(state.ended_at(3), 105.0)
        self.assertEqual(state.last_ts, 106.0)

    def test_an_unsaved_scan_is_redone(self):
        self.upload(self.steps['first_row1'])
        state = self.spool.read_state()
        with self.spool.lock():
            self.spool.append(self.spool.raw_size(), self.log[self.spool.raw_size() :])
            self.spool.scan(self.spool.read_state())
            # The process dies before saving the state.
        with self.spool.lock():
            again = self.spool.read_state()
            self.assertEqual(again.records, state.records)
            self.spool.scan(again)
            self.spool.write_state(again)
        entries = self.spool.index_entries(0, again.records + 5)
        self.assertEqual(len(entries), len(self.steps))

    def test_garbage_stops_the_scan_not_the_uploads(self):
        self.upload(self.steps['engine'])
        with self.spool.lock():
            state = self.spool.read_state()
            self.spool.append(self.spool.raw_size(), b'\x09garbage-garbage-garbage')
            self.spool.scan(state)
            self.spool.write_state(state)
        state = self.spool.read_state()
        self.assertIn('unknown record version', state.scan_error)
        self.assertEqual(state.scanned, self.steps['engine'])

    def with_big_record(self, args):
        """The log with a record of ``first`` of ``args`` 100-byte arguments after its row1."""
        cut = self.steps['first_row1']
        fields = [b'x' * 100] * args
        big = fx.record(102.15, 'suite/first', 'Self', '%s' * args, *fields, log_id=2)
        self.log = self.log[:cut] + big + self.log[cut:]
        return cut, len(big)

    def test_a_record_bigger_than_a_scan_chunk(self):
        cut, length = self.with_big_record(20)
        with mock.patch.object(spool, 'SCAN_CHUNK', 256):
            self.upload(cut + length - 1)
            self.assertEqual(self.spool.read_state().scanned, cut)
            self.upload(len(self.log))
        state = self.spool.read_state()
        self.assertIsNone(state.scan_error)
        self.assertEqual(state.scanned, len(self.log))
        self.assertEqual(state.records, len(self.steps) + 1)

    def test_a_record_over_the_largest_stops_the_scan(self):
        cut, _ = self.with_big_record(20)
        with mock.patch.object(spool, 'SCAN_CHUNK', 256), mock.patch.object(
            spool, 'MAX_RECORD', 1024
        ):
            self.upload(len(self.log))
        state = self.spool.read_state()
        self.assertIn(f'record at offset {cut} is over 1024 bytes', state.scan_error)
        self.assertEqual(state.scanned, cut)

    def test_node_ids_no_node_can_have_are_filed_under_none(self):
        cut = self.steps['first_row1']
        bad = fx.record(102.15, 'suite/first', 'Self', 'bad ID', log_id=0xFFFFFFF0)
        bad_start = fx.start_message(102.16, 2**40, 2, 1, 'first')
        self.log = self.log[:cut] + bad + bad_start + self.log[cut:]
        self.upload(len(self.log))
        entries = self.spool.index_entries(0, len(self.steps) + 2)
        self.assertEqual([entry.node for entry in entries[7:9]], [0, 0])
        self.assertEqual(entries[7].log_id, 0xFFFFFFF0)
        self.assertLess(os.path.getsize(self.spool.path('nodes')), 1024)
        state = self.spool.read_state()
        self.assertEqual(state.nodes, 3)
        self.assertEqual(state.open, [])
        self.assertEqual(self.spool.node(2).end_ts, 103.0)

    def test_the_holes_of_a_sparse_file_take_no_room(self):
        self.upload(len(self.log))
        before = self.spool.disk_size()
        with open(self.spool.path('nodes'), 'r+b') as nodes:
            nodes.truncate(1024**3)
        self.assertLess(self.spool.disk_size(), before + 1024**2)

    def test_link_to_a_run(self):
        state = self.spool.read_state()
        state.run_id = 41
        self.spool.write_state(state)
        self.spool.link_run(41)
        self.assertEqual(Spool.for_run(41).dir, self.spool.dir)
        self.assertIsNone(Spool.for_run(42))
        self.spool.delete()
        self.assertIsNone(Spool.for_run(41))
        self.assertFalse(os.path.exists(self.spool.dir))
        self.assertEqual(os.listdir(self.root), ['.runs'])


class CapsTest(SpoolTestCase):
    @override_settings(LIVE_LOGS_MAX_RUN_SIZE=100)
    def test_run_cap(self):
        self.upload(100)
        with self.assertRaises(RunTooLargeError) as caught:
            self.spool.append(100, b'x')
        self.assertEqual(caught.exception.status_code, 413)

    def test_total_cap(self):
        # The cap counts the chunks of all runs as stored, compressed.
        other = Spool('suite/2026/12/08/cfg-13:00:00')
        other.create({'version': 1, 'metas': []})
        with other.lock():
            other.append(0, self.log[:100])
        cap = other.size() + len(store.compress(self.log[:50]))
        with override_settings(LIVE_LOGS_MAX_TOTAL_SIZE=cap):
            self.spool.append(0, self.log[:50])
            with self.assertRaises(NoRoomError):
                self.spool.append(50, b'x')

    @override_settings(LIVE_LOGS_MIN_FREE=1000, LIVE_LOGS_STORAGE='local')
    def test_free_disk_floor(self):
        # A chunk kept on the spool's disk takes its stored size there.
        local = Spool('suite/2026/12/08/cfg-13:00:00')
        local.create({'version': 1, 'metas': []})
        first = len(store.compress(self.log[:50]))
        self.assertGreater(len(store.compress(self.log[50:])), first)
        usage = mock.Mock(free=1000 + first)
        with mock.patch.object(spool.shutil, 'disk_usage', return_value=usage):
            local.append(0, self.log[:50])
            with self.assertRaises(NoRoomError):
                local.append(50, self.log[50:])

    def test_lock_is_one_at_a_time(self):
        other = Spool(SUBPATH)
        with self.spool.lock(), self.assertRaises(SpoolBusyError), other.lock(timeout=0.1):
            pass
        with self.spool.lock(timeout=0.1):
            pass

    def test_a_deleted_run_cannot_be_locked(self):
        self.spool.delete()
        with self.assertRaises(SpoolNotFoundError), self.spool.lock():
            pass
        self.assertFalse(os.path.exists(self.spool.dir))

    def test_an_upload_waiting_for_a_deletion_finds_the_run_gone(self):
        caught = []

        def wait():
            try:
                with Spool(SUBPATH).lock(timeout=5):
                    pass
            except SpoolNotFoundError as error:
                caught.append(error)

        with self.spool.lock():
            waiter = threading.Thread(target=wait)
            waiter.start()
            time.sleep(0.2)
            self.spool.delete()
        waiter.join()
        self.assertEqual(len(caught), 1)
        self.assertFalse(os.path.exists(self.spool.dir))

    def test_chunk_error_is_413(self):
        self.assertEqual(ChunkTooLargeError(message='x').status_code, 413)
