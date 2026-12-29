# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.cache import ProjectCache
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class LoadProjectTagsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = models.Project.objects.create(name='project')
        cls.other_project = models.Project.objects.create(name='other')
        data.run(
            cls.project,
            tags=[
                ('important', '1'),
                ('relevant', '1'),
                ('irrelevant', '1'),
                ('categorised-elsewhere', '1'),
                ('uncategorised', '1'),
            ],
        )
        data.run(cls.other_project, tags=[('foreign', '1')])

        cls._categorise('important', 3, cls.project)
        cls._categorise('relevant', 9, cls.project)
        cls._categorise('irrelevant', 10, cls.project)
        cls._categorise('categorised-elsewhere', 1, cls.other_project)

    @staticmethod
    def _categorise(tag_name, priority, project):
        category = models.MetaCategory.objects.create(
            name=tag_name,
            type='tag',
            priority=priority,
            project=project,
        )
        category.metas.add(models.Meta.objects.get(type='tag', name=tag_name))

    def _loaded(self, data_key):
        metas_cache = ProjectCache(self.project.id).metas
        metas_cache.load()
        return set(metas_cache.get(data_key).values())

    def test_important_tags_are_those_of_high_priority_in_the_project(self):
        assert self._loaded('important_tags') == {'important=1'}

    def test_relevant_tags_include_those_not_categorised_in_the_project(self):
        assert self._loaded('relevant_tags') == {
            'relevant=1',
            'categorised-elsewhere=1',
            'uncategorised=1',
        }

    def test_all_tags_leave_out_irrelevant_ones(self):
        assert self._loaded('all_tags') == {
            'important=1',
            'relevant=1',
            'categorised-elsewhere=1',
            'uncategorised=1',
        }
