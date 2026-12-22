# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

"""
Management command: force_import_gradually
Usage: python manage.py force_import_gradually [-i <id> ...] [-f <date>]
       [-t <date>] [--imported-from <datetime>] [--imported-to <datetime>]
       [-c <criterion> ...] [--done-after <datetime>] [--max-running <n>]
       [--hours <start>-<end>] [--poll <seconds>] [--task-timeout <hours>]
       [--dry-run]

Force imports runs from their logs, gradually, so that other imports are not
held up: no more than --max-running imports of the runs run at a time, and the
next one is scheduled only when no other task waits in the Celery queue or in a
worker, and a worker process is free. An import not started or not finished
in --task-timeout is revoked, so that it frees its worker process for the next
one. Each run is imported by its ID into the project it belongs to, whatever
project and key metas its meta_data.json has, but its import fails if the key
metas are those of another run. The runs with no logs source found and those
whose logs are gone from their source are left out beforehand, as their imports
would fail. A run whose import is already waiting or running is skipped.

The runs are selected by IDs and dates, unfinished runs never being selected:
-f and -t select runs by their own dates, while --imported-from and
--imported-to select them by the time of their last successful import, which
tells what version of Bublik imported them: runs whose imports are not known
are not selected by these, and are reported, so that they can be selected by
IDs. With --done-after, runs imported successfully since then are skipped, so
that the command can be stopped and run again to go on.
With criteria (-c), only the runs meeting all of them are selected.

The command runs until all the imports are finished, which may take days, so it
is to be run in a terminal multiplexer such as tmux.
"""

from __future__ import annotations

from collections import Counter
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone
from django.utils.termcolors import make_style

from bublik.core.argparse import (
    parser_type_date,
    parser_type_datetime,
    parser_type_hours,
)
from bublik.core.importruns.force_import import (
    RUN_CRITERIA,
    GradualForceImport,
    check_logs,
    last_import_times,
)
from bublik.data.models import TestIterationResult


SEPARATOR = '=' * 57

# Django gives no blue style
BLUE = make_style(fg='blue')


