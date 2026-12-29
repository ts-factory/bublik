# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from datetime import datetime
from functools import wraps
import logging
import os
import re
from typing import TYPE_CHECKING
from urllib.parse import quote, urljoin

from bs4 import BeautifulSoup

from bublik.core import s3
from bublik.core.checks import check_run_file
from bublik.core.exceptions import (
    BublikError,
    RunCompromisedError,
    URLFetchError,
    get_safe_error_message,
)
from bublik.core.importruns.source.storage import (
    local_storage_for_url,
    s3_storage_for_url,
    unsupported_source_error,
    url_scheme,
)
from bublik.core.importruns.utils import indicate_collision, runtime
from bublik.core.logs_storage import is_local_url, is_s3_url
from bublik.core.shortcuts import build_absolute_uri
from bublik.core.url import fetch_url
from bublik.core.utils import create_event, get_import_job_task
from bublik.data.models import EventLog, Project
from bublik.interfaces.celery import tasks


if TYPE_CHECKING:
    from rest_framework.request import Request


logger = logging.getLogger(__name__)


def with_path_processing_events(func):
    @wraps(func)
    def wrapper(*args, **options):
        start_time = datetime.now()

        # Log URLs without a training slash are valid, but they don't pass
        # Kerberos authorization check (bug 11109, bug 11168).
        init_url = options['url']
        if not init_url.endswith('/'):
            init_url += '/'
            options['url'] = init_url

        job_id = options['job_id']
        job_task_execution = get_import_job_task(job_id)

        create_event(
            facility=EventLog.FacilityChoices.IMPORTRUNS,
            severity=EventLog.SeverityChoices.INFO,
            msg=f'started processing the path {init_url}',
            job_task_execution=job_task_execution,
        )

        try:
            result = func(*args, **options)
            create_event(
                facility=EventLog.FacilityChoices.IMPORTRUNS,
                severity=EventLog.SeverityChoices.INFO,
                msg=(
                    f'finished processing the path {init_url} '
                    f'-- runtime: {runtime(start_time)} sec'
                ),
                job_task_execution=job_task_execution,
            )
            return result
        except Exception as e:
            # Update exception debug details with init url
            debug_details = getattr(e, 'debug_details', [])
            debug_details.append(f'Init URL: {init_url}')
            e.debug_details = debug_details

            error_data = get_safe_error_message(e)
            event_msg = (
                f'failed processing the path {init_url} '
                f'-- Error: {error_data} '
                f'-- runtime: {runtime(start_time)} sec'
            )

            create_event(
                facility=EventLog.FacilityChoices.IMPORTRUNS,
                severity=EventLog.SeverityChoices.ERR,
                msg=event_msg,
                job_task_execution=job_task_execution,
            )

            raise

    return wrapper


def with_run_events(gen_func):
    @wraps(gen_func)
    def wrapper(self, *args, **kwargs):
        for run_source_url, error in gen_func(self, *args, **kwargs):
            if error is None:
                create_event(
                    facility=EventLog.FacilityChoices.IMPORTRUNS,
                    severity=EventLog.SeverityChoices.INFO,
                    msg=f'discovered run {run_source_url}',
                    job_task_execution=self.job_task_execution,
                )
            else:
                severity = (
                    EventLog.SeverityChoices.ERR
                    if isinstance(error, URLFetchError)
                    else EventLog.SeverityChoices.WARNING
                )
                # Users are given only a safe message, so write the details to the server
                # error log
                if isinstance(error, URLFetchError) or not isinstance(error, BublikError):
                    logger.error(
                        f'failed to look for runs at {run_source_url}',
                        exc_info=error,
                    )
                error_data = get_safe_error_message(error)
                create_event(
                    facility=EventLog.FacilityChoices.IMPORTRUNS,
                    severity=severity,
                    msg=f'no import is started for {run_source_url} -- Error: {error_data}',
                    job_task_execution=self.job_task_execution,
                )
            yield run_source_url, error

    return wrapper


class HTTPDirectoryTraverser:
    def __init__(self, url, job_id):
        super().__init__()
        self.url = url
        self.job_task_execution = get_import_job_task(job_id)

    def __find_runs(self, url):
        html = fetch_url(url, quiet_404=True)

        ast = BeautifulSoup(markup=html, features='html.parser')
        if ast.find(
            lambda t: (
                t.name == 'a' and t.string and t.string.strip().lower() == 'trc_compromised.js'
            ),
        ):
            raise RunCompromisedError

        # If the server fails to tell whether it is a run, report that, as the run would
        # be silently skipped otherwise, and look for runs in the subdirectories anyway
        try:
            is_run = check_run_file('meta_data.json', url)
        except URLFetchError as e:
            is_run = False
            yield url, e

        if is_run:
            yield url, None
            return

        # NOTE: the parser relies on links to directories ending with a slash "/"
        for node in ast.find_all(
            lambda t: (
                t.name == 'a'
                and hasattr(t, 'href')
                and not re.match(r'(\./)?\.\./?', t['href'])
                and t['href'].endswith('/')
            ),
        ):
            a_href = node['href'].strip()
            url_next = urljoin(url + '/', a_href)

            try:
                yield from self.__find_runs(url_next)
            except Exception as e:
                yield url_next, e

    @with_run_events
    def find_runs(self):
        yield from self.__find_runs(self.url)


