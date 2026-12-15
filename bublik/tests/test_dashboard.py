# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase
from rest_framework.test import APIRequestFactory

from bublik.core.dashboard import DashboardService
from bublik.data.models import (
    Config,
    ConfigTypes,
    GlobalConfigs,
    MetaCategory,
    MetaResult,
    Project,
    Reference,
    RunConclusion,
    RunStatus,
)
from bublik.interfaces.api_v2.dashboard import DashboardViewSet
from bublik.tests import classification_data as data


DATE = '2026-12-15'


def dashboard_run(project, *metas):
    """A run of the dashboard date, with the given metas."""
    run = data.run(project)
    for meta in (data.meta('label', DATE, 'CAMPAIGN_DATE'), *metas):
        MetaResult.objects.create(result=run, meta=meta)
    return run


@data.isolated_caches
class DashboardTest(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='project')

    def rows(self, columns):
        dashboard = DashboardService.get_dashboard_data(DATE, columns=columns)
        return {row['context']['run_id']: row for row in dashboard['rows']}

    def test_a_live_run_that_lost_its_import_context_is_shown_with_an_error(self):
        run = dashboard_run(
            self.project,
            data.meta('import', 'live', 'import_mode'),
            data.meta('label', RunStatus.RUNNING, 'RUN_STATUS'),
        )
        run.finish = None
        run.save()

        context = self.rows({})[run.id]['context']

        assert context['status'] == RunStatus.ERROR
        assert context['conclusion'] == RunConclusion.ERROR

    def test_metas_of_runs_of_other_projects_are_not_mixed_up(self):
        other_project = Project.objects.create(name='other')
        mine = data.meta('branch', 'mine', 'branch')
        theirs = data.meta('branch', 'theirs', 'branch')
        for project, meta in ((self.project, mine), (other_project, theirs)):
            category = MetaCategory.objects.create(
                name='Branch',
                type='branch',
                project=project,
            )
            category.metas.add(meta)
        run = dashboard_run(self.project, mine, theirs)
        other_run = dashboard_run(other_project, mine, theirs)

        rows = self.rows({'Branch': {}})

        assert rows[run.id]['row_cells']['Branch'] == {'value': 'mine'}
        assert rows[other_run.id]['row_cells']['Branch'] == {'value': 'theirs'}

    def test_a_column_leads_to_the_report_of_its_run(self):
        Config.objects.create(
            type=ConfigTypes.GLOBAL,
            name=GlobalConfigs.PER_CONF.name,
            is_active=True,
            content={'DASHBOARD_COLUMNS': [{'key': 'total', 'payload': 'go_report'}]},
        )
        report_config = Config.objects.create(
            type=ConfigTypes.REPORT,
            name='report',
            project=self.project,
            is_active=True,
            content={'tests': {'ping': {}}},
        )
        tree = data.TestTree()
        run, other_run = (dashboard_run(self.project) for _ in range(2))
        data.result(run, data.iteration(tree.ping))
        data.result(other_run, data.iteration(tree.reset))

        response = DashboardViewSet.as_view({'get': 'list'})(
            APIRequestFactory().get('/', {'date': DATE}),
        )

        cells = {
            row['context']['run_id']: row['row_cells']['total'] for row in response.data['rows']
        }
        assert cells == {
            run.id: {
                'value': 1,
                'payload': {
                    'url': 'runs',
                    'params': f'{run.id}/report/?config={report_config.id}',
                },
            },
            other_run.id: {'value': 1},
        }

    def test_a_column_leads_to_the_sources_of_its_run(self):
        Config.objects.create(
            type=ConfigTypes.GLOBAL,
            name=GlobalConfigs.PER_CONF.name,
            is_active=True,
            content={'DASHBOARD_COLUMNS': [{'key': 'total', 'payload': 'go_source'}]},
        )
        reference = Reference.objects.create(name='logs', uri='https://logs/')
        runs = [dashboard_run(self.project) for _ in range(2)]
        for run in runs:
            MetaResult.objects.create(
                result=run,
                meta=data.meta('log', f'run-{run.id}'),
                reference=reference,
            )

        response = DashboardViewSet.as_view({'get': 'list'})(
            APIRequestFactory().get('/', {'date': DATE}),
        )

        urls = {
            row['context']['run_id']: row['row_cells']['total']['payload']['url']
            for row in response.data['rows']
        }
        assert urls == {run.id: f'https://logs/run-{run.id}' for run in runs}
