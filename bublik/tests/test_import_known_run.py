# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import TestCase
from django.utils import timezone

from bublik.core.exceptions import ImportrunsError
from bublik.core.importruns import identify_run
from bublik.core.importruns.source import execution
from bublik.core.run.classification import ClassificationService
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class ImportKnownRunTest(TestCase):
    """A known run is imported whatever its key metas, unless they are another run's."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        for name in ('set_run_import_mode', 'clear_run_count', 'add_tags', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        mock.patch.object(execution, 'handle_iterations').start()
        self.addCleanup(mock.patch.stopall)
        self.known = data.run(self.project)

    def _import(self, found_run_id):
        """Import the known run, its key metas finding the given run."""
        mock.patch.object(execution, 'identify_run', return_value=found_run_id).start()
        now = timezone.now()
        meta_data = mock.Mock(run_start=now, run_finish=now)
        run, _ = execution.incremental_import(
            {'iters': []},
            self.project.id,
            meta_data,
            run_completed=True,
            force=True,
            known_run_id=self.known.id,
        )
        return run

    def test_run_found_by_its_key_metas_is_imported(self):
        assert self._import(self.known.id) == self.known

    def test_run_not_found_by_its_key_metas_is_imported(self):
        runs = models.TestIterationResult.objects.count()

        assert self._import(None) == self.known
        assert models.TestIterationResult.objects.count() == runs

    def test_logs_of_another_run_are_not_imported(self):
        other_run = data.run(self.project)

        with self.assertRaises(ImportrunsError):
            self._import(other_run.id)


@data.isolated_caches
class IdentifyKnownRunTest(TestCase):
    """Of the runs having the key metas, the known one is found if it is among them."""

    def setUp(self):
        project = models.Project.objects.create(name='proj')
        self.runs = [data.run(project) for _ in range(3)]
        meta = data.meta('label', 'host-1', 'HOST')
        for run in self.runs[:2]:
            models.MetaResult.objects.create(result=run, meta=meta)
        self.key_metas = [{'type': 'label', 'name': 'HOST', 'value': 'host-1'}]

    def test_known_run_having_the_key_metas_is_found(self):
        for run in self.runs[:2]:
            assert identify_run(self.key_metas, run.id) == run.id

    def test_another_run_is_found_if_the_known_one_has_not_the_key_metas(self):
        assert identify_run(self.key_metas, self.runs[2].id) in {
            run.id for run in self.runs[:2]
        }
