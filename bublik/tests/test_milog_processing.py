# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from unittest.mock import patch

from django.test import TestCase

from bublik.core.importruns.milog import HandlerArtifacts
from bublik.core.queries import get_first_or_create
from bublik.core.shortcuts import serialize
from bublik.data.models import (
    ChartView,
    Measurement,
    MeasurementResult,
    MeasurementResultList,
    View,
)
from bublik.tests.fake_generator import (
    gen_mi_entry,
    gen_test_iteration_result_simple,
    repeat_measurement_rows,
)


def result(n, entries):
    return {
        'name': f'name{n}',
        'type': f'type{n}',
        'description': f'description{n}',
        'entries': entries,
    }


class MiLogHandleTest(TestCase):
    def setUp(self):
        self.result = gen_test_iteration_result_simple('2077.01.01')
        mi_log = {
            'type': 'measurement',
            'version': '1',
            'tool': 'mytool',
            'keys': {'foo': 'bar'},
            'results': [
                result(1, [gen_mi_entry(1), gen_mi_entry(2)]),
                result(2, [gen_mi_entry(3), gen_mi_entry(4)]),
                result(3, [gen_mi_entry(5, aggr='max')]),
            ],
            'views': [
                {
                    'name': 'graph1',
                    'type': 'line-graph',
                    'title': 'graph1title',
                    'axis_x': {'name': 'name1', 'type': 'type1'},
                },
                {
                    'name': 'graph2',
                    'type': 'line-graph',
                    'axis_x': {'name': 'name2', 'type': 'type2'},
                    'axis_y': [{'name': 'name1', 'type': 'type1'}],
                },
                {
                    'name': 'graph3',
                    'type': 'line-graph',
                    'axis_x': {'name': 'auto-seqno'},
                },
                {
                    'name': 'graph4',
                    'type': 'point',
                    'value': {'name': 'name3', 'type': 'type3', 'aggr': 'max'},
                },
            ],
        }
        HandlerArtifacts(self.result).handle_mi_artifact(mi_log)

    def measurement(self, n):
        return Measurement.objects.get(metas__name='name', metas__value=f'name{n}')

    def chart_views(self, view_name, view_type):
        return list(
            ChartView.objects.filter(
                view__metas__value=view_name,
                type=view_type,
                result=self.result,
            ).values_list('measurement', flat=True),
        )

    def test_measurement_has_metas_of_all_levels(self):
        metas = set(self.measurement(1).metas.values_list('name', 'value'))
        assert metas == {
            ('type', 'measurement'),
            ('version', '1'),
            ('tool', 'mytool'),
            ('foo', 'bar'),
            ('name', 'name1'),
            ('type', 'type1'),
            ('description', 'description1'),
            ('aggr', 'single'),
            ('base_units', ''),
            ('multiplier', '1'),
        }

    def test_entries_of_the_same_measurement_make_a_list(self):
        lists = MeasurementResultList.objects.filter(result=self.result)
        assert sorted(lists.values_list('value', flat=True)) == [[1, 2], [3, 4]]
        singles = MeasurementResult.objects.filter(result=self.result)
        single = (self.measurement(3).id, 5)
        assert list(singles.values_list('measurement', 'value')) == [single]

    def test_line_graph_without_axis_y_takes_the_other_lists(self):
        assert self.chart_views('graph1', 'X') == [self.measurement(1).id]
        assert self.chart_views('graph1', 'Y') == [self.measurement(2).id]

    def test_line_graph_with_axis_y(self):
        assert self.chart_views('graph2', 'X') == [self.measurement(2).id]
        assert self.chart_views('graph2', 'Y') == [self.measurement(1).id]

    def test_line_graph_with_sequence_number_axis_x(self):
        assert self.chart_views('graph3', 'X') == [None]
        lists = [self.measurement(1).id, self.measurement(2).id]
        assert sorted(self.chart_views('graph3', 'Y')) == lists

    def test_point(self):
        assert self.chart_views('graph4', 'P') == [self.measurement(3).id]


