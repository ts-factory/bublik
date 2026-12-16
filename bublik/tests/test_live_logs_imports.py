# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import os
import time
from unittest import mock

from django.test.utils import override_settings

from bublik.core.importruns import ImportMode
from bublik.core.live_logs import feed, imports
from bublik.core.live_logs import spool as spool_module
from bublik.core.live_logs.services import LiveLogsService
from bublik.core.live_logs.spool import Spool, SpoolBusyError, SpoolNotFoundError
from bublik.core.live_logs.sweep import sweep
from bublik.core.run.objects import set_run_import_mode
from bublik.core.run.stats import get_run_status
from bublik.data.models import EventLog, TaskExecution, TestIterationResult
from bublik.interfaces.celery import app
from bublik.interfaces.celery import tasks as celery_tasks

# Modules, not their test classes: a class imported here would run here too.
from bublik.tests import test_live_logs_feed as feed_tests
from bublik.tests import test_live_logs_sweep as sweep_tests


ENQUEUE = imports.enqueue


class BackgroundImportTestCase(feed_tests.LiveFeedTestCase):
    """Uploads whose import tasks are queued, not run, until a test runs them."""

    def setUp(self):
        super().setUp()
        app.conf.task_always_eager = False
        enqueue = mock.patch.object(imports, 'enqueue', autospec=True, return_value=True)
        self.enqueue = enqueue.start()
        self.addCleanup(enqueue.stop)

    def run_task(self):
        imports.run(self.spool.subpath)

    def pending(self):
        return os.path.exists(self.spool.path(imports.PENDING))

    def run_count(self):
        return TestIterationResult.objects.filter(test_run__isnull=True).count()


