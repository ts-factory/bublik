# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import datetime
from io import StringIO
import re
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from bublik.core.importruns.force_import import ForceImportReport, LogsCheck
from bublik.data.models import EventLog, TestIterationResult
from bublik.interfaces.management.commands import force_import_gradually
from bublik.tests.fake_generator import gen_test_iteration_result_simple


class ForceImportCommandSelectionTest(TestCase):
    """What runs the command selects to force import."""

    def setUp(self):
        # Imported in January, in March, and with no import known
        self.january, self.march, self.unknown = (
            gen_test_iteration_result_simple('2026.01.01').id for _ in range(3)
        )
        self.add_import(self.january, '2026-01-10')
        self.add_import(self.march, '2026-03-10')

    def add_import(self, run_id, date):
        event = EventLog.objects.create(
            facility=EventLog.FacilityChoices.IMPORTRUNS,
            severity=EventLog.SeverityChoices.INFO,
            msg=f'successful import https://logs.example.com/ -- run_id={run_id} -- runtime: 1',
        )
        EventLog.objects.filter(id=event.id).update(
            timestamp=timezone.make_aware(datetime.fromisoformat(date)),
        )

    def select(self, *args, no_logs=(), not_checked=(), stdout=None):
        """
        Run the command, the logs of the runs being found but those of no_logs,
        and those of not_checked not being checked.
        """

        def check_logs(run_ids):
            return LogsCheck(
                to_import=[run_id for run_id in run_ids if run_id not in no_logs],
                no_source=[],
                no_logs=[run_id for run_id in run_ids if run_id in no_logs],
                not_checked=[run_id for run_id in run_ids if run_id in not_checked],
            )

        logs = mock.patch.object(force_import_gradually, 'check_logs', side_effect=check_logs)
        gradual = mock.patch.object(force_import_gradually, 'GradualForceImport')
        with logs, gradual as force_import:
            force_import.return_value.run.return_value = ForceImportReport()
            call_command('force_import_gradually', *args, stdout=stdout or StringIO())
        return force_import.call_args.args[0] if force_import.called else []

    def test_runs_are_selected_by_ids(self):
        assert self.select('-i', str(self.march), '-i', str(self.unknown)) == [
            self.march,
            self.unknown,
        ]

    def test_unfinished_run_is_not_selected(self):
        TestIterationResult.objects.filter(id=self.march).update(finish=None)
        assert self.select('-f', '2026.01.01') == [self.january, self.unknown]

    def test_imported_from_includes_its_moment(self):
        assert self.select('--imported-from', '2026-03-10 00:00') == [self.march]
        assert self.select('--imported-from', '2026-03-10 00:01') == []

    def test_imported_to_excludes_its_moment(self):
        assert self.select('--imported-to', '2026-03-10 00:00') == [self.january]
        assert self.select('--imported-to', '2026-03-10 00:01') == [self.january, self.march]

    def test_runs_imported_since_done_after_are_skipped(self):
        assert self.select('-f', '2026.01.01', '--done-after', '2026-02-01 00:00') == [
            self.january,
            self.unknown,
        ]

    def test_run_has_to_meet_both_the_criterion_and_the_import_time(self):
        criterion = mock.Mock()
        criterion.filter.side_effect = lambda runs: runs.exclude(id=self.unknown)
        with mock.patch.dict(force_import_gradually.RUN_CRITERIA, {'some': criterion}):
            assert self.select('-f', '2026.01.01', '-c', 'some') == [self.january, self.march]
            assert self.select('--imported-to', '2026-02-01 00:00', '-c', 'some') == [
                self.january,
            ]

    def test_nothing_is_scheduled_by_dry_run(self):
        assert self.select('-f', '2026.01.01', '--dry-run') == []

    def test_runs_whose_logs_are_gone_are_not_selected(self):
        stdout = StringIO()
        assert self.select('-f', '2026.01.01', no_logs=[self.march], stdout=stdout) == [
            self.january,
            self.unknown,
        ]
        assert f'Logs not found at their source (not selected): 1\n\t[{self.march}]' in (
            stdout.getvalue()
        )

    def test_runs_whose_logs_are_gone_are_counted_by_dry_run(self):
        stdout = StringIO()
        self.select('-f', '2026.01.01', '--dry-run', no_logs=[self.march], stdout=stdout)

        assert re.search(r'Logs not found at their source\s+1\n', stdout.getvalue())
        assert re.search(r'To force import\s+2\n', stdout.getvalue())

    def test_runs_whose_logs_are_not_checked_are_selected_and_counted(self):
        stdout = StringIO()
        assert self.select('-f', '2026.01.01', not_checked=[self.march], stdout=stdout) == [
            self.january,
            self.march,
            self.unknown,
        ]
        assert f'Logs not checked (imported anyway): 1\n\t[{self.march}]' in stdout.getvalue()

        stdout = StringIO()
        self.select('-f', '2026.01.01', '--dry-run', not_checked=[self.march], stdout=stdout)

        assert re.search(r'Logs not checked \(imported anyway\)\s+1\n', stdout.getvalue())
        assert re.search(r'To force import\s+3\n', stdout.getvalue())
