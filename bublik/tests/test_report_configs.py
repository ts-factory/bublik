# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.history.services import HistoryService
from bublik.core.report.services import ReportService
from bublik.data.models import Config, ConfigTypes, Project
from bublik.tests import classification_data as data


@data.isolated_caches
class ReportConfigsTest(TestCase):
    def setUp(self):
        self.tree = data.TestTree()
        self.project = Project.objects.create(name='project')

    def _config(self, name, *tests, project=None, is_active=True):
        return Config.objects.create(
            type=ConfigTypes.REPORT,
            name=name,
            project=project or self.project,
            is_active=is_active,
            content={'tests': {test: {} for test in tests}},
        )

    def _run(self, *tests, project=None):
        run = data.run(project or self.project)
        for test in tests:
            data.result(run, data.iteration(test))
        return run

    def test_each_run_gets_the_configs_of_its_project_and_tests(self):
        other_project = Project.objects.create(name='other')
        ping = self._config('ping', 'ping')
        both = self._config('both', 'ping', 'reset')
        self._config('inactive', 'ping', is_active=False)
        self._config('other', 'reset', project=other_project)
        ran_ping = self._run(self.tree.ping)
        ran_reset = self._run(self.tree.reset)
        ran_nothing = self._run()
        of_other_project = self._run(self.tree.ping, project=other_project)
        runs = [ran_ping, ran_reset, ran_nothing, of_other_project]

        configs = ReportService.get_configs_by_runs(runs)

        assert {
            run_id: {config.id for config in run_configs}
            for run_id, run_configs in configs.items()
        } == {
            ran_ping.id: {ping.id, both.id},
            ran_reset.id: {both.id},
            ran_nothing.id: set(),
            of_other_project.id: set(),
        }
        assert ReportService.get_most_recent_config_ids_by_runs(runs) == {
            ran_ping.id: both.id,
            ran_reset.id: both.id,
            ran_nothing.id: None,
            of_other_project.id: None,
        }

    def test_runs_are_not_searched_without_configured_tests(self):
        self._config('empty')
        run = self._run(self.tree.ping)

        # Only the configs are got
        with self.assertNumQueries(1):
            assert ReportService.get_configs_for_run_report(run) == []

    def test_history_gives_the_config_of_the_run_of_each_result(self):
        config = self._config('ping', 'ping')
        run = self._run(self.tree.ping)
        run_without_configs = self._run(
            self.tree.ping,
            project=Project.objects.create(name='other'),
        )

        history = HistoryService.get_history('ping')

        assert {result.run_id: result.report_config_id for result in history.results} == {
            run.id: config.id,
            run_without_configs.id: None,
        }