class BackgroundAppendTest(BackgroundImportTestCase):
    def test_an_upload_answers_before_it_is_imported(self):
        answer = LiveLogsService.append(self.key, 0, self.log[: self.steps['first_end']])
        self.assertEqual(answer.offset, self.steps['first_end'])
        self.assertIsNone(answer.run_id)
        self.assertEqual(self.state().scanned, 0)
        self.assertEqual(self.run_count(), 0)
        self.enqueue.assert_called_once()
        self.assertTrue(self.pending())

        self.run_task()
        self.assertFalse(self.pending())
        self.assertEqual(self.state().scanned, self.steps['first_end'])
        self.assertEqual(set(self.results()), {'suite', 'first'})
        answer = LiveLogsService.append(self.key, answer.offset, b'')
        self.assertEqual(answer.run_id, self.state().run_id)

    def test_an_upload_does_not_wait_for_an_import(self):
        self.upload_to('engine')
        with self.spool.import_lock(), mock.patch.object(spool_module, 'LOCK_TIMEOUT', 0.1):
            self.assertEqual(self.upload_to('first_end'), self.steps['first_end'])

    def test_one_task_is_queued_for_many_uploads(self):
        for step in ('plan', 'engine', 'first_start', 'first_end'):
            self.upload_to(step)
        self.enqueue.assert_called_once()
        # The one task imports all of them, in order.
        self.run_task()
        self.assertEqual(self.state().scanned, self.steps['first_end'])
        results = self.results()
        self.assertEqual(set(results), {'suite', 'first'})
        self.assertEqual(self.obtained(results['first']), 'PASSED')

    def test_an_upload_after_the_task_started_queues_another(self):
        self.upload_to('engine')
        catch_up = imports.catch_up

        def upload_meanwhile(spool):
            # The task has taken the mark: the upload is its own wakeup.
            self.upload_to('first_end')
            return catch_up(spool)

        with mock.patch.object(imports, 'catch_up', upload_meanwhile):
            self.run_task()
        self.assertEqual(self.enqueue.call_count, 2)
        self.assertTrue(self.pending())
        self.run_task()
        self.assertEqual(self.state().scanned, self.steps['first_end'])
        self.assertFalse(self.pending())

    def test_a_lost_task_is_queued_again_by_the_next_upload(self):
        self.upload_to('engine')
        self.upload_to('first_start')
        self.enqueue.assert_called_once()
        then = time.time() - imports.PENDING_STALE - 1
        os.utime(self.spool.path(imports.PENDING), (then, then))
        self.upload_to('first_end')
        self.assertEqual(self.enqueue.call_count, 2)

    def test_a_task_that_cannot_be_queued_is_queued_by_the_next_upload(self):
        no_broker = mock.patch.object(
            celery_tasks.live_import, 'apply_async', side_effect=OSError('no broker')
        )
        with mock.patch.object(imports, 'enqueue', ENQUEUE), no_broker as apply_async:
            self.upload_to('engine')
            self.assertFalse(self.pending())
            self.upload_to('first_start')
            self.assertEqual(apply_async.call_count, 2)
        apply_async.assert_called_with(
            (self.spool.subpath,), queue=None, countdown=5, retry=False
        )

    @override_settings(LIVE_LOGS_IMPORT_QUEUE='live')
    def test_tasks_go_to_the_import_queue(self):
        queued = mock.patch.object(celery_tasks.live_import, 'apply_async')
        with mock.patch.object(imports, 'enqueue', ENQUEUE), queued as apply_async:
            self.upload_to('engine')
        apply_async.assert_called_once_with(
            (self.spool.subpath,), queue='live', countdown=5, retry=False
        )

    @override_settings(LIVE_LOGS_IMPORT_DELAY=0)
    def test_a_task_waits_for_no_uploads_without_a_delay(self):
        queued = mock.patch.object(celery_tasks.live_import, 'apply_async')
        with mock.patch.object(imports, 'enqueue', ENQUEUE), queued as apply_async:
            self.upload_to('engine')
        apply_async.assert_called_once_with(
            (self.spool.subpath,), queue=None, countdown=None, retry=False
        )

    def test_uploads_while_a_task_waits_queue_no_other(self):
        queued = mock.patch.object(celery_tasks.live_import, 'apply_async')
        with mock.patch.object(imports, 'enqueue', ENQUEUE), queued as apply_async:
            self.upload_to('engine')
            self.upload_to('first_start')
            self.upload_to('first_end')
        apply_async.assert_called_once()

    @override_settings(LIVE_LOGS_IMPORT_BATCH=64)
    def test_a_task_imports_in_passes_until_it_has_caught_up(self):
        self.upload(len(self.log))
        with mock.patch.object(feed, 'feed', wraps=feed.feed) as fed:
            self.run_task()
        self.assertGreater(fed.call_count, 3)
        self.assertEqual(self.state().scanned, len(self.log))
        self.assertTrue(self.state().finished)
        self.assertEqual(
            {name: self.obtained(result) for name, result in self.results().items()},
            {'suite': None, 'first': 'PASSED', 'second': 'FAILED'},
        )

    def test_a_task_finding_another_import_busy_fails_to_be_retried(self):
        self.upload_to('engine')
        with self.spool.import_lock(), self.assertRaises(SpoolBusyError):
            self.run_task()
        # Its mark stays: no other task is queued meanwhile.
        self.assertTrue(self.pending())
        self.upload_to('first_start')
        self.enqueue.assert_called_once()

    def test_the_celery_task_retries_while_another_import_is_busy(self):
        class RetriedError(Exception):
            pass

        busy = mock.patch.object(imports, 'run', side_effect=SpoolBusyError(message='busy'))
        retry = mock.patch.object(celery_tasks.live_import, 'retry', side_effect=RetriedError)
        with busy, retry as retried, self.assertRaises(RetriedError):
            celery_tasks.live_import.run(self.spool.subpath)
        countdown = retried.call_args.kwargs['countdown']
        self.assertEqual(countdown, celery_tasks.LIVE_IMPORT_BUSY_RETRY)

    def test_a_task_for_a_run_that_is_gone_does_nothing(self):
        self.upload_to('engine')
        self.spool.delete()
        self.run_task()

    def test_the_sweep_queues_the_import_of_a_run_whose_task_was_lost(self):
        self.upload_to('engine')
        self.assertEqual(sweep().woken, 0)
        then = time.time() - imports.PENDING_STALE - 1
        os.utime(self.spool.path(imports.PENDING), (then, then))
        self.assertEqual(sweep().woken, 1)
        self.assertEqual(self.enqueue.call_count, 2)
        self.run_task()
        self.assertEqual(sweep().woken, 0)

    def test_an_upload_does_not_write_the_state(self):
        self.upload_to('engine')
        self.run_task()
        state = self.state()
        before = time.time()
        with mock.patch.object(Spool, 'write_state') as write_state:
            self.upload_to('first_end')
        write_state.assert_not_called()
        self.assertEqual(self.state(), state)
        # The raw log's time is the time of the upload.
        self.assertGreaterEqual(self.spool.last_upload(state), before - 1)

    def test_import_tasks_make_no_task_records_or_events(self):
        celery_tasks.add_received_import_task_event(
            sender=imports.TASK,
            headers={'id': 'live-task'},
            body=((self.spool.subpath,), {}, {}),
        )
        self.assertFalse(TaskExecution.objects.exists())
        self.assertFalse(EventLog.objects.exists())


