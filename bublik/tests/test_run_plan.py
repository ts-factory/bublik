# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import SimpleTestCase
from django.test.utils import override_settings

from bublik.core.importruns.live.plan_tracking import PlanItem
from bublik.core.live_logs.services import LiveLogsService
from bublik.core.run.plan import _Plan, save_imported_plan
from bublik.core.run.services import RunService
from bublik.core.tree.services import TreeService
from bublik.data.models import RunPlan
from bublik.tests.test_live_logs_feed import LiveFeedTestCase


# Plan IDs: root 0, prologue 1, A 2, t1 3-5 (three iterations), the nameless
# session 6, t2 7, t3 8, epilogue 9.
PLAN = {
    'type': 'pkg',
    'name': 'root',
    'prologue': {'type': 'test', 'name': 'prologue'},
    'children': [
        {
            'type': 'pkg',
            'name': 'A',
            'children': [{'type': 'test', 'name': 't1', 'iterations': 3}],
        },
        {'type': 'session', 'name': '', 'children': [{'type': 'test', 'name': 't2'}]},
        {'type': 'test', 'name': 't3'},
    ],
    'epilogue': {'type': 'test', 'name': 'epilogue'},
}

# Plan IDs: root 0, then keepalive 1, a 2, keepalive 3, a 4, keepalive 5 (of
# the skipped test, which takes none), keepalive 6, b 7.
KEEPALIVE_PLAN = {
    'type': 'pkg',
    'name': 'root',
    'keepalive': {'type': 'test', 'name': 'ka'},
    'children': [
        {'type': 'test', 'name': 'a', 'iterations': 2},
        {'type': 'skipped', 'name': 's'},
        {'type': 'test', 'name': 'b'},
    ],
}


def shape(nodes):
    """(plan ID, name, type, iterations, children) of planned nodes, nested.

    A test that stands for several iterations has the plan ID of the last.
    """
    return [
        (node.plan_id, node.name, node.type, node.iterations, shape(node.children))
        for node in nodes
    ]


class PlanWalkTest(SimpleTestCase):
    def pending(self, plan, groups, last_plan_id):
        return {
            result_id: shape(nodes)
            for result_id, nodes in _Plan(plan).pending(groups, last_plan_id).items()
        }

    def test_plan_ids_are_those_of_the_import(self):
        for plan in (PLAN, KEEPALIVE_PLAN):
            self.assertEqual(_Plan(plan).size(plan), PlanItem(plan).tree_nodes_num())

    def test_nothing_is_placed_before_the_run_starts(self):
        self.assertEqual(self.pending(PLAN, {}, -1), {})

    def test_what_is_left_goes_under_the_started_packages(self):
        self.assertEqual(
            self.pending(PLAN, {0: 100, 2: 200}, 3),
            {
                200: [(5, 't1', 'test', 2, [])],
                100: [
                    (6, 'session', 'session', 1, [(7, 't2', 'test', 1, [])]),
                    (8, 't3', 'test', 1, []),
                    (9, 'epilogue', 'test', 1, []),
                ],
            },
        )

    def test_a_package_that_has_all_run_has_nothing_left(self):
        self.assertEqual(
            self.pending(PLAN, {0: 100, 2: 200, 6: 300}, 6),
            {
                300: [(7, 't2', 'test', 1, [])],
                100: [(8, 't3', 'test', 1, []), (9, 'epilogue', 'test', 1, [])],
            },
        )

    def test_nothing_is_left_once_the_last_item_starts(self):
        self.assertEqual(self.pending(PLAN, {0: 100, 2: 200, 6: 300}, 9), {})

    def test_a_package_not_seen_starting_gets_nothing(self):
        self.assertEqual(
            self.pending(PLAN, {0: 100}, 3),
            {
                100: [
                    (6, 'session', 'session', 1, [(7, 't2', 'test', 1, [])]),
                    (8, 't3', 'test', 1, []),
                    (9, 'epilogue', 'test', 1, []),
                ],
            },
        )

    def test_keepalives_are_counted_not_shown_and_skipped_tests_neither(self):
        self.assertEqual(
            self.pending(KEEPALIVE_PLAN, {0: 100}, 0),
            {100: [(4, 'a', 'test', 2, []), (7, 'b', 'test', 1, [])]},
        )
        self.assertEqual(
            self.pending(KEEPALIVE_PLAN, {0: 100}, 2),
            {100: [(4, 'a', 'test', 1, []), (7, 'b', 'test', 1, [])]},
        )

    def test_iterations_left_keep_the_id_of_their_node(self):
        # t1 runs three times: the node of those left goes by the last one.
        self.assertEqual(
            self.pending(PLAN, {0: 100, 2: 200}, 2)[200],
            [(5, 't1', 'test', 3, [])],
        )
        self.assertEqual(
            self.pending(PLAN, {0: 100, 2: 200}, 4)[200],
            [(5, 't1', 'test', 1, [])],
        )


