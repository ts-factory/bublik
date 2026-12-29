# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from operator import attrgetter
from typing import TYPE_CHECKING, NamedTuple

from bublik.core.classification import SUPPRESSION_FILTER
from bublik.data.models import (
    Meta,
    MetaResult,
    ResultType,
    RuleResult,
    TestIterationResult,
)


if TYPE_CHECKING:
    from datetime import datetime


# The count each verdict goes to
STATS_BY_VERDICT = {
    'PASSED': 'passed',
    'FAILED': 'failed',
    'SKIPPED': 'skipped',
    'EMPTY': 'skipped',
    'KILLED': 'abnormal',
    'CORED': 'abnormal',
    'FAKED': 'abnormal',
    'INCOMPLETE': 'abnormal',
}


class ResultRow(NamedTuple):
    id: int
    parent_id: int | None
    exec_seqno: int | None
    start: datetime
    finish: datetime | None
    test_id: int
    test_name: str
    result_type: str


class RunResults:
    """
    What the stats of a run are counted from, read at once: the number of
    queries does not depend on the number of results.
    """

    def __init__(self, run_id, requirement_metas=()):
        self.children = defaultdict(list)
        self.by_test = defaultdict(list)
        for row in (
            TestIterationResult.objects.filter(test_run=run_id)
            .order_by('start', 'id')
            .values_list(
                'id',
                'parent_package_id',
                'exec_seqno',
                'start',
                'finish',
                'iteration__test__id',
                'iteration__test__name',
                'iteration__test__result_type',
            )
        ):
            result = ResultRow(*row)
            self.children[result.parent_id].append(result)
            self.by_test[result.parent_id, result.test_name].append(result)

        # The metas are read apart from the results having them: joining them
        # by type, the database goes through the verdicts of all its runs.
        results_by_meta = defaultdict(list)
        for meta_id, result_id in MetaResult.objects.filter(
            result__test_run=run_id,
        ).values_list('meta_id', 'result_id'):
            results_by_meta[meta_id].append(result_id)

        self.objectives = {}
        self.verdicts = defaultdict(set)
        unexpected = set()
        for meta_id, meta_type, value in Meta.objects.filter(
            id__in=list(results_by_meta),
            type__in=('objective', 'result', 'err'),
        ).values_list('id', 'type', 'value'):
            result_ids = results_by_meta[meta_id]
            if meta_type == 'objective':
                self.objectives.update(dict.fromkeys(result_ids, value))
            elif meta_type == 'err':
                unexpected.update(result_ids)
            elif value in STATS_BY_VERDICT:
                for result_id in result_ids:
                    self.verdicts[result_id].add(STATS_BY_VERDICT[value])

        # Subtract effectively-expected results (stamped by an expected rule
        # on an open issue) from the unexpected set.
        self.unexpected = unexpected.difference(
            RuleResult.objects.filter(
                result__test_run=run_id,
                **SUPPRESSION_FILTER,
            ).values_list('result_id', flat=True),
        )

        self.required = [set(results_by_meta[meta.id]) for meta in requirement_metas]

    def iterations(self, result, period):
        """
        The iterations of the test of a result, in the same package, run in the
        period and meeting the requirements.
        """
        start, finish = period
        iterations = self.by_test[result.parent_id, result.test_name]
        for iteration in iterations[bisect_left(iterations, start, key=attrgetter('start')) :]:
            if finish is not None:
                if iteration.start > finish:
                    break
                if iteration.finish is None or iteration.finish > finish:
                    continue
            if all(iteration.id in required for required in self.required):
                yield iteration

    def children_with_periods(self, package):
        """
        The children of a package with the periods they ran in. The iterations
        of a test going one after another are given as one, the first.
        """
        first = finish = None
        for child in self.children[package.id]:
            if (
                first is None
                or child.test_name != first.test_name
                or child.result_type != ResultType.conv(ResultType.TEST)
            ):
                if first is not None:
                    yield first, (first.start, finish)
                first = child
            finish = child.finish
        if first is not None:
            yield first, (first.start, finish)
