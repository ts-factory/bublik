# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import copy
from typing import ClassVar
from unittest import mock

from django.test import TestCase

from bublik.core.importruns.milog import HandlerArtifacts, reuse_found_measurements
from bublik.data.models import ChartView, Measurement, MeasurementResult
from bublik.data.serializers import MeasurementSerializer, ViewSerializer
from bublik.tests.fake_generator import gen_test_iteration_result_simple


def result(n, value):
    return {
        'name': f'name{n}',
        'type': f'type{n}',
        'entries': [{'aggr': 'single', 'value': value, 'base_units': '', 'multiplier': '1'}],
    }


class MiLogReuseTest(TestCase):
    """The same measurements and view are imported for two iteration results."""

    mi_log: ClassVar[dict] = {
        'type': 'measurement',
        'version': '1',
        'tool': 'mytool',
        'results': [result(1, 1), result(2, 2)],
        'views': [
            {
                'name': 'graph1',
                'type': 'point',
                'value': {'name': 'name2', 'type': 'type2', 'aggr': 'single'},
            },
        ],
    }

    def setUp(self):
        self.results = [gen_test_iteration_result_simple('2077.01.01') for _ in range(2)]
        self.lookups = {
            serializer_class: mock.patch.object(
                serializer_class,
                'get_or_create',
                autospec=True,
                side_effect=serializer_class.get_or_create,
            ).start()
            for serializer_class in (MeasurementSerializer, ViewSerializer)
        }
        self.addCleanup(mock.patch.stopall)

    def _handle(self):
        for test_iter_result in self.results:
            HandlerArtifacts(test_iter_result).handle_mi_artifact(copy.deepcopy(self.mi_log))

    def measurement(self, n):
        return Measurement.objects.get(metas__name='name', metas__value=f'name{n}')

    def test_found_measurements_and_views_are_reused(self):
        with reuse_found_measurements():
            self._handle()
        assert self.lookups[MeasurementSerializer].call_count == len(self.mi_log['results'])
        assert self.lookups[ViewSerializer].call_count == len(self.mi_log['views'])

    def test_reused_measurements_and_views_are_saved_for_every_result(self):
        with reuse_found_measurements():
            self._handle()
        values = {(self.measurement(1).id, 1), (self.measurement(2).id, 2)}
        for test_iter_result in self.results:
            singles = MeasurementResult.objects.filter(result=test_iter_result)
            assert set(singles.values_list('measurement', 'value')) == values
            points = ChartView.objects.filter(result=test_iter_result, type='P')
            assert list(points.values_list('measurement', flat=True)) == [
                self.measurement(2).id,
            ]

    def test_nothing_is_reused_outside_an_import(self):
        self._handle()
        measurements = len(self.mi_log['results']) * len(self.results)
        views = len(self.mi_log['views']) * len(self.results)
        assert self.lookups[MeasurementSerializer].call_count == measurements
        assert self.lookups[ViewSerializer].call_count == views
