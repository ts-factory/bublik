# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import os
import shutil
import tempfile
from unittest import mock

from django.core.cache import caches
from django.db import OperationalError
from django.test import TestCase
from django.test.utils import override_settings

from bublik.core.history.services import HistoryService
from bublik.core.importruns import ImportMode
from bublik.core.importruns.live.check import livelog_check_run_timeout
from bublik.core.live_logs import feed, imports
from bublik.core.live_logs.services import LiveLogsService
from bublik.core.live_logs.spool import DatabaseBusyError, LiveLogsError, Spool
from bublik.core.result.services import ResultService
from bublik.core.run.objects import set_run_import_mode
from bublik.core.run.stats import (
    generate_results_details,
    get_run_stats_detailed,
    get_run_status,
)
from bublik.core.tree.services import TreeService
from bublik.data.models import EventLog, MetaResult, Project, TestIterationResult
from bublik.tests import live_logs_fixtures as fx
from bublik.tests.test_live_logs_api import meta_data


class LiveFeedTestCase(TestCase):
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
        self.log, self.steps = fx.run_log()
        self.key = LiveLogsService.start(meta_data()).key
        self.spool = Spool.from_key(self.key)

    def upload(self, end, log=None):
        log = self.log if log is None else log
        offset = self.spool.raw_size()
        return LiveLogsService.append(self.key, offset, log[offset:end]).offset

    def upload_to(self, step):
        return self.upload(self.steps[step])

    def state(self):
        return self.spool.read_state()

    def live_run(self):
        return TestIterationResult.objects.get(id=self.state().run_id)

    def results(self):
        """{name: result} of the run's results."""
        return {
            result.iteration.test.name: result
            for result in TestIterationResult.objects.filter(
                test_run=self.live_run()
            ).select_related(
                'iteration__test',
            )
        }

    def obtained(self, result):
        meta = MetaResult.objects.filter(result=result, meta__type='result').first()
        return meta.meta.value if meta else None


