# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import timedelta
from unittest import mock
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from bublik.core.importruns import import_run
from bublik.core.importruns.source import run_traversal
from bublik.core.job_task import JobTaskExecutionService
from bublik.core.run.objects import set_import_id, set_run_status
from bublik.data import models
from bublik.tests import classification_data as data


URL = 'https://logs.example.com/run-42/'
IMPORTRUNS_PARAMS = {
    'url': URL,
    'project_name': None,
    'date_from': None,
    'date_to': None,
    'force': False,
}


def import_task(status, url=URL, run=None):
    """An import task of the run at the URL in a job of its own."""
    job = models.ImportJob.objects.create(
        name=models.Job.NameChoices.IMPORTRUNS,
        started_at=timezone.now(),
        url=url,
    )
    task_execution = models.TaskExecution.objects.create(task_id=uuid4(), status=status)
    return models.JobTaskExecutionResult.objects.create(
        job=job,
        task_execution=task_execution,
        url=url,
        run=run,
    )


class ImportToContinueTest(TestCase):
    """Finding the import that a new import of a run continues."""

    def setUp(self):
        self.job_task = import_task(models.TaskExecution.StatusChoices.SUCCESS)
        self.task_id = self.job_task.task_execution.task_id

    def test_found_by_task_and_url(self):
        found = JobTaskExecutionService.get_import_to_continue(self.task_id, URL)
        assert found == self.job_task

    def test_found_by_url_without_trailing_slash(self):
        found = JobTaskExecutionService.get_import_to_continue(self.task_id, URL.rstrip('/'))
        assert found == self.job_task

    def test_not_found_for_another_url(self):
        assert JobTaskExecutionService.get_import_to_continue(self.task_id, f'{URL}x/') is None

    def test_not_found_without_task(self):
        assert JobTaskExecutionService.get_import_to_continue(None, URL) is None


class ContinueImportTest(TestCase):
    """An import that continues an earlier one keeps its job and task row."""

    def setUp(self):
        self.apply_async = mock.patch.object(
            run_traversal.tasks.importruns,
            'apply_async',
        ).start()
        mock.patch.object(run_traversal, 'build_absolute_uri', return_value=None).start()
        self.addCleanup(mock.patch.stopall)

    def _continue(self, job_task, url=URL):
        return run_traversal.continue_import(
            request=None,
            requesting_host='https://bublik.example.com/',
            job_task=job_task,
            **{**IMPORTRUNS_PARAMS, 'url': url},
        )

    def _assert_not_scheduled(self, status):
        job_task = import_task(status)
        task_id = job_task.task_execution.task_id

        reply = self._continue(job_task)

        assert reply['job_id'] == job_task.job_id
        assert reply['job_tasks_data'][0]['celery_task_id'] == str(task_id)
        self.apply_async.assert_not_called()

    def test_queued_task_is_the_one_to_import(self):
        self._assert_not_scheduled(models.TaskExecution.StatusChoices.RECEIVED)

    def test_running_task_is_the_one_to_import(self):
        self._assert_not_scheduled(models.TaskExecution.StatusChoices.RUNNING)

    def test_waiting_task_is_replaced_in_its_row(self):
        job_task = import_task(models.TaskExecution.StatusChoices.WAITING)
        earlier = job_task.task_execution

        reply = self._continue(job_task)

        assert reply['job_tasks_data'][0]['celery_task_id'] != str(earlier.task_id)
        self.apply_async.assert_called_once()

    def test_finished_task_is_replaced_in_its_row(self):
        job_task = import_task(models.TaskExecution.StatusChoices.FAILURE)
        earlier = job_task.task_execution

        reply = self._continue(job_task)

        task_id = reply['job_tasks_data'][0]['celery_task_id']
        assert reply['job_id'] == job_task.job_id
        assert task_id != str(earlier.task_id)
        job_task.refresh_from_db()
        assert str(job_task.task_execution.task_id) == task_id
        assert not models.TaskExecution.objects.filter(id=earlier.id).exists()
        self.apply_async.assert_called_once()
        call = self.apply_async.call_args
        assert call.kwargs['args'][1:] == (job_task.job_id, URL)
        assert call.kwargs['kwargs']['continued_task'] == str(earlier.task_id)
        assert call.kwargs['task_id'] == task_id

    def test_run_source_url_of_earlier_import_is_imported(self):
        job_task = import_task(models.TaskExecution.StatusChoices.SUCCESS)

        reply = self._continue(job_task, url=URL.rstrip('/'))

        assert reply['job_tasks_data'][0]['run_source_url'] == URL
        assert self.apply_async.call_args.kwargs['args'][2] == URL

    def test_start_of_earlier_import_is_kept(self):
        job_task = import_task(models.TaskExecution.StatusChoices.SUCCESS)
        started_at = timezone.now() - timedelta(hours=1)
        models.TaskExecution.objects.filter(id=job_task.task_execution_id).update(
            started_at=started_at,
        )

        self._continue(job_task)

        job_task.refresh_from_db()
        assert job_task.task_execution.started_at == started_at

    def test_task_not_sent_is_taken_as_failed(self):
        job_task = import_task(models.TaskExecution.StatusChoices.FAILURE)
        self.apply_async.side_effect = OSError('broker is unreachable')

        with self.assertRaises(OSError):
            self._continue(job_task)

        job_task.refresh_from_db()
        assert job_task.task_execution.status == models.TaskExecution.StatusChoices.FAILURE
        not_sent = self.apply_async.call_args.kwargs['task_id']

        # The next import continuing it is scheduled
        self.apply_async.side_effect = None
        self._continue(job_task)
        assert self.apply_async.call_args.kwargs['task_id'] != not_sent