class Command(BaseCommand):
    help = 'Force import runs gradually, so that other imports are not held up'

    def add_arguments(self, parser):
        parser.add_argument(
            '-i',
            '--id',
            type=int,
            action='append',
            default=[],
            metavar='run_id',
            help='Run ID to force import (repeatable: -i 1 -i 2).',
        )
        parser.add_argument(
            '-f',
            '--from',
            type=parser_type_date,
            help='Select runs with start date >= this date (YYYY.MM.DD).',
        )
        parser.add_argument(
            '-t',
            '--to',
            type=parser_type_date,
            help='Select runs with finish date <= this date (YYYY.MM.DD).',
        )
        parser.add_argument(
            '--imported-from',
            type=parser_type_datetime,
            metavar='datetime',
            help=(
                'Select runs last imported successfully at this moment or later '
                '(YYYY-MM-DD HH:MM in UTC, or with an offset, e.g. +03:00).'
            ),
        )
        parser.add_argument(
            '--imported-to',
            type=parser_type_datetime,
            metavar='datetime',
            help=(
                'Select runs last imported successfully before this moment '
                '(YYYY-MM-DD HH:MM in UTC, or with an offset, e.g. +03:00).'
            ),
        )
        parser.add_argument(
            '-c',
            '--criterion',
            action='append',
            default=[],
            choices=sorted(RUN_CRITERIA),
            help=(
                'Select only runs meeting this criterion (repeatable). '
                + ' '.join(
                    f'{name}: {criterion.help}'
                    for name, criterion in sorted(RUN_CRITERIA.items())
                )
            ),
        )
        parser.add_argument(
            '--done-after',
            type=parser_type_datetime,
            metavar='datetime',
            help=(
                'Skip runs imported successfully since this moment (YYYY-MM-DD HH:MM '
                'in UTC, or with an offset, e.g. +03:00), '
                'e.g. since the previous start of the command.'
            ),
        )
        parser.add_argument(
            '--max-running',
            type=int,
            default=2,
            metavar='n',
            help=(
                'The most imports of the runs running at a time (default: 2). '
                'It is lowered to leave other imports at least one Celery worker process.'
            ),
        )
        parser.add_argument(
            '--hours',
            type=parser_type_hours,
            metavar='start-end',
            help=(
                'Schedule imports only in these hours of the day in UTC, '
                'the end excluded (e.g. 19-4).'
            ),
        )
        parser.add_argument(
            '--poll',
            type=float,
            default=30,
            metavar='seconds',
            help='Seconds between checks of the imports and the queue (default: 30).',
        )
        parser.add_argument(
            '--task-timeout',
            type=float,
            default=3,
            metavar='hours',
            help=(
                'Hours an import may wait to be started or run before it is revoked '
                '(default: 3).'
            ),
        )
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help=(
                'Only report the runs that would be force imported, with counts of how '
                'they are selected and per project, the runs with no import known and '
                'those with no logs source or logs found.'
            ),
        )

    def check_options(self, options):
        if not any(
            options[name] for name in ('id', 'from', 'to', 'imported_from', 'imported_to')
        ):
            msg = 'Specify at least one of: -i, -f, -t, --imported-from, --imported-to.'
            raise CommandError(msg)
        if (
            options['imported_from']
            and options['imported_to']
            and options['imported_from'] >= options['imported_to']
        ):
            msg = '--imported-from must be earlier than --imported-to.'
            raise CommandError(msg)
        if options['max_running'] < 1:
            msg = '--max-running must be at least 1.'
            raise CommandError(msg)
        if options['poll'] <= 0:
            msg = '--poll must be positive.'
            raise CommandError(msg)
        if options['task_timeout'] <= 0:
            msg = '--task-timeout must be positive.'
            raise CommandError(msg)

    def handle(self, *args, **options):
        self.check_options(options)
        run_ids = options['id']
        run_from = options['from']
        run_to = options['to']

        runs_query = Q(test_run=None, finish__isnull=False)
        if run_ids:
            runs_query &= Q(id__in=run_ids)
        if run_from:
            runs_query &= Q(start__date__gte=run_from)
        if run_to:
            runs_query &= Q(finish__date__lte=run_to)

        runs = TestIterationResult.objects.filter(runs_query)
        total = runs.count()
        stats = {'Finished runs selected by IDs and dates': total}
        for name in options['criterion']:
            runs = RUN_CRITERIA[name].filter(runs)

        # The criteria may be costly, so the runs meeting them are got once
        selected = list(runs.order_by('id').values_list('id', flat=True))
        if options['criterion']:
            stats['Not meeting the criteria'] = total - len(selected)

        imported_from = options['imported_from']
        imported_to = options['imported_to']
        done_after = options['done_after']
        imported = (
            last_import_times(selected) if imported_from or imported_to or done_after else {}
        )

        unknown = []
        if imported_from or imported_to:
            unknown = [run_id for run_id in selected if run_id not in imported]
            in_time = [
                run_id
                for run_id in selected
                if run_id in imported
                and (not imported_from or imported[run_id] >= imported_from)
                and (not imported_to or imported[run_id] < imported_to)
            ]
            stats['With no import known'] = len(unknown)
            stats['Last imported out of the given time'] = (
                len(selected) - len(unknown) - len(in_time)
            )
            selected = in_time

        done = set()
        if done_after:
            done = {
                run_id
                for run_id in selected
                if run_id in imported and imported[run_id] >= done_after
            }
            selected = [run_id for run_id in selected if run_id not in done]
            stats['Imported since --done-after'] = len(done)

        if run_ids:
            missing = set(run_ids) - set(selected) - done
            if missing:
                self.stdout.write(
                    self.style.WARNING(
                        f'Runs not found, unfinished, not meeting the criteria, '
                        f'with no import known or last imported out of the given time: '
                        f'{sorted(missing)}',
                    ),
                )
        if done:
            self.stdout.write(f'Skipped as imported since {options["done_after"]}: {len(done)}')

        logs = self.check_logs(selected, stats)
        selected = logs.to_import
        if unknown:
            self.stdout.write(
                self.style.WARNING(
                    f'Runs not selected as their imports are not known: {len(unknown)} '
                    '(listed by --dry-run, they can be selected by IDs '
                    'without --imported-from and --imported-to)',
                ),
            )

        self.stdout.write(f'Runs to force import: {len(selected)}')

        if options['dry_run']:
            self.write_dry_run_summary(selected, unknown, logs, stats)
            return
        self.write_runs_without_logs(logs)
        if not selected:
            return

        force_import = GradualForceImport(
            selected,
            max_running=options['max_running'],
            hours=options['hours'],
            poll_interval=options['poll'],
            task_timeout=timedelta(hours=options['task_timeout']),
            notify=self.notify,
        )
        try:
            report = force_import.run()
        except KeyboardInterrupt:
            report = force_import.report
            self.stdout.write(self.style.WARNING('\nInterrupted.'))
        except Exception:
            # The imports scheduled go on, so what is known of them is reported
            self.write_summary(force_import.report)
            raise

        self.write_summary(report)

    def notify(self, message, outcome=None):
        styles = {
            'success': self.style.SUCCESS,
            'error': self.style.ERROR,
            'warning': self.style.WARNING,
        }
        # The time is in UTC, as --done-after and --hours are
        separator = '' if message.startswith('[') else ' '
        message = f'[{timezone.now():%Y-%m-%d %H:%M:%S}]{separator}{message}'
        self.stdout.write(styles[outcome](message) if outcome else message)

    def check_logs(self, selected, stats):
        if selected:
            self.stdout.write(f'Checking the logs of {len(selected)} runs at their sources...')
        logs = check_logs(selected)
        stats['No logs source found'] = len(logs.no_source)
        stats['Logs not found at their source'] = len(logs.no_logs)
        stats['Logs not checked (imported anyway)'] = len(logs.not_checked)
        return logs

    def write_runs(self, label, run_ids, style=None):
        """Write the runs with their number, if there are any."""
        if run_ids:
            self.stdout.write(f'\n{label}: {len(run_ids)}')
            self.stdout.write(self.styled(f'\t{run_ids}', style))

    def write_counts(self, rows):
        """Write a table of (label, count, style) rows."""
        self.stdout.write(SEPARATOR)
        self.stdout.write('Counts:')
        col_w = max(len(label) for label, _, _ in rows)
        for label, count, style in rows:
            self.stdout.write(self.styled(f'\t{label:<{col_w}}  {count}', style))
        self.stdout.write(SEPARATOR)

    def styled(self, text, style):
        if not style:
            return text
        if style == 'BLUE':
            # Colored only if the other styles are, e.g. not with --no-color
            return BLUE(text) if self.style.SUCCESS(text) != text else text
        return getattr(self.style, style)(text)

    def write_runs_without_logs(self, logs):
        self.write_runs('No logs source found (not selected)', logs.no_source, 'ERROR')
        self.write_runs(
            'Logs not found at their source (not selected)', logs.no_logs, 'WARNING'
        )
        self.write_runs('Logs not checked (imported anyway)', logs.not_checked, 'WARNING')

    def write_dry_run_summary(self, selected, unknown, logs, stats):
        projects = Counter(
            TestIterationResult.objects.filter(id__in=selected).values_list(
                'project__name',
                flat=True,
            ),
        )

        self.stdout.write(SEPARATOR)
        self.stdout.write('Force import summary (dry run, nothing is scheduled):')
        self.write_runs('Runs to force import', selected)
        self.write_runs_without_logs(logs)
        self.write_runs('With no import known (not selected)', unknown, 'WARNING')

        rows = [
            *((label, count, None) for label, count in stats.items()),
            ('To force import', len(selected), 'SUCCESS'),
            *(
                (f'  of them in project {name or "(none)"}', count, None)
                for name, count in sorted(projects.items(), key=lambda p: str(p[0]))
            ),
        ]
        self.write_counts(rows)

    def write_summary(self, report):
        imported = ('Imported', report.succeeded, 'SUCCESS')
        rows = [
            ('Failed', report.failed, 'ERROR'),
            ('Revoked', report.revoked, 'WARNING'),
            ('Skipped (no logs source found)', report.no_source, 'ERROR'),
            ('Skipped (import already in progress)', report.in_progress, None),
            ('In progress', report.running, 'BLUE'),
            ('Not scheduled (interrupted)', report.not_scheduled, None),
        ]

        self.stdout.write(SEPARATOR)
        self.stdout.write('Force import summary:')
        # The runs imported are only counted, as there are most of them
        for label, run_ids, style in rows:
            self.write_runs(label, run_ids, style)
        self.write_counts(
            [
                (label, len(run_ids), style)
                for label, run_ids, style in [imported, *rows]
                if run_ids or label == imported[0]
            ],
        )
