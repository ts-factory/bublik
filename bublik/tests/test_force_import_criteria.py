# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.importruns.force_import import RUN_CRITERIA
from bublik.core.run.objects import add_expected_result, add_obtained_result
from bublik.data.models import TestIterationResult
from bublik.tests.fake_generator import gen_test_iteration_result_simple


def add_run_with_result():
    run = gen_test_iteration_result_simple('2026.01.01')
    result = TestIterationResult.objects.create(
        test_run=run,
        start=run.start,
        finish=run.finish,
        project=run.project,
    )
    return run, result


def select(criterion_name):
    runs = TestIterationResult.objects.filter(test_run=None)
    return set(RUN_CRITERIA[criterion_name].filter(runs).values_list('id', flat=True))


class MissingTagExpressionTest(TestCase):
    def add_run(self, tag_expression, unexpected=True):
        run, result = add_run_with_result()
        add_obtained_result(result, 'FAILED', err='unexpected' if unexpected else None)
        add_expected_result(result, 'PASSED', tag_expression=tag_expression)
        return run

    def select(self):
        return select('missing-tag-expression')

    def test_run_with_unexpected_result_without_tag_expression_is_selected(self):
        run = self.add_run(tag_expression=None)
        assert self.select() == {run.id}

    def test_run_with_unexpected_result_with_tag_expression_is_not_selected(self):
        self.add_run(tag_expression='linux')
        assert self.select() == set()

    def test_run_with_expected_result_without_tag_expression_is_not_selected(self):
        self.add_run(tag_expression=None, unexpected=False)
        assert self.select() == set()


class DuplicatedExpectedResultsTest(TestCase):
    def add_run(self, *expected_results):
        run, result = add_run_with_result()
        for expected_result in expected_results:
            add_expected_result(result, *expected_result)
        return run

    def select(self):
        return select('duplicated-expected-results')

    def test_run_with_expected_results_of_the_same_result_and_verdicts_is_selected(self):
        run = self.add_run(('FAILED', ['verdict']), ('FAILED', ['verdict'], 'tag'))
        assert self.select() == {run.id}

    def test_run_with_expected_results_of_different_results_is_not_selected(self):
        self.add_run(('PASSED',), ('FAILED', ['verdict']))
        assert self.select() == set()

    def test_run_with_expected_results_of_different_verdicts_is_not_selected(self):
        self.add_run(('FAILED', ['verdict 1']), ('FAILED', ['verdict 2']))
        assert self.select() == set()
