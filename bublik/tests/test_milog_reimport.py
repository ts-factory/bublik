# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import TestCase

from bublik.core.importruns.milog import HandlerArtifacts, results_with_measurements
from bublik.core.importruns.source import execution
from bublik.core.importruns.stats import collect_import_stats
from bublik.data.models import ChartView, MeasurementResult, MeasurementResultList
from bublik.tests.fake_generator import (
    gen_mi_entry,
    gen_test_iteration_result_simple,
    repeat_measurement_rows,
)


def mi_log(*results, views=()):
    """An MI artifact with results 1 (a list of values) and 2 (a single value)."""
    all_results = {
        1: {'name': 'name1', 'type': 'type1', 'entries': [gen_mi_entry(1), gen_mi_entry(2)]},
        2: {'name': 'name2', 'type': 'type2', 'entries': [gen_mi_entry(3, aggr='max')]},
    }
    all_views = {
        'graph': {
            'name': 'graph',
            'type': 'line-graph',
            'axis_x': {'name': 'auto-seqno'},
        },
        'point': {
            'name': 'point',
            'type': 'point',
            'value': {'name': 'name2', 'type': 'type2', 'aggr': 'max'},
        },
    }
    return {
        'type': 'measurement',
        'version': '1',
        'tool': 'mytool',
        'results': [all_results[n] for n in results],
        'views': [all_views[name] for name in views],
    }


class MiLogReimportTest(TestCase):
    """The measurements of an item are imported again, from a log that may have changed."""

    def setUp(self):
        self.result = gen_test_iteration_result_simple('2077.01.01')
        HandlerArtifacts(self.result).handle_mi_artifacts(
            [mi_log(1, 2, views=['graph', 'point'])],
        )

    def _replace(self, *artifacts):
        HandlerArtifacts(self.result).replace_mi_artifacts(list(artifacts))

    def _rows(self, model):
        return set(model.objects.filter(result=self.result).values_list('id', flat=True))

    def _all_rows(self):
        return [
            self._rows(model) for model in (MeasurementResult, MeasurementResultList, ChartView)
        ]

    def test_unchanged_item_keeps_its_rows(self):
        rows = self._all_rows()
        assert all(rows)
        self._replace(mi_log(1, 2, views=['graph', 'point']))
        assert self._all_rows() == rows

    def test_measurements_not_in_log_are_removed(self):
        self._replace(mi_log(1, views=['graph']))
        assert self._rows(MeasurementResultList)
        assert not self._rows(MeasurementResult)
        views = set(
            ChartView.objects.filter(result=self.result).values_list(
                'view__metas__value',
                flat=True,
            ),
        )
        assert 'graph' in views
        assert 'point' not in views

    def test_views_not_in_log_are_removed(self):
        measurements = self._rows(MeasurementResult), self._rows(MeasurementResultList)
        self._replace(mi_log(1, 2))
        assert (self._rows(MeasurementResult), self._rows(MeasurementResultList)) == (
            measurements
        )
        assert not self._rows(ChartView)

    def test_all_are_removed_if_log_has_none(self):
        self._replace()
        assert self._all_rows() == [set(), set(), set()]

    def test_removed_rows_are_counted(self):
        rows = sum(map(len, self._all_rows()))
        with collect_import_stats() as stats:
            self._replace(mi_log(1, views=['graph']))
        left = sum(map(len, self._all_rows()))
        assert stats.counts['deleted_meas_res_obj'] == rows - left > 0

    def test_other_items_are_kept(self):
        other = gen_test_iteration_result_simple('2077.01.02')
        HandlerArtifacts(other).handle_mi_artifacts([mi_log(1, 2, views=['graph'])])
        self._replace()
        assert MeasurementResult.objects.filter(result=other).exists()
        assert MeasurementResultList.objects.filter(result=other).exists()
        assert ChartView.objects.filter(result=other).exists()

    def test_repeated_rows_are_removed(self):
        rows = self._all_rows()
        repeat_measurement_rows(self.result)
        self._replace(mi_log(1, 2, views=['graph', 'point']))
        assert self._all_rows() == rows

    def test_rows_are_kept_if_log_fails(self):
        repeat_measurement_rows(self.result)
        rows = self._all_rows()
        failing = mi_log(1)
        failing['version'] = '2'
        self._replace(failing)
        assert self._all_rows() == rows


class ItemMeasurementsReimportTest(TestCase):
    """Only the items having measurements may have ones to remove on a reimport."""

    def setUp(self):
        self.result = gen_test_iteration_result_simple('2077.01.01')
        HandlerArtifacts(self.result).handle_mi_artifacts([mi_log(1, 2)])

    def _import(self, measured_results):
        execution.handle_iteration_measurements(self.result, [], measured_results)

    def _exist(self):
        return MeasurementResult.objects.filter(result=self.result).exists()

    def test_measured_item(self):
        self._import({self.result.id})
        assert not self._exist()

    def test_item_not_known_to_be_measured(self):
        self._import(set())
        assert self._exist()


class LogWithoutMeasurementsTest(TestCase):
    """A run having measurements is imported again, from a log that may have none."""

    def setUp(self):
        self.run_row = gen_test_iteration_result_simple('2077.01.01')
        self.result = gen_test_iteration_result_simple('2077.01.01')
        self.result.test_run = self.run_row
        self.result.save()
        HandlerArtifacts(self.result).handle_mi_artifacts([mi_log(1, 2)])

    def _measured_results(self, *items):
        """The results whose measurements may be removed by the import."""
        with mock.patch.object(execution, 'handle_iteration') as handle_iteration:
            execution.handle_iterations(
                {'iters': list(items)},
                self.run_row,
                None,
                {},
                reimport=True,
            )
        return handle_iteration.call_args.args[-1]

    def test_measurements_are_kept_if_log_has_none(self):
        assert self._measured_results({'iters': [{'iters': None}]}) == set()

    def test_measurements_are_replaced_if_any_item_has_them(self):
        measured = {'iters': None, 'measurements': [mi_log(1)]}
        assert self._measured_results({'iters': [measured]}) == {self.result.id}


class ResultsWithMeasurementsTest(TestCase):
    """The results of a run whose measurements or charts may need to be removed."""

    def _result(self, run, mi_artifact=None):
        result = gen_test_iteration_result_simple('2077.01.01')
        result.test_run = run
        result.save()
        if mi_artifact:
            HandlerArtifacts(result).handle_mi_artifacts([mi_artifact])
        return result

    def test_results_with_measurements(self):
        run = gen_test_iteration_result_simple('2077.01.01')
        with_list = self._result(run, mi_log(1))
        with_value = self._result(run, mi_log(2))
        with_view = self._result(run, mi_log(2, views=['point']))
        MeasurementResult.objects.filter(result=with_view).delete()
        self._result(run)
        self._result(gen_test_iteration_result_simple('2077.01.02'), mi_log(1, 2))

        assert MeasurementResultList.objects.filter(result=with_list).exists()
        assert not MeasurementResult.objects.filter(result=with_list).exists()
        assert MeasurementResult.objects.filter(result=with_value).exists()
        assert ChartView.objects.filter(result=with_view).exists()
        assert results_with_measurements(run) == {with_list.id, with_value.id, with_view.id}
