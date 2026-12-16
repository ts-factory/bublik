# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""What a run still going has yet to run, from its execution plan.

TE numbers the items of the execution plan in the order it runs them: an
item's plan ID is its place in a depth-first walk of the plan, in which a
package's prologue comes first and its epilogue last, a child is visited
once per iteration with the package's keepalive before each, and a child of
type ``skipped`` is not visited (its keepalives are). So every item started
so far has a plan ID at most the highest one started, and every item with a
higher one is yet to run.

What is yet to run is placed under the started package or session it is
in. The iterations of a test that follow each other fold into one node.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import transaction

from bublik.data.models import RunPlan, TestIterationResult


if TYPE_CHECKING:
    from collections.abc import Iterator


SESSION_NAME = 'session'


def enabled() -> bool:
    """Whether plans are kept and shown: with live logs (``LIVE_LOGS_ENABLED``)."""
    return bool(getattr(settings, 'LIVE_LOGS_ENABLED', False))


@dataclass
class PlannedNode:
    """A package, session or test of the plan that has not started yet."""

    # Of a test that stands for several iterations: that of the last one.
    plan_id: int
    name: str
    type: str
    # A test: how many of its iterations, in a row, the node stands for.
    iterations: int = 1
    children: list[PlannedNode] = field(default_factory=list)
    # The plan item the node is made from: iterations fold only into a node
    # of the same item.
    item_key: int = field(default=0, repr=False, compare=False)

    @property
    def tests(self) -> int:
        """The test iterations the node stands for, in all."""
        if self.type == 'test':
            return self.iterations
        return sum(child.tests for child in self.children)


class _Plan:
    """A walk over an execution plan as TE numbers it."""

    def __init__(self, plan: dict):
        self.plan = plan
        self._sizes: dict[int, int] = {}

    @staticmethod
    def children(item: dict) -> Iterator[tuple[dict, bool]]:
        """The children of an item in run order: (child, is it a keepalive)."""
        if isinstance(item.get('prologue'), dict):
            yield item['prologue'], False
        keepalive = item.get('keepalive') if isinstance(item.get('keepalive'), dict) else None
        for child in item.get('children') or []:
            for _ in range(child.get('iterations', 1)):
                if keepalive is not None:
                    yield keepalive, True
                if child.get('type') != 'skipped':
                    yield child, False
        if isinstance(item.get('epilogue'), dict):
            yield item['epilogue'], False

    def size(self, item: dict) -> int:
        """How many plan IDs an item and everything in it take."""
        key = id(item)
        if key not in self._sizes:
            self._sizes[key] = 1 + sum(self.size(child) for child, _ in self.children(item))
        return self._sizes[key]

    def planned(self, item: dict, plan_id: int) -> PlannedNode:
        """An item yet to run, with everything in it."""
        name = item.get('name') or ''
        if item.get('type') == 'session' and not name:
            name = SESSION_NAME
        node = PlannedNode(plan_id, name, item.get('type', ''), item_key=id(item))
        child_id = plan_id + 1
        for child, keepalive in self.children(item):
            if not keepalive:
                _add_folded(node.children, self.planned(child, child_id))
            child_id += self.size(child)
        return node

    def pending(
        self, groups: dict[int, int], last_plan_id: int
    ) -> dict[int, list[PlannedNode]]:
        """What is yet to run, by the result ID of the started package or
        session it goes under."""
        pending: dict[int, list[PlannedNode]] = {}

        def place(item: dict, plan_id: int, under: list[PlannedNode] | None) -> None:
            if plan_id > last_plan_id:
                if under is not None:
                    _add_folded(under, self.planned(item, plan_id))
                return
            if plan_id + self.size(item) - 1 <= last_plan_id:
                # It has all run, or been skipped.
                return
            # Started, with something in it yet to run.
            result_id = groups.get(plan_id)
            children = None if result_id is None else pending.setdefault(result_id, [])
            child_id = plan_id + 1
            for child, keepalive in self.children(item):
                if not keepalive:
                    place(child, child_id, children)
                child_id += self.size(child)

        place(self.plan, 0, None)
        return {result_id: nodes for result_id, nodes in pending.items() if nodes}


def _add_folded(nodes: list[PlannedNode], node: PlannedNode) -> None:
    """Add a node; an iteration of the test before it folds into that one.

    The folded node goes by the plan ID of its last iteration: it keeps its
    ID while its iterations start one by one, so what shows it tells it is
    the same node with fewer iterations left.
    """
    last = nodes[-1] if nodes else None
    if last is not None and node.type == 'test' and last.item_key == node.item_key:
        last.iterations += node.iterations
        last.plan_id = node.plan_id
        return
    nodes.append(node)


def pending_of_run(run_id: int) -> dict[int, list[PlannedNode]]:
    """What a run still going has yet to run (see :meth:`_Plan.pending`);
    nothing for a run without a plan or one that has finished, or with
    live logs off."""
    if not enabled():
        return {}
    run_plan = (
        RunPlan.objects.filter(run_id=run_id, run__finish__isnull=True)
        .only('plan', 'groups', 'last_plan_id')
        .first()
    )
    if run_plan is None or not isinstance(run_plan.plan, dict):
        return {}
    groups = {int(plan_id): result_id for plan_id, result_id in run_plan.groups.items()}
    return _Plan(run_plan.plan).pending(groups, run_plan.last_plan_id)


def planned_id(node: PlannedNode) -> int:
    """The ID a planned node goes by next to results: below zero, so that it
    is never a result's."""
    return -(node.plan_id + 1)


def save_plan(run: TestIterationResult, plan: dict) -> None:
    """Keep the plan of a run that has just started."""
    if not enabled():
        return
    RunPlan.objects.update_or_create(
        run=run,
        defaults={'plan': plan, 'groups': {}, 'last_plan_id': -1},
    )


def advance_plan(run_id: int, groups: dict[int, int], last_plan_id: int) -> None:
    """Note the packages and sessions started and the highest plan ID started."""
    with transaction.atomic():
        run_plan = RunPlan.objects.select_for_update().filter(run_id=run_id).first()
        if run_plan is None:
            return
        run_plan.groups.update(
            {str(plan_id): result_id for plan_id, result_id in groups.items()}
        )
        run_plan.last_plan_id = max(run_plan.last_plan_id, last_plan_id)
        run_plan.save(update_fields=['groups', 'last_plan_id'])


def save_imported_plan(run: TestIterationResult, run_log: dict) -> None:
    """Keep the plan of a run imported from its log while it is still going,
    with how far the log has got through it."""
    if not enabled():
        return
    seqnos: dict[int, int] = {}
    last_plan_id = -1
    stack = list(run_log.get('iters') or [])
    while stack:
        item = stack.pop()
        plan_id = item.get('plan_id', -1)
        last_plan_id = max(last_plan_id, plan_id)
        if plan_id >= 0 and item.get('type') in ('pkg', 'session'):
            seqnos[plan_id] = item.get('test_id')
        stack.extend(item.get('iters') or [])
    result_ids = dict(
        TestIterationResult.objects.filter(
            test_run=run,
            exec_seqno__in=list(seqnos.values()),
        ).values_list('exec_seqno', 'id'),
    )
    groups = {
        str(plan_id): result_ids[seqno]
        for plan_id, seqno in seqnos.items()
        if seqno in result_ids
    }
    RunPlan.objects.update_or_create(
        run=run,
        defaults={'plan': run_log['plan'], 'groups': groups, 'last_plan_id': last_plan_id},
    )


def drop_plan(run_id: int) -> None:
    """Forget the plan of a run once it has finished."""
    RunPlan.objects.filter(run_id=run_id).delete()
