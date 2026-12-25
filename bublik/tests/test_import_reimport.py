# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import TestCase
from django.utils import timezone

from bublik.core.exceptions import ImportrunsError
from bublik.core.importruns.source import execution
from bublik.core.run import objects
from bublik.core.run.classification import ClassificationService
from bublik.data import models
from bublik.tests import classification_data as data


OBTAINED_TYPES = ('result', 'verdict', 'err')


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

        mock.patch.object(execution, 'add_test').start()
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

    def _import(self, status, verdicts=(), err=None, reimport=True, without=()):
        timestamp = self.result_row.start.timestamp()
        data = {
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
        }
        for key in without:
            del data[key]
        execution.handle_iteration(
            data,
            self.run_row,
            self.project.id,
            None,
            None,
            None,
            0,
            {},
            reimport,
            set(),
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

    def test_item_without_plan_id(self):
        self._import('PASSED', without=['plan_id'])
        assert self._obtained() == {('result', 'PASSED')}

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

    def test_first_import_only_adds(self):
        replace = mock.patch.object(execution, 'replace_meta_results').start()
        add = mock.patch.object(execution, 'add_meta_results').start()
        self._import('PASSED', reimport=False)
        replace.assert_not_called()
        add.assert_called_once()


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


@data.isolated_caches
class ImportWithoutLogTest(TestCase):
    """A run is imported again, but its log is not available or has no items."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        mock.patch.object(execution, 'identify_run', return_value=self.run_row.id).start()
        mock.patch.object(execution, 'set_run_import_mode').start()
        self.addCleanup(mock.patch.stopall)
        now = timezone.now()
        self.meta_data = mock.Mock(run_start=now, run_finish=now)

    def _import(self, force=True, run_completed=True, run_log=None):
        return execution.incremental_import(
            run_log,
            self.project.id,
            self.meta_data,
            run_completed=run_completed,
            force=force,
        )

    def _add_result(self):
        data.result(self.run_row, data.iteration(data.TestTree().ping))

    def _assert_left_as_it_is(self, **kwargs):
        with self.assertRaisesMessage(ImportrunsError, 'run logs not found'):
            self._import(**kwargs)
        self.meta_data.handle.assert_not_called()

    def test_run_having_results_is_left_as_it_is(self):
        self._add_result()
        for run_completed in (True, False):
            with self.subTest(run_completed=run_completed):
                self._assert_left_as_it_is(run_completed=run_completed)

    def test_log_without_items_is_taken_as_missing(self):
        self._add_result()
        self._assert_left_as_it_is(run_log={'iters': []})

    def test_unfinished_run_having_results_is_left_as_it_is(self):
        self._add_result()
        self.run_row.finish = None
        self.run_row.save()
        self._assert_left_as_it_is(force=False)

    def test_finished_run_is_not_imported_again_without_force(self):
        self._add_result()
        assert self._import(force=False) == (self.run_row, False)

    def test_metadata_of_run_without_results_is_updated(self):
        assert self._import() == (self.run_row, True)
        self.meta_data.handle.assert_called_once_with(self.run_row, True, run_existed=True)


@data.isolated_caches
class ReimportRunCountTest(TestCase):
    """A run is imported again, from a log that no longer has its execution plan."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        for name, value in (('expected_items', '5'), ('other_items', '3')):
            models.MetaResult.objects.create(
                result=self.run_row,
                meta=data.meta('count', value, name),
            )
        mock.patch.object(execution, 'identify_run', return_value=self.run_row.id).start()
        for name in ('set_run_import_mode', 'add_tags', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        self.addCleanup(mock.patch.stopall)

    def test_count_of_plan_is_cleared(self):
        now = timezone.now()
        execution.incremental_import(
            {'iters': []},
            self.project.id,
            mock.Mock(run_start=now, run_finish=now),
            run_completed=True,
            force=True,
        )
        assert set(
            models.MetaResult.objects.filter(
                result=self.run_row,
                meta__type='count',
            ).values_list('meta__name', 'meta__value'),
        ) == {('other_items', '3')}


@data.isolated_caches
class BlankDuplicatesTest(TestCase):
    """
    A run has blank items with the same execution numbers as its other items, as
    left by the imports of runs imported live.
    """

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        self.tree = data.TestTree()
        self.result_row = data.result(self.run_row, data.iteration(self.tree.ping))
        self.blank_row = data.result(
            self.run_row,
            models.TestIteration.objects.create(test=self.tree.ping, hash=''),
        )
        self.blank_row.exec_seqno = self.result_row.exec_seqno
        self.blank_row.save()

    def _exists(self, row):
        return models.TestIterationResult.objects.filter(id=row.id).exists()

    def test_blank_duplicates_are_removed(self):
        objects.del_blank_iteration_results(self.run_row.id)
        assert not self._exists(self.blank_row)
        assert self._exists(self.result_row)

    def test_blank_duplicates_holding_other_items_are_kept(self):
        child = data.result(self.run_row, data.iteration(self.tree.reset))
        child.parent_package = self.blank_row
        child.save()
        objects.del_blank_iteration_results(self.run_row.id)
        assert self._exists(self.blank_row)
        assert self._exists(child)


@data.isolated_caches
class UnfilledBlankItemsTest(TestCase):
    """
    A run imported live is imported again from its log, which may not fill in the
    items that the live import made up for lost events.
    """

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        self.tree = data.TestTree()
        self.result_row = data.result(self.run_row, data.iteration(self.tree.ping))
        self.blank_row = self._blank(self.tree.reset)
        mock.patch.object(execution, 'identify_run', return_value=self.run_row.id).start()
        for name in ('set_run_import_mode', 'clear_run_count', 'add_tags', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        self.handle_iterations = execution.handle_iterations
        self.handle = mock.patch.object(execution, 'handle_iterations').start()
        self.addCleanup(mock.patch.stopall)

    def _blank(self, test, parent=None, tin=objects.BLANK_ITEM_TIN):
        row = data.result(
            self.run_row,
            models.TestIteration.objects.create(test=test, hash=''),
            status=objects.LOST_RESULT,
        )
        row.tin = tin
        row.parent_package = parent
        row.save()
        return row

    def _import(self, run_completed=True, items=None):
        now = timezone.now()
        if items is None:
            items = [
                {
                    'test_id': self.result_row.exec_seqno,
                    'name': 'ping',
                    'type': 'test',
                    'iters': None,
                },
            ]
        execution.incremental_import(
            {'iters': items},
            self.project.id,
            mock.Mock(run_start=now, run_finish=now),
            run_completed=run_completed,
            force=True,
        )

    def _exists(self, row):
        return models.TestIterationResult.objects.filter(id=row.id).exists()

    def test_unfilled_blank_items_are_removed(self):
        child = self._blank(self.tree.ping, parent=self.blank_row)
        self._import()
        assert not self._exists(self.blank_row)
        assert not self._exists(child)
        assert self._exists(self.result_row)

    def test_unfilled_blank_items_of_old_live_imports_are_removed(self):
        package = self._blank(self.tree.net, tin=-1)
        child = self._blank(self.tree.ping, parent=package, tin=-1)
        self._import()
        assert not self._exists(package)
        assert not self._exists(child)
        assert self._exists(self.result_row)

    def test_items_with_results_from_log_are_kept(self):
        package = self._blank(self.tree.net, tin=-1)
        models.MetaResult.objects.create(result=package, meta=data.meta('result', 'PASSED'))
        self.result_row.tin = -1
        self.result_row.save()
        rows = (package, 'net', 'pkg'), (self.result_row, 'ping', 'test')
        self._import(
            items=[
                {'test_id': row.exec_seqno, 'name': name, 'type': item_type, 'iters': None}
                for row, name, item_type in rows
            ],
        )
        assert self._exists(package)
        assert self._exists(self.result_row)

    def test_blank_items_of_unfinished_run_are_kept(self):
        self._import(run_completed=False)
        assert self._exists(self.blank_row)

    def _item(self, row, test, tin):
        timestamp = row.start.timestamp()
        return {
            'name': test.name,
            'type': 'test',
            'params': {},
            'hash': row.iteration.hash or test.name,
            'start_ts_utc': timestamp,
            'end_ts_utc': timestamp,
            'tin': tin,
            'test_id': row.exec_seqno,
            'objective': f'Run {test.name}',
            'reqs': [],
            'obtained': {'result': {'status': 'PASSED', 'verdicts': []}},
            'plan_id': 1,
            'err': None,
            'iters': None,
        }

    def test_blank_items_filled_in_by_log_are_kept(self):
        tests = {test.name: test for test in (self.tree.ping, self.tree.reset)}
        mock.patch.object(
            execution,
            'add_test',
            side_effect=lambda name, _result_type, _parent: tests[name],
        ).start()
        mock.patch.object(
            execution,
            'get_expectation',
            return_value=models.Expectation.objects.create(hash='expected'),
        ).start()
        self.handle.side_effect = self.handle_iterations
        self.result_row.tin = 0
        self.result_row.save()
        unfilled = self._blank(self.tree.ping)
        filling = self._item(self.blank_row, self.tree.reset, tin=1)
        self._import(items=[self._item(self.result_row, self.tree.ping, tin=0), filling])
        filled = models.TestIterationResult.objects.get(id=self.blank_row.id)
        assert filled.tin == filling['tin']
        assert not self._exists(unfilled)
        assert self._exists(self.result_row)

    def test_blank_items_with_other_children_are_kept(self):
        self.result_row.parent_package = self.blank_row
        self.result_row.save()
        self._import()
        assert self._exists(self.blank_row)
        assert self._exists(self.result_row)


@data.isolated_caches
class LogOfAnotherRunTest(TestCase):
    """A run is imported again, with a log that may be the log of another run."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        self.tree = data.TestTree()
        self.result_row = data.result(self.run_row, data.iteration(self.tree.ping))
        mock.patch.object(execution, 'identify_run', return_value=self.run_row.id).start()
        for name in ('set_run_import_mode', 'clear_run_count', 'add_tags', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        self.handle_iterations = mock.patch.object(execution, 'handle_iterations').start()
        self.addCleanup(mock.patch.stopall)
        self.meta_data = mock.Mock(run_start=timezone.now(), run_finish=timezone.now())

    @staticmethod
    def _item(exec_seqno, name, iters=None, iteration_hash=''):
        return {
            'test_id': exec_seqno,
            'name': name,
            'type': 'test',
            'hash': iteration_hash,
            'iters': iters,
        }

    def _import(self, *items):
        return execution.incremental_import(
            {'iters': list(items)},
            self.project.id,
            self.meta_data,
            run_completed=True,
            force=True,
        )

    def _assert_left_as_it_is(self, *items, difference):
        start = self.run_row.start
        with self.assertRaisesMessage(ImportrunsError, 'not the log of this run') as cm:
            self._import(*items)
        assert cm.exception.debug_details[-1].endswith(difference)
        self.meta_data.handle.assert_not_called()
        self.handle_iterations.assert_not_called()
        self.run_row.refresh_from_db()
        assert self.run_row.start == start

    def test_log_of_run_is_imported(self):
        seqno = self.result_row.exec_seqno
        assert self._import(self._item(seqno, 'ping')) == (self.run_row, True)
        self.handle_iterations.assert_called_once()

    def test_item_may_be_nested(self):
        seqno = self.result_row.exec_seqno
        session = self._item(seqno - 1, '', [self._item(seqno, 'ping')])
        session['type'] = 'session'
        assert self._import(session) == (self.run_row, True)

    def test_log_may_have_more_items(self):
        seqno = self.result_row.exec_seqno
        assert self._import(self._item(seqno, 'ping'), self._item(seqno + 1, 'reset'))[1]

    def test_log_without_item_of_run(self):
        self._assert_left_as_it_is(
            self._item(self.result_row.exec_seqno + 1, 'ping'),
            difference='(ping): missing',
        )

    def test_log_with_another_test_in_place_of_item(self):
        self._assert_left_as_it_is(
            self._item(self.result_row.exec_seqno, 'reset'),
            difference='(ping): reset in the log',
        )

    def test_log_with_same_iteration_in_place_of_item(self):
        seqno, iteration_hash = self.result_row.exec_seqno, self.result_row.iteration.hash
        assert self._import(self._item(seqno, 'ping', iteration_hash=iteration_hash))[1]

    def test_log_with_other_params_in_place_of_item(self):
        self._assert_left_as_it_is(
            self._item(self.result_row.exec_seqno, 'ping', iteration_hash='other'),
            difference='(ping): other parameters in the log',
        )

    def test_item_of_run_without_execution_number(self):
        seqno = self.result_row.exec_seqno
        self.result_row.exec_seqno = None
        self.result_row.save()
        self._assert_left_as_it_is(self._item(seqno, 'ping'), difference='(ping): missing')

    def test_item_imported_without_hash(self):
        for iteration_hash in ('', None):
            with self.subTest(iteration_hash=iteration_hash):
                self.result_row.iteration.hash = iteration_hash
                self.result_row.iteration.save()
                seqno = self.result_row.exec_seqno
                assert self._import(self._item(seqno, 'ping', iteration_hash='other'))[1]

    def test_blank_items_are_not_checked(self):
        # Tests and packages that the live import made up for lost events, now and
        # at first
        for tin in (objects.BLANK_ITEM_TIN, -1):
            for test in (self.tree.reset, self.tree.net):
                blank = data.result(
                    self.run_row,
                    models.TestIteration.objects.create(test=test, hash=''),
                    status=objects.LOST_RESULT,
                )
                blank.tin = tin
                blank.save()
        assert self._import(self._item(self.result_row.exec_seqno, 'ping'))[1]

    def test_execution_number_may_be_string(self):
        assert self._import(self._item(str(self.result_row.exec_seqno), 'ping'))[1]


@data.isolated_caches
class ReimportIterationMetasTest(TestCase):
    """
    The objective, requirements, artifacts, prologue count and obtained result of
    an item are imported again, from a log that may have changed.
    """

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project)
        self.result_row = data.result(
            self.run_row,
            data.iteration(data.TestTree().ping),
            verdicts=['V1', 'V2'],
        )
        for meta in (
            data.meta('objective', 'Ping the peer'),
            data.meta('requirement', 'R1'),
            data.meta('requirement', 'R2'),
            data.meta('artifact', 'Peer is up'),
            data.meta('count', '3', 'expected_items_prologue'),
            data.meta('note', 'Not from the log'),
        ):
            models.MetaResult.objects.create(result=self.result_row, meta=meta)

    def _import(
        self,
        objective='Ping the peer',
        requirements=('R1', 'R2'),
        artifacts=('Peer is up',),
        prologue_count=3,
        verdicts=('V1', 'V2'),
    ):
        execution.handle_iteration_metas(
            self.result_row,
            {
                'objective': objective,
                'reqs': list(requirements),
                'obtained': {
                    'result': {
                        'status': 'FAILED',
                        'verdicts': list(verdicts),
                        'artifacts': list(artifacts),
                    },
                },
                'err': 'unexpected',
            },
            prologue_count,
            reimport=True,
        )

    def _rows(self, meta_type=None):
        rows = models.MetaResult.objects.filter(result=self.result_row)
        if meta_type:
            rows = rows.filter(meta__type=meta_type)
        return rows

    def _metas(self, meta_type):
        return sorted(self._rows(meta_type).values_list('meta__value', 'serial'))

    def test_unchanged_item_keeps_its_rows(self):
        rows = set(self._rows().values_list('id', flat=True))
        self._import(requirements=('R2', 'R1'))
        assert set(self._rows().values_list('id', flat=True)) == rows

    def test_objective_is_replaced(self):
        self._import(objective='Ping the peer twice')
        assert self._metas('objective') == [('Ping the peer twice', 0)]

    def test_only_changed_requirements_are_replaced(self):
        kept = self._rows('requirement').get(meta__value='R2').id
        self._import(requirements=('R2', 'R3'))
        assert self._metas('requirement') == [('R2', 0), ('R3', 0)]
        assert self._rows('requirement').filter(id=kept).exists()

    def test_artifacts_not_in_log_are_removed(self):
        self._import(artifacts=())
        assert self._metas('artifact') == []

    def test_prologue_count_is_replaced(self):
        self._import(prologue_count=5)
        assert self._metas('count') == [('5', 0)]

    def test_prologue_count_not_in_log_is_removed(self):
        self._import(prologue_count=None)
        assert self._metas('count') == []

    def test_verdicts_are_replaced_in_order(self):
        self._import(verdicts=('V2', 'V1'))
        assert self._metas('verdict') == [('V1', 1), ('V2', 0)]

    def test_other_metas_are_kept(self):
        self._import(objective='Ping the peer twice', requirements=())
        assert self._metas('note') == [('Not from the log', 0)]


@data.isolated_caches
class ReimportTagsTest(TestCase):
    """The tags of a run are imported again, from a log that may have changed."""

    def setUp(self):
        self.project = models.Project.objects.create(name='proj')
        self.run_row = data.run(self.project, tags=[('a', '1'), ('b', '2')])
        mock.patch.object(execution, 'identify_run', return_value=self.run_row.id).start()
        for name in ('set_run_import_mode', 'clear_run_count', 'call_command'):
            mock.patch.object(execution, name).start()
        mock.patch.object(ClassificationService, 'apply_rules_after_import').start()
        self.addCleanup(mock.patch.stopall)
        self.meta_data = mock.Mock(run_start=timezone.now(), run_finish=timezone.now())

    def _import(self, run_log):
        execution.incremental_import(
            run_log,
            self.project.id,
            self.meta_data,
            run_completed=True,
            force=True,
        )

    def _tags(self):
        return set(
            models.MetaResult.objects.filter(
                result=self.run_row,
                meta__type='tag',
            ).values_list('meta__name', 'meta__value'),
        )

    def test_tags_are_replaced(self):
        self._import({'iters': [], 'tags': {'a': '1', 'c': '3'}})
        assert self._tags() == {('a', '1'), ('c', '3')}

    def test_unchanged_tags_keep_their_rows(self):
        rows = set(self.run_row.meta_results.filter(meta__type='tag').values_list('id'))
        self._import({'iters': [], 'tags': {'b': '2', 'a': '1'}})
        assert set(self.run_row.meta_results.filter(meta__type='tag').values_list('id')) == rows

    def test_tags_are_kept_if_log_has_none(self):
        for run_log in ({'iters': []}, {'iters': [], 'tags': {}}):
            with self.subTest(run_log=run_log):
                self._import(run_log)
                assert self._tags() == {('a', '1'), ('b', '2')}

    def test_only_changed_tags_are_replaced(self):
        kept = self.run_row.meta_results.get(meta__type='tag', meta__name='a').id
        self._import({'iters': [], 'tags': {'a': '1', 'b': '3'}})
        assert self._tags() == {('a', '1'), ('b', '3')}
        assert self.run_row.meta_results.filter(id=kept).exists()
