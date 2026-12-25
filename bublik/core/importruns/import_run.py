# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from datetime import datetime
from functools import wraps
import json
import os
import shutil
import tempfile

from django.core.management import call_command
from django.db import transaction
from django.db.models import Q
import jsonschema
from jsonschema import validate

from bublik.core.checks import check_run_file
from bublik.core.config.services import ConfigServices
from bublik.core.exceptions import (
    ImportrunsError,
    InvalidImportDataError,
    RunAlreadyExistsError,
    RunOutsidePeriodError,
    get_safe_error_message,
)
from bublik.core.importruns import categorization, extract_logs_base
from bublik.core.importruns.source import incremental_import
from bublik.core.importruns.telog import JSONLog
from bublik.core.importruns.utils import MeasureTime, describe_schema_error, runtime
from bublik.core.logging import get_task_or_server_logger
from bublik.core.run.actions import prepare_cache_for_completed_run
from bublik.core.run.metadata import MetaData
from bublik.core.run.objects import add_import_id, add_run_log
from bublik.core.url import save_url_to_dir
from bublik.core.utils import create_event, get_import_job_task
from bublik.data.models import EventLog, GlobalConfigs, JobTaskExecutionResult, Project
from bublik.data.schemas.services import load_schema


# The most interrupted attempts of an import task. A task interrupted by the loss
# of its worker process is queued again, which is to survive e.g. a restart of the
# worker, but one interrupted every time would be attempted endlessly. Attempts
# that failed, e.g. to be retried after losing the connection to the database,
# are not counted.
MAX_IMPORT_ATTEMPTS = 3


