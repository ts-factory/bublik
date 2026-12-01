# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import TestCase

from bublik.core.run.compromised import is_run_compromised, mark_run_compromised
from bublik.data.models import Project
from bublik.interfaces.celery.tasks import meta_categorization
from bublik.tests import classification_data as data


@data.isolated_caches
class MarkRunCompromisedTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = Project.objects.create(name='proj')
        cls.run_row = data.run(cls.project)

    def test_the_categorization_starts_once_the_mark_is_committed(self):
        with mock.patch.object(meta_categorization, 'delay') as delay:
            with self.captureOnCommitCallbacks() as callbacks:
                mark_run_compromised(self.run_row.id, 'broken rig', None, None)

            assert is_run_compromised(self.run_row.id)
            delay.assert_not_called()

            for callback in callbacks:
                callback()
            delay.assert_called_once_with('proj')