class LiveFeedTest(LiveFeedTestCase):
    def test_no_run_before_the_plan(self):
        self.upload_to('versions')
        self.assertIsNone(self.state().run_id)
        self.assertEqual(self.state().feed, feed.FEED_PENDING)

    def test_answers_name_the_run_once_it_is_started(self):
        answer = LiveLogsService.append(self.key, 0, self.log[: self.steps['versions']])
        self.assertIsNone(answer.run_id)
        self.assertIsNone(LiveLogsService.start(meta_data()).run_id)
        offset = answer.offset
        rest = self.log[offset : self.steps['engine']]
        answer = LiveLogsService.append(self.key, offset, rest)
        if not imports.inline():
            # Answered before its import: the next answer names the run.
            self.assertIsNone(answer.run_id)
            answer = LiveLogsService.append(self.key, answer.offset, b'')
        self.assertIsNotNone(answer.run_id)
        self.assertEqual(answer.run_id, self.state().run_id)
        self.assertEqual(LiveLogsService.start(meta_data()).run_id, answer.run_id)

    def test_the_plan_starts_the_run(self):
        self.upload_to('engine')
        state = self.state()
        self.assertEqual(state.feed, feed.FEED_RUNNING)
        run = self.live_run()
        self.assertIsNone(run.finish)
        self.assertEqual(run.import_mode, ImportMode.LIVE)
        self.assertEqual(run.project, self.project)
        self.assertEqual(Spool.for_run(run.id).dir, self.spool.dir)
        self.assertEqual(state.project_id, self.project.id)
        self.assertIsNotNone(state.context)
        tags = MetaResult.objects.filter(result=run, meta__type='tag')
        self.assertEqual(list(tags.values_list('meta__name', flat=True)), ['linux'])

    def test_results_appear_as_tests_start_and_end(self):
        self.upload_to('first_row1')
        results = self.results()
        self.assertEqual(set(results), {'suite', 'first'})
        self.assertIsNone(results['first'].finish)
        self.assertIsNone(self.obtained(results['first']))

        self.upload_to('first_end')
        first = self.results()['first']
        self.assertIsNotNone(first.finish)
        self.assertEqual(self.obtained(first), 'PASSED')

        self.upload_to('second_row1')
        results = self.results()
        self.assertIsNone(results['second'].finish)
        self.assertIsNone(self.live_run().finish)

    def test_results_are_numbered_by_te_node_id(self):
        self.upload(len(self.log))
        numbers = {name: result.exec_seqno for name, result in self.results().items()}
        self.assertEqual(numbers, {'suite': 1, 'first': 2, 'second': 3})

    def test_the_end_of_the_root_finishes_the_run(self):
        self.upload(len(self.log))
        state = self.state()
        self.assertEqual(state.feed, feed.FEED_DONE)
        self.assertTrue(state.finished)
        self.assertIsNone(state.context)
        run = self.live_run()
        self.assertIsNotNone(run.finish)
        self.assertEqual(self.obtained(self.results()['second']), 'FAILED')

    def test_byte_by_byte(self):
        for end in range(1, len(self.log) + 1):
            self.upload(end)
        self.assertEqual(self.state().feed, feed.FEED_DONE)
        self.assertEqual(
            {name: self.obtained(result) for name, result in self.results().items()},
            {'suite': None, 'first': 'PASSED', 'second': 'FAILED'},
        )

    def test_the_state_is_kept_in_the_spool_not_the_cache(self):
        self.upload_to('first_row1')
        caches['run'].clear()
        self.upload(len(self.log))
        self.assertEqual(self.obtained(self.results()['second']), 'FAILED')

    def test_the_dashboard_does_not_close_a_run_fed_from_uploads(self):
        self.upload_to('first_row1')
        caches['run'].clear()
        self.assertFalse(livelog_check_run_timeout(self.live_run()))
        self.assertIsNone(self.live_run().finish)

    def test_the_dashboard_does_not_close_a_run_whose_state_is_not_saved_yet(self):
        # As between the commit of the feed that made the run and its state
        # put in place.
        self.upload_to('first_row1')
        caches['run'].clear()
        state = self.state()
        run_id, state.run_id = state.run_id, None
        self.spool.write_state(state)
        self.assertFalse(livelog_check_run_timeout(TestIterationResult.objects.get(id=run_id)))

    def test_the_dashboard_leaves_live_runs_where_the_spool_is_not_seen(self):
        self.upload_to('first_row1')
        caches['run'].clear()
        with override_settings(LIVE_LOGS_DIR=os.path.join(self.root, 'not-mounted')):
            self.assertFalse(livelog_check_run_timeout(self.live_run()))
        self.assertIsNone(self.live_run().finish)

    def test_the_dashboard_closes_live_runs_with_live_logs_off(self):
        self.upload_to('first_row1')
        caches['run'].clear()
        root = os.path.join(self.root, 'never-made')
        with override_settings(LIVE_LOGS_ENABLED=False, LIVE_LOGS_DIR=root):
            self.assertTrue(livelog_check_run_timeout(self.live_run()))

    def test_the_dashboard_closes_a_live_run_with_no_state_anywhere(self):
        self.upload_to('first_row1')
        caches['run'].clear()
        run = self.live_run()
        self.spool.delete()
        self.assertTrue(livelog_check_run_timeout(run))
        self.assertEqual(get_run_status(TestIterationResult.objects.get(id=run.id)), 'ERROR')

    def test_a_run_taken_over_is_fed_no_more(self):
        self.upload_to('first_row1')
        size = self.spool.raw_size()
        # The final import commits after the upload has checked the run.
        set_run_import_mode(self.live_run(), ImportMode.SOURCE)
        with self.spool.lock():
            state = self.state()
            self.spool.append(size, self.log[size : self.steps['second_row1']])
            feed.feed(self.spool, state, self.spool.scan(state))
        results = self.results()
        self.assertEqual(set(results), {'suite', 'first'})
        self.assertIsNone(results['first'].finish)
        self.assertEqual(self.state().scanned, self.steps['second_row1'])

    def test_records_whose_state_is_not_saved_are_fed_again_once(self):
        self.upload_to('first_row1')
        full = mock.patch.object(Spool, 'stage_state', side_effect=OSError('disk full'))
        if imports.inline():
            with full, self.assertRaises(OSError):
                self.upload_to('second_row1')
        else:
            # The upload is taken; its import task fails.
            with mock.patch.object(imports, 'enqueue'):
                self.upload_to('second_row1')
            with full, self.assertRaises(OSError):
                imports.run(self.spool.subpath)
        # Nothing of it is kept ...
        self.assertEqual(set(self.results()), {'suite', 'first'})
        self.assertIsNone(self.results()['first'].finish)
        # ... and the next upload feeds it.
        self.upload(len(self.log))
        self.assertEqual(
            {name: self.obtained(result) for name, result in self.results().items()},
            {'suite': None, 'first': 'PASSED', 'second': 'FAILED'},
        )
        self.assertEqual(
            TestIterationResult.objects.filter(test_run=self.live_run()).count(), 3
        )


