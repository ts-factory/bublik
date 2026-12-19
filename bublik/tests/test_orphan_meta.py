# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.data.models import (
    Expectation,
    ExpectMeta,
    Measurement,
    Meta,
    MetaCategory,
    MetaResult,
    MetaTest,
    Test,
    View,
)
from bublik.tests.fake_generator import gen_test_iteration_result_simple


class OrphanMetaTest(TestCase):
    def setUp(self):
        self.meta = Meta.objects.create(type='result', value='CORED', hash='cored')
        self.result = gen_test_iteration_result_simple('2077.01.01')
        MetaResult.objects.create(meta=self.meta, result=self.result)

    def drop_result_meta(self):
        MetaResult.objects.filter(meta=self.meta, result=self.result).delete()

    def meta_exists(self):
        return Meta.objects.filter(id=self.meta.id).exists()

    def test_meta_used_by_nothing_else_is_deleted(self):
        self.drop_result_meta()
        assert not self.meta_exists()

    def test_meta_used_by_another_result_is_kept(self):
        MetaResult.objects.create(
            meta=self.meta,
            result=gen_test_iteration_result_simple('2077.01.02'),
        )
        self.drop_result_meta()
        assert self.meta_exists()

    def test_meta_of_an_expectation_is_kept_with_it(self):
        expectation = Expectation.objects.create(hash='expectation')
        ExpectMeta.objects.create(expectation=expectation, meta=self.meta)
        self.drop_result_meta()
        assert self.meta_exists()
        assert ExpectMeta.objects.filter(expectation=expectation, meta=self.meta).exists()

    def test_meta_of_a_measurement_is_kept_with_it(self):
        measurement = Measurement.objects.create(hash='measurement')
        measurement.metas.add(self.meta)
        self.drop_result_meta()
        assert self.meta_exists()
        assert measurement.metas.filter(id=self.meta.id).exists()

    def test_meta_of_a_view_is_kept_with_it(self):
        view = View.objects.create(hash='view')
        view.metas.add(self.meta)
        self.drop_result_meta()
        assert self.meta_exists()
        assert view.metas.filter(id=self.meta.id).exists()

    def test_meta_left_only_in_a_category_is_deleted(self):
        category = MetaCategory.objects.create(name='category', type='result')
        category.metas.add(self.meta)
        self.drop_result_meta()
        assert not self.meta_exists()

    def test_meta_of_a_test_is_kept_when_its_last_result_is_dropped(self):
        MetaTest.objects.create(meta=self.meta, test=Test.objects.create(name='test'), serial=0)
        self.drop_result_meta()
        assert self.meta_exists()

    def test_meta_of_a_result_is_kept_when_its_last_test_is_dropped(self):
        MetaTest.objects.create(meta=self.meta, test=Test.objects.create(name='test'), serial=0)
        MetaTest.objects.filter(meta=self.meta).delete()
        assert self.meta_exists()
