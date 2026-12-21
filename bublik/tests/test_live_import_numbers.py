# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import collections
from datetime import datetime, timezone
from unittest import mock

from django.test import SimpleTestCase

from bublik.core.importruns.live import context
from bublik.core.importruns.live.plan_tracking import PlanItem, PlanTracker


def node(name, node_type='test', **kwargs):
    return {'name': name, 'type': node_type, **kwargs}


# The names of the items are unique, so an item is told by its name
PLAN = node(
    'suite',
    'pkg',
    children=[
        node(
            'net',
            'pkg',
            prologue=node('prologue'),
            children=[node('ping'), node('reset')],
            epilogue=node('epilogue'),
        ),
        node('perf', 'pkg', children=[node('tx'), node('rx')]),
    ],
)
PLAN_IDS = {
    name: plan_id
    for plan_id, name in enumerate(
        ('suite', 'net', 'prologue', 'ping', 'reset', 'epilogue', 'perf', 'tx', 'rx'),
    )
}
PARENTS = {
    'net': 'suite',
    'prologue': 'net',
    'ping': 'net',
    'reset': 'net',
    'epilogue': 'net',
    'perf': 'suite',
    'tx': 'perf',
    'rx': 'perf',
}
# The test iteration number of the items made up for lost events
LOST_ITEM_TIN = -2

PACKAGES = ('suite', 'net', 'perf')

ALL_EXECUTED = tuple(PLAN_IDS)
# TE leaves out the tests of a package whose prologue has failed
PROLOGUE_FAILED = ('suite', 'net', 'prologue', 'epilogue', 'perf', 'tx', 'rx')


class LiveImportNumbersTest(SimpleTestCase):
    """
    The items of a run imported live have the numbers that TE has given them, even
    if some events are lost.
    """

    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        for name in ('add_test', 'add_iteration', 'add_expected_result'):
            mock.patch.object(context, name).start()
        mock.patch.object(
            context,
            'add_iteration_result',
            side_effect=self._add_result,
        ).start()
        self.results = []
        self.add_test = context.add_test
        self.add_obtained = mock.patch.object(context, 'add_obtained_result').start()

        # Created without the metadata, which is not relevant here
        self.ctx = context.LiveLogContext.__new__(context.LiveLogContext)
        self.ctx.run = mock.Mock()
        self.ctx.project = mock.Mock()
        self.ctx.last_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.ctx.plan_tracker = PlanTracker(PlanItem(PLAN))
        self.ctx.test_stack = collections.deque()
        self.ctx.max_node_id = 0
        self.ctx.node_conv = context.NodeIDConverter()

    def _add_result(self, **kwargs):
        self.results.append(mock.Mock(**kwargs))
        return self.results[-1]

    @staticmethod
    def _events(executed):
        """The events of a run, as (whether it is a start, name) of each."""
        events = []
        running = []
        for name in executed:
            while running and running[-1] != PARENTS[name]:
                events.append((False, running.pop()))
            events.append((True, name))
            running.append(name)
        return events + [(False, name) for name in reversed(running)]

    def _run(self, executed, lost_starts=(), lost_ends=()):
        """Import a run and return the numbers of its items: received and lost ones."""
        ids = {name: number for number, name in enumerate(executed, 1)}
        for start, name in self._events(executed):
            if name in (lost_starts if start else lost_ends):
                continue
            event = {
                'type': 'test_start' if start else 'test_end',
                'id': ids[name],
                'parent': ids.get(PARENTS.get(name), 0),
                'plan_id': PLAN_IDS[name],
                'ts': 1767225600,
            }
            if start:
                event['name'] = name
                event['node_type'] = 'pkg' if name in PACKAGES else 'test'
            else:
                event['obtained'] = {'status': 'PASSED'}
            self.ctx.feed([event])

        assert not self.ctx.test_stack
        received, lost = {}, {}
        for test, result in zip(self.add_test.call_args_list, self.results):
            items = lost if result.tin == LOST_ITEM_TIN else received
            items[test.args[0]] = result.exec_seqno
        assert received == {
            name: number for name, number in ids.items() if name not in lost_starts
        }
        # The lost items that are added have the numbers of the log as well
        assert lost.items() <= ids.items()
        return set(lost)

    def test_no_events_lost(self):
        assert self._run(ALL_EXECUTED) == set()
        self.add_obtained.assert_called()

    def test_no_events_lost_after_failed_prologue(self):
        assert self._run(PROLOGUE_FAILED) == set()

    def test_lost_items_are_added_if_all_are_executed(self):
        lost = {'prologue', 'ping'}
        assert self._run(ALL_EXECUTED, lost, lost) == lost

    def test_lost_items_of_several_packages_are_added(self):
        lost = {'reset', 'epilogue', 'perf', 'tx'}
        assert self._run(ALL_EXECUTED, lost, {'net', 'reset', 'epilogue', 'tx'}) == lost

    def test_items_not_executed_are_not_added(self):
        assert self._run(PROLOGUE_FAILED, {'prologue'}, {'prologue'}) == set()

    def test_lost_parent_is_added(self):
        lost = {'prologue', 'epilogue', 'perf'}
        assert self._run(PROLOGUE_FAILED, lost, lost - {'perf'}) == {'perf'}

    def test_lost_start_of_test(self):
        assert self._run(ALL_EXECUTED, {'ping'}) == {'ping'}

    def test_lost_start_of_test_after_items_not_executed(self):
        assert self._run(PROLOGUE_FAILED, {'prologue', 'epilogue'}, {'prologue'}) == {
            'epilogue',
        }

    def test_lost_end_of_test(self):
        assert self._run(PROLOGUE_FAILED, lost_ends={'prologue'}) == set()

    def test_lost_end_of_last_test(self):
        assert self._run(ALL_EXECUTED, lost_ends={'rx', 'perf'}) == set()

    def test_lost_end_of_package_after_failed_prologue(self):
        # Nothing is executed after the prologue, so no number is missing
        executed = ('suite', 'net', 'prologue', 'perf', 'tx', 'rx')
        assert self._run(executed, lost_ends={'net'}) == set()

    def test_lost_package_after_failed_prologue(self):
        executed = ('suite', 'net', 'prologue', 'perf', 'tx', 'rx')
        assert self._run(executed, {'net'}, {'net'}) == {'net'}
        suite, _, _, perf = self.results[:4]
        assert perf.parent_package is suite

    def test_end_of_package_after_lost_items(self):
        # The end of a package does not tell how many of its items were executed
        lost = {'reset', 'epilogue'}
        assert self._run(ALL_EXECUTED, lost, lost) == set()

    def test_lost_items_after_end_of_package_with_lost_items(self):
        # There are as many items in the second package as unused numbers, but some
        # of the numbers belong to the lost items of the first one
        lost = {'reset', 'epilogue', 'perf', 'tx', 'rx'}
        assert self._run(ALL_EXECUTED, lost, lost - {'perf'}) == {'perf'}

    def test_guessed_number_of_lost_parent_is_corrected(self):
        # The number of the suite is not known until its end
        lost = {'suite', 'net', 'prologue', 'epilogue', 'perf'}
        lost_ends = {'net', 'prologue', 'epilogue'}
        assert self._run(PROLOGUE_FAILED, lost, lost_ends) == {'suite', 'perf'}

    def test_lost_beginning_of_run(self):
        lost = {'suite', 'net', 'prologue'}
        assert self._run(ALL_EXECUTED, lost, {'prologue'}) == lost
