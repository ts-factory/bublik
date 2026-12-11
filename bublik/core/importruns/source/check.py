# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import timedelta

from django.db.models import Max
from django.utils import timezone

from bublik.core.config.services import ConfigServices
from bublik.core.importruns import ImportMode
from bublik.core.job_task import JobTaskExecutionService
from bublik.core.logging import get_task_or_server_logger
from bublik.core.run.objects import is_run_going, set_run_status
from bublik.data.models import GlobalConfigs, JobTaskExecutionResult, TaskExecution


def check_incomplete_run_timeout(run):
    """
    Take a run imported while it was going as interrupted once it has not been
    imported again for INCOMPLETE_RUN_TIMEOUT hours, as nothing publishes its
    logs any more. Only its status is set, so that a later import of the
    complete run is still taken, and its imports waiting for the rest of it
    are taken as interrupted too. Return whether the run is taken as
    interrupted.
    """
    if run.import_mode != ImportMode.SOURCE or not is_run_going(run):
        return False

    imports = JobTaskExecutionResult.objects.filter(run=run)
    if imports.filter(task_execution__status__in=TaskExecution.UNFINISHED_STATUSES).exists():
        return False

    last_import = imports.aggregate(last=Max('task_execution__finished_at'))['last']
    timeout = ConfigServices.getattr_from_global(
        GlobalConfigs.PER_CONF.name,
        'INCOMPLETE_RUN_TIMEOUT',
        run.project.id,
    )
    if last_import is None or timezone.now() - last_import < timedelta(hours=timeout):
        return False

    get_task_or_server_logger().info(
        f'run {run.id} has not been imported again for {timeout} hours, '
        'so it is taken as interrupted',
    )
    set_run_status(run, 'RUN_STATUS_INTERRUPTED')
    JobTaskExecutionService.interrupt_waiting_imports(run.id)
    return True
