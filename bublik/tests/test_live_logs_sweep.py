# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from io import StringIO
import os
import tempfile
import time
from unittest import mock

from django.core.management import call_command
from django.test.utils import override_settings

from bublik.core.importruns import ImportMode
from bublik.core.importruns.source import incremental_import
from bublik.core.live_logs import feed
from bublik.core.live_logs import sweep as sweep_module
from bublik.core.live_logs.services import LiveLogsService
from bublik.core.live_logs.spool import CHUNKS, Spool, SpoolNotFoundError
from bublik.core.live_logs.sweep import hand_over, maybe_sweep, sweep
from bublik.core.run.metadata import MetaData
from bublik.core.run.stats import get_run_status
from bublik.data.models import EventLog, TestIterationResult
from bublik.tests.test_live_logs_api import meta_data
from bublik.tests.test_live_logs_feed import LiveFeedTestCase


HOUR = 3600


class HandOverTest(LiveFeedTestCase):
    def final_import(self):
        """The final import of the run, as import_run makes it, committed."""
        meta_data = MetaData(self.spool.meta_data())
        with self.captureOnCommitCallbacks(execute=True):
            run, created = incremental_import(None, self.project.id, meta_data, True, False)
        return run, created

    def test_the_final_import_takes_the_live_run_over(self):
        self.upload_to('second_row1')
        live = self.live_run()
        run, created = self.final_import()
        self.assertTrue(created)
        self.assertEqual(run.id, live.id)
        self.assertEqual(
            TestIterationResult.objects.get(id=run.id).import_mode, ImportMode.SOURCE
        )
        self.assertFalse(self.spool.exists())
        self.assertIsNone(Spool.for_run(run.id))

    def test_a_run_whose_project_was_given_apart_from_its_metas(self):
        # As TE's selftest publishes: no PROJECT meta, the project passed alongside
        metas = meta_data(PROJECT=None)
        self.spool.delete()
        self.key = LiveLogsService.start(metas, self.project.name).key
        self.spool = Spool.from_key(self.key)
        self.upload_to('second_row1')
        live = self.live_run()
        with self.captureOnCommitCallbacks(execute=True):
            run, _ = incremental_import(
                None, self.project.id, MetaData(metas, self.project), True, False
            )
        self.assertEqual(run.id, live.id)
        self.assertFalse(self.spool.exists())

    def test_uploads_after_the_hand_over_are_refused(self):
        size = self.upload_to('first_row1')
        self.final_import()
        with self.assertRaises(SpoolNotFoundError):
            LiveLogsService.append(self.key, size, b'')

    def test_a_spool_not_mounted_where_the_import_runs_is_swept(self):
        self.upload_to('first_row1')
        with override_settings(LIVE_LOGS_DIR=tempfile.gettempdir() + '/nonexistent-spool'):
            self.final_import()
        self.assertTrue(self.spool.exists())
        # Nothing serves it any more ...
        with self.assertRaises(SpoolNotFoundError):
            LiveLogsService.append(self.key, self.spool.raw_size(), b'')
        self.assertFalse(self.spool.exists())

    def test_the_sweep_deletes_a_taken_over_spool(self):
        self.upload_to('first_row1')
        with override_settings(LIVE_LOGS_DIR=tempfile.gettempdir() + '/nonexistent-spool'):
            self.final_import()
        report = sweep()
        self.assertEqual(report.handed_over, 1)
        self.assertFalse(self.spool.exists())

    def test_a_run_imported_before_its_feed_made_it(self):
        self.upload_to('versions')
        self.final_import()
        self.assertEqual(sweep().handed_over, 1)
        self.assertFalse(self.spool.exists())

    def test_the_final_results_replace_the_live_ones(self):
        self.upload_to('second_row1')
        live_ids = {name: result.id for name, result in self.results().items()}
        run_id = self.live_run().id

        def node(node_type, name, test_id, plan_id, status, iters=()):
            return {
                'type': node_type,
                'name': name,
                'params': {'x': str(test_id)} if node_type == 'test' else {},
                'hash': f'{test_id:032x}' if node_type == 'test' else '',
                'tin': -1,
                'test_id': test_id,
                'plan_id': plan_id,
                'objective': None,
                'reqs': [],
                'err': None,
                'obtained': {'result': {'status': status}},
                'start_ts_utc': 101.0 + test_id,
                'end_ts_utc': 102.0 + test_id,
                'iters': list(iters),
            }

        run_log = {
            'iters': [
                node(
                    'pkg',
                    'suite',
                    1,
                    0,
                    'PASSED',
                    [
                        node('test', 'first', 2, 1, 'PASSED'),
                        node('test', 'second', 3, 2, 'FAILED'),
                    ],
                ),
            ],
        }
        meta_data = MetaData(self.spool.meta_data())
        with self.captureOnCommitCallbacks(execute=True):
            incremental_import(run_log, self.project.id, meta_data, True, False)
        results = {
            result.iteration.test.name: result
            for result in TestIterationResult.objects.filter(test_run_id=run_id)
        }
        self.assertEqual({name: r.id for name, r in results.items()}, live_ids)
        self.assertEqual(self.obtained(results['second']), 'FAILED')
        self.assertIsNotNone(results['second'].finish)

    def test_hand_over_of_a_run_without_a_spool(self):
        self.assertFalse(hand_over(123456))

    def test_a_spool_busy_with_an_upload_is_left_to_the_sweep(self):
        self.upload_to('first_row1')
        with self.spool.lock():
            self.final_import()
        self.assertTrue(self.spool.exists())
        self.assertEqual(sweep().handed_over, 1)
        self.assertFalse(self.spool.exists())

    def test_an_abort_after_the_final_import_changes_nothing(self):
        self.upload_to('second_row1')
        with override_settings(LIVE_LOGS_DIR=tempfile.gettempdir() + '/nonexistent-spool'):
            run, _ = self.final_import()
        finish = TestIterationResult.objects.get(id=run.id).finish
        with self.assertRaises(SpoolNotFoundError):
            LiveLogsService.abort(self.key)
        run = TestIterationResult.objects.get(id=run.id)
        self.assertEqual(run.finish, finish)
        self.assertNotEqual(get_run_status(run), 'INTERRUPTED')
        self.assertFalse(self.spool.exists())


