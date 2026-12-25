# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.
"""
This module provides shortcuts to generate common in testing area objects.
It can be improved by implementing Factory.

Links to rely on:
https://github.com/joke2k/faker
https://factoryboy.readthedocs.io
"""

from django.utils import timezone

from bublik.core.argparse import parser_type_date
from bublik.data.models import (
    ChartView,
    MeasurementResult,
    MeasurementResultList,
    Project,
    TestIterationResult,
)


def gen_meta_data(v=0, set_data=None):
    mock_data = f't{v}'
    data = dict.fromkeys(('name', 'type', 'value'), mock_data)
    data.update(set_data or {})
    return data


def gen_reference_data(v=0, set_data=None):
    data = {'name': f't{v}1', 'uri': f't{v}2'}
    data.update(set_data or {})
    return data


def gen_expect_meta_data(v=0, set_data=None):
    data = {'meta': gen_meta_data(v), 'reference': gen_reference_data(v), 'serial': v}
    data.update(set_data or {})
    return data


def gen_expectation_data(n=2):
    return {'expectmeta_set': [gen_expect_meta_data(v) for v in range(n)]}


def gen_test_iteration_result_simple(date):
    date = timezone.make_aware(parser_type_date(date))
    project, _ = Project.objects.get_or_create(name='test')
    return TestIterationResult.objects.create(start=date, finish=date, project=project)


def gen_mi_entry(value, aggr='single'):
    return {'aggr': aggr, 'value': value, 'base_units': '', 'multiplier': '1'}


def repeat_measurement_rows(result):
    """Repeat the measurement data of a result, as the imports of earlier versions did."""
    for model in (MeasurementResult, MeasurementResultList, ChartView):
        for row in model.objects.filter(result=result):
            row.pk = None
            row.save()
