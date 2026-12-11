# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from concurrent.futures import ThreadPoolExecutor
import logging
from pprint import pformat
import time
from unittest import mock

from django.db import connection
from django.test import TestCase
import psycopg2

from bublik.core.importruns.stats import collect_import_stats
from bublik.core.shortcuts import serialize
from bublik.data import models
from bublik.data.serializers import (
    ExpectationSerializer,
    MeasurementSerializer,
    MetaSerializer,
    ViewSerializer,
)
from bublik.tests.fake_generator import gen_expectation_data, gen_meta_data


logger = logging.getLogger()


class HashSystemTest(TestCase):
    """Test hash system based on HashedModelSerializer."""

    def test_generate_hash(self):
        """
        Check that a hash generated in HashedModelSerializer does not depend
        on the ordering: neither dict keys nor its nested lists order.
        It should be also true in case of dict - for any named iterable
        in case of list - for any iterable.
        """

        logger.info('TEST: Compare hashes of 3 the same dicts with unordered elements')

        d1 = {'metas': [{'name': 0, 'value': [0, 1, 2]}, {'name': 1}]}
        d2 = {'metas': [{'value': [0, 1, 2], 'name': 0}, {'name': 1}]}
        d3 = {'metas': [{'name': 1}, {'name': 0, 'value': [2, 0, 1]}]}

        h1 = MeasurementSerializer().create_hash(d1)
        h2 = MeasurementSerializer().create_hash(d2)
        h3 = MeasurementSerializer().create_hash(d3)

        logger.info(f'{d1} -> {h1}')
        logger.info(f'{d2} -> {h2}')
        logger.info(f'{d3} -> {h3}')

        self.assertTrue(h1 == h2 == h3)
        logger.info('PASSED')

    def test_create_hashed_object(self):
        """Get or create hashed object through serializer."""

        logger.info('TEST: Create hashed objects')

        def test(serializer_class, data):
            model = serializer_class.Meta.model

            logger.info(f'Create {model._meta.object_name} object')
            logger.info(f'Incoming data:\n{pformat(data)}')

            serializer = serialize(serializer_class, data)
            o, _ = serializer.get_or_create()

            logger.info(f'Serialized data:\n{pformat(serializer.data)}')
            logger.info(f'Hash: {o.hash}')

            self.assertIsInstance(o, model)

        test(MetaSerializer, gen_meta_data())
        test(ExpectationSerializer, gen_expectation_data())

        logger.info('PASSED')

    def test_update_hashed_object(self):
        """
        Update hashed object through serializer.
        Check whether its hash was updated properly.
        """

        logger.info('TEST: Check hash recalculation after instance updating')

        ms = serialize(MetaSerializer, gen_meta_data(set_data={'value': 'init'}))
        logger.info(f'Create Meta object:\n{pformat(ms.validated_data)}')

        m1, _ = ms.get_or_create()
        m1_hash = m1.hash
        logger.info(f'Hash: {m1_hash}')

        logger.info("Update with value='new'")
        ms2 = serialize(MetaSerializer, instance=m1, data={'value': 'new'}, partial=True)
        m2 = ms2.update(m1, ms2.validated_data)
        m2_hash = m2.hash
        logger.info(f'Value: {m2.value}, hash: {m2_hash}')

        logger.info("Update again with value='init'")
        ms3 = serialize(MetaSerializer, instance=m2, data={'value': 'init'}, partial=True)
        ms3.save()
        m3 = ms3.update_hash()
        m3_hash = m3.hash
        logger.info(f'Value: {m3.value}, hash: {m3_hash}')

        self.assertTrue(m1_hash == m3_hash != m2_hash)
        logger.info('PASSED')

    def test_update_many_hashed(self):
        """Recalculate hashes for a queryset through its model serializer."""

        logger.info('TEST: Recalculate hashes for a set of hashed objects')

        for i in range(3):
            serializer = serialize(MetaSerializer, gen_meta_data(i))
            serializer.get_or_create()

        metas = models.Meta.objects
        hashes_before_update = list(metas.all().values_list('hash', flat=True))
        MetaSerializer.update_hash_for_many()
        hashes_after_update = list(metas.all().values_list('hash', flat=True))

        self.assertListEqual(hashes_before_update, hashes_after_update, msg='PASS')
        logger.info('PASSED')


class CreatedObjectStatsTest(TestCase):
    """An object inserted past Model.save() is still counted as created."""

    def test_a_created_measurement_is_counted_once(self):
        with collect_import_stats() as stats:
            for _ in range(2):
                metas = [{'name': 'name', 'type': 'measurement_subject', 'value': 'counted'}]
                serialize(MeasurementSerializer, {'metas': metas}).get_or_create()

        self.assertEqual(stats.counts['created_meas_obj'], 1)


