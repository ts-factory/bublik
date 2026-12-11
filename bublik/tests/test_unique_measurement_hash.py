# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


BEFORE = [('data', '0019_alter_taskexecution_status')]
AFTER = [('data', '0020_measurement_view_unique_hash')]


class UniqueMeasurementHashMigrationTest(TransactionTestCase):
    """
    Measurements and views that concurrent imports made twice, with one
    hash, are merged into one before the hash is made unique. A result is
    left with one value of the merged measurement and with no chart view
    twice, as an import expects.
    """

    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def setUp(self):
        apps = self.migrate(BEFORE)
        self.addCleanup(self.migrate, executor_leaf_nodes())

        project = apps.get_model('data', 'Project').objects.create(name='hashes')
        result_model = apps.get_model('data', 'TestIterationResult')
        meta = apps.get_model('data', 'Meta').objects.create(
            name='name',
            type='measurement_subject',
            value='throughput',
            hash='meta-hash',
        )
        measurement_model = apps.get_model('data', 'Measurement')
        view_model = apps.get_model('data', 'View')

        self.results = []
        self.measurements = []
        self.views = []
        for serial in range(2):
            result = result_model.objects.create(start=timezone.now(), project=project)
            measurement = measurement_model.objects.create(hash='measurement-hash')
            measurement.metas.add(meta)
            view = view_model.objects.create(hash='view-hash')
            view.metas.add(meta)
            apps.get_model('data', 'MeasurementResult').objects.create(
                measurement=measurement,
                result=result,
                value=serial,
            )
            apps.get_model('data', 'MeasurementResultList').objects.create(
                measurement=measurement,
                result=result,
                value=[serial],
            )
            apps.get_model('data', 'ChartView').objects.create(
                view=view,
                measurement=measurement,
                result=result,
            )
            self.results.append(result.id)
            self.measurements.append(measurement.id)
            self.views.append(view.id)

        # The first result was imported again: finding its measurement and its
        # view twice, the import took them for missing, and gave the result new
        # values and chart views, of the copies made last.
        again = {'measurement_id': self.measurements[1], 'result_id': self.results[0]}
        apps.get_model('data', 'MeasurementResult').objects.create(**again, value=10)
        apps.get_model('data', 'MeasurementResultList').objects.create(**again, value=[10])
        chart_views = apps.get_model('data', 'ChartView').objects
        chart_views.create(**again, view_id=self.views[1])
        for view in self.views:
            chart_views.create(view_id=view, result_id=self.results[0], type='X')

        # A measurement made once, which the merge is to leave as it is.
        self.other = measurement_model.objects.create(hash='other-hash').id
        for value in (5, 6):
            apps.get_model('data', 'MeasurementResult').objects.create(
                measurement_id=self.other,
                result_id=self.results[0],
                value=value,
            )

    def test_objects_with_one_hash_are_merged(self):
        apps = self.migrate(AFTER)
        measurement_model = apps.get_model('data', 'Measurement')
        view_model = apps.get_model('data', 'View')

        measurement, view = self.measurements[0], self.views[0]
        first, second = self.results

        self.assertCountEqual(
            measurement_model.objects.values_list('id', flat=True),
            [measurement, self.other],
        )
        self.assertEqual(list(view_model.objects.values_list('id', flat=True)), [view])
        # The first result has the value imported last.
        self.assertCountEqual(
            apps.get_model('data', 'MeasurementResult').objects.values_list(
                'result_id',
                'measurement_id',
                'value',
            ),
            [
                (first, measurement, 10),
                (second, measurement, 1),
                (first, self.other, 5),
                (first, self.other, 6),
            ],
        )
        self.assertCountEqual(
            apps.get_model('data', 'MeasurementResultList').objects.values_list(
                'result_id',
                'measurement_id',
                'value',
            ),
            [(first, measurement, [10]), (second, measurement, [1])],
        )
        self.assertCountEqual(
            apps.get_model('data', 'ChartView').objects.values_list(
                'result_id',
                'view_id',
                'measurement_id',
                'type',
            ),
            [
                (first, view, measurement, 'P'),
                (first, view, None, 'X'),
                (second, view, measurement, 'P'),
            ],
        )
        self.assertEqual(
            list(
                measurement_model.objects.get(id=measurement).metas.values_list(
                    'value',
                    flat=True,
                ),
            ),
            ['throughput'],
        )

        with self.assertRaises(IntegrityError), transaction.atomic():
            measurement_model.objects.create(hash='measurement-hash')
        with self.assertRaises(IntegrityError), transaction.atomic():
            view_model.objects.create(hash='view-hash')


def executor_leaf_nodes():
    """The latest migrations, to leave the database as the other tests expect it."""
    executor = MigrationExecutor(connection)
    return executor.loader.graph.leaf_nodes()
