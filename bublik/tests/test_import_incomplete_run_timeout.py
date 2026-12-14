# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone

from bublik.core.importruns import ImportMode
from bublik.core.importruns.source.check import check_incomplete_run_timeout
from bublik.core.run.objects import set_run_import_mode, set_run_status
from bublik.core.run.stats import get_run_status
from bublik.data import models
from bublik.data.models.result import RunStatus
from bublik.tests import classification_data as data


TIMEOUT_HOURS = 24


@data.isolated_caches
class IncompleteRunTimeoutTest(TestCase):
    """A run imported while it was going and not imported since is interrupted."""

    def setUp(self):
        self.run_row = data.run(models.Project.objects.create(name='proj'))
        self.run_row.finish = None
        self.run_row.save()
        set_run_import_mode(self.run_row, ImportMode.SOURCE)
        set_run_status(self.run_row, 'RUN_STATUS_RUNNING')

    def _imported(self, hours_ago, status=models.TaskExecution.StatusChoices.SUCCESS):
        job = models.ImportJob.objects.create(
            name=models.Job.NameChoices.IMPORTRUNS,
            started_at=timezone.now(),
            url='https://logs.example.com/run-42/',
        )
        task_execution = models.TaskExecution.objects.create(
            task_id=uuid4(),
            status=status,
            finished_at=timezone.now() - timedelta(hours=hours_ago),
        )
        models.JobTaskExecutionResult.objects.create(
            job=job,
            task_execution=task_execution,
            url=job.url,
            run=self.run_row,
        )
        return task_execution

    def test_run_not_imported_for_long_is_interrupted(self):
        self._imported(hours_ago=TIMEOUT_HOURS + 1)
        assert check_incomplete_run_timeout(self.run_row)
        assert get_run_status(self.run_row) == RunStatus.INTERRUPTED

    def test_waiting_imports_of_interrupted_run_are_interrupted(self):
        task_execution = self._imported(
            hours_ago=TIMEOUT_HOURS + 1,
            status=models.TaskExecution.StatusChoices.WAITING,
        )
        assert check_incomplete_run_timeout(self.run_row)
        task_execution.refresh_from_db()
        assert task_execution.status == models.TaskExecution.StatusChoices.INTERRUPTED

    def test_run_imported_lately_is_going(self):
        self._imported(hours_ago=TIMEOUT_HOURS + 1)
        self._imported(hours_ago=1)
        assert not check_incomplete_run_timeout(self.run_row)
        assert get_run_status(self.run_row) == RunStatus.RUNNING

    def test_run_being_imported_is_going(self):
        self._imported(hours_ago=TIMEOUT_HOURS + 1)
        self._imported(hours_ago=0, status=models.TaskExecution.StatusChoices.RUNNING)
        assert not check_incomplete_run_timeout(self.run_row)

    def test_finished_run_is_not_checked(self):
        self.run_row.finish = self.run_row.start
        self.run_row.save()
        self._imported(hours_ago=TIMEOUT_HOURS + 1)
        assert not check_incomplete_run_timeout(self.run_row)

    def test_run_not_reported_running_is_not_checked(self):
        set_run_status(self.run_row, 'RUN_STATUS_DONE')
        self._imported(hours_ago=TIMEOUT_HOURS + 1)
        assert not check_incomplete_run_timeout(self.run_row)
