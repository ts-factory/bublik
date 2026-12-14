# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from datetime import datetime
import os
import subprocess
from urllib.parse import urljoin

from celery.exceptions import Ignore
from celery.signals import (
    after_task_publish,
    task_failure,
    task_postrun,
    task_prerun,
    task_received,
    task_revoked,
    task_success,
)
from django.core.management import call_command
from django.db import InterfaceError, OperationalError
from django.db.models import DateTimeField, F, Value
from django.db.models.functions import Coalesce
import pendulum

from bublik import settings
from bublik.core.exceptions import get_safe_error_message
from bublik.core.importruns.stats import collect_import_stats
from bublik.core.job_task import JobTaskExecutionService
from bublik.core.logging import (
    continue_task_log,
    get_task_or_server_logger,
    parse_log,
    settle_task_log,
)
from bublik.core.mail import send_importruns_failed_mail
from bublik.core.utils import create_event, get_import_job_task
from bublik.data.models import EventLog, Project, TaskExecution, TestIterationResult
from bublik.interfaces.celery import app


@after_task_publish.connect()
def add_received_import_task_event(sender=None, headers=None, body=None, **kwargs):
    task_id = headers['id']
    TaskExecution.objects.update_or_create(
        task_id=task_id,
        defaults={
            'status': TaskExecution.StatusChoices.RECEIVED,
        },
    )

    args = body[0]
    job_id = args[1] if args else None
    url = args[2] if args else None
    job_task_execution = get_import_job_task(
        job_id=job_id,
        task_id=task_id,
        run_source_url=url,
    )

    msg = ' '.join(
        filter(None, (f'received {sender}', url, f'-- Celery task ID {task_id}')),
    )
    create_event(
        facility=EventLog.FacilityChoices.CELERY,
        severity=EventLog.SeverityChoices.INFO,
        msg=msg,
        job_task_execution=job_task_execution,
    )


@task_received.connect()
def add_started_import_task_event(sender=None, request=None, headers=None, body=None, **kwargs):
    task_id = request.id

    args = request.args
    job_id = args[1] if args else None
    url = args[2] if args else None
    job_task_execution = get_import_job_task(
        job_id=job_id,
        task_id=task_id,
        run_source_url=url,
    )

    msg = ' '.join(
        filter(
            None,
            (f'started processing {request.name}', url, f'-- Celery task ID {task_id}'),
        ),
    )
    create_event(
        facility=EventLog.FacilityChoices.CELERY,
        severity=EventLog.SeverityChoices.INFO,
        msg=msg,
        job_task_execution=job_task_execution,
    )


@task_prerun.connect()
def task_started_handler(sender=None, task_id=None, **kwargs):
    # A task keeps the start of its first attempt, and one continuing an
    # earlier import the start of that import (see continue_import)
    TaskExecution.objects.filter(task_id=task_id).exclude(
        status=TaskExecution.StatusChoices.REVOKED,
    ).update(
        status=TaskExecution.StatusChoices.RUNNING,
        started_at=Coalesce(
            F('started_at'),
            Value(datetime.now(), output_field=DateTimeField()),
        ),
    )


@task_success.connect()
def add_successful_import_task_event(sender=None, headers=None, body=None, **kwargs):
    task_id = sender.request.id
    JobTaskExecutionService.set_task_succeeded(task_id)

    args = sender.request.args
    job_id = args[1] if args else None
    url = args[2] if args else None
    job_task_execution = get_import_job_task(
        job_id=job_id,
        task_id=task_id,
        run_source_url=url,
    )

    msg = ' '.join(
        filter(
            None,
            (f'successful {sender.name}', url, f'-- Celery task ID {task_id}'),
        ),
    )
    create_event(
        facility=EventLog.FacilityChoices.CELERY,
        severity=EventLog.SeverityChoices.INFO,
        msg=msg,
        job_task_execution=job_task_execution,
    )


@task_failure.connect()
def add_failed_import_task_event(sender=None, headers=None, body=None, **kwargs):
    task_id = sender.request.id
    exception = kwargs['exception']
    JobTaskExecutionService.set_task_failed(
        task_id,
        run_completed=getattr(exception, 'run_completed', None),
    )

    args = sender.request.args
    job_id = args[1] if args else None
    url = args[2] if args else None
    job_task_execution = get_import_job_task(
        job_id=job_id,
        task_id=task_id,
        run_source_url=url,
    )

    error_data = getattr(exception, 'message', type(exception).__name__)
    msg = ' '.join(
        filter(
            None,
            (
                f'failed {sender.name}',
                url,
                f'-- Celery task ID {task_id} -- Error: {error_data}',
            ),
        ),
    )
    create_event(
        facility=EventLog.FacilityChoices.CELERY,
        severity=EventLog.SeverityChoices.ERR,
        msg=msg,
        job_task_execution=job_task_execution,
    )


