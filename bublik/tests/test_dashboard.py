# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.dashboard import DashboardService
from bublik.data.models import MetaResult, Project, RunConclusion, RunStatus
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
