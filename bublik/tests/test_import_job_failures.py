# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import uuid

from rest_framework import status
from rest_framework.test import APITestCase

from bublik.core.utils import create_event, create_import_job, get_import_job_task
from bublik.data.models import EventLog, TaskExecution


LIST_URL = '/api/v2/session_import/'


def job_event(job, severity, msg, task_id=None, url=None):
    create_event(
        facility=EventLog.FacilityChoices.IMPORTRUNS,
        severity=severity,
        msg=msg,
        job_task_execution=get_import_job_task(job.id, task_id, url),
    )


def refused_upload(name='te_logs.tar', reason='missing mandatory files: raw_log_bundle.tpxz'):
    """What the upload endpoint records for a tarball it refuses."""
    job = create_import_job(f'upload:{name}')
    job_event(
        job,
        EventLog.SeverityChoices.ERR,
        f'rejected upload {name} -- Error: invalid log tarball: {reason}',
    )
    return job


def imported_run(url, task_status=TaskExecution.StatusChoices.SUCCESS):
    """An import job whose path was processed and whose run got a task."""
    job = create_import_job(url)
    task_id = uuid.uuid4()
    job_event(job, EventLog.SeverityChoices.INFO, f'started processing the path {url}')
    job_event(job, EventLog.SeverityChoices.INFO, f'received import {url}', task_id, url)
    TaskExecution.objects.filter(task_id=task_id).update(status=task_status)
    return job, task_id


class ImportJobFailuresTest(APITestCase):
    """Imports that failed before a task was started are listed among the tasks."""

    def rows(self, **params):
        response = self.client.get(LIST_URL, params)
        if response.status_code == status.HTTP_404_NOT_FOUND:
            return []
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data['results']

    def test_a_refused_upload_is_listed_as_a_failure_with_its_reason(self):
        job = refused_upload()
        (row,) = self.rows()
        self.assertEqual(row['status'], 'FAILURE')
        self.assertEqual(row['run_source_url'], 'upload:te_logs.tar')
        self.assertIsNone(row['celery_task'])
        self.assertIsNone(row['run_id'])
        self.assertEqual(row['job_id'], job.id)
        self.assertEqual(
            row['error_msg'],
            'invalid log tarball: missing mandatory files: raw_log_bundle.tpxz',
        )
        self.assertEqual(len(row['event_logs']), 1)
        self.assertIsNotNone(row['started_at'])

    def test_a_path_that_could_not_be_processed_is_listed_with_all_its_events(self):
        url = 'https://logs.example/logs/nowhere/'
        job = create_import_job(url)
        job_event(job, EventLog.SeverityChoices.INFO, f'started processing the path {url}')
        job_event(
            job,
            EventLog.SeverityChoices.ERR,
            f'failed processing the path {url} -- Error: failed to check the URL '
            '-- runtime: 0.1 sec',
        )
        (row,) = self.rows()
        self.assertEqual(row['run_source_url'], url)
        self.assertEqual(row['error_msg'], 'failed to check the URL')
        self.assertEqual(
            [event['severity'] for event in row['event_logs']],
            ['info', 'err'],
        )

    def test_a_job_without_an_error_is_listed_by_its_tasks_only(self):
        _, task_id = imported_run('https://logs.example/logs/run/')
        (row,) = self.rows()
        self.assertEqual(str(row['celery_task']), str(task_id))
        self.assertEqual(row['status'], 'SUCCESS')

    def test_failures_and_tasks_are_listed_together_the_newest_first(self):
        imported_run('https://logs.example/logs/first/')
        refused_upload('second.tar')
        imported_run('https://logs.example/logs/third/')
        self.assertEqual(
            [row['run_source_url'] for row in self.rows()],
            [
                'https://logs.example/logs/third/',
                'upload:second.tar',
                'https://logs.example/logs/first/',
            ],
        )

    def test_filters_apply_to_failures(self):
        job = refused_upload('one.tar')
        refused_upload('two.tar')
        _, task_id = imported_run('https://logs.example/logs/run/')

        def urls(**params):
            return sorted(row['run_source_url'] for row in self.rows(**params))

        self.assertEqual(urls(job=job.id), ['upload:one.tar'])
        self.assertEqual(urls(url='upload:two.tar'), ['upload:two.tar'])
        self.assertEqual(urls(status='FAILURE'), ['upload:one.tar', 'upload:two.tar'])
        # Only a task has a status other than FAILURE, a Celery task or a run.
        self.assertEqual(urls(status='SUCCESS'), ['https://logs.example/logs/run/'])
        self.assertEqual(urls(celery_task=str(task_id)), ['https://logs.example/logs/run/'])
        self.assertEqual(urls(run=1), [])
