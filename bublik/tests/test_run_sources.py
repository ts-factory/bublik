# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.db import DatabaseError
from django.test import TestCase

from bublik.core.run.external_links import get_sources, get_sources_by_runs
from bublik.data.models import (
    Config,
    ConfigTypes,
    GlobalConfigs,
    MetaResult,
    Project,
    Reference,
)
from bublik.tests import classification_data as data


@data.isolated_caches
class RunSourcesTest(TestCase):
    def setUp(self):
        self.tree = data.TestTree()
        self.project = Project.objects.create(name='project')
        self.reference = Reference.objects.create(name='logs', uri='https://logs')

    def _add_log(self, result, path):
        MetaResult.objects.create(
            result=result,
            meta=data.meta('log', path),
            reference=self.reference,
        )

    def test_each_run_gets_its_own_source(self):
        moved_project = Project.objects.create(name='moved')
        Config.objects.create(
            type=ConfigTypes.GLOBAL,
            name=GlobalConfigs.REFERENCES.name,
            project=moved_project,
            is_active=True,
            content={'LOGS_BASES': [{'name': 'logs', 'uri': ['https://new-logs/']}]},
        )
        run, without_log = (data.run(self.project) for _ in range(2))
        moved = data.run(moved_project)
        self._add_log(run, 'old')
        self._add_log(run, 'run')
        self._add_log(moved, 'moved')

        sources = get_sources_by_runs([run, without_log, moved])

        assert sources == {
            run.id: 'https://logsrun',
            without_log.id: None,
            moved.id: 'https://new-logs/moved',
        }
        assert get_sources(run) == sources[run.id]

    def test_the_log_of_the_main_package_is_used_if_the_run_has_none(self):
        run, ambiguous = (data.run(self.project) for _ in range(2))
        self._add_log(data.result(run, self.tree.suite_iteration), '/package')
        for _ in range(2):
            self._add_log(data.result(ambiguous, self.tree.suite_iteration), '/package')

        assert get_sources_by_runs([run, ambiguous]) == {
            run.id: 'https://logs/package',
            ambiguous.id: None,
        }

    def test_no_run_has_a_source_if_their_logs_fail_to_be_got(self):
        run = data.run(self.project)
        self._add_log(run, 'run')

        with mock.patch(
            'bublik.core.run.external_links.get_last_logs_by_results',
            side_effect=DatabaseError,
        ):
            assert get_sources_by_runs([run]) == {run.id: None}
            assert get_sources(run) is None
