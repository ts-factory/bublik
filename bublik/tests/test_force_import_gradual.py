# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import timedelta
from unittest import mock
import uuid

from django.db import InterfaceError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from bublik.core.importruns import force_import, import_run
from bublik.core.importruns.force_import import GradualForceImport
from bublik.core.utils import create_import_job
from bublik.data.models import JobTaskExecutionResult, TaskExecution
from bublik.tests.fake_generator import gen_test_iteration_result_simple


Status = TaskExecution.StatusChoices


def source_url(run_id):
    return f'https://logs.example.com/{run_id}/'


class GradualForceImportTest(TestCase):
    def setUp(self):
        self.runs = [gen_test_iteration_result_simple('2026.01.01').id for _ in range(3)]
        # Celery task ID -> run ID, for the imports scheduled
        self.tasks = {}

        self.app = mock.patch.object(force_import, 'app').start()
        inspect = self.app.control.inspect.return_value
        inspect.stats.return_value = {'worker': {'pool': {'max-concurrency': 4}}}
        inspect.reserved.return_value = {'worker': []}
        inspect.active.return_value = {'worker': []}
        connection = self.app.connection_for_read.return_value.__enter__.return_value
        connection.default_channel.queue_declare.return_value.message_count = 0

        mock.patch.object(force_import, 'find_sources', side_effect=source_url).start()
        self.schedule = mock.patch.object(
            force_import,
            'schedule_run_import',
            side_effect=self.fake_schedule,
        ).start()
        self.sleep = mock.patch.object(force_import.time, 'sleep').start()
        self.revoke = mock.patch.object(
            force_import.JobTaskExecutionService,
            'revoke_task',
        ).start()
        self.addCleanup(mock.patch.stopall)

    def fake_schedule(self, requesting_host, job_id, run_source_url, **params):
        """Record the task as Celery does once it is sent to the queue."""
        task_id = uuid.uuid4()
        task_execution = TaskExecution.objects.create(task_id=task_id, status=Status.RECEIVED)
        JobTaskExecutionResult.objects.create(
            job_id=job_id,
            task_execution=task_execution,
            url=run_source_url,
        )
        self.tasks[str(task_id)] = int(run_source_url.rstrip('/').rsplit('/', 1)[1])
        return task_id

    def finish(self, status):
        """Finish the imports not finished yet with the given status."""
        for task_id, run_id in self.tasks.items():
            tasks = TaskExecution.objects.filter(task_id=task_id, status=Status.RECEIVED)
            if tasks.update(status=status) and status == Status.SUCCESS:
                JobTaskExecutionResult.objects.filter(
                    task_execution__task_id=task_id,
                ).update(run_id=run_id)

    def force_import(self, **kwargs):
        return GradualForceImport(self.runs, notify=mock.Mock(), **kwargs)

    def test_no_more_imports_than_the_limit_run_at_a_time(self):
        running = []

        def poll(_):
            running.append(TaskExecution.objects.filter(status=Status.RECEIVED).count())
            self.finish(Status.SUCCESS)

        self.sleep.side_effect = poll
        report = self.force_import(max_running=2).run()

        assert running == [2, 1]
        assert report.succeeded == self.runs

    def test_no_import_is_scheduled_while_a_worker_has_reserved_tasks(self):
        reserved = self.app.control.inspect.return_value.reserved
        reserved.return_value = {'worker': [{'id': 'other'}]}
        self.runs = self.runs[:1]

        def poll(_):
            if reserved.return_value['worker']:
                assert not self.tasks
                reserved.return_value = {'worker': []}
            else:
                self.finish(Status.SUCCESS)

        self.sleep.side_effect = poll
        report = self.force_import().run()

        assert report.succeeded == self.runs

    def test_no_import_is_scheduled_while_all_worker_processes_are_busy(self):
        inspect = self.app.control.inspect.return_value
        inspect.stats.return_value = {'worker': {'pool': {'max-concurrency': 1}}}
        inspect.active.return_value = {'worker': [{'id': 'other'}]}
        self.runs = self.runs[:1]

        def poll(_):
            if inspect.active.return_value['worker']:
                assert not self.tasks
                inspect.active.return_value = {'worker': []}
            else:
                self.finish(Status.SUCCESS)

        self.sleep.side_effect = poll
        report = self.force_import().run()

        assert report.succeeded == self.runs

    def test_force_import_goes_on_once_the_broker_is_available_again(self):
        self.app.connection_for_read.side_effect = OSError('connection refused')
        self.runs = self.runs[:1]

        def poll(_):
            if self.app.connection_for_read.side_effect:
                assert not self.tasks
                self.app.connection_for_read.side_effect = None
            else:
                self.finish(Status.SUCCESS)

        self.sleep.side_effect = poll
        report = self.force_import().run()

        assert report.succeeded == self.runs

    def test_no_import_is_scheduled_until_a_worker_answers(self):
        inspect = self.app.control.inspect.return_value
        stats = inspect.stats.return_value
        inspect.stats.return_value = None
        self.runs = self.runs[:1]

        def poll(_):
            if inspect.stats.return_value is None:
                assert not self.tasks
                inspect.stats.return_value = stats
            else:
                self.finish(Status.SUCCESS)

        self.sleep.side_effect = poll
        report = self.force_import().run()

        assert report.succeeded == self.runs

    def test_import_not_started_in_time_is_revoked(self):
        self.runs = self.runs[:1]
        report = self.force_import(task_timeout=timedelta(0)).run()

        self.revoke.assert_called_once()
        assert report.revoked == self.runs

    def test_failed_import_is_reported(self):
        self.sleep.side_effect = lambda _: self.finish(Status.FAILURE)
        report = self.force_import().run()

        assert report.failed == self.runs
        assert report.succeeded == []

    def test_run_is_imported_by_its_id(self):
        self.runs = self.runs[:1]
        self.sleep.side_effect = lambda _: self.finish(Status.SUCCESS)
        self.force_import().run()

        assert self.schedule.call_args.kwargs['run_id'] == self.runs[0]

    def test_run_being_imported_is_skipped(self):
        self.runs = self.runs[:1]
        self.fake_schedule(
            'http://bublik/',
            create_import_job(source_url(self.runs[0])).id,
            source_url(self.runs[0]),
        )
        report = self.force_import().run()

        self.schedule.assert_not_called()
        assert report.in_progress == self.runs

    def test_lost_import_does_not_make_run_skipped(self):
        self.runs = self.runs[:1]
        job = create_import_job(source_url(self.runs[0]))
        job.started_at = timezone.now() - timedelta(days=1)
        job.save()
        self.fake_schedule('http://bublik/', job.id, source_url(self.runs[0]))
        self.sleep.side_effect = lambda _: self.finish(Status.SUCCESS)
        report = self.force_import().run()

        assert report.succeeded == self.runs

    def test_lost_database_connection_is_waited_for(self):
        self.runs = self.runs[:1]
        collect_finished = GradualForceImport.collect_finished
        lost = [InterfaceError('connection already closed')]

        def lose_connection_once(gradual):
            if lost:
                raise lost.pop()
            collect_finished(gradual)

        mock.patch.object(GradualForceImport, 'collect_finished', lose_connection_once).start()
        connection = mock.patch.object(force_import, 'connection').start()
        self.sleep.side_effect = lambda _: self.finish(Status.SUCCESS)
        report = self.force_import().run()

        connection.close.assert_called_once()
        connection.ensure_connection.assert_called_once()
        assert report.succeeded == self.runs

    def test_lost_database_connection_while_sending_an_import_stops_it(self):
        self.schedule.side_effect = InterfaceError('connection already closed')

        with self.assertRaises(InterfaceError):
            self.force_import().run()

    def test_interrupted_force_import_reports_runs_running_and_not_scheduled(self):
        self.sleep.side_effect = KeyboardInterrupt
        interrupted = self.force_import(max_running=1)

        with self.assertRaises(KeyboardInterrupt):
            interrupted.run()

        assert interrupted.report.running == self.runs[:1]
        assert interrupted.report.not_scheduled == self.runs[1:]


class CheckLogsTest(SimpleTestCase):
    def setUp(self):
        mock.patch.object(force_import, 'find_sources', side_effect=self.find_sources).start()
        mock.patch.object(import_run, 'url_exists', side_effect=self.url_exists).start()
        self.addCleanup(mock.patch.stopall)

    def find_sources(self, run_id):
        return None if run_id == 1 else source_url(run_id)

    def url_exists(self, url, **_):
        logs = {
            # Gone
            2: False,
            # Only the last of the log files found
            3: url.endswith(import_run.RUN_LOG_FILES[-1]),
            # Cannot be checked
            4: None,
        }
        return logs[int(url.split('/')[3])]

    def test_runs_are_split_by_their_logs_in_their_order(self):
        logs = force_import.check_logs([4, 3, 2, 1])

        assert logs.to_import == [4, 3]
        assert logs.no_source == [1]
        assert logs.no_logs == [2]
        assert logs.not_checked == [4]
