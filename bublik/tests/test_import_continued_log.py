# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import logging
import os
import tempfile
from unittest import mock

from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from bublik.core import logging as task_logging
from bublik.core.importruns.source import execution
from bublik.core.importruns.stats import collect_import_stats, current_stats
from bublik.core.run.classification import ClassificationService
from bublik.data import models
from bublik.tests import classification_data as data


SECOND_IMPORT = 2
THIRD_IMPORT = 3


def record(msg, level=logging.INFO, incremental=False):
    item = logging.makeLogRecord({'msg': msg, 'levelno': level})
    if incremental:
        item.incremental = True
    return item


class Target:
    """A handler that keeps what it is given."""

    logpath = '/tmp/task'

    def __init__(self):
        self.messages = []

    def handle(self, item):
        self.messages.append(item.msg)

    def close(self):
        pass


class ContinuedImportLogHandlerTest(SimpleTestCase):
    """The log of an import that continues an earlier one."""

    def setUp(self):
        self.target = Target()
        self.handler = task_logging.ContinuedImportLogHandler(self.target)
        for item in (
            record('incremental import 2 is started', incremental=True),
            record('downloading run logs'),
            record('plan is missing', level=logging.WARNING),
        ):
            self.handler.emit(item)

    def test_records_are_held_back(self):
        assert self.target.messages == []

    def test_import_of_incomplete_run_logs_its_lines_and_warnings(self):
        self.handler.settle(final=False)
        self.handler.emit(record('run id is 1'))
        self.handler.emit(record('incremental import 2 is completed', incremental=True))
        assert self.target.messages == [
            'incremental import 2 is started',
            'plan is missing',
            'incremental import 2 is completed',
        ]

    def test_import_of_complete_run_logs_in_full(self):
        self.handler.settle(final=True)
        self.handler.emit(record('run id is 1'))
        assert self.target.messages == [
            'downloading run logs',
            'plan is missing',
            'run id is 1',
        ]

    def test_first_settling_counts(self):
        self.handler.settle(final=True)
        self.handler.settle(final=False)
        self.handler.emit(record('run id is 1'))
        assert 'run id is 1' in self.target.messages


class ContinueTaskLogTest(SimpleTestCase):
    """One file holds the logs of all imports of a run."""

    def setUp(self):
        logs = tempfile.TemporaryDirectory()
        self.addCleanup(logs.cleanup)
        mock.patch.object(task_logging.settings, 'MANAGEMENT_COMMANDS_LOG', logs.name).start()
        self.addCleanup(mock.patch.stopall)
        self.folder = os.path.join(logs.name, 'runs_2026.12.10')
        os.makedirs(self.folder)

    def _log(self, name, *messages):
        with open(os.path.join(self.folder, name), 'w') as f:
            f.writelines(f'{{"message": "{message}"}}\n' for message in messages)

    def _continue(self, task_id, continued_task):
        number = task_logging.continue_task_log(task_id, continued_task)
        self.addCleanup(task_logging.get_task_logger(task_id).handlers[0].close)
        return number

    def test_log_is_renamed_after_the_task(self):
        self._log('first', 'run id is 1')
        assert self._continue('second', 'first') == SECOND_IMPORT
        assert os.listdir(self.folder) == ['second']

    def test_imports_are_numbered_on(self):
        self._log('third', 'incremental import 2 (task second) is started')
        assert self._continue('fourth', 'third') == THIRD_IMPORT

    def test_retried_task_keeps_its_number(self):
        self._log(
            'third',
            'incremental import 2 (task second) is started',
            'incremental import 3 (task third) is started',
        )
        assert self._continue('third', 'second') == THIRD_IMPORT

    def test_task_without_log_to_continue_has_its_own(self):
        assert task_logging.continue_task_log('second', 'first') is None


class ParseLogTest(SimpleTestCase):
    """Only the errors of the latest import are reported."""

    def test_errors_before_offset_are_skipped(self):
        with tempfile.NamedTemporaryFile('w', delete=False) as f:
            f.write('"the project name is proj"\n"ERROR" earlier\n')
            offset = f.tell()
            f.write('"ERROR" latest\n')
        self.addCleanup(os.remove, f.name)

        errors, project_name = task_logging.parse_log(
            r'"ERROR"',
            r'the project name is ([^"]+)',
            f.name,
            offset=offset,
        )

        assert 'latest' in errors
        assert 'earlier' not in errors
        assert project_name == 'proj'


class NestedImportStatsTest(SimpleTestCase):
    """The counts of an import are seen by the task that runs it."""

    def test_nested_counts_are_added_up(self):
        with collect_import_stats() as outer:
            with collect_import_stats() as inner:
                current_stats().incr('created_iter_res_obj', 2)
            current_stats().incr('created_iter_res_obj')
        assert outer.counts['created_iter_res_obj'] == inner.counts['created_iter_res_obj'] + 1


@data.isolated_caches
class FinalImportTest(TestCase):
    """The import of the complete run after its incomplete ones is marked in the log."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        self.run_row.finish = None
        self.run_row.save()
        for name in (
            'set_run_import_mode',
            'clear_run_count',
            'add_tags',
            'call_command',
            'del_blank_iteration_results',
        ):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        mock.patch.object(execution, 'identify_run', return_value=self.run_row.id).start()
        self.addCleanup(mock.patch.stopall)

    def _import(self, run_completed):
        now = timezone.now()
        with self.assertLogs('bublik.server', 'INFO') as logs:
            execution.incremental_import(
                {'iters': None},
                self.project.id,
                mock.Mock(run_start=now, run_finish=now),
                run_completed=run_completed,
                force=False,
            )
        return logs.output

    def test_import_of_complete_run_is_final(self):
        assert any('this is the final import of the run' in line for line in self._import(True))

    def test_import_of_incomplete_run_is_not_final(self):
        assert not any(
            'this is the final import of the run' in line for line in self._import(False)
        )
