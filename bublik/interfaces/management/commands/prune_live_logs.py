# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.core.management.base import BaseCommand

from bublik.core.live_logs.config import spool_root
from bublik.core.live_logs.sweep import sweep


class Command(BaseCommand):
    help = (
        'Sweep the live logs spool (LIVE_LOGS_DIR): delete the spools of runs whose '
        'final logs are imported, mark runs with no upload for LIVE_LOGS_STALE_AFTER '
        'seconds interrupted, delete the spools of runs over for LIVE_LOGS_RETENTION '
        'seconds, drop splits and pages unused for LIVE_LOGS_CACHE_TTL seconds, and '
        'queue the import of uploads whose import task was lost. '
        'Requests already do this in the background every few minutes; this is for cron.'
    )

    def handle(self, *args, **options):
        report = sweep()
        self.stdout.write(
            f'{spool_root()}: {report.handed_over} handed over, {report.abandoned} '
            f'abandoned, {report.expired} expired, caches of {report.caches} dropped, '
            f'imports of {report.woken} queued again',
        )
