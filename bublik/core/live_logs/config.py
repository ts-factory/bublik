# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""The ``LIVE_LOGS_*`` settings, with their defaults."""

from __future__ import annotations

import os

from django.conf import settings


GIB = 1024**3
MIB = 1024**2

DEFAULTS = {
    'LIVE_LOGS_ENABLED': False,
    # LIVE_LOGS_DIR: <BASE_DIR>/live-logs, see spool_root().
    'LIVE_LOGS_MAX_RUN_SIZE': 4 * GIB,
    # 0: no cap.
    'LIVE_LOGS_MAX_TOTAL_SIZE': 0,
    'LIVE_LOGS_MIN_FREE': 2 * GIB,
    'LIVE_LOGS_CHUNK_MAX': 64 * MIB,
    'LIVE_LOGS_INTERVAL': 3,
    'LIVE_LOGS_CACHE_TTL': 3600,
    'LIVE_LOGS_STALE_AFTER': 12 * 3600,
    'LIVE_LOGS_RETENTION': 7 * 24 * 3600,
    'LIVE_LOGS_GENERATION_TIMEOUT': 600,
    # How many log pages of live runs are made at once, and for how many
    # requests the newest rows of tests, over all runs; 0: no limit
    # (bublik.core.live_logs.slots).
    'LIVE_LOGS_PAGE_SLOTS': 2,
    'LIVE_LOGS_TAIL_SLOTS': 2,
    # Agents' messages reach the log up to about a second after the test
    # they belong to has ended; a test counts as complete this long after.
    'LIVE_LOGS_GRACE': 3,
    # background: a Celery task imports uploads after they are answered;
    # inline: an upload imports its bytes before it answers.
    'LIVE_LOGS_IMPORT': 'background',
    # The Celery queue of those tasks; '': Celery's default queue.
    'LIVE_LOGS_IMPORT_QUEUE': '',
    # The most bytes of the log one import transaction takes.
    'LIVE_LOGS_IMPORT_BATCH': 16 * MIB,
    # Seconds a queued import waits before it starts: the uploads of the run
    # that come meanwhile go into the same import.
    'LIVE_LOGS_IMPORT_DELAY': 5,
    # What that delay grows to while the workers do not keep up
    # (bublik.core.live_logs.pace); no more than it: it never grows.
    'LIVE_LOGS_IMPORT_DELAY_MAX': 30,
    # Where the bytes of the logs are kept (bublik.core.live_logs.store):
    # local, in the run's directory under LIVE_LOGS_DIR, or s3, in the
    # bucket below of the S3 storage at S3_ENDPOINT_URL.
    'LIVE_LOGS_STORAGE': 'local',
    'LIVE_LOGS_S3_BUCKET': 'bublik-live-logs',
    # Keys are <prefix>/<run path>/<store ID>/<offset>.gz; '': no prefix.
    'LIVE_LOGS_S3_PREFIX': '',
    # The S3 URL engine hosts can reach, to upload chunks straight to the
    # bucket with URLs Bublik signs for them; '': they upload through Bublik.
    'LIVE_LOGS_S3_UPLOAD_ENDPOINT': '',
    # How long such a URL is good for, in seconds.
    'LIVE_LOGS_S3_UPLOAD_EXPIRY': 300,
    # Decompressed chunks a process keeps for reading again, in bytes.
    'LIVE_LOGS_CHUNK_CACHE': 64 * MIB,
}


def setting(name: str):
    return getattr(settings, name, DEFAULTS[name])


def enabled() -> bool:
    return bool(setting('LIVE_LOGS_ENABLED'))


def spool_root() -> str:
    return getattr(settings, 'LIVE_LOGS_DIR', None) or os.path.join(
        settings.BASE_DIR,
        'live-logs',
    )


def int_setting(name: str) -> int:
    return int(setting(name))
