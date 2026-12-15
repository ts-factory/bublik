# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from bublik.core.logging import compress_old_local_logs


class Command(BaseCommand):
    help = (
        'Compress with gzip the logs of import and other tasks that have not been '
        'modified for more than the passed number of days. Compressed logs stay '
        'available in Bublik as before.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--older-than-days',
            type=int,
            default=30,
            help='Compress the logs not modified for more than this many days (default: 30)',
        )

    def handle(self, *args, **options):
        older_than_days = options['older_than_days']
        if older_than_days < 1:
            msg = '--older-than-days must be a positive number.'
            raise CommandError(msg)

        logdir = settings.MANAGEMENT_COMMANDS_LOG
        if not os.path.isdir(logdir):
            msg = f'The logs directory {logdir} does not exist.'
            raise CommandError(msg)

        compressed, size_before, size_after, errors = compress_old_local_logs(
            older_than_days,
            logdir,
        )

        self.stdout.write(
            self.style.SUCCESS(
                f'Logs compression completed: compressed={compressed}, '
                f'size_before={size_before} bytes, size_after={size_after} bytes',
            ),
        )

        if errors:
            for error in errors:
                self.stderr.write(error)
            msg = f'Logs failed to be compressed and left as is: {len(errors)}.'
            raise CommandError(msg)