class TaskStartTest(TestCase):
    """A task keeps the start of its first attempt or of the import it continues."""

    def _started(self, started_at):
        task_execution = models.TaskExecution.objects.create(
            task_id=uuid4(),
            status=models.TaskExecution.StatusChoices.RECEIVED,
            started_at=started_at,
        )
        run_traversal.tasks.task_started_handler(task_id=task_execution.task_id)
        task_execution.refresh_from_db()
        assert task_execution.status == models.TaskExecution.StatusChoices.RUNNING
        return task_execution.started_at

    def test_start_is_set(self):
        assert self._started(None) is not None

    def test_earlier_start_is_kept(self):
        started_at = timezone.now() - timedelta(hours=1)
        assert self._started(started_at) == started_at


@data.isolated_caches
class TaskSucceededTest(TestCase):
    """An import of a run that is still going waits for the rest of it."""

    def setUp(self):
        self.run_row = data.run(models.Project.objects.create(name='proj'))

    def _going(self):
        self.run_row.finish = None
        self.run_row.save()
        set_run_status(self.run_row, 'RUN_STATUS_RUNNING')

    def _succeeded(self, job_task):
        JobTaskExecutionService.set_task_succeeded(job_task.task_execution.task_id)
        job_task.task_execution.refresh_from_db()
        return job_task.task_execution.status

    def test_import_of_going_run_waits(self):
        self._going()
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING, run=self.run_row)
        assert self._succeeded(job_task) == models.TaskExecution.StatusChoices.WAITING

    def test_import_of_incomplete_run_not_going_succeeds(self):
        self._going()
        set_run_status(self.run_row, 'RUN_STATUS_DONE')
        waiting = import_task(models.TaskExecution.StatusChoices.WAITING, run=self.run_row)
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING, run=self.run_row)
        assert self._succeeded(job_task) == models.TaskExecution.StatusChoices.SUCCESS
        waiting.task_execution.refresh_from_db()
        assert waiting.task_execution.status == models.TaskExecution.StatusChoices.SUCCESS

    def test_import_of_complete_run_stops_waiting(self):
        waiting = import_task(models.TaskExecution.StatusChoices.WAITING, run=self.run_row)
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING, run=self.run_row)
        assert self._succeeded(job_task) == models.TaskExecution.StatusChoices.SUCCESS
        waiting.task_execution.refresh_from_db()
        assert waiting.task_execution.status == models.TaskExecution.StatusChoices.SUCCESS

    def test_task_without_run_succeeds(self):
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING)
        assert self._succeeded(job_task) == models.TaskExecution.StatusChoices.SUCCESS


@data.isolated_caches
class TaskFailedTest(TestCase):
    """A failed import of a run that is still going waits for the rest of it."""

    def setUp(self):
        self.run_row = data.run(models.Project.objects.create(name='proj'))
        self.run_row.finish = None
        self.run_row.save()
        set_run_status(self.run_row, 'RUN_STATUS_RUNNING')

    def _failed(self, job_task, run_completed=None):
        JobTaskExecutionService.set_task_failed(
            job_task.task_execution.task_id,
            run_completed=run_completed,
        )
        job_task.task_execution.refresh_from_db()
        return job_task.task_execution.status

    def test_import_of_going_run_waits(self):
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING, run=self.run_row)
        assert self._failed(job_task) == models.TaskExecution.StatusChoices.WAITING

    def test_import_that_has_found_run_complete_fails(self):
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING, run=self.run_row)
        assert (
            self._failed(job_task, run_completed=True)
            == models.TaskExecution.StatusChoices.FAILURE
        )

    def test_import_of_complete_run_fails(self):
        self.run_row.finish = timezone.now()
        self.run_row.save()
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING, run=self.run_row)
        assert self._failed(job_task) == models.TaskExecution.StatusChoices.FAILURE

    def test_task_without_run_fails(self):
        job_task = import_task(models.TaskExecution.StatusChoices.RUNNING)
        assert self._failed(job_task) == models.TaskExecution.StatusChoices.FAILURE


