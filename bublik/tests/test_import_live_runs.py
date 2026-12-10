# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import TestCase

from bublik.core.exceptions import RunImportedLiveError
from bublik.core.importruns import ImportMode
from bublik.core.importruns.source import execution
from bublik.core.run.classification import ClassificationService
from bublik.core.run.objects import set_run_import_mode
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class ImportLiveRunTest(TestCase):
    """Imports of the logs of a run that is imported live and still going."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run = data.run(self.project)
        self.run.finish = None
        self.run.save()
        set_run_import_mode(self.run, ImportMode.LIVE)

        mock.patch.object(execution, 'identify_run', return_value=self.run.id).start()
        for name in ('clear_run_count', 'add_tags', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        self.addCleanup(mock.patch.stopall)

    def _import(self, run_completed, force=False):
        meta_data = mock.Mock(run_start=self.run.start, run_finish=self.run.start)
        return execution.incremental_import(
            {'iters': None},
            self.project.id,
            meta_data,
            run_completed=run_completed,
            force=force,
        )

    def _import_mode(self):
        return models.TestIterationResult.objects.get(id=self.run.id).import_mode

    def test_incomplete_logs_are_not_imported(self):
        with self.assertRaises(RunImportedLiveError):
            self._import(run_completed=False)
        assert self._import_mode() == ImportMode.LIVE

    def test_incomplete_logs_are_imported_forcibly(self):
        _, created = self._import(run_completed=False, force=True)
        assert created
        assert self._import_mode() == ImportMode.SOURCE

    def test_complete_logs_are_imported(self):
        _, created = self._import(run_completed=True)
        assert created
        assert self._import_mode() == ImportMode.SOURCE