def with_import_events(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        logger = get_task_or_server_logger()

        job_id = kwargs.get('job_id')
        task_id = kwargs.get('task_id')
        run_source_url = kwargs.get('run_source_url')

        job_task_execution = get_import_job_task(
            job_id=job_id,
            task_id=task_id,
            run_source_url=run_source_url,
        )

        task_msg = f'Celery task ID {task_id}'
        start_time = datetime.now()

        # An import task whose worker process is lost is queued again
        # (see the importruns task), so each attempt starts here, and those
        # interrupted have neither succeeded nor failed
        events = EventLog.objects.filter(
            job_task_execution=job_task_execution,
            facility=EventLog.FacilityChoices.IMPORTRUNS,
        )
        previous_attempts = (
            events.filter(msg__startswith='started import ').count()
            - events.filter(
                Q(msg__startswith='successful import ') | Q(msg__startswith='failed import '),
            ).count()
        )

        create_event(
            facility=EventLog.FacilityChoices.IMPORTRUNS,
            severity=EventLog.SeverityChoices.INFO,
            msg=f'started import {run_source_url} -- {task_msg}',
            job_task_execution=job_task_execution,
        )

        try:
            if previous_attempts >= MAX_IMPORT_ATTEMPTS:
                msg = (
                    f'the import was interrupted {previous_attempts} times '
                    'without finishing, so it is not attempted again'
                )
                raise ImportrunsError(message=msg)

            run = func(*args, **kwargs)
            create_event(
                facility=EventLog.FacilityChoices.IMPORTRUNS,
                severity=EventLog.SeverityChoices.INFO,
                msg=(
                    f'successful import {run_source_url} '
                    f'-- run_id={run.id} '
                    f'-- {task_msg} '
                    f'-- runtime: {runtime(start_time)} sec'
                ),
                job_task_execution=job_task_execution,
            )
            return run

        except Exception as e:
            # Update exception debug details with run source url
            debug_details = getattr(e, 'debug_details', [])
            debug_details.append(f'Run source URL: {run_source_url}')
            e.debug_details = debug_details

            is_warning_error = isinstance(e, (RunOutsidePeriodError, RunAlreadyExistsError))
            error_data = get_safe_error_message(e)
            create_event(
                facility=EventLog.FacilityChoices.IMPORTRUNS,
                severity=(
                    EventLog.SeverityChoices.WARNING
                    if is_warning_error
                    else EventLog.SeverityChoices.ERR
                ),
                msg=(
                    f'failed import {run_source_url} '
                    f'-- {task_msg} '
                    f'-- Error: {error_data} '
                    f'-- runtime: {runtime(start_time)} sec'
                ),
                job_task_execution=job_task_execution,
            )
            raise

        finally:
            logger.info(f'completed in [{datetime.now() - start_time}]')

    return wrapper


@with_import_events
def import_run(  # noqa: C901
    job_id: int,
    task_id: str,
    run_source_url: str,
    project_name: str | None = None,
    date_from: datetime = datetime.min,
    date_to: datetime = datetime.max,
    force: bool = False,
):
    logger = get_task_or_server_logger()

    project = Project.objects.get(name=project_name) if project_name is not None else None
    process_dir = None

    try:
        # Create temp dir for logs processing
        process_dir = tempfile.mkdtemp()

        logger.info(f'downloading and parsing meta_data at {process_dir=}')

        # Fetch meta_data.json if available. If the server fails to give it, it must not
        # be taken as missing, as the run would be identified by metadata generated instead
        meta_data_saved = save_url_to_dir(
            run_source_url,
            process_dir,
            'meta_data.json',
            raise_on_error=True,
        )

        # Fetch available logs, convert and load JSON log. A log that the server fails
        # to give must not be taken as missing, even if another one is available: the run
        # would be imported without it, or on a force import its data would be silently
        # replaced by those of the other log
        log_files = [
            'bublik.json',
            'bublik.xml',
            'log.json.xz',
            'log.xml.xz',
            'raw_log_bundle.tpxz',
        ]
        log_file = next(
            (
                f
                for f in log_files
                if save_url_to_dir(run_source_url, process_dir, f, raise_on_error=True)
            ),
            None,
        )
        if log_file:
            args = (process_dir, log_file) if log_file == 'bublik.json' else (process_dir,)
            json_data = JSONLog().convert_from_dir(*args)
            logger.info(
                f'run logs were downloaded from {os.path.join(run_source_url, log_file)}',
            )
        else:
            json_data = None
            logger.warning('no logs were downloaded')

        # Validate JSON log
        run_log_schema = load_schema('run_log')
        if run_log_schema:
            try:
                validate(instance=json_data, schema=run_log_schema)
            except jsonschema.exceptions.ValidationError as jeve:
                raise InvalidImportDataError(
                    message='invalid run log format',
                    debug_details=describe_schema_error(jeve, json_data),
                ) from None
            logger.info('run logs format is valid')

        if meta_data_saved:
            meta_data_path = os.path.join(process_dir, 'meta_data.json')

            # Validate meta_data.json
            meta_data_schema = load_schema('meta_data')
            if meta_data_schema:
                with open(meta_data_path) as meta_data_file:
                    meta_data_json = json.load(meta_data_file)
                try:
                    validate(instance=meta_data_json, schema=meta_data_schema)
                except jsonschema.exceptions.ValidationError as jeve:
                    raise InvalidImportDataError(
                        message='invalid meta_data.json format',
                        debug_details=describe_schema_error(jeve, meta_data_json),
                    ) from None
                logger.info('meta_data.json format is valid')

            # Load meta_data.json
            meta_data = MetaData.load(meta_data_path, project)
        else:
            # The run is identified by its metadata, so metadata generated instead
            # might not match the run imported before, and must not replace its data
            files_saved = False
            if project is not None and not force:
                # Save to process dir available files for generating metadata
                files_to_try = ConfigServices.getattr_from_global(
                    GlobalConfigs.PER_CONF.name,
                    'FILES_TO_GENERATE_METADATA',
                    project_id=project.id,
                )
                for filename in files_to_try:
                    filename_saved = save_url_to_dir(
                        run_source_url,
                        process_dir,
                        filename,
                        raise_on_error=True,
                    )
                    if filename_saved:
                        logger.info(f'Save {filename} for generating metadata')
                        files_saved = True

            # Metadata must not be generated from nothing
            if not log_file and not files_saved:
                msg = (
                    'no run data found at the run source URL: there are no run logs '
                    'and no metadata'
                )
                raise ImportrunsError(message=msg)

            if force:
                msg = (
                    'meta_data.json not found, and metadata is not generated on '
                    'a force import, so the run is not imported'
                )
                raise ImportrunsError(message=msg)

            if project is None:
                error_msg = (
                    'meta_data.json not found. You must either add meta_data.json '
                    'to the run source directory or specify the project so that '
                    'meta_data.json can be generated using the FILES_TO_GENERATE_METADATA '
                    'from the corresponding main project configuration.'
                )
                raise ImportrunsError(
                    message=error_msg,
                )

            # Generate meta_data.json from available data
            meta_data = MetaData.generate(process_dir, project)

        project = meta_data.project if project is None else project
        logger.info(f'the project name is {project.name}')

        # Extract logs base
        logger.info('downloading run logs: %s', run_source_url)
        logs_base, suffix_url = extract_logs_base(run_source_url, project.id)
        if not suffix_url:
            error_msg = (
                "run URL doesn't match any of the logs bases URIs specified "
                "in the project's references configuration"
            )
            logs_bases = ConfigServices.getattr_from_global(
                GlobalConfigs.REFERENCES.name,
                'LOGS_BASES',
                project.id,
            )
            allowed_uris = {uri for logs_base in logs_bases for uri in logs_base.get('uri', [])}
            debug_details = [f'Allowed URIs: {allowed_uris}']
            raise ImportrunsError(
                message=error_msg,
                debug_details=debug_details,
            )

        # Filter out runs that don't fit the specified interval
        if not meta_data.check_run_period(date_from, date_to):
            msg = (
                "run isn't satisfy "
                f'the period {date_from.to_date_string()} - '
                f'{date_to.to_date_string()}'
            )
            raise RunOutsidePeriodError(
                message=msg,
            )

        if meta_data_saved:
            # A completed run must not be taken as one still going if the server fails
            # to tell whether the file marking its completion exists
            run_completed = check_run_file(
                ConfigServices.getattr_from_global(
                    GlobalConfigs.PER_CONF.name,
                    'RUN_COMPLETE_FILE',
                    project.id,
                ),
                run_source_url,
                logger,
                raise_on_error=True,
            )
        else:
            # Always count Logs without meta_data.json as completed
            run_completed = True

        # Import run incrementally. The logs link is added in the same transaction,
        # as force import removes it along with other metas missing from metadata.
        with transaction.atomic():
            run, created = incremental_import(
                json_data,
                project.id,
                meta_data,
                run_completed,
                force,
            )
            if created:
                add_import_id(run, task_id)
                add_run_log(run, suffix_url, logs_base)

        JobTaskExecutionResult.objects.filter(
            job_id=job_id,
            task_execution__task_id=task_id,
        ).update(run_id=run.id)

        if not created:
            msg = f'run already exists -- run_id={run.id}'
            raise RunAlreadyExistsError(
                message=msg,
            )

        categorization.categorize_metas(meta_data=meta_data, project_id=project.id)
        prepare_cache_for_completed_run(run)
        with MeasureTime('fixing timestamps'):
            call_command('fix_result_timestamps', '-i', run.id)

        logger.info(f'run id is {run.id}')

        return run

    finally:
        # Cleanup temporary dir
        if process_dir and os.path.isdir(process_dir):
            try:
                shutil.rmtree(process_dir)
            except OSError as e:
                logger.error(
                    f'[Importruns] Failed to remove {process_dir=} ({e.strerror})',
                )
