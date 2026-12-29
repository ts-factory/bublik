# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import TYPE_CHECKING

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import (
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    UUIDField,
    Value,
)
from django.db.models.functions import Coalesce, JSONObject, Now

from bublik.core.exceptions import BublikAPIError, NotFoundError
from bublik.data.models import (
    EventLog,
    Job,
    JobTaskExecution,
    JobTaskExecutionResult,
    TaskExecution,
)
from bublik.interfaces.celery import app


if TYPE_CHECKING:
    from datetime import datetime, timedelta
    from uuid import UUID


@dataclass
class TaskExecutionResult:
    status: str
    run_source_url: str
    # None for a job that failed before any task was started.
    celery_task: str | None
    started_at: datetime | None
    finished_at: datetime | None
    runtime: timedelta | None
    job_id: int
    run_id: int | None
    event_logs: list
    error_msg: str | None


@dataclass
class TaskSummary:
    status: str
    run_source_url: str
    celery_task: str
    run_id: int | None


class JobTaskExecutionService:
    @staticmethod
    def list_job_task_queryset():
        return JobTaskExecutionResult.objects.filter(
            job__name=Job.NameChoices.IMPORTRUNS,
            task_execution__isnull=False,
        ).annotate(
            celery_task=F('task_execution__task_id'),
            status=F('task_execution__status'),
            run_source_url=F('url'),
        )

    @staticmethod
    def list_job_failure_queryset():
        """
        The import jobs that failed before a task could report it: an upload
        refused by its checks, or a path that could not be processed. Their
        errors are events of the job's own record, the one without a task.
        """
        errors = EventLog.objects.filter(
            job_task_execution=OuterRef('pk'),
            severity=EventLog.SeverityChoices.ERR,
        )
        return JobTaskExecution.objects.filter(
            Exists(errors),
            job__name=Job.NameChoices.IMPORTRUNS,
            task_execution__isnull=True,
        )

    @staticmethod
    def filter_job_failures(job=None, run=None, url=None, celery_task=None, status=None):
        """
        The failed jobs matching the filters of the task list, or ``None`` if
        the filters ask for what only a task has: a run, a Celery task or a
        status other than FAILURE.

        Args:
            job: The ID of the job
            run: The ID of the imported run
            url: The URL the job was started with (``upload:<file>`` for an upload)
            celery_task: Celery task UUID
            status: Task status

        Returns:
            Queryset of JobTaskExecution, or None
        """
        if run is not None or celery_task is not None:
            return None
        if status and status != TaskExecution.StatusChoices.FAILURE:
            return None
        queryset = JobTaskExecutionService.list_job_failure_queryset()
        if job is not None:
            queryset = queryset.filter(job_id=job)
        if url:
            queryset = queryset.filter(job__importjob__url=url)
        return queryset

    @staticmethod
    def _extract_error(event_logs: list[dict]) -> str | None:
        """
        Extract error message from event logs if present.

        Args:
            event_logs: List of event log dicts with 'msg' key

        Returns:
            Extracted error string, or None
        """
        pattern = r'--\s*Error:\s*(.*?)(?:\s*--|$)'
        for event_log in event_logs:
            msg = event_log.get('msg', '')
            if m := re.search(pattern, msg):
                return m.group(1)
        return None

    @staticmethod
    def get_tasks_by_job(job_id: int) -> list[TaskSummary]:
        """
        Get all task execution results for a given job ID.

        Args:
            job_id: The ID of the job

        Returns:
            List of TaskSummary with status, run_source_url, celery_task, run_id

        Raises:
            NotFoundError: if no tasks found for the given job
        """
        task_results = list(
            JobTaskExecutionService.list_job_task_queryset()
            .filter(job_id=job_id)
            .order_by('id')
            .values(
                'status',
                'run_source_url',
                'celery_task',
                'run_id',
            ),
        )

        if not task_results:
            msg = "Tasks corresponding to the passed job doesn't exist"
            raise NotFoundError(msg)

        return [TaskSummary(**tr) for tr in task_results]

    @staticmethod
    def list_tasks(filtered_queryset, job_failures=None) -> list[TaskExecutionResult]:
        """
        Annotate and return a list of task execution results with
        timing, event logs, and extracted error messages.

        A job that failed before any task was started is listed as well, as a
        FAILURE without a Celery task: otherwise a refused upload would leave
        no trace where imports are looked at.

        Args:
            filtered_queryset: Pre-filtered queryset of JobTaskExecutionResult
            job_failures: Pre-filtered queryset of the failed jobs' own records
                (see filter_job_failures), or None to list tasks only

        Returns:
            List of TaskExecutionResult with full task details including error_msg,
            the newest first

        Raises:
            NotFoundError: if nothing matches the given parameters
        """
        event_logs = ArrayAgg(
            JSONObject(
                timestamp=F('eventlog__timestamp'),
                facility=F('eventlog__facility'),
                severity=F('eventlog__severity'),
                msg=F('eventlog__msg'),
            ),
            ordering='eventlog__timestamp',
        )
        fields = (
            'id',
            'status',
            'run_source_url',
            'celery_task',
            'started_at',
            'finished_at',
            'runtime',
            'job_id',
            'run_id',
            'event_logs',
        )

        task_results = list(
            filtered_queryset.order_by('-id')
            .annotate(
                started_at=F('task_execution__started_at'),
                finished_at=F('task_execution__finished_at'),
                runtime=ExpressionWrapper(
                    Coalesce(F('task_execution__finished_at'), Now())
                    - F('task_execution__started_at'),
                    output_field=DurationField(),
                ),
                event_logs=event_logs,
            )
            .values(*fields),
        )

        if job_failures is not None:
            task_results += list(
                job_failures.annotate(
                    status=Value(TaskExecution.StatusChoices.FAILURE.value),
                    run_source_url=F('job__importjob__url'),
                    celery_task=Value(None, output_field=UUIDField()),
                    started_at=F('job__started_at'),
                    finished_at=F('job__finished_at'),
                    runtime=ExpressionWrapper(
                        Coalesce(F('job__finished_at'), Now()) - F('job__started_at'),
                        output_field=DurationField(),
                    ),
                    run_id=Value(None, output_field=IntegerField()),
                    event_logs=event_logs,
                ).values(*fields),
            )
            # Tasks and jobs' own records are rows of one table, so their
            # IDs tell which came later.
            task_results.sort(key=lambda result: result['id'], reverse=True)

        if not task_results:
            msg = "Tasks corresponding to the passed parameters doesn't exist"
            raise NotFoundError(msg)

        for result in task_results:
            del result['id']

        return [
            TaskExecutionResult(
                **tr,
                error_msg=(
                    JobTaskExecutionService._extract_error(tr['event_logs'])
                    if tr['status'] == TaskExecution.StatusChoices.FAILURE
                    else None
                ),
            )
            for tr in task_results
        ]

    @staticmethod
    def revoke_task(task_id: UUID) -> None:
        """
        Revoke an unfinished import task: a queued task won't be started,
        a running one is terminated.

        Args:
            task_id: Celery task UUID

        Raises:
            NotFoundError: if there is no import task with the given ID
            BublikAPIError: if the task has already finished
        """
        import_tasks = TaskExecution.objects.filter(
            task_id=task_id,
            jobtaskexecution__job__name=Job.NameChoices.IMPORTRUNS,
        )
        if not import_tasks.exists():
            msg = "Import task corresponding to the passed ID doesn't exist"
            raise NotFoundError(msg)

        unfinished_tasks = import_tasks.filter(
            status__in=[
                TaskExecution.StatusChoices.RECEIVED,
                TaskExecution.StatusChoices.RUNNING,
            ],
        )
        if not unfinished_tasks.exists():
            msg = 'Import task has already finished'
            raise BublikAPIError(msg)

        app.control.revoke(str(task_id), terminate=True)

        # The worker forgets revoked tasks on restart, so the revocation is
        # also recorded in the database, unless the task has finished or the
        # worker has recorded it meanwhile
        unfinished_tasks.update(status=TaskExecution.StatusChoices.REVOKED)