class SweepTest(LiveFeedTestCase):
    def age(self, seconds):
        """Make the last upload ``seconds`` old."""
        then = time.time() - seconds
        state = self.state()
        state.updated = then
        self.spool.write_state(state)
        os.utime(self.spool.path(CHUNKS), (then, then))

    @override_settings(LIVE_LOGS_STALE_AFTER=HOUR)
    def test_an_abandoned_run_is_interrupted_and_kept(self):
        self.upload_to('first_row1')
        self.age(HOUR + 1)
        report = sweep()
        self.assertEqual(report.abandoned, 1)
        self.assertEqual(get_run_status(self.live_run()), 'INTERRUPTED')
        self.assertTrue(self.spool.exists())
        state = self.state()
        self.assertTrue(state.aborted)
        event = EventLog.objects.get(severity=EventLog.SeverityChoices.WARNING)
        self.assertIn('marked interrupted', event.msg)
        # Its logs are still served.
        self.assertIsNotNone(Spool.for_run(self.live_run().id))

    @override_settings(LIVE_LOGS_STALE_AFTER=HOUR, LIVE_LOGS_RETENTION=HOUR)
    def test_a_run_with_a_broken_live_import_state_is_closed_all_the_same(self):
        self.upload_to('first_row1')
        state = self.state()
        state.context = 'bm90IGEgcGlja2xl'
        self.spool.write_state(state)
        self.age(HOUR + 1)
        self.assertEqual(sweep().abandoned, 1)
        self.assertEqual(get_run_status(self.live_run()), 'INTERRUPTED')
        self.assertEqual(self.state().feed, feed.FEED_FAILED)
        self.assertEqual(sweep().expired, 1)
        self.assertFalse(self.spool.exists())

    @override_settings(LIVE_LOGS_STALE_AFTER=HOUR, LIVE_LOGS_RETENTION=HOUR)
    def test_a_run_that_cannot_be_interrupted_is_over_all_the_same(self):
        self.upload_to('first_row1')
        self.age(HOUR + 1)
        with mock.patch.object(feed, 'interrupt', side_effect=RuntimeError('no database')):
            self.assertEqual(sweep().abandoned, 1)
        state = self.state()
        self.assertTrue(state.finished)
        self.assertEqual(state.feed, feed.FEED_FAILED)
        self.assertEqual(sweep().expired, 1)
        self.assertFalse(self.spool.exists())

    @override_settings(LIVE_LOGS_STALE_AFTER=HOUR)
    def test_an_upload_while_the_sweep_waits_for_the_lock_saves_the_run(self):
        self.upload_to('first_row1')
        self.age(HOUR + 1)
        lock = Spool.lock

        def lock_after_an_upload(spool, timeout=None):
            self.age(0)
            return lock(spool, timeout)

        with mock.patch.object(Spool, 'lock', lock_after_an_upload):
            self.assertEqual(sweep().abandoned, 0)
        self.assertIsNone(self.live_run().finish)
        self.assertFalse(self.state().finished)
        self.assertFalse(EventLog.objects.exists())

    @override_settings(LIVE_LOGS_STALE_AFTER=HOUR)
    def test_a_run_with_recent_uploads_is_left(self):
        self.upload_to('first_row1')
        self.age(HOUR - 60)
        self.assertEqual(sweep().abandoned, 0)
        self.assertIsNone(self.live_run().finish)

    @override_settings(LIVE_LOGS_RETENTION=HOUR)
    def test_a_run_over_long_ago_is_deleted(self):
        self.upload(len(self.log))
        self.age(HOUR + 1)
        report = sweep()
        self.assertEqual(report.expired, 1)
        self.assertFalse(self.spool.exists())
        self.assertTrue(
            EventLog.objects.filter(msg__contains='its live logs are deleted').exists(),
        )
        # The run itself stays.
        self.assertTrue(TestIterationResult.objects.filter(id=self.state_run_id).exists())

    def setUp(self):
        super().setUp()
        self.state_run_id = None

    def upload(self, end, log=None):
        size = super().upload(end, log)
        self.state_run_id = self.state().run_id
        return size

    @override_settings(LIVE_LOGS_CACHE_TTL=HOUR)
    def test_unused_pages_go(self):
        self.upload_to('first_row1')
        for name in ('.index', 'json', 'html'):
            os.makedirs(os.path.join(self.spool.dir, name))
        lock = os.path.join(self.spool.dir, '.pages.lock')
        open(lock, 'a').close()
        self.assertEqual(sweep().caches, 0)
        os.utime(lock, (time.time() - HOUR - 1,) * 2)
        self.assertEqual(sweep().caches, 1)
        for name in ('json', 'html'):
            self.assertFalse(os.path.exists(os.path.join(self.spool.dir, name)))
        # The index stays: indexing the whole log again costs.
        self.assertTrue(os.path.isdir(os.path.join(self.spool.dir, '.index')))
        self.assertEqual(self.spool.read_raw(0, 1), b'\x01')

    def test_leftover_scratch_goes(self):
        self.upload_to('first_row1')
        old = os.path.join(self.spool.dir, '.tail-dead')
        new = os.path.join(self.spool.dir, '.tail-alive')
        os.mkdir(old)
        os.mkdir(new)
        os.utime(old, (time.time() - 2 * HOUR,) * 2)
        sweep()
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(new))

    def test_a_deleted_run_takes_its_spool(self):
        self.upload_to('first_row1')
        self.live_run().delete()
        self.assertEqual(sweep().handed_over, 1)
        self.assertFalse(self.spool.exists())
        self.assertFalse(
            os.path.lexists(os.path.join(self.root, '.runs', str(self.state_run_id)))
        )

    def test_maybe_sweep_is_throttled(self):
        self.upload_to('first_row1')
        with mock.patch.object(sweep_module, 'sweep') as swept:
            thread = maybe_sweep()
            self.assertIsNotNone(thread)
            thread.join()
            self.assertIsNone(maybe_sweep())
        swept.assert_called_once()

    def test_command(self):
        self.upload_to('first_row1')
        out = StringIO()
        with override_settings(LIVE_LOGS_STALE_AFTER=0):
            self.age(10)
            call_command('prune_live_logs', stdout=out)
        self.assertIn('1 abandoned', out.getvalue())

    def test_a_busy_spool_is_skipped(self):
        self.upload_to('first_row1')
        self.age(10)
        with override_settings(LIVE_LOGS_STALE_AFTER=0), self.spool.lock():
            self.assertEqual(sweep().abandoned, 0)
        self.assertIsNone(self.live_run().finish)
        self.assertIsNotNone(sweep_module)
