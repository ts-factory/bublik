# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from collections import defaultdict
import os.path
import re
from urllib.parse import urlparse

from django.shortcuts import get_object_or_404

from bublik.core.config.services import ConfigServices
from bublik.core.run.tests_organization import get_run_root
from bublik.data import models
from bublik.data.models import GlobalConfigs


NUMBER_PATTERN = re.compile(r'[0-9]+')
COMMIT_HASH_PATTERN = re.compile(r'[0-9a-fA-F]{7,40}')


def get_last_logs_by_results(results):
    """
    Prepare the meta results of the last logs of results as following:
    {result_id: log, }. Results with no log are left out.
    """

    log_metas = (
        models.MetaResult.objects.filter(result__in=results, meta__type='log')
        .select_related('meta', 'reference')
        .order_by('id')
    )
    return {log.result_id: log for log in log_metas}


def build_source_link(log, project_id):
    """
    Returns run's source link by the meta result of its log.
    """

    try:
        if not log or not log.reference:
            return None

        references_logs_bases = ConfigServices.getattr_from_global(
            GlobalConfigs.REFERENCES.name,
            'LOGS_BASES',
            project_id,
        )
        log_base = next(
            (
                ref_lb['uri'][-1]
                for ref_lb in references_logs_bases
                if ref_lb['name'] == log.reference.name and ref_lb['uri']
            ),
            log.reference.uri,
        )
        source_tail = log.meta.value
        if log_base.endswith('/') or source_tail.startswith('/'):
            return f'{log_base.rstrip("/")}/{source_tail.lstrip("/")}'
        return log_base + source_tail

    except Exception:
        # TODO: Should be writen to a runtime debug logger
        return None


def get_logs_by_runs(runs):
    """
    Prepare the meta results of run logs as following: {run_id: log, }.
    A run with no log is left out or has None.
    """

    logs = get_last_logs_by_results(runs)

    runs_without_logs = [run for run in runs if run.id not in logs]
    if runs_without_logs:
        # Backward compatibility for bug 11190.
        main_packages = defaultdict(list)
        for run_id, package_id in models.TestIterationResult.objects.filter(
            test_run__in=runs_without_logs,
            parent_package__isnull=True,
        ).values_list('test_run_id', 'id'):
            main_packages[run_id].append(package_id)
        # The main package is known only if it is the only one
        main_packages = {
            run_id: package_ids[0]
            for run_id, package_ids in main_packages.items()
            if len(package_ids) == 1
        }
        packages_logs = get_last_logs_by_results(list(main_packages.values()))
        for run_id, package_id in main_packages.items():
            logs[run_id] = packages_logs.get(package_id)

    return logs


def get_sources_by_runs(runs):
    """
    Prepare run source links as following: {run_id: link, }.
    A run with no source has None, as do all runs if their logs fail to be got.
    """

    try:
        logs = get_logs_by_runs(runs)
    except Exception:
        # TODO: Should be writen to a runtime debug logger
        logs = {}

    return {run.id: build_source_link(logs.get(run.id), run.project_id) for run in runs}


def get_sources(result, source=None):
    """
    Param @result can be either TestIterationResult object or ID
    of a run itself or any test result.

    Returns run's source link.
    """

    run = get_run_root(result)
    if not run:
        return None
    return get_sources_by_runs([run])[run.id]


def get_result_log(result):
    """
    Returns result source link to log.

    Param @result can be either TestIterationResult object or ID
    of a run itself or any test result.
    """

    try:
        run_source_link = get_sources(result)
        if not run_source_link:
            return None

        if not isinstance(result, models.TestIterationResult):
            result = get_object_or_404(models.TestIterationResult, id=result)

        if not result.test_run:
            # The root TIR's link is a link to all logs of its run
            html_tail = 'html/node_1_0.html'
        else:
            html_tail = f'html/node_id{result.exec_seqno!s}.html'

        return os.path.join(run_source_link, html_tail)

    except Exception:
        # TODO: Should be writen to a runtime debug logger
        return None


def get_trc_brief(result):
    """
    Returns result source link to trc-brief.
    """

    # bublik.core.log imports bublik.core.run.stats, which imports this module.
    from bublik.core.log.s3_logs import browser_url  # noqa: PLC0415

    try:
        run_source_link = get_sources(result)
        if not run_source_link:
            return None
        return browser_url(os.path.join(run_source_link, 'trc-brief.html'))
    except Exception:
        # TODO: Should be writen to a runtime debug logger
        return None


def is_http_url(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    return parsed.scheme in {'http', 'https'} and bool(parsed.netloc)


def shorten_url(url):
    """
    Return '#<number>' for a URL ending with a number,
    the 7-character prefix for a URL ending with a commit hash,
    and the URL itself otherwise.
    """
    last_segment = urlparse(url).path.rstrip('/').rsplit('/', 1)[-1]
    if NUMBER_PATTERN.fullmatch(last_segment):
        return f'#{last_segment}'
    if COMMIT_HASH_PATTERN.fullmatch(last_segment):
        return last_segment[:7]
    return url
