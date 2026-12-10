# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import TestCase
from django.utils import timezone

from bublik.core.importruns.source import execution
from bublik.core.importruns.stats import collect_import_stats
from bublik.core.run.classification import ClassificationService
from bublik.core.run.objects import set_prologues_counts
from bublik.data import models
from bublik.tests import classification_data as data


OBTAINED_TYPES = ('result', 'verdict', 'err')
PROLOGUE_COUNT = 'expected_items_prologue'


@data.isolated_caches
class ReimportIterationTest(TestCase):
    """
    An item of a run imported before is imported again, as on a forced import
    of a run whose log has changed.
    """

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.tree = data.TestTree()
        self.run_row = data.run(self.project)
        # The item as the earlier import saw it: unfinished, so unexpected.
        self.result_row = data.result(
            self.run_row,
            data.iteration(self.tree.ping),
            status='INCOMPLETE',
            verdicts=['Started'],
        )
        models.MetaResult.objects.create(
            result=self.result_row,
            meta=data.meta('objective', 'Ping the peer'),
        )

        # The expectation of the item in the log being imported
        self.expectation = models.Expectation.objects.create(hash='expected')

        for name in ('add_test', 'add_objective', 'add_requirements'):
            mock.patch.object(execution, name).start()
        mock.patch.object(
            execution,
            'get_expectation',
            return_value=self.expectation,
        ).start()
        mock.patch.object(
            execution,
            'add_iteration',
            return_value=self.result_row.iteration,
        ).start()
        mock.patch.object(
            execution,
            'add_iteration_result',
            return_value=self.result_row,
        ).start()
        self.addCleanup(mock.patch.stopall)

    def _import(self, status, verdicts=(), err=None, reimport=True, prologues=None):
        timestamp = self.result_row.start.timestamp()
        execution.handle_iteration(
            {
                'name': 'ping',
                'type': 'test',
                'params': {},
                'hash': 'ping',
                'start_ts_utc': timestamp,
                'end_ts_utc': timestamp,
                'tin': 1,
                'test_id': self.result_row.exec_seqno,
                'objective': 'Ping the peer',
                'reqs': [],
                'obtained': {'result': {'status': status, 'verdicts': list(verdicts)}},
                'plan_id': 1,
                'err': err,
                'iters': None,
            },
            self.run_row,
            self.project.id,
            None,
            None,
            None,
            0,
            prologues or {},
            reimport,
        )

    def _obtained(self):
        return set(
            models.MetaResult.objects.filter(
                result=self.result_row,
                meta__type__in=OBTAINED_TYPES,
            ).values_list('meta__type', 'meta__value'),
        )

    def test_reimport_replaces_obtained_result(self):
        self._import('PASSED')
        assert self._obtained() == {('result', 'PASSED')}

    def test_reimport_replaces_verdicts_and_error(self):
        self._import('FAILED', verdicts=['Timeout'], err='unexpected')
        assert self._obtained() == {
            ('result', 'FAILED'),
            ('verdict', 'Timeout'),
            ('err', 'unexpected'),
        }

    def test_reimport_keeps_other_metas(self):
        self._import('PASSED')
        assert models.MetaResult.objects.filter(
            result=self.result_row,
            meta__type='objective',
        ).exists()

    def test_reimport_of_unchanged_item_keeps_its_rows(self):
        rows = set(self.result_row.meta_results.values_list('id', flat=True))
        self._import('INCOMPLETE', verdicts=['Started'], err='unexpected')
        assert set(self.result_row.meta_results.values_list('id', flat=True)) == rows

    def test_replaced_results_are_counted(self):
        with collect_import_stats() as stats:
            self._import('PASSED')
        assert stats.counts['replaced_obtained_result'] == 1

    def test_unchanged_results_are_not_counted(self):
        with collect_import_stats() as stats:
            self._import('INCOMPLETE', verdicts=['Started'], err='unexpected')
        assert stats.counts['replaced_obtained_result'] == 0

    def _expectation_rows(self):
        return set(
            models.Expectation.results.through.objects.filter(
                testiterationresult=self.result_row,
            ).values_list('id', 'expectation_id'),
        )

    def test_reimport_keeps_unchanged_expectations(self):
        self.result_row.expectations.add(self.expectation)
        rows = self._expectation_rows()
        self._import('PASSED')
        assert self._expectation_rows() == rows

    def test_reimport_replaces_changed_expectations(self):
        self.result_row.expectations.add(models.Expectation.objects.create(hash='earlier'))
        self._import('PASSED')
        assert list(self.result_row.expectations.all()) == [self.expectation]

    def test_first_import_adds_expectations(self):
        self._import('PASSED', reimport=False)
        assert list(self.result_row.expectations.all()) == [self.expectation]

    def _prologue_counts(self):
        return list(
            models.MetaResult.objects.filter(
                result=self.result_row,
                meta__name=PROLOGUE_COUNT,
                meta__type='count',
            ).values_list('meta__value', flat=True),
        )

    def test_unpassed_prologue_counts_its_tests(self):
        self._import('FAILED', err='unexpected', prologues={1: 5})
        assert self._prologue_counts() == ['5']

    def test_prologue_going_in_going_run_counts_nothing(self):
        self.run_row.finish = None
        self.run_row.save()
        self._import('INCOMPLETE', err='unexpected', prologues={1: 5})
        assert self._prologue_counts() == []

    def test_prologue_cut_off_in_finished_run_counts_its_tests(self):
        self._import('INCOMPLETE', err='unexpected', prologues={1: 5})
        assert self._prologue_counts() == ['5']

    def test_passed_prologue_drops_earlier_count(self):
        set_prologues_counts(self.result_row, PROLOGUE_COUNT, 5)
        self._import('PASSED', prologues={1: 5})
        assert self._prologue_counts() == []

    def test_first_import_only_adds(self):
        replace = mock.patch.object(execution, 'replace_obtained_result').start()
        add = mock.patch.object(execution, 'add_obtained_result').start()
        clear_count = mock.patch.object(execution, 'clear_prologues_counts').start()
        self._import('PASSED', reimport=False, prologues={1: 5})
        replace.assert_not_called()
        add.assert_called_once()
        clear_count.assert_not_called()


@data.isolated_caches
class ReimportFlagTest(TestCase):
    """The items of a run are handled as re-imported only if the run existed."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        for name in ('set_run_import_mode', 'clear_run_count', 'add_tags', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        self.handle_iterations = mock.patch.object(execution, 'handle_iterations').start()
        self.addCleanup(mock.patch.stopall)

    def _import(self, run_id):
        mock.patch.object(execution, 'identify_run', return_value=run_id).start()
        now = timezone.now()
        meta_data = mock.Mock(run_start=now, run_finish=now)
        execution.incremental_import(
            {'iters': []},
            self.project.id,
            meta_data,
            run_completed=False,
            force=False,
        )
        return self.handle_iterations.call_args.kwargs['reimport']

    def test_new_run(self):
        assert self._import(None) is False

    def test_existing_run(self):
        run = data.run(self.project)
        run.finish = None
        run.save()
        assert self._import(run.id) is True