@task_revoked.connect()
def add_revoked_import_task_event(sender=None, request=None, terminated=None, **kwargs):
    task_id = request.id
    # A task that finished before its termination landed keeps its outcome
    revoked = (
        TaskExecution.objects.filter(task_id=task_id)
        .exclude(
            status__in=[
                TaskExecution.StatusChoices.SUCCESS,
                TaskExecution.StatusChoices.FAILURE,
                TaskExecution.StatusChoices.WAITING,
                TaskExecution.StatusChoices.INTERRUPTED,
            ],
        )
        .update(
            status=TaskExecution.StatusChoices.REVOKED,
            finished_at=datetime.now(),
        )
    )
    if not revoked:
        return

    args = request.args
    job_id = args[1] if args else None
    url = args[2] if args else None
    job_task_execution = get_import_job_task(
        job_id=job_id,
        task_id=task_id,
        run_source_url=url,
    )

    msg = ' '.join(
        filter(
            None,
            (
                f'revoked {sender.name}',
                url,
                f'-- Celery task ID {task_id}',
                '-- terminated' if terminated else None,
            ),
        ),
    )
    create_event(
        facility=EventLog.FacilityChoices.CELERY,
        severity=EventLog.SeverityChoices.WARNING,
        msg=msg,
        job_task_execution=job_task_execution,
    )


@task_postrun.connect()
def task_finished_handler(sender=None, task_id=None, **kwargs):
    TaskExecution.objects.filter(task_id=task_id).update(finished_at=datetime.now())


# Delays in seconds before the retries of an import that lost the connection to
# the database, e.g. while it was restarted
IMPORT_RETRY_DELAYS = (60, 120, 240)

# SQLSTATE codes of the database server shutting down or starting up
DATABASE_SHUTDOWN_CODES = ('57P01', '57P02', '57P03')


def is_database_connection_lost(error: BaseException) -> bool:
    """Whether the error, or one it was raised from, is a lost database connection."""
    while error is not None:
        if isinstance(error, InterfaceError):
            return True
        if isinstance(error, OperationalError):
            # Errors of the client, e.g. failing to connect, have no code
            # (psycopg2 gives it as pgcode, psycopg as sqlstate)
            cause = error.__cause__
            code = getattr(cause, 'pgcode', None) or getattr(cause, 'sqlstate', None)
            return code is None or code.startswith('08') or code in DATABASE_SHUTDOWN_CODES
        error = error.__cause__ or error.__context__
    return False