class S3PrefixTraverser:
    """Discovers runs under an ``s3://`` prefix of an S3 logs base.

    A prefix holding ``meta_data.json`` is a run; otherwise every sub-prefix
    is searched, the way HTTPDirectoryTraverser follows directory links.
    """

    def __init__(self, url, job_id, project_id=None):
        self.url = url
        self.storage = s3_storage_for_url(url, project_id)
        self.job_task_execution = get_import_job_task(job_id)

    def __find_runs(self, url):
        target = self.storage.target
        prefix = self.storage.key(url)
        if s3.object_exists(prefix + 'trc_compromised.js', target=target):
            raise RunCompromisedError

        if s3.object_exists(prefix + 'meta_data.json', target=target):
            yield url, None
            return

        for sub_prefix in s3.list_prefixes(prefix, target=target):
            url_next = self.storage.url(sub_prefix)
            try:
                yield from self.__find_runs(url_next)
            except Exception as e:
                yield url_next, e

    @with_run_events
    def find_runs(self):
        yield from self.__find_runs(self.url)


class LocalDirectoryTraverser:
    """Discovers runs under a ``file://`` directory of a local logs base.

    A directory holding ``meta_data.json`` is a run; otherwise every
    sub-directory is searched, as the other traversers do.
    """

    def __init__(self, url, job_id, project_id=None):
        self.url = url
        self.storage = local_storage_for_url(url, project_id)
        self.job_task_execution = get_import_job_task(job_id)

    def __find_runs(self, url, path):
        if os.path.isfile(os.path.join(path, 'trc_compromised.js')):
            raise RunCompromisedError

        if os.path.isfile(os.path.join(path, 'meta_data.json')):
            yield url, None
            return

        for entry in sorted(os.scandir(path), key=lambda entry: entry.name):
            if not entry.is_dir(follow_symlinks=False) or entry.name.startswith('.'):
                continue
            # The URL is extended as it was given, not made anew from the
            # path: the import matches it against the logs base URI as a
            # string, and the two may spell the same directory differently.
            url_next = f'{url}{quote(entry.name, safe=":")}/'
            try:
                yield from self.__find_runs(url_next, entry.path)
            except Exception as e:
                yield url_next, e

    @with_run_events
    def find_runs(self):
        url = self.url if self.url.endswith('/') else self.url + '/'
        yield from self.__find_runs(url, self.storage.path_of(self.url))


def traverser_for(url: str, job_id: int, project_name: str | None = None):
    """The traverser discovering the runs under ``url``, chosen by scheme."""
    if url_scheme(url) in ('http', 'https'):
        return HTTPDirectoryTraverser(url, job_id)
    if is_s3_url(url) or is_local_url(url):
        project_id = (
            Project.objects.get(name=project_name).id if project_name is not None else None
        )
        if is_s3_url(url):
            return S3PrefixTraverser(url, job_id, project_id)
        return LocalDirectoryTraverser(url, job_id, project_id)
    raise unsupported_source_error(url)


@with_path_processing_events
def schedule_runs(
    request: Request,
    requesting_host: str,
    job_id: int,
    **importruns_params,
):
    tasks_data = []
    spear = traverser_for(
        importruns_params.pop('url'),
        job_id,
        importruns_params.get('project_name'),
    )

    for run_source_url, error in spear.find_runs():
        if error is not None:
            tasks_data.append(
                {
                    'run_source_url': run_source_url,
                    'celery_task_id': None,
                    'flower': None,
                    'import_log': None,
                },
            )
            continue

        task_id = tasks.importruns.delay(
            requesting_host,
            job_id,
            run_source_url,
            **importruns_params,
        )
        if indicate_collision(str(task_id), run_source_url):
            task_id = tasks.importruns.delay(
                requesting_host,
                job_id,
                run_source_url,
                **importruns_params,
            )
        tasks_data.append(
            {
                'run_source_url': run_source_url,
                'celery_task_id': str(task_id),
                'flower': build_absolute_uri(request, f'flower/task/{task_id}'),
                'import_log': build_absolute_uri(request, f'importlog/{task_id}'),
            },
        )

    return tasks_data