class RunningResultTest(LiveFeedTestCase):
    def test_the_running_test_is_marked_in_the_tree_and_the_results(self):
        self.upload_to('first_row1')
        results = self.results()
        tree = TreeService.get_tree(self.live_run().id).tree
        running = {tree[r.id].name: tree[r.id].running for r in results.values()}
        self.assertEqual(running, {'suite': True, 'first': True})
        rows = {row['name']: row for row in generate_results_details(results.values())}
        self.assertTrue(rows['first']['running'])
        self.assertIsNone(rows['first']['obtained_result']['result_type'])

        self.upload_to('second_row1')
        results = self.results()
        tree = TreeService.get_tree(self.live_run().id).tree
        self.assertFalse(tree[results['first'].id].running)
        self.assertTrue(tree[results['second'].id].running)
        rows = {row['name']: row for row in generate_results_details(results.values())}
        self.assertFalse(rows['first']['running'])
        self.assertTrue(rows['second']['running'])

    def test_the_running_test_is_an_incomplete_result_so_far(self):
        self.upload_to('second_row1')
        results = self.results()
        parent = results['suite'].id

        def names(statuses):
            listed = ResultService.list_results(parent_id=parent, results=statuses)
            return sorted(result.iteration.test.name for result in listed)

        self.assertEqual(names('PASSED;FAILED;INCOMPLETE'), ['first', 'second'])
        self.assertEqual(names('INCOMPLETE'), ['second'])
        self.assertEqual(names('PASSED;FAILED'), ['first'])

        self.upload(len(self.log))
        self.assertEqual(names('INCOMPLETE'), [])

    def test_the_running_test_is_on_the_run_table_before_any_test_ends(self):
        self.upload_to('first_row1')
        stats = get_run_stats_detailed(self.live_run().id)
        self.assertIsNotNone(stats)
        self.assertEqual(stats['test_name'], 'suite')
        self.assertEqual([child['test_name'] for child in stats['children']], ['first'])

    def test_nothing_runs_in_a_finished_run(self):
        self.upload(len(self.log))
        tree = TreeService.get_tree(self.live_run().id).tree
        self.assertFalse(any(node.running for node in tree.values()))
        rows = generate_results_details(self.results().values())
        self.assertFalse(any(row['running'] for row in rows))

    def test_history_leaves_out_the_running_test(self):
        self.upload_to('second_row1')
        day = self.live_run().start.date().isoformat()
        for name, count in (('first', 1), ('second', 0)):
            history = HistoryService.get_history(name, from_date=day, to_date=day)
            self.assertEqual(len(history.results), count, name)
            grouped = HistoryService.get_history_grouped(name, from_date=day, to_date=day)
            self.assertEqual(grouped.counts.total_results, count, name)

    def test_the_tree_api_sends_running(self):
        self.upload_to('first_row1')
        response = self.client.get(f'/api/v2/tree/{self.live_run().id}/')
        self.assertEqual(response.status_code, 200)
        first = self.results()['first']
        self.assertIs(response.json()['tree'][str(first.id)]['running'], True)


