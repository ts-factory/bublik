# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.cache import RunCache
from bublik.core.run.compromised import is_run_compromised
from bublik.core.run.stats import (
    get_run_state,
    get_run_status,
    get_states_by_runs,
    get_stats_by_runs,
)
from bublik.data.models import MetaResult, Project, RunConclusion, RunStatus
from bublik.tests import classification_data as data


@data.isolated_caches
class RunStatesTest(TestCase):
    def setUp(self):
        self.tree = data.TestTree()
        project = Project.objects.create(name='project')
        self.planned, self.compromised, self.empty = (data.run(project) for _ in range(3))

        failed = data.result(self.planned, data.iteration(self.tree.ping))
        for test in (self.tree.ping, self.tree.reset):
            data.result(self.planned, data.iteration(test), 'PASSED', unexpected=False)
        self._add_meta(self.planned, data.meta('label', RunStatus.DONE, 'RUN_STATUS'))
        self._add_meta(self.planned, data.meta('count', '10', 'expected_items'))
        self._add_meta(failed, data.meta('count', '2', 'expected_items_prologue'))

        data.result(
            self.compromised,
            data.iteration(self.tree.ping),
            'PASSED',
            unexpected=False,
        )
        self._add_meta(self.compromised, data.meta('note', None, 'compromised'))

        self.runs = [self.planned, self.compromised, self.empty]

    def _add_meta(self, result, meta):
        MetaResult.objects.create(result=result, meta=meta)

    def test_each_run_gets_its_own_statistics(self):
        assert get_stats_by_runs(self.runs) == {
            self.planned.id: {
                'total': 3,
                'unexpected': 1,
                'total_expected': 10,
                'progress': 0.5,
            },
            self.compromised.id: {'total': 1, 'unexpected': 0},
            self.empty.id: {'total': 0, 'unexpected': 0},
        }

    def test_cached_statistics_are_not_calculated_again(self):
        cached = {'total': 100, 'unexpected': 50}
        RunCache.by_obj(self.planned, 'stats_sum').data = cached

        stats = get_stats_by_runs(self.runs)

        assert stats[self.planned.id] == cached
        assert stats[self.compromised.id] == {'total': 1, 'unexpected': 0}
        assert RunCache.by_obj(self.compromised, 'stats_sum').data == {
            'total': 1,
            'unexpected': 0,
        }

    def test_each_run_gets_its_own_state(self):
        states = get_states_by_runs(self.runs)

        assert {run_id: state.conclusion for run_id, state in states.items()} == {
            self.planned.id: RunConclusion.WARNING,
            self.compromised.id: RunConclusion.COMPROMISED,
            self.empty.id: RunConclusion.ERROR,
        }
        assert states[self.planned.id].status == RunStatus.DONE
        assert states[self.compromised.id].status is None
        assert not states[self.planned.id].compromised

    def test_the_state_of_one_run_is_the_same(self):
        states = get_states_by_runs(self.runs)

        for run in self.runs:
            assert get_run_state(run) == states[run.id]
            assert get_run_status(run) == states[run.id].status
            assert is_run_compromised(run) == states[run.id].compromised