@app.task(bind=True, name='import', acks_late=True, reject_on_worker_lost=True)
def importruns(  # noqa: PLR0913
    self,
    requesting_host,
    job_id,
    run_source_url,
    project_name,
    date_from,
    date_to,
    force,
    *,
    continued_task=None,
):
    task_id = self.request.id
    os.environ['TASK_ID'] = task_id

    # An import that continues an earlier one logs into the log of that import
    number = continue_task_log(task_id, continued_task) if continued_task else None

    logger = get_task_or_server_logger()
    logpath = logger.handlers[0].logpath
    log_offset = os.path.getsize(logpath) if number else 0
    start_time = datetime.now()
    if number:
        logger.info(
            f'incremental import {number} (task {task_id}) is started',
            extra={'incremental': True},
        )

    # To avoid cyclic dependency between importruns.py and this module
    from bublik.core.importruns.import_run import import_run  # noqa: PLC0415

    retrying = False
    stats = None
    try:
        # The worker forgets revoked tasks on restart, so the revocation
        # of a queued task is also checked in the database
        if TaskExecution.objects.filter(
            task_id=task_id,
            status=TaskExecution.StatusChoices.REVOKED,
        ).exists():
            logger.info('importruns task was revoked before it started')
            task_revoked.send(
                sender=self,
                request=self.request,
                terminated=False,
                signum=None,
                expired=False,
            )
            raise Ignore

        query_url = urljoin(
            requesting_host,
            f'importruns/source/?from={date_from}&to={date_to}&url={run_source_url}'
            f'&force={force}&project_name={project_name}',
        )

        logger.info('importruns task started:')
        logger.info(f'[ID]:   {task_id}')
        logger.info(f'[FROM]: {date_from or ""}')
        logger.info(f'[TO]:   {date_to or ""}')
        logger.info(f'[URL]:  {run_source_url}')
        logger.info(f'[RUN]:  curl {query_url}')

        with collect_import_stats() as stats:
            import_run(
                job_id=job_id,
                task_id=task_id,
                run_source_url=run_source_url,
                project_name=project_name,
                date_from=(
                    pendulum.instance(
                        datetime.combine(
                            pendulum.parse(date_from).date(),
                            datetime.min.time(),
                        ),
                    )
                    if date_from
                    else pendulum.instance(
                        datetime.combine(
                            datetime.min.date(),
                            datetime.min.time(),
                        ),
                    )
                ),
                date_to=(
                    pendulum.instance(
                        datetime.combine(
                            pendulum.parse(date_to).date(),
                            datetime.max.time(),
                        ),
                    )
                    if date_to
                    else pendulum.instance(
                        datetime.combine(
                            datetime.max.date(),
                            datetime.max.time(),
                        ),
                    )
                ),
                force=force,
            )

        if number:
            logger.info(
                f'incremental import {number} (task {task_id}) is completed in '
                f'[{datetime.now() - start_time}] -- '
                f'{stats.counts["replaced_obtained_result"]} results updated, '
                f'{stats.counts["created_iter_res_obj"]} added',
                extra={'incremental': True},
            )

        return task_id

    except Ignore:
        raise

    except Exception as e:
        # The import is done in a transaction, so it can be done again
        if is_database_connection_lost(e) and self.request.retries < len(IMPORT_RETRY_DELAYS):
            delay = IMPORT_RETRY_DELAYS[self.request.retries]
            logger.warning(
                f'Importruns lost the connection to the database, retrying in {delay} seconds',
            )
            retrying = True
            raise self.retry(exc=e, countdown=delay) from e

        # Whether more of the run is to be imported after the failure
        e.run_completed = stats.run_completed if stats is not None else None

        error_data = get_safe_error_message(e)
        logger.error(
            f'Importruns failed: {error_data}',
        )
        if number:
            logger.error(
                f'incremental import {number} (task {task_id}) is failed in '
                f'[{datetime.now() - start_time}] -- Error: {error_data}',
                extra={'incremental': True},
            )
        raise

    finally:
        # To send email in case of any error, not only when some occur
        # initiating importruns task

        # The failure is reported once the import is not retried
        if not retrying:
            add_to_message = None
            settle_task_log(final=False)

            try:
                errors, log_project_name = parse_log(
                    r'"ERROR"',
                    r'the project name is ([^"]+)',
                    logpath,
                    offset=log_offset,
                )
                project_name = log_project_name or project_name
                project_id = (
                    Project.objects.filter(name=project_name)
                    .values_list('id', flat=True)
                    .first()
                    if project_name
                    else None
                )

                if errors:
                    add_to_message = f'Preview:\n{errors}'
                    send_importruns_failed_mail(
                        requesting_host,
                        project_id,
                        task_id,
                        run_source_url,
                        add_to_message,
                    )

            except Exception as e:
                error_data = get_safe_error_message(e)
                logger.warning(f'failed to report the import failure by email: {error_data}')


@app.task(bind=True)
def meta_categorization(self, project_name):
    task_id = self.request.id
    os.environ['TASK_ID'] = task_id

    logger = get_task_or_server_logger()
    logpath = logger.handlers[0].logpath

    query_url = f"curl 'http://{settings.BUBLIK_HOST}/meta_categorization/'"

    logger.info('meta categorization task started:')
    logger.info(f'[RUN]:  {query_url}')

    with open(logpath, 'a') as f:
        call_command('meta_categorization', project_name=project_name, stdout=f, stderr=f)

    return task_id


@app.task(bind=True)
def run_cache(self, *args, **kwargs):
    """This is a wrapper to execute an action in the background."""
    call_command('run_cache', *args, **kwargs)


@app.task(bind=True)
def update_all_hashed_objects(self):
    """This is a wrapper to execute an action in the background."""
    call_command('update_all_hashed_objects')


@app.task(bind=True)
def clear_all_runs_stats_cache(self):
    task_id = self.request.id
    os.environ['TASK_ID'] = task_id

    logger = get_task_or_server_logger()
    logpath = logger.handlers[0].logpath

    query_url = f"curl 'http://{settings.BUBLIK_HOST}/clear_all_runs_stats_cache/'"

    logger.info('clear all runs stats cache task started:')
    logger.info(f'[RUN]:  {query_url}')

    test_run_ids = list(
        TestIterationResult.objects.order_by('test_run_id')
        .distinct('test_run_id')
        .values_list('test_run_id', flat=True),
    )
    test_run_ids = [f'-i {trid}' for trid in test_run_ids if trid is not None]

    with open(logpath, 'a') as log:
        cmd_run_cache = [
            './manage.py',
            'run_cache',
            'delete',
            '-d',
            'stats',
            '--logger_out',
            'True',
        ]
        subprocess.run(
            [*cmd_run_cache, *test_run_ids],
            stdout=log,
            stderr=log,
            shell=False,
            check=True,
        )
        log.flush()

    return task_id