class LiveFeedFailureTest(LiveFeedTestCase):
    def wrong_log(self):
        """The log with ``second`` started under a name the plan does not have."""
        start = self.steps['first_late']
        wrong = fx.start_message(104.0, 3, 1, 2, 'unplanned')
        return self.log[:start] + wrong

    def test_a_failed_feed_does_not_fail_the_upload(self):
        self.upload_to('first_late')
        log = self.wrong_log()
        self.assertEqual(self.upload(len(log), log), len(log))
        state = self.state()
        self.assertEqual(state.feed, feed.FEED_FAILED)
        self.assertIn('unplanned', state.feed_error)
        self.assertIsNone(state.context)
        self.assertEqual(state.scanned, len(log))
        event = EventLog.objects.get(facility=EventLog.FacilityChoices.IMPORTRUNS)
        self.assertIn('results stop updating', event.msg)
        self.assertEqual(event.severity, EventLog.SeverityChoices.ERR)

    def test_a_feed_the_database_aborted_is_done_again(self):
        self.upload_to('first_late')
        with self.spool.lock():
            offset = self.spool.raw_size()
            self.spool.append(offset, self.log[offset:])
        before = self.state()
        deadlock = OperationalError('deadlock detected')
        deadlock.__cause__ = Exception()
        deadlock.__cause__.pgcode = '40P01'
        aborted = mock.patch.object(feed.Feed, 'handle', side_effect=deadlock)
        with aborted, self.assertRaises(DatabaseBusyError), self.spool.import_lock():
            imports.catch_up(self.spool)
        self.assertEqual(self.state(), before)
        self.assertFalse(EventLog.objects.exists())
        with self.spool.import_lock():
            imports.catch_up(self.spool)
        self.assertEqual(self.state().feed, feed.FEED_DONE)

    def test_nothing_of_the_failed_batch_is_kept_and_results_stop(self):
        self.upload_to('first_row1')
        log = self.wrong_log()
        self.upload(len(log), log)
        # first's end was in the failed batch: rolled back.
        self.assertIsNone(self.results()['first'].finish)
        more = log + fx.end_message(105.0, 3, 1, 2)
        self.assertEqual(self.upload(len(more), more), len(more))
        self.assertEqual(set(self.results()), {'suite', 'first'})

    def test_a_run_that_exists_already(self):
        self.upload(len(self.log))
        other = Spool('suite/2026/12/08/cfg-12:00:01')
        other.create(self.spool.meta_data())
        with other.lock():
            state = other.read_state()
            other.append(0, self.log)
            feed.feed(other, state, other.scan(state))
        self.assertEqual(state.feed, feed.FEED_FAILED)
        self.assertIn('already exists', state.feed_error)

    def test_start_checks_meta_data_for_the_live_import(self):
        with self.assertRaises(LiveLogsError) as caught:
            LiveLogsService.start(
                meta_data(RUN_STATUS=None, START_TIMESTAMP='2026-12-08T13:00:00+00:00')
            )
        self.assertIn('status meta', caught.exception.message)


class LiveAbortTest(LiveFeedTestCase):
    def test_abort_interrupts_the_run(self):
        self.upload_to('first_row1')
        LiveLogsService.abort(self.key)
        run = self.live_run()
        self.assertIsNotNone(run.finish)
        self.assertEqual(get_run_status(run), 'INTERRUPTED')
        for name in ('suite', 'first'):
            result = self.results()[name]
            self.assertIsNotNone(result.finish, name)
        self.assertEqual(self.obtained(self.results()['first']), 'LOST')
        state = self.state()
        self.assertTrue(state.aborted)
        self.assertTrue(state.finished)
        self.assertIsNone(state.context)
        # The logs stay, and later bytes are kept but fed to nothing.
        self.assertEqual(self.upload(len(self.log)), len(self.log))
        self.assertEqual(set(self.results()), {'suite', 'first'})

    def test_abort_after_a_failed_feed(self):
        self.upload_to('first_row1')
        state = self.state()
        state.feed = feed.FEED_FAILED
        state.context = None
        self.spool.write_state(state)
        LiveLogsService.abort(self.key)
        self.assertEqual(get_run_status(self.live_run()), 'INTERRUPTED')
        self.assertEqual(self.obtained(self.results()['first']), 'LOST')
        self.assertIsNotNone(self.results()['suite'].finish)

    def test_abort_a_finished_run_changes_nothing(self):
        self.upload(len(self.log))
        finish = self.live_run().finish
        LiveLogsService.abort(self.key)
        self.assertEqual(self.live_run().finish, finish)
        self.assertNotEqual(get_run_status(self.live_run()), 'INTERRUPTED')

    def test_abort_with_a_broken_live_import_state(self):
        self.upload_to('first_row1')
        state = self.state()
        state.context = 'bm90IGEgcGlja2xl'
        self.spool.write_state(state)
        LiveLogsService.abort(self.key)
        self.assertEqual(get_run_status(self.live_run()), 'INTERRUPTED')
        self.assertEqual(self.obtained(self.results()['first']), 'LOST')
        state = self.state()
        self.assertEqual(state.feed, feed.FEED_FAILED)
        self.assertTrue(state.finished)

    def test_interrupt_leaves_a_run_taken_over(self):
        self.upload_to('first_row1')
        set_run_import_mode(self.live_run(), ImportMode.SOURCE)
        feed.interrupt(self.state())
        self.assertIsNone(self.live_run().finish)
        self.assertIsNone(self.results()['first'].finish)

    def test_abort_before_the_plan(self):
        self.upload_to('versions')
        LiveLogsService.abort(self.key)
        self.assertTrue(self.state().aborted)
        self.assertIsNone(self.state().run_id)
