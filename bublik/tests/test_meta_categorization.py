# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import threading

from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from bublik.core.meta.categorization import categorize_meta
from bublik.core.run.services import RunService
from bublik.data.models import (
    Config,
    ConfigTypes,
    GlobalConfigs,
    Meta,
    MetaCategory,
    MetaPattern,
    MetaResult,
    Project,
    TestIterationResult,
)


class CategorizeMetaTest(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='project')
        now = timezone.now()
        self.run = TestIterationResult.objects.create(
            start=now,
            finish=now,
            project=self.project,
        )
        self.notes = MetaCategory.objects.create(
            name='Notes',
            type='comment',
            project=self.project,
        )
        self.ts = MetaCategory.objects.create(
            name='Test Suite',
            type='label',
            project=self.project,
        )
        MetaPattern.objects.create(pattern='^TS_NAME$', category=self.ts)

    def comment_categories(self):
        mr = MetaResult.objects.get(result=self.run, meta__type='comment')
        return list(mr.meta.category.values_list('name', flat=True))

    def test_new_run_comment_is_categorized(self):
        RunService.create_run_comment(self.run.id, 'first')

        assert self.comment_categories() == ['Notes']

    def test_updated_run_comment_is_categorized(self):
        RunService.create_run_comment(self.run.id, 'first')
        RunService.create_run_comment(self.run.id, 'second')

        assert self.comment_categories() == ['Notes']

    def test_patterns_are_matched_against_name(self):
        metas = [
            Meta.objects.create(type='label', name=name, value='v', hash=name)
            for name in ('TS_NAME', 'OTHER')
        ]
        unnamed = Meta.objects.create(type='label', name=None, value='v', hash='unnamed')
        for meta in [*metas, unnamed]:
            categorize_meta(meta)

        assert list(self.ts.metas.values_list('name', flat=True)) == ['TS_NAME']


def set_meta_categories(project, content):
    """Make content the meta categories of the project and categorize by it."""
    config, created = Config.objects.get_or_create(
        type=ConfigTypes.GLOBAL,
        name=GlobalConfigs.META.name,
        project=project,
        defaults={'version': 1, 'is_active': True, 'description': '', 'content': content},
    )
    if not created:
        config.content = content
        # Saving an active configuration runs meta_categorization.
        config.save()


class MetaCategorizationTest(TestCase):
    """Categorizing the metas again changes the categories there are."""

    def setUp(self):
        self.project = Project.objects.create(name='project')
        self.metas = {
            name: Meta.objects.create(type='label', name=name, value='v', hash=name)
            for name in ('TS_NAME', 'CFG', 'OTHER')
        }
        set_meta_categories(
            self.project,
            {
                'Test Suite': {'type': 'label', 'set-patterns': ['^TS_NAME$']},
                'Labels': {'type': 'label', 'set-comment': 'Every label'},
                'Dropped': {'type': 'label', 'set-patterns': ['^OTHER$']},
            },
        )

    def categories(self):
        return {
            category.name: (
                category.id,
                category.priority,
                category.comment,
                sorted(category.pattern.values_list('pattern', flat=True)),
                sorted(category.metas.values_list('name', flat=True)),
            )
            for category in MetaCategory.objects.filter(project=self.project)
        }

    def test_metas_are_categorized(self):
        ids = dict(MetaCategory.objects.values_list('name', 'id'))
        assert self.categories() == {
            'Test Suite': (ids['Test Suite'], 4, None, ['^TS_NAME$'], ['TS_NAME']),
            'Labels': (ids['Labels'], 4, 'Every label', [], ['CFG', 'OTHER', 'TS_NAME']),
            'Dropped': (ids['Dropped'], 4, None, ['^OTHER$'], ['OTHER']),
        }

    def test_same_configuration_keeps_the_categories(self):
        categories = self.categories()

        call_command('meta_categorization', project_name=self.project.name)

        assert self.categories() == categories

    def test_changed_configuration_updates_the_categories(self):
        ids = dict(MetaCategory.objects.values_list('name', 'id'))

        set_meta_categories(
            self.project,
            {
                'Test Suite': {
                    'type': 'label',
                    'set-patterns': ['^CFG$', '^OTHER$'],
                    'set-priority': 2,
                    'set-comment': 'What was run',
                },
                'Labels': {'type': 'label', 'set-patterns': ['^TS_']},
                'Added': {'type': 'label'},
            },
        )

        categories = self.categories()
        added = categories.pop('Added')
        assert added[1:] == (4, None, [], ['CFG', 'OTHER', 'TS_NAME'])
        assert added[0] not in ids.values()
        # The categories still configured are those there were.
        assert categories == {
            'Test Suite': (
                ids['Test Suite'],
                2,
                'What was run',
                ['^CFG$', '^OTHER$'],
                ['CFG', 'OTHER'],
            ),
            'Labels': (ids['Labels'], 4, None, ['^TS_'], ['TS_NAME']),
        }

    def test_empty_configuration_removes_the_categories(self):
        set_meta_categories(self.project, {})

        assert self.categories() == {}


class MetaCategorizationDuringImportTest(TransactionTestCase):
    """
    Metas are categorized again while an import has made a meta and linked
    it to a category, and has not committed yet.
    """

    def test_the_import_commits_its_categorized_meta(self):
        project = Project.objects.create(name='project')
        set_meta_categories(project, {'Notes': {'type': 'comment'}})
        linked = threading.Event()
        categorized = threading.Event()
        errors = []

        def import_run():
            try:
                with transaction.atomic():
                    meta = Meta.objects.create(type='comment', value='new', hash='new')
                    categorize_meta(meta)
                    linked.set()
                    categorized.wait(10)
            except Exception as error:
                errors.append(error)
            finally:
                linked.set()
                connection.close()

        thread = threading.Thread(target=import_run)
        thread.start()
        try:
            assert linked.wait(10)
            call_command('meta_categorization', project_name=project.name)
        finally:
            categorized.set()
            thread.join()

        assert errors == [], errors
        notes = MetaCategory.objects.get(project=project)
        assert list(notes.metas.values_list('value', flat=True)) == ['new']