class BackgroundAbortTest(BackgroundImportTestCase):
    def test_abort_imports_what_was_uploaded_first(self):
        self.upload_to('engine')
        self.run_task()
        self.upload_to('first_end')
        LiveLogsService.abort(self.key)
        self.assertFalse(self.pending())
        run = self.live_run()
        self.assertEqual(get_run_status(run), 'INTERRUPTED')
        self.assertEqual(self.obtained(self.results()['first']), 'PASSED')
        # The task queued for the upload finds nothing to do.
        self.run_task()
        self.assertTrue(self.state().aborted)

    def test_abort_waits_for_an_import(self):
        self.upload_to('engine')
        short = mock.patch.object(spool_module, 'LOCK_TIMEOUT', 0.1)
        with self.spool.import_lock(), short, self.assertRaises(SpoolBusyError):
            LiveLogsService.abort(self.key)


class BackgroundHandOverTest(BackgroundImportTestCase):
    final_import = sweep_tests.HandOverTest.final_import

    def test_a_task_queued_before_the_hand_over_finds_the_spool_gone(self):
        self.upload_to('engine')
        self.run_task()
        self.upload_to('first_end')
        self.final_import()
        self.assertFalse(self.spool.exists())
        self.run_task()

    def test_a_spool_an_import_is_busy_with_is_deleted_by_the_next_import(self):
        self.upload_to('engine')
        self.run_task()
        with self.spool.import_lock():
            self.final_import()
            self.assertTrue(self.spool.exists())
            # An upload meanwhile is refused; the spool is left to the import.
            with self.assertRaises(SpoolNotFoundError):
                self.upload_to('first_end')
            self.assertTrue(self.spool.exists())
        self.run_task()
        self.assertFalse(self.spool.exists())

    def test_an_import_after_the_take_over_feeds_nothing(self):
        self.upload_to('suite_start')
        self.run_task()
        self.upload_to('first_end')
        set_run_import_mode(self.live_run(), ImportMode.SOURCE)
        with mock.patch.object(imports.sweep, 'taken_over', return_value=False):
            self.run_task()
        self.assertEqual(set(self.results()), {'suite'})


@override_settings(LIVE_LOGS_IMPORT='inline')
class InlineImportTest(feed_tests.LiveFeedTestCase):
    def test_an_upload_is_imported_before_it_answers(self):
        with mock.patch.object(imports, 'enqueue') as enqueue:
            answer = LiveLogsService.append(self.key, 0, self.log[: self.steps['first_end']])
        enqueue.assert_not_called()
        self.assertEqual(answer.run_id, self.state().run_id)
        self.assertEqual(self.state().scanned, self.steps['first_end'])
        self.assertEqual(self.obtained(self.results()['first']), 'PASSED')
        self.assertFalse(os.path.exists(self.spool.path(imports.PENDING)))

    def test_an_upload_waits_for_another_import(self):
        short = mock.patch.object(spool_module, 'LOCK_TIMEOUT', 0.1)
        with self.spool.import_lock(), short, self.assertRaises(SpoolBusyError):
            self.upload_to('engine')


@override_settings(LIVE_LOGS_IMPORT='inline')
class InlineLiveFeedTest(feed_tests.LiveFeedTest):
    """The feed tests, with uploads imported in their requests."""


@override_settings(LIVE_LOGS_IMPORT='inline')
class InlineLiveAbortTest(feed_tests.LiveAbortTest):
    """The abort tests, with uploads imported in their requests."""
