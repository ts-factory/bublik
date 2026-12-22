# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

import os.path
import re
from urllib.parse import urlparse

from django.shortcuts import get_object_or_404

from bublik.core.config.services import ConfigServices
from bublik.core.queries import get_or_none
from bublik.data import models
from bublik.data.models import GlobalConfigs


NUMBER_PATTERN = re.compile(r'[0-9]+')
COMMIT_HASH_PATTERN = re.compile(r'[0-9a-fA-F]{7,40}')


def find_sources(result):
    """
    Param @result can be either TestIterationResult object or ID
    of a run itself or any test result.

    Returns run's source link, or None if there is no such run or it has none.
    Errors, e.g. a lost database connection, are raised.
    """

    if not isinstance(result, models.TestIterationResult):
        result = (
            models.TestIterationResult.objects.select_related('test_run')
            .filter(id=result)
            .first()
        )
        if result is None:
            return None
    run = result.test_run or result

    log = run.meta_results.filter(meta__type='log').order_by('id').last()

    if not log:
        # Backward compatibility for bug 11190.
        main_package = get_or_none(
            models.TestIterationResult.objects,
            test_run=run,
            parent_package__isnull=True,
        )
        if main_package:
            log = main_package.meta_results.filter(meta__type='log').order_by('id').last()

    if log and log.reference:
        project_id = run.project.id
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

    return None


def get_sources(result, source=None):
    """
    Returns run's source link, as find_sources() does, but takes errors for
    no source found.
    """

    try:
        return find_sources(result)
    except Exception:
        # TODO: Should be writen to a runtime debug logger
        return None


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

    try:
        run_source_link = get_sources(result)
        if not run_source_link:
            return None
        return os.path.join(run_source_link, 'trc-brief.html')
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