class LivePlanTest(LiveFeedTestCase):
    """Package ``suite`` (plan ID 0) holds tests ``first`` (1) and ``second`` (2)."""

    def planned_in_tree(self):
        tree = TreeService.get_tree(self.live_run().id).tree
        return {
            node.id: (node.name, node.entity, node.iterations)
            for node in tree.values()
            if node.planned
        }

    def test_the_tests_yet_to_run_are_in_the_tree(self):
        self.upload_to('first_row1')
        self.assertEqual(self.planned_in_tree(), {-3: ('second', 'test', 1)})
        tree = TreeService.get_tree(self.live_run().id).tree
        suite = self.results()['suite']
        self.assertEqual(tree[suite.id].children[-1], -3)
        self.assertIsNone(tree[-3].start)

        self.upload_to('second_row1')
        self.assertEqual(self.planned_in_tree(), {})

    def test_the_tests_yet_to_run_are_in_the_run_stats(self):
        self.upload_to('first_row1')
        stats = RunService.get_run_stats(self.live_run().id)
        self.assertEqual(stats.planned_tests, 1)
        planned = [child for child in stats.children if child.planned]
        self.assertEqual(
            [(c.test_name, c.result_id, c.planned_tests) for c in planned],
            [
                ('second', -3, 1),
            ],
        )
        self.assertEqual(planned[0].path, ['suite', 'second'])
        self.assertIsNone(planned[0].test_id)

    def test_a_requirements_filter_leaves_them_out(self):
        self.upload_to('first_row1')
        stats = RunService.get_run_stats(self.live_run().id, 'REQ')
        self.assertFalse(stats and any(child.planned for child in stats.children))

    def test_the_plan_goes_once_the_run_ends(self):
        self.upload_to('first_row1')
        self.assertTrue(RunPlan.objects.filter(run=self.live_run()).exists())
        self.upload(len(self.log))
        self.assertFalse(RunPlan.objects.filter(run=self.live_run()).exists())

    def test_the_plan_goes_once_the_run_is_aborted(self):
        self.upload_to('first_row1')
        LiveLogsService.abort(self.key)
        self.assertFalse(RunPlan.objects.filter(run=self.live_run()).exists())

    def test_nothing_planned_is_shown_with_live_logs_off(self):
        self.upload_to('first_row1')
        with override_settings(LIVE_LOGS_ENABLED=False):
            self.assertEqual(self.planned_in_tree(), {})
            self.assertEqual(RunService.get_run_stats(self.live_run().id).planned_tests, 0)

    def test_an_import_of_a_run_still_going_keeps_its_plan(self):
        self.upload_to('first_row1')
        run = self.live_run()
        RunPlan.objects.filter(run=run).delete()
        run_log = {
            'plan': PLAN_OF_FIXTURE,
            'iters': [
                {
                    'type': 'pkg',
                    'plan_id': 0,
                    'test_id': 1,
                    'iters': [{'type': 'test', 'plan_id': 1, 'test_id': 2, 'iters': []}],
                },
            ],
        }
        save_imported_plan(run, run_log)
        run_plan = RunPlan.objects.get(run=run)
        self.assertEqual(run_plan.groups, {'0': self.results()['suite'].id})
        self.assertEqual(run_plan.last_plan_id, 1)
        self.assertEqual(self.planned_in_tree(), {-3: ('second', 'test', 1)})

        RunPlan.objects.filter(run=run).delete()
        with override_settings(LIVE_LOGS_ENABLED=False):
            save_imported_plan(run, run_log)
        self.assertFalse(RunPlan.objects.filter(run=run).exists())


PLAN_OF_FIXTURE = {
    'type': 'pkg',
    'name': 'suite',
    'children': [{'type': 'test', 'name': 'first'}, {'type': 'test', 'name': 'second'}],
}