class MiLogRepeatedRowsTest(TestCase):
    """An item has repeated rows, as left by the imports of earlier versions."""

    def setUp(self):
        self.result = gen_test_iteration_result_simple('2077.01.01')
        self._handle(1, 2, 3)
        repeat_measurement_rows(self.result)

    def _handle(self, *values):
        mi_log = {
            'type': 'measurement',
            'version': '1',
            'tool': 'mytool',
            'results': [
                result(1, [gen_mi_entry(value) for value in values[:-1]]),
                result(2, [gen_mi_entry(values[-1], aggr='max')]),
            ],
            'views': [
                {
                    'name': 'graph1',
                    'type': 'point',
                    'value': {'name': 'name2', 'type': 'type2', 'aggr': 'max'},
                },
            ],
        }
        HandlerArtifacts(self.result).handle_mi_artifact(mi_log)

    def _values(self, model):
        return list(
            model.objects.filter(result=self.result)
            .order_by('id')
            .values_list('value', flat=True),
        )

    def _views(self):
        return set(ChartView.objects.filter(result=self.result).values_list('id', flat=True))

    def test_row_with_empty_list_is_found(self):
        row = MeasurementResultList.objects.filter(result=self.result).first()
        row.value = []
        row.save()
        assert get_first_or_create(MeasurementResultList.objects, id=row.id) == (row, False)

    def test_first_of_repeated_rows_is_updated(self):
        views = self._views()
        self._handle(4, 5, 6)
        assert self._values(MeasurementResultList) == [[4, 5], [1, 2]]
        assert self._values(MeasurementResult) == [6, 3]
        assert self._views() == views


class MiLogUndefinedValueTest(TestCase):
    def setUp(self):
        self.result = gen_test_iteration_result_simple('2077.01.01')
        mi_log = {
            'type': 'measurement',
            'version': '1',
            'tool': 'mytool',
            'results': [
                result(1, [gen_mi_entry(1), gen_mi_entry(None), gen_mi_entry(3)]),
                result(2, [gen_mi_entry(None, aggr='max')]),
            ],
            'views': [
                {
                    'name': 'graph1',
                    'type': 'point',
                    'value': {'name': 'name2', 'type': 'type2', 'aggr': 'max'},
                },
            ],
        }
        HandlerArtifacts(self.result).handle_mi_artifact(mi_log)

    def measurement(self, n):
        return Measurement.objects.get(metas__name='name', metas__value=f'name{n}')

    def test_undefined_value_keeps_its_position_in_a_list(self):
        lists = MeasurementResultList.objects.filter(result=self.result)
        assert list(lists.values_list('value', flat=True)) == [[1, None, 3]]

    def test_single_undefined_value_is_saved(self):
        singles = MeasurementResult.objects.filter(result=self.result)
        assert list(singles.values_list('measurement', 'value')) == [
            (self.measurement(2).id, None),
        ]

    def test_point_of_undefined_value_is_saved(self):
        chart_views = ChartView.objects.filter(
            view__metas__value='graph1',
            type='P',
            result=self.result,
        )
        assert list(chart_views.values_list('measurement', flat=True)) == [
            self.measurement(2).id,
        ]


class MiLogFailedMetaTest(TestCase):
    def setUp(self):
        self.result = gen_test_iteration_result_simple('2077.01.01')
        self.mi_log = {
            'type': 'measurement',
            'version': '1',
            'tool': 'mytool',
            'results': [result(1, [gen_mi_entry(1, aggr='max')])],
            'views': [
                {
                    'name': 'graph1',
                    'type': 'point',
                    'value': {'name': 'name1', 'type': 'type1', 'aggr': 'max'},
                },
            ],
        }

    def handle_failing_on(self, meta_type):
        def failing_serialize(serializer_class, data, **kwargs):
            if data.get('type') == meta_type:
                msg = 'failed to add a meta'
                raise ValueError(msg)
            return serialize(serializer_class, data, **kwargs)

        with patch('bublik.data.serializers.measurement.serialize', failing_serialize):
            HandlerArtifacts(self.result).handle_mi_artifact(self.mi_log)

    def test_measurement_is_not_left_without_some_of_its_metas(self):
        self.handle_failing_on('measurement_subject')
        assert not Measurement.objects.exists()

    def test_view_is_not_left_without_some_of_its_metas(self):
        self.handle_failing_on('measurement_view')
        assert Measurement.objects.exists()
        assert not View.objects.exists()