@data.isolated_caches
class StopWaitingImportsTest(TestCase):
    """A waiting import ends as its last attempt did."""

    def setUp(self):
        self.run_row = data.run(models.Project.objects.create(name='proj'))

    def _waiting(self, *attempt_ends):
        job_task = import_task(models.TaskExecution.StatusChoices.WAITING, run=self.run_row)
        for end in attempt_ends:
            for msg in ('started import', f'{end} import'):
                models.EventLog.objects.create(
                    facility=models.EventLog.FacilityChoices.IMPORTRUNS,
                    severity=models.EventLog.SeverityChoices.INFO,
                    msg=f'{msg} {URL} -- Celery task ID {job_task.task_execution.task_id}',
                    job_task_execution=job_task,
                )
        return job_task

    def _status(self, job_task):
        job_task.task_execution.refresh_from_db()
        return job_task.task_execution.status

    def test_import_whose_last_attempt_succeeded_succeeds(self):
        job_task = self._waiting('failed', 'successful')
        JobTaskExecutionService.stop_waiting_imports(self.run_row.id)
        assert self._status(job_task) == models.TaskExecution.StatusChoices.SUCCESS

    def test_import_whose_last_attempt_failed_fails(self):
        job_task = self._waiting('successful', 'failed')
        JobTaskExecutionService.stop_waiting_imports(self.run_row.id)
        assert self._status(job_task) == models.TaskExecution.StatusChoices.FAILURE


class ExtractErrorTest(TestCase):
    """The error shown for a task is that of its last attempt."""

    @staticmethod
    def _events(*msgs):
        return [{'msg': msg} for msg in msgs]

    def test_error_of_last_attempt(self):
        events = self._events(
            'started import u -- Celery task ID 1',
            'failed import u -- Celery task ID 1 -- Error: first -- runtime: 1 sec',
            'started import u -- Celery task ID 2',
            'failed import u -- Celery task ID 2 -- Error: second -- runtime: 1 sec',
        )
        assert JobTaskExecutionService._extract_error(events) == 'second'

    def test_no_error_after_successful_attempt(self):
        events = self._events(
            'started import u -- Celery task ID 1',
            'failed import u -- Celery task ID 1 -- Error: first -- runtime: 1 sec',
            'started import u -- Celery task ID 2',
            'successful import u -- run_id=1 -- Celery task ID 2 -- runtime: 1 sec',
        )
        assert JobTaskExecutionService._extract_error(events) is None


@data.isolated_caches
class ImportIdTest(TestCase):
    """A run keeps the import ID of its latest import only."""

    def test_import_id_is_replaced(self):
        project = models.Project.objects.create(name='proj')
        run = data.run(project)
        set_import_id(run, 'first')
        set_import_id(run, 'second')
        assert list(
            run.meta_results.filter(
                meta__name='import_id',
                meta__type='import',
            ).values_list('meta__value', flat=True),
        ) == ['second']


@data.isolated_caches
class ContinuedImportEventsTest(TestCase):
    """Each import of a run, a continued one too, records its own events."""

    def setUp(self):
        self.job_task = import_task(models.TaskExecution.StatusChoices.RUNNING)
        self.run_row = data.run(models.Project.objects.create(name='proj'))

    def _continue(self):
        """Put a new task in the row, as the continuation of an import does."""
        earlier = self.job_task.task_execution
        self.job_task.task_execution = models.TaskExecution.objects.create(task_id=uuid4())
        self.job_task.save(update_fields=['task_execution'])
        earlier.delete()

    def _import(self, error=None):
        @import_run.with_import_events
        def imported(**kwargs):
            if error:
                raise error
            return self.run_row

        imported(
            job_id=self.job_task.job_id,
            task_id=str(self.job_task.task_execution.task_id),
            run_source_url=URL,
        )

    def _events(self):
        return [
            msg.split(' ', 2)[0]
            for msg in models.EventLog.objects.filter(
                job_task_execution=self.job_task,
                facility=models.EventLog.FacilityChoices.IMPORTRUNS,
            )
            .order_by('id')
            .values_list('msg', flat=True)
        ]

    def test_continued_import_records_start_and_success(self):
        self._import()
        self._continue()
        self._import()
        assert self._events() == ['started', 'successful', 'started', 'successful']

    def test_attempts_of_earlier_imports_do_not_count(self):
        # Attempts of earlier imports of the run interrupted without an end
        for _ in range(import_run.MAX_IMPORT_ATTEMPTS):
            self._continue()
            task_id = self.job_task.task_execution.task_id
            models.EventLog.objects.create(
                facility=models.EventLog.FacilityChoices.IMPORTRUNS,
                severity=models.EventLog.SeverityChoices.INFO,
                msg=f'started import {URL} -- Celery task ID {task_id}',
                job_task_execution=self.job_task,
            )
        self._continue()
        self._import()
        assert self._events()[-1] == 'successful'

    def test_continued_import_records_failure(self):
        self._import()
        self._continue()
        with self.assertRaises(RuntimeError):
            self._import(error=RuntimeError('lost'))
        assert self._events() == ['started', 'successful', 'started', 'failed']