class ConcurrentCreateTest(TestCase):
    """
    Another import commits the same hashed object while this one makes it:
    the unique hash fails this insert, and the object made is taken instead.
    """

    table = 'bublik_meta'

    def make_serializer(self):
        return serialize(
            MetaSerializer,
            {'name': 'CFG', 'type': 'label', 'value': f'concurrent-{self._testMethodName}'},
        )

    def columns(self):
        """The columns of the object the other import inserts."""
        data = self.serializer.validated_data_and_hash
        return {k: data[k] for k in ('name', 'type', 'value', 'comment', 'hash')}

    def setUp(self):
        self.serializer = self.make_serializer()
        self.hash = self.serializer.validated_data_and_hash['hash']

    def insert_elsewhere(self, other):
        """Insert the same object on another connection, leaving it uncommitted."""
        columns = self.columns()
        with other.cursor() as cursor:
            cursor.execute(
                f'INSERT INTO {self.table} ({", ".join(columns)}) '
                f'VALUES ({", ".join(["%s"] * len(columns))}) RETURNING id',
                list(columns.values()),
            )
            object_id = cursor.fetchone()[0]
        self.addCleanup(self.delete_elsewhere, object_id)
        return object_id

    def commit_elsewhere(self):
        """Insert the same object on a connection of its own, and commit it."""
        other = psycopg2.connect(**connection.get_connection_params())
        try:
            with other:
                return self.insert_elsewhere(other)
        finally:
            other.close()

    def delete_elsewhere(self, object_id):
        other = psycopg2.connect(**connection.get_connection_params())
        try:
            with other, other.cursor() as cursor:
                cursor.execute(f'DELETE FROM {self.table} WHERE id = %s', [object_id])
        finally:
            other.close()

    def test_an_object_committed_after_the_lookup_is_taken(self):
        lookup = self.serializer.get_or_none
        made_elsewhere = []

        def lookup_then_lose_the_race(**kwargs):
            found = lookup(**kwargs)
            if not made_elsewhere:
                made_elsewhere.append(self.commit_elsewhere())
            return found

        with mock.patch.object(self.serializer, 'get_or_none', lookup_then_lose_the_race):
            obj, created = self.serializer.get_or_create()

        self.assertFalse(created)
        self.assertEqual(obj.id, made_elsewhere[0])
        # The transaction is still usable.
        model = self.serializer.Meta.model
        self.assertEqual(model.objects.filter(hash=self.hash).count(), 1)

    def test_an_object_another_import_is_making_is_waited_for(self):
        other = psycopg2.connect(**connection.get_connection_params())
        self.addCleanup(other.close)
        object_id = self.insert_elsewhere(other)
        # Only this test's own wait counts, the server may have others.
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            waiting_pid = cursor.fetchone()[0]

        def commit_once_waited_for():
            deadline = time.monotonic() + 5
            with other.cursor() as cursor:
                while time.monotonic() < deadline:
                    cursor.execute(
                        'SELECT count(*) FROM pg_locks WHERE NOT granted AND pid = %s',
                        [waiting_pid],
                    )
                    if cursor.fetchone()[0]:
                        break
                    time.sleep(0.05)
            other.commit()

        with ThreadPoolExecutor(max_workers=1) as pool:
            committing = pool.submit(commit_once_waited_for)
            obj, created = self.serializer.get_or_create()
            committing.result()

        self.assertFalse(created)
        self.assertEqual(obj.id, object_id)

    def test_an_earlier_empty_lookup_in_the_transaction_is_not_trusted(self):
        # The import looked the object up earlier in its transaction, and
        # django-cachalot (when installed) keeps that empty answer.
        self.assertIsNone(self.serializer.get_or_none(hash=self.hash))
        object_id = self.commit_elsewhere()

        obj, created = self.serializer.get_or_create()

        self.assertFalse(created)
        self.assertEqual(obj.id, object_id)


class ConcurrentExpectationCreateTest(ConcurrentCreateTest):
    table = 'bublik_expectation'

    def make_serializer(self):
        return serialize(ExpectationSerializer, gen_expectation_data())

    def columns(self):
        return {'hash': self.hash}


class ConcurrentMeasurementCreateTest(ConcurrentCreateTest):
    table = 'bublik_measurement'
    serializer_class = MeasurementSerializer

    def make_serializer(self):
        metas = [{'name': 'name', 'type': 'measurement_subject', 'value': self._testMethodName}]
        return serialize(self.serializer_class, {'metas': metas})

    def columns(self):
        return {'hash': self.hash}


class ConcurrentViewCreateTest(ConcurrentMeasurementCreateTest):
    table = 'bublik_view'
    serializer_class = ViewSerializer
