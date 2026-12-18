# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

"""
Force importing runs gradually, so that other imports are not held up.
Each run is imported by its ID into the project it belongs to.

The imports of the runs are scheduled one by one: no more than a given number
of them run at a time, and the next one is scheduled only when it can start at
once: no other task is waiting in the Celery queue or reserved by a worker, and
a worker process is free. A fresh import thus waits at most for the tasks
already running. An import not started or not finished in time is revoked, so
that it frees its worker process for the next one. A run whose import is already
waiting or running, e.g. scheduled by an interrupted earlier force import, is
skipped. The runs whose logs are gone from their source are to be left out
beforehand (see check_logs()), as their imports would fail. The runs can be
selected by criteria (see RunCriterion and RUN_CRITERIA).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import time
from typing import TYPE_CHECKING, ClassVar
from urllib.parse import urljoin
from uuid import UUID

from django.conf import settings
from django.db import connection
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from bublik.core.exceptions import BublikAPIError, NotFoundError
from bublik.core.importruns.import_run import run_logs_available
from bublik.core.importruns.source.run_traversal import schedule_run_import
from bublik.core.job_task.services import JobTaskExecutionService
from bublik.core.run.external_links import find_sources
from bublik.core.utils import create_import_job
from bublik.data.models import (
    EventLog,
    Expectation,
    JobTaskExecutionResult,
    TaskExecution,
    TestIterationResult,
)
from bublik.interfaces.celery import app
from bublik.interfaces.celery.tasks import is_database_connection_lost


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from django.db.models import QuerySet


class RunCriterion:
    """
    A criterion for selecting runs to force import.

    To add one, subclass it, set the name it is chosen by and its description,
    implement filter(), and add an instance to RUN_CRITERIA.
    """

    name: ClassVar[str]
    help: ClassVar[str]

    def filter(self, runs: QuerySet) -> QuerySet:
        """Return the runs of the given ones that meet the criterion."""
        raise NotImplementedError


class MissingTagExpression(RunCriterion):
    name = 'missing-tag-expression'
    help = (
        'Runs with an unexpected result whose expected results have no tag expression: '
        'from v1.10.0 until v2.20.0, the import of run logs did not save it for '
        'unexpected results. '
        'Expected results of TRC "default" entries and those taken from the obtained '
        'results, if the log has none, have no tag expression either, so runs having '
        'them are selected too.'
    )

    def filter(self, runs):
        untagged_links = Expectation.results.through.objects.filter(
            testiterationresult_id=OuterRef('pk'),
        ).exclude(expectation__expectmeta__meta__type='tag_expression')
        untagged_unexpected = TestIterationResult.objects.filter(
            test_run_id=OuterRef('pk'),
            meta_results__meta__type='err',
        ).filter(Exists(untagged_links))
        return runs.filter(Exists(untagged_unexpected))


# Runs having test iteration results with several expected results of the same
# result and verdicts
DUPLICATED_EXPECTED_RESULTS_QUERY = """
WITH run_links AS (
    SELECT er.expectation_id, er.testiterationresult_id, r.test_run_id
    FROM bublik_expectation_results er
    JOIN bublik_testiterationresult r ON r.id = er.testiterationresult_id
    WHERE r.test_run_id = ANY(%s)
),
expectation_signatures AS (
    SELECT em.expectation_id,
           string_agg(m.value, '') FILTER (WHERE m.type = 'result') AS status,
           array_agg(m.value ORDER BY em.serial)
               FILTER (WHERE m.type = 'verdict_expected') AS verdicts
    FROM bublik_expectmeta em
    JOIN bublik_meta m ON m.id = em.meta_id
    WHERE em.expectation_id IN (SELECT expectation_id FROM run_links)
    GROUP BY em.expectation_id
)
SELECT DISTINCT l.test_run_id
FROM run_links l
JOIN expectation_signatures s ON s.expectation_id = l.expectation_id
GROUP BY l.testiterationresult_id, l.test_run_id, s.status, s.verdicts
HAVING count(*) > 1
"""


class DuplicatedExpectedResults(RunCriterion):
    name = 'duplicated-expected-results'
    help = (
        'Runs with a test iteration result having several expected results with '
        'the same result and verdicts, which are shown as duplicates: until v2.13.0, '
        'importing a run again kept the expected results of the earlier imports, and '
        'from v1.10.0 until v2.19.1, an expected result inherited the keys and notes '
        'of the preceding ones, so that even the first import duplicated them. '
        'Runs whose expected results of the same result and verdicts are not '
        'duplicates are selected too, and importing them again does not change their '
        'expected results.'
    )

    def filter(self, runs):
        run_ids = list(runs.values_list('id', flat=True))
        with connection.cursor() as cursor:
            cursor.execute(DUPLICATED_EXPECTED_RESULTS_QUERY, [run_ids])
            duplicated = [run_id for (run_id,) in cursor.fetchall()]
        return runs.filter(id__in=duplicated)


# The criteria runs can be selected by, by their names
RUN_CRITERIA: dict[str, RunCriterion] = {
    criterion.name: criterion
    for criterion in (MissingTagExpression(), DuplicatedExpectedResults())
}


# The time of the last successful import of each of the given runs. Since v0.2.0,
# every successful import of a run makes an event naming the run imported, also
# when the run was found in a directory, and the event is made once the import
# has finished.
LAST_IMPORT_QUERY = r"""
SELECT run_id, max(imported_at)
FROM (
    SELECT substring(msg FROM ' -- run_id=(\d+) ')::bigint AS run_id,
           timestamp AS imported_at
    FROM bublik_eventlog
    WHERE facility = %(facility)s AND msg LIKE 'successful import %%'
) imports
WHERE run_id = ANY(%(run_ids)s)
GROUP BY run_id
"""


def last_import_times(run_ids: list[int]) -> dict[int, datetime]:
    """
    Return the time of the last successful import of each of the given runs,
    that is, when the import finished. Runs whose imports are not known, as
    their events were removed or they were only imported live, are left out.
    """
    if not run_ids:
        return {}
    with connection.cursor() as cursor:
        cursor.execute(
            LAST_IMPORT_QUERY,
            {'run_ids': list(run_ids), 'facility': EventLog.FacilityChoices.IMPORTRUNS},
        )
        return dict(cursor.fetchall())


# Runs whose logs are checked at a time
LOGS_CHECK_THREADS = 8


@dataclass
class LogsCheck:
    # Runs whose logs are found, or cannot be checked, so that their imports
    # tell what is wrong
    to_import: list[int]
    no_source: list[int]
    # Runs whose logs are gone from their source
    no_logs: list[int]
    # Runs to import whose logs cannot be checked, e.g. the server cannot be
    # reached
    not_checked: list[int]


def check_logs(run_ids: list[int]) -> LogsCheck:
    """
    Check whether the runs can be imported from their logs, keeping their order.
    The logs of several runs are checked at a time, as each check waits for
    the server.
    """
    sources = {run_id: find_sources(run_id) for run_id in run_ids}
    with_source = [run_id for run_id in run_ids if sources[run_id]]
    executor = ThreadPoolExecutor(LOGS_CHECK_THREADS)
    try:
        available = dict(
            zip(
                with_source,
                executor.map(run_logs_available, (sources[run_id] for run_id in with_source)),
            ),
        )
    finally:
        # If interrupted, the checks not started yet are dropped, not waited for
        executor.shutdown(cancel_futures=True)
    return LogsCheck(
        to_import=[run_id for run_id in with_source if available[run_id] is not False],
        no_source=[run_id for run_id in run_ids if not sources[run_id]],
        no_logs=[run_id for run_id in with_source if available[run_id] is False],
        not_checked=[run_id for run_id in with_source if available[run_id] is None],
    )


@dataclass
class ForceImportReport:
    succeeded: list[int] = field(default_factory=list)
    failed: list[int] = field(default_factory=list)
    # Runs whose imports were revoked, as not started or not finished in time,
    # or by a user
    revoked: list[int] = field(default_factory=list)
    no_source: list[int] = field(default_factory=list)
    # Runs skipped as their import is already waiting or running
    in_progress: list[int] = field(default_factory=list)
    # Runs being imported when interrupted: their imports go on
    running: list[int] = field(default_factory=list)
    # Runs not scheduled yet when interrupted
    not_scheduled: list[int] = field(default_factory=list)


class GradualForceImport:
    """
    Force import the given runs, scheduling the imports gradually.

    @notify: called as notify(message) or notify(message, outcome) on each
        change, where outcome is 'success', 'error' or 'warning'.
    @max_running: the most imports of the runs running at a time. It is lowered
        to leave other imports at least one Celery worker process if the number
        of the processes is known.
    @hours: (start, end) hours of the day in UTC (TIME_ZONE) to schedule imports
        in, the end hour excluded, e.g. (22, 7) for 22:00-07:00; None to schedule
        them at any time.
    @poll_interval: seconds between checks of the imports and the queue.
    @task_timeout: how long an import may run, or wait to be started, before
        it is revoked.
    """

    def __init__(
        self,
        run_ids: Iterable[int],
        notify: Callable[..., None],
        max_running: int = 2,
        hours: tuple[int, int] | None = None,
        poll_interval: float = 30,
        task_timeout: timedelta = timedelta(hours=3),
    ):
        self.pending = list(run_ids)
        self.total = len(self.pending)
        # Run ID -> its position among the runs, to show in the messages
        self.positions = {run_id: i for i, run_id in enumerate(self.pending, 1)}
        self.max_running = max_running
        self.hours = hours
        self.poll_interval = poll_interval
        self.task_timeout = task_timeout
        self.notify = notify
        self.report = ForceImportReport()
        # Celery task ID -> run ID
        self.running: dict[str, int] = {}
        # Celery task ID -> when the import was scheduled
        self.scheduled_at: dict[str, datetime] = {}
        # The number of Celery worker processes, None until it is known
        self.processes: int | None = None
        # Whether the last check of Celery failed, so that it is told only once
        self.celery_check_failed = False
        # Whether the database connection was lost on the last step, so that it is
        # told only once
        self.database_lost = False
        # Whether an import is being sent to Celery, so that it is not sent again
        self.sending = False
        # Bublik URL for the links in import failure emails, as a request
        # would give it (see get_current_scheme_host_prefix())
        scheme = 'https' if settings.SECURE_HTTP else 'http'
        self.requesting_host = (
            urljoin(f'{scheme}://{settings.BUBLIK_HOST}', settings.URL_PREFIX).rstrip('/') + '/'
        )

    def run(self) -> ForceImportReport:
        """
        Import the runs and return the report. If interrupted, the report
        is still complete: the runs not scheduled yet are listed apart from
        those being imported (their imports go on).
        """
        try:
            self.limit_to_workers()
            while self.pending or self.running:
                try:
                    scheduled = self.step()
                except Exception as e:
                    # Unless an import was being sent to Celery, nothing has been
                    # done that would be done twice when the step is taken again
                    if self.sending or not is_database_connection_lost(e):
                        raise
                    self.database_connection_failure(e)
                    scheduled = False
                else:
                    self.database_connection_restored()
                # The queue is checked again before the next one
                if not scheduled and (self.pending or self.running):
                    time.sleep(self.poll_interval)
        finally:
            self.report.running = list(self.running.values())
            self.report.not_scheduled = [
                run_id for run_id in self.pending if run_id not in self.report.running
            ]
        return self.report

    def step(self) -> bool:
        """
        Collect the imports finished, and schedule the import of the next run if
        it can start at once. Return whether it is scheduled.
        """
        # A step may make no query, so the lost connection is checked first,
        # not to tell that it is restored while it is not
        if self.database_lost:
            connection.ensure_connection()
        self.collect_finished()
        if not (self.pending and self.can_schedule()):
            return False
        # The run is removed from the pending ones only once it is scheduled,
        # so that it is reported if scheduling fails
        self.schedule(self.pending[0])
        self.pending.pop(0)
        return True

    def database_connection_failure(self, error: Exception):
        """
        Close the lost database connection, so that the next step connects again,
        and tell it once until the connection is restored.
        """
        connection.close()
        if not self.database_lost:
            self.database_lost = True
            self.notify(
                f'the database connection is lost ({error}): going on once it is restored',
                'warning',
            )

    def database_connection_restored(self):
        if self.database_lost:
            self.database_lost = False
            self.notify('the database connection is restored: going on')

    def limit_to_workers(self):
        """
        Get the number of Celery worker processes, and lower the limit of running
        imports to leave other imports at least one of them.
        """
        try:
            stats = app.control.inspect(timeout=5).stats() or {}
            processes = sum(worker['pool']['max-concurrency'] for worker in stats.values())
        except Exception as e:
            self.celery_check_failure(f'cannot get the number of worker processes: {e}')
            return
        if not processes:
            self.celery_check_failure('no worker answered')
            return

        self.processes = processes
        limit = max(processes - 1, 1)
        if self.max_running > limit:
            self.notify(
                f'Celery has {processes} worker process(es): no more than {limit} '
                f'import(s) of the runs will run at a time instead of {self.max_running}',
            )
            self.max_running = limit
        if processes == 1:
            self.notify(
                'with a single Celery worker process, other imports wait for '
                'an import of the runs running',
            )

    def can_schedule(self) -> bool:
        return (
            len(self.running) < self.max_running
            and self.in_hours(timezone.localtime())
            and self.can_start_at_once()
        )

    def in_hours(self, now: datetime) -> bool:
        if self.hours is None:
            return True
        start, end = self.hours
        if start <= end:
            return start <= now.hour < end
        return now.hour >= start or now.hour < end

    def can_start_at_once(self) -> bool:
        """
        Whether an import scheduled now would start at once, so that it does not
        hold up the imports scheduled after it any longer than it runs: no task
        waits in the Celery queue, nor among the tasks the workers have reserved
        (a worker takes several tasks from the queue in advance, see
        worker_prefetch_multiplier), and a worker process is free. If this cannot
        be checked, e.g. the broker is down, no import is scheduled until it can.
        """
        if self.processes is None:
            self.limit_to_workers()
            if self.processes is None:
                return False
        try:
            with app.connection_for_read() as connection:
                queue = connection.default_channel.queue_declare(
                    queue=app.conf.task_default_queue,
                    passive=True,
                )
                if queue.message_count:
                    return False
            inspect = app.control.inspect(timeout=5)
            # None if no worker answered
            reserved, active = inspect.reserved(), inspect.active()
        except Exception as e:
            self.celery_check_failure(f'cannot check the queue: {e}')
            return False
        if reserved is None or active is None:
            self.celery_check_failure('no worker answered')
            return False

        if self.celery_check_failed:
            self.celery_check_failed = False
            self.notify('Celery is available again: scheduling imports goes on')
        busy = sum(len(tasks) for tasks in active.values())
        return not any(reserved.values()) and busy < self.processes

    def celery_check_failure(self, reason: str):
        """Tell that Celery cannot be checked, once until it can be again."""
        if not self.celery_check_failed:
            self.celery_check_failed = True
            self.notify(
                f'Celery is not available ({reason}): no imports are scheduled until it is',
                'warning',
            )

    def schedule(self, run_id: int):
        run_source_url = find_sources(run_id)
        if not run_source_url:
            self.report.no_source.append(run_id)
            self.notify(
                f'{self.position(run_id)} run {run_id}: no logs source found, skipped',
                'error',
            )
            return
        if self.import_in_progress(run_id, run_source_url):
            self.report.in_progress.append(run_id)
            self.notify(
                f'{self.position(run_id)} run {run_id}: its import is already '
                'waiting or running, skipped',
            )
            return

        # The run is imported into the project it belongs to: the project
        # in meta_data.json may differ (e.g. be renamed since) or be missing
        project_name = (
            TestIterationResult.objects.filter(id=run_id)
            .values_list('project__name', flat=True)
            .first()
        )

        import_job = create_import_job(run_source_url)
        self.sending = True
        try:
            task_id = schedule_run_import(
                self.requesting_host,
                import_job.id,
                run_source_url,
                project_name=project_name,
                date_from=None,
                date_to=None,
                force=True,
                run_id=run_id,
            )
            self.running[str(task_id)] = run_id
            self.scheduled_at[str(task_id)] = timezone.now()
        finally:
            import_job.finished_at = timezone.now()
            import_job.save()
        self.sending = False

        self.notify(f'{self.position(run_id)} run {run_id}: import scheduled as task {task_id}')

    def import_in_progress(self, run_id: int, run_source_url: str) -> bool:
        """
        Whether an import of the run is waiting or running, e.g. scheduled by
        an interrupted earlier force import or by a user. The imports not
        started or not finished in the time an import may take are left out, as
        they are likely lost.
        """
        since = timezone.now() - self.task_timeout
        url = run_source_url.rstrip('/')
        return (
            JobTaskExecutionResult.objects.filter(
                Q(url__in=(url, f'{url}/')) | Q(run_id=run_id),
            )
            .filter(
                Q(
                    task_execution__status=TaskExecution.StatusChoices.RECEIVED,
                    job__started_at__gte=since,
                )
                | Q(
                    task_execution__status=TaskExecution.StatusChoices.RUNNING,
                    task_execution__started_at__gte=since,
                ),
            )
            .exists()
        )

    def collect_finished(self):
        if not self.running:
            return

        executions = {
            str(task_id): (status, started_at)
            for task_id, status, started_at in TaskExecution.objects.filter(
                task_id__in=list(self.running),
            ).values_list('task_id', 'status', 'started_at')
        }
        now = timezone.now()
        for task_id, run_id in list(self.running.items()):
            status, started_at = executions.get(task_id, (None, None))
            if status == TaskExecution.StatusChoices.SUCCESS:
                self.forget(task_id)
                self.report.succeeded.append(run_id)
                self.notify(f'{self.position(run_id)} run {run_id}: imported', 'success')
            elif status == TaskExecution.StatusChoices.FAILURE:
                self.forget(task_id)
                self.report.failed.append(run_id)
                self.notify(
                    f'{self.position(run_id)} run {run_id}: import failed',
                    'error',
                )
            elif status == TaskExecution.StatusChoices.REVOKED:
                self.forget(task_id)
                self.report.revoked.append(run_id)
                self.notify(
                    f'{self.position(run_id)} run {run_id}: import revoked',
                    'warning',
                )
            elif status == TaskExecution.StatusChoices.RUNNING and started_at is not None:
                if now - started_at > self.task_timeout:
                    self.revoke(task_id, run_id, 'not finished')
            # The import has not been started, e.g. its task is lost
            elif now - self.scheduled_at[task_id] > self.task_timeout:
                self.revoke(task_id, run_id, 'not started')

    def revoke(self, task_id: str, run_id: int, state: str):
        try:
            JobTaskExecutionService.revoke_task(UUID(task_id))
        except NotFoundError:
            # No import task is recorded for the task, so it is revoked
            # in Celery only
            app.control.revoke(task_id, terminate=True)
        except BublikAPIError:
            # The import has just finished: it is collected on the next check
            return
        self.forget(task_id)
        self.report.revoked.append(run_id)
        self.notify(
            f'{self.position(run_id)} run {run_id}: import {state} in '
            f'{self.task_timeout}, revoked',
            'warning',
        )

    def forget(self, task_id: str):
        del self.running[task_id]
        del self.scheduled_at[task_id]

    def position(self, run_id: int) -> str:
        """The run's position among the runs, e.g. [3/23] for the third of 23."""
        return f'[{self.positions[run_id]}/{self.total}]'
