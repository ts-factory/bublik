# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import SimpleTestCase
from jsonschema import ValidationError, validate

from bublik.core.importruns.utils import describe_schema_error
from bublik.data.schemas.services import load_schema


def make_iteration(iteration_type, name, test_id, **fields):
    return {
        'type': iteration_type,
        'name': name,
        'params': {},
        'hash': '',
        'tin': -1,
        'test_id': test_id,
        'objective': None,
        'reqs': [],
        'err': None,
        'obtained': {'result': {'status': 'PASSED'}},
        'start_ts': '2026.03.29 01:00:00.000',
        'end_ts': '2026.03.29 01:00:01.000',
        'iters': [],
        **fields,
    }


def make_run_log(entries):
    test = make_iteration(
        'test',
        'throughput',
        2,
        hash='0123456789abcdef0123456789abcdef',
        tin=42,
        params={'mtu': '1500'},
        measurements=[
            {
                'type': 'measurement',
                'version': 1,
                'results': [{'type': 'throughput', 'entries': entries}],
            },
        ],
    )
    return {'iters': [make_iteration('pkg', 'net-drv-ts', 1, iters=[test])]}


def make_entry(value):
    return {'aggr': 'mean', 'base_units': 'bps', 'multiplier': '1', 'value': value}


class DescribeSchemaErrorTest(SimpleTestCase):
    def setUp(self):
        self.schema = load_schema('run_log')

    def get_details(self, instance):
        with self.assertRaises(ValidationError) as cm:
            validate(instance=instance, schema=self.schema)
        return describe_schema_error(cm.exception, instance)

    def test_violation_is_located(self):
        details = self.get_details(make_run_log([make_entry(1.5), make_entry(True)]))
        assert details == [
            "Error: True is not of type 'number', 'string', 'null'",
            'Iteration: net-drv-ts/throughput (TIN 42)',
            (
                'Element: measurements #1 (measurement) > results #1 (throughput) '
                '> entries #2 > value'
            ),
            ('Data: {"aggr": "mean", "base_units": "bps", "multiplier": "1", "value": true}'),
        ]

    def test_iteration_violation_has_no_element(self):
        run_log = make_run_log([make_entry(1.5)])
        del run_log['iters'][0]['params']
        details = self.get_details(run_log)
        assert details[:2] == [
            "Error: 'params' is a required property",
            'Iteration: net-drv-ts (TIN -1)',
        ]
        assert not any(line.startswith('Element') for line in details)

    def test_iteration_with_invalid_name_is_located(self):
        run_log = make_run_log([make_entry(1.5)])
        run_log['iters'][0]['name'] = 123
        details = self.get_details(run_log)
        assert details[:3] == [
            "Error: 123 is not of type 'string', 'null'",
            'Iteration: 123 (TIN -1)',
            'Element: name',
        ]

    def test_data_is_shortened(self):
        run_log = make_run_log([make_entry(1.5) for _ in range(200)])
        del run_log['iters'][0]['params']
        data = self.get_details(run_log)[-1]
        assert data.startswith('Data: {"type": "pkg", "name": "net-drv-ts"')
        assert data.endswith('...')
        assert len(data) <= len('Data: ') + 500

    def test_violation_outside_iterations(self):
        details = self.get_details({'iters': 'not a list'})
        assert details[1] == 'Element: iters'
        assert not any(line.startswith('Iteration') for line in details)

    def test_violation_of_whole_data(self):
        details = self.get_details([])
        assert details[1] == 'Element: the whole data'


class RunLogSchemaTest(SimpleTestCase):
    def setUp(self):
        self.schema = load_schema('run_log')

    def test_undefined_measurement_values_are_valid(self):
        series = {'aggr': 'series', 'base_units': 'bps', 'multiplier': '1', 'values': [1, None]}
        validate(instance=make_run_log([make_entry(None), series]), schema=self.schema)
