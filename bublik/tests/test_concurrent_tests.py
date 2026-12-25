# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import threading

from django.db import connection, transaction
from django.test import TransactionTestCase

from bublik.core.hash_system import get_or_create_hashed_locked
from bublik.core.run.objects import add_iteration, add_test
from bublik.core.shortcuts import serialize
from bublik.data.models import Measurement, Meta, ResultType, Test, TestIteration, View
from bublik.data.serializers import MeasurementSerializer, ViewSerializer


METAS = {'metas': [{'name': 'name', 'type': 'measurement_subject', 'value': 'throughput'}]}


class ConcurrentTestsTest(TransactionTestCase):
    """Two imports meet a test, its iteration or its measurement first at once."""

    def race(self, manager, lookup, make):
        """
        Make an object in an import that has looked it up before another one
        made and committed it; return both objects.
        """
        looked, made, objects = threading.Event(), threading.Event(), []

        def other():
            try:
                looked.wait(5)
                objects.append(make())
            finally:
                made.set()
                connection.close()

        thread = threading.Thread(target=other)
        thread.start()
        with transaction.atomic():
            # An empty lookup, which django-cachalot keeps for the transaction.
            with self.assertRaises(manager.model.DoesNotExist):
                manager.get(**lookup)
            self.assertIsNone(manager.filter(**lookup).order_by('id').first())
            looked.set()
            made.wait(5)
            objects.append(make())
            self.assertTrue(manager.exists())
        thread.join()
        return objects

    def test_a_test_is_made_once(self):
        suite = add_test('suite', ResultType.PACKAGE, None)
        other, mine = self.race(
            Test.objects,
            {'name': 'new', 'parent': suite, 'result_type': ResultType.conv(ResultType.TEST)},
            lambda: add_test('new', ResultType.TEST, suite),
        )
        self.assertEqual(mine, other)

    def test_an_iteration_is_made_once(self):
        suite = add_test('suite', ResultType.PACKAGE, None)
        root = add_iteration(suite, None, None, None, 0)
        test = add_test('new', ResultType.TEST, suite)
        other, mine = self.race(
            TestIteration.objects,
            {'test': test, 'hash': 'hash'},
            lambda: add_iteration(test, {'a': '1'}, 'hash', root, 1),
        )
        self.assertEqual(mine, other)
        self.assertEqual(TestIteration.objects.filter(test=test).count(), 1)

    def test_a_measurement_and_a_view_are_made_once(self):
        for model, serializer_class in (
            (Measurement, MeasurementSerializer),
            (View, ViewSerializer),
        ):
            with self.subTest(model=model.__name__):
                hash_value = serialize(serializer_class, METAS).validated_data_and_hash['hash']
                other, mine = self.race(
                    model.objects,
                    {'hash': hash_value},
                    lambda cls=serializer_class: get_or_create_hashed_locked(cls, METAS)[0],
                )
                self.assertEqual(mine, other)
                self.assertEqual(model.objects.count(), 1)
                self.assertEqual(mine.metas.get().value, 'throughput')

    def test_of_measurements_made_twice_the_first_is_taken(self):
        first, _ = get_or_create_hashed_locked(MeasurementSerializer, METAS)
        second = Measurement.objects.create(hash=first.hash)
        second.metas.add(Meta.objects.get())
        taken, created = get_or_create_hashed_locked(MeasurementSerializer, METAS)
        self.assertFalse(created)
        self.assertEqual(taken, first)

    def test_two_imports_making_an_iteration_take_turns(self):
        suite = add_test('suite', ResultType.PACKAGE, None)
        root = add_iteration(suite, None, None, None, 0)
        test = add_test('new', ResultType.TEST, suite)
        start, ids = threading.Barrier(4, timeout=10), []

        def one():
            try:
                start.wait()
                with transaction.atomic():
                    ids.append(add_iteration(test, {'a': '1'}, 'hash', root, 1).id)
            finally:
                connection.close()

        threads = [threading.Thread(target=one) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 1)
