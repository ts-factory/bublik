# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.cache import RunCache
from bublik.core.run.stats import get_run_stats_detailed
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class RunStatsUntriagedTest(TestCase):
    """
    The untriaged counter of the run statistics: the failures of a test
    carrying no stamp, summed into its package.
    """

    @classmethod
    def setUpTestData(cls):
        project = models.Project.objects.create(name='proj')
        cls.tree = data.TestTree()
        cls.run_row = data.run(project)
        package = data.result(
            cls.run_row,
            cls.tree.net_iteration,
            status='PASSED',
            unexpected=False,
        )
        ping = data.iteration(cls.tree.ping)
        cls.failed = data.result(cls.run_row, ping)
        cls.other_failed = data.result(cls.run_row, ping)
        data.result(cls.run_row, ping, status='PASSED', unexpected=False)
        data.result(cls.run_row, data.iteration(cls.tree.reset))
        models.TestIterationResult.objects.filter(test_run=cls.run_row).exclude(
            id=package.id,
        ).update(parent_package=package)
        cls.issue = data.issue(project)

    def _untriaged(self):
        package = get_run_stats_detailed(self.run_row.id)
        return {
            'net': package['stats']['untriaged'],
            **{test['test_name']: test['stats']['untriaged'] for test in package['children']},
        }

    def test_failures_without_stamps_are_counted(self):
        assert self._untriaged() == {'net': 3, 'ping': 2, 'reset': 1}

    def test_a_stamp_takes_a_failure_out_whatever_its_rule_decides(self):
        # Neither stamp suppresses the failure: it stays unexpected.
        data.stamp(self.failed, data.rule(self.issue, self.tree.ping, expected=None))
        data.stamp(self.other_failed, data.rule(self.issue, self.tree.ping, expected=False))
        assert self._untriaged() == {'net': 1, 'ping': 0, 'reset': 1}

    def test_statistics_cached_without_the_counter_are_rebuilt(self):
        cache = RunCache.by_obj(self.run_row, 'stats')
        package = get_run_stats_detailed(self.run_row.id)
        del package['stats']['untriaged']
        cache.data = package
        assert 'untriaged' not in RunCache.by_obj(self.run_row, 'stats').data['stats']
        assert self._untriaged() == {'net': 3, 'ping': 2, 'reset': 1}

    def test_a_package_with_no_counted_result_stays_out(self):
        # A status of no group is counted in no other counter, so its package
        # had no row before this one: the untriaged alone do not give it one.
        package = models.TestIterationResult.objects.get(
            test_run=self.run_row,
            parent_package__isnull=True,
        )
        nested = models.Test.objects.create(
            name='nested',
            parent=self.tree.net,
            result_type=models.ResultType.conv('pkg'),
        )
        probe = models.Test.objects.create(
            name='probe',
            parent=nested,
            result_type=models.ResultType.conv('test'),
        )
        nested_package = data.result(
            self.run_row,
            data.iteration(nested),
            status='PASSED',
            unexpected=False,
        )
        models.TestIterationResult.objects.filter(id=nested_package.id).update(
            parent_package=package,
        )
        unspec = data.result(self.run_row, data.iteration(probe), status='UNSPEC')
        models.TestIterationResult.objects.filter(id=unspec.id).update(
            parent_package=nested_package,
        )
        assert self._untriaged() == {'net': 3, 'ping': 2, 'reset': 1}
