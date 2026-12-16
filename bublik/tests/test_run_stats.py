# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.conf import settings
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from bublik.core.cache import RunCache
from bublik.core.run.stats import get_run_stats_detailed
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class RunStatsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = models.Project.objects.create(name='proj')
        cls.tests = data.TestTree()
        cls.run_row = data.run(cls.project)
        cls.suite = cls.node(cls.tests.suite_iteration)
        cls.net = cls.node(cls.tests.net_iteration, cls.suite)

    @classmethod
    def node(cls, iteration, parent=None):
        node = data.result(cls.run_row, iteration, unexpected=False)
        node.meta_results.all().delete()
        node.parent_package = parent
        node.save()
        return node

    def add(self, test, status='PASSED', unexpected=False, parent=None):
        result = data.result(
            self.run_row, data.iteration(test), status=status, unexpected=unexpected
        )
        result.parent_package = parent or self.net
        result.save()
        return result

    def tree(self, *requirements):
        for key in ('stats', 'stats_reqs'):
            del RunCache.by_obj(self.run_row, key).data
        return get_run_stats_detailed(
            self.run_row.id, settings.QUERY_DELIMITER.join(requirements)
        )

    def groups(self):
        net = self.tree()['children'][0]
        return [(child['test_name'], self.told(child)) for child in net['children']]

    @staticmethod
    def told(node):
        return {name: count for name, count in node['stats'].items() if count}

    def test_iterations_in_a_row_are_one_node(self):
        first = self.add(self.tests.ping)
        self.add(self.tests.ping, 'FAILED', unexpected=True)
        self.add(self.tests.reset, 'SKIPPED')
        self.add(self.tests.ping, 'KILLED', unexpected=True)
        self.assertEqual(
            self.groups(),
            [
                ('ping', {'passed': 1, 'failed_unexpected': 1}),
                ('reset', {'skipped': 1}),
                ('ping', {'abnormal': 1}),
            ],
        )
        tree = self.tree()
        self.assertEqual(
            self.told(tree),
            {'passed': 1, 'failed_unexpected': 1, 'skipped': 1, 'abnormal': 1},
        )
        ping = tree['children'][0]['children'][0]
        self.assertEqual(ping['result_id'], first.id)
        self.assertEqual(ping['path'], ['suite', 'net', 'ping'])

    def test_packages_with_nothing_to_count_are_left_out_unless_going(self):
        self.assertIsNone(self.tree())
        models.TestIterationResult.objects.filter(
            id__in=[self.suite.id, self.net.id],
        ).update(finish=None)
        running = self.add(self.tests.ping)
        running.meta_results.all().delete()
        self.assertEqual(self.groups(), [('ping', {})])

    def test_only_results_meeting_all_requirements_are_counted(self):
        both, one = self.add(self.tests.ping), self.add(self.tests.ping)
        for result, requirement in ((both, 'R1'), (both, 'R2'), (one, 'R1')):
            models.MetaResult.objects.create(
                result=result, meta=data.meta('requirement', requirement)
            )
        self.assertEqual(self.tree('R1')['stats']['passed'], 2)
        self.assertEqual(self.tree('R1', 'R2')['stats']['passed'], 1)
        self.assertIsNone(self.tree('R1', 'unknown'))

    def test_the_queries_do_not_grow_with_the_run(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                self.tree()
            return len(captured)

        self.add(self.tests.ping)
        few = queries()
        for test in (self.tests.reset, self.tests.ping) * 5:
            self.add(test, 'FAILED', unexpected=True)
        self.assertEqual(queries(), few)

    def test_stats_of_a_run_still_going_are_kept_for_moments(self):
        live = data.run(self.project)
        live.finish = None
        live.save()
        for key, kept in (('stats', {'total': 1}), ('stats_reqs', None)):
            RunCache.by_obj(live, key).data = {'total': 1}
            self.assertEqual(RunCache.by_obj(live, key).data, kept)
