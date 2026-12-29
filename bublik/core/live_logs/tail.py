# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The newest log rows of a test of a live run.

The rows of a test are the records filed under its node in the spool's
index: its own, and those without a test ID that fall in its time. A batch
of them is cut out of the log into a small raw log of its own and
converted with ``rgt-proc-raw-log``, so a row is exactly a row of a JSON log
page (the TE tool expands the text). Rows nested under a step on a page are
flattened: each follows its parent.

A cursor says where the next batch starts and how many rows came before it,
so rows keep their numbers whichever cursor they come through.

The first answer for a test also has the header of its log page (what the
test is, its parameters, its scenario), made the same way from its start
message, so that it is shown from the start of the test and not only with
the page made when it ends.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import tempfile

from bublik.core.live_logs import config, pages, rawlog, slots
from bublik.core.live_logs.spool import (
    LiveLogsError,
    Spool,
    SpoolNotFoundError,
)
from bublik.core.live_logs.sweep import maybe_sweep
from bublik.core.log.tools import LogGenerationError, run_tool
from bublik.data.models import ResultType, TestIterationResult


DEFAULT_LIMIT = 1000
MAX_LIMIT = 5000
# Index entries read at once while looking for a test's records.
INDEX_BATCH = 20000
TAIL_SCRATCH = '.tail-'
# Where a record's log ID is, from its start.
LOG_ID = slice(11, 15)
HEADER_BLOCK = 'te-log-meta'
# More nodes around a test than any run has: a start message naming itself
# as its parent must not be followed for ever.
MAX_DEPTH = 100


@dataclass
class TailDTO:
    rows: list[dict] = field(default_factory=list)
    cursor: str | None = None
    result: int | None = None
    complete: bool = False
    more: bool = False
    running_result: int | None = None
    # The header of the result's log page, with the first answer for it.
    header: dict | None = None


@dataclass(frozen=True)
class Cursor:
    result: int
    position: int
    lines: int

    def __str__(self):
        return f'{self.result}.{self.position}.{self.lines}'

    @classmethod
    def parse(cls, value: str | None) -> Cursor | None:
        if not value:
            return None
        try:
            result, position, lines = (int(part) for part in value.split('.'))
        except ValueError:
            msg = f'not a cursor: {value!r}'
            raise LiveLogsError(message=msg) from None
        if position < 0 or lines < 0:
            msg = f'not a cursor: {value!r}'
            raise LiveLogsError(message=msg)
        return cls(result, position, lines)


def _limit(limit) -> int:
    if limit in (None, ''):
        return DEFAULT_LIMIT
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        msg = f'limit must be a number from 1 to {MAX_LIMIT}'
        raise LiveLogsError(message=msg)
    return limit


def _live_run(run_id) -> tuple[TestIterationResult, Spool]:
    try:
        run_id = int(run_id)
    except (TypeError, ValueError):
        msg = 'run must be a run ID'
        raise LiveLogsError(message=msg) from None
    run = TestIterationResult.objects.filter(id=run_id, test_run__isnull=True).first()
    spool = pages.live_spool(run) if run is not None else None
    if spool is None:
        msg = 'this run has no live logs'
        raise SpoolNotFoundError(message=msg)
    return run, spool


def running_result(run: TestIterationResult, spool: Spool) -> TestIterationResult | None:
    """The result of the test running now, if one is."""
    state = spool.read_state()
    if state.finished or not state.open:
        return None
    node = state.open[-1][0]
    return TestIterationResult.objects.filter(
        test_run=run,
        exec_seqno=node,
        finish__isnull=True,
        iteration__test__result_type=ResultType.conv(ResultType.TEST),
    ).first()


def tail(run_id, result_id=None, after: str | None = None, limit=None) -> TailDTO:
    """Rows of a test of a live run after ``after``; of the running test without ``result_id``.

    Raises :class:`SpoolNotFoundError` if the run has no live logs, and
    :class:`LiveLogsError` for a result of another run, a bad cursor or limit,
    and :class:`LogBusyError` if too many requests' rows are being made.
    """
    maybe_sweep()
    limit = _limit(limit)
    cursor = Cursor.parse(after)
    run, spool = _live_run(run_id)
    running = running_result(run, spool)
    answer = TailDTO(running_result=running.id if running else None)

    if result_id in (None, ''):
        result = running
    else:
        try:
            result = TestIterationResult.objects.filter(id=int(result_id), test_run=run).first()
        except (TypeError, ValueError):
            result = None
        if result is None:
            msg = f'result {result_id} is not a result of run {run.id}'
            raise LiveLogsError(message=msg)
    if result is None:
        return answer

    answer.result = result.id
    node = result.exec_seqno
    first = cursor is None or cursor.result != result.id
    if first:
        cursor = Cursor(result.id, 0, 0)
    state = spool.read_state()
    entry = spool.node(node)
    if entry is None:
        if first:
            with slots.slot(slots.TAIL):
                answer.header = header(spool, node)
        answer.cursor = str(cursor)
        return answer

    start = max(cursor.position, entry.first)
    stop = min(entry.last + 1, state.records)
    picked, position, answer.more = _pick(spool, node, start, stop, limit)
    rows = []
    if first or picked:
        with slots.slot(slots.TAIL):
            if first:
                answer.header = header(spool, node)
            if picked:
                rows = _rows(spool, picked)
    for number, row in enumerate(rows, cursor.lines + 1):
        row['line_number'] = number
    answer.rows = rows
    answer.cursor = str(Cursor(result.id, position, cursor.lines + len(rows)))
    answer.complete = (
        not answer.more and position > entry.last and pages.node_complete(state, entry)
    )
    return answer


def _pick(spool: Spool, node: int, start: int, stop: int, limit: int):
    """Up to ``limit`` entries filed under ``node`` from positions ``start`` to ``stop``.

    Returns them, the position to go on from and whether the limit cut it.
    """
    picked = []
    position = start
    while position < stop:
        entries = spool.index_entries(position, min(stop, position + INDEX_BATCH))
        if not entries:
            break
        for entry in entries:
            position += 1
            if entry.node == node:
                picked.append(entry)
                if len(picked) == limit:
                    return picked, position, position < stop
    return picked, max(position, start), False


def _rows(spool: Spool, entries) -> list[dict]:
    """The entries' records as rows of a JSON log page, flat."""
    with tempfile.TemporaryDirectory(dir=spool.dir, prefix=TAIL_SCRATCH) as scratch:
        raw_path = os.path.join(scratch, 'tail.raw')
        records = []
        chunks = spool.chunks()
        for entry in entries:
            record = bytearray(spool.read_raw(entry.offset, entry.length, chunks))
            # Out of its test, a record with a test ID makes the tool
            # complain for each one; the rows are the same.
            record[LOG_ID] = b'\0\0\0\0'
            records.append(record)
        # The step a sub-step is in may be in the batch before this one,
        # and TE's tool breaks on a sub-step that is in no step: it gets a
        # step of its own, whose row is left out.
        orphan = _orphan_substep(records)
        with open(raw_path, 'wb') as out:
            out.write(b'\x01')
            if orphan is not None:
                out.write(rawlog.with_user(orphan, rawlog.STEP, like=records[0]))
            out.writelines(records)
        out_dir = os.path.join(scratch, 'json')
        os.mkdir(out_dir)
        run_tool(
            [
                'rgt-proc-raw-log',
                f'--raw-log={raw_path}',
                f'--json={out_dir}',
                '--rgt-conv-incomplete-log',
                '--no-sniff-log',
            ],
            'convert the newest log rows',
            config.int_setting('LIVE_LOGS_GENERATION_TIMEOUT'),
        )
        rows = []
        for name in sorted(os.listdir(out_dir)):
            if name.endswith('.json'):
                with open(os.path.join(out_dir, name)) as page:
                    try:
                        rows.extend(page_rows(json.load(page)))
                    except ValueError:
                        # The tool broke half way and said nothing.
                        msg = 'failed to convert the newest log rows'
                        raise LogGenerationError(message=msg) from None
        return rows[1:] if orphan is not None else rows


def _orphan_substep(records: list[bytearray]) -> bytearray | None:
    """The first sub-step among records, if no step comes before it."""
    for record in records:
        where = rawlog.user_field(record)
        if where is None:
            continue
        user = bytes(record[where[0] : where[0] + where[1]])
        if user == rawlog.STEP:
            return None
        if user == rawlog.SUBSTEP:
            return record
    return None


def header(spool: Spool, node: int) -> dict | None:
    """The header of a node's log page as of its start: its ``te-log-meta`` block.

    Made by TE's tool from the start messages of the node and of the nodes
    it runs in, so it is the header the node's page has, without what only
    the end of the node tells: it has no end and no duration, and no
    verdicts or artifacts. ``None`` if it cannot be made: the rows of the
    test are shown without it.
    """
    records = []
    current = node
    while current > 0 and len(records) < MAX_DEPTH:
        start = spool.start_record(current)
        if start is None:
            return None
        record, current = start
        records.append(record)
    if not records:
        return None
    try:
        with tempfile.TemporaryDirectory(dir=spool.dir, prefix=TAIL_SCRATCH) as scratch:
            raw_path = os.path.join(scratch, 'header.raw')
            with open(raw_path, 'wb') as out:
                out.write(b'\x01')
                # Outermost first, as they are in the log.
                out.writelines(reversed(records))
            out_dir = os.path.join(scratch, 'json')
            os.mkdir(out_dir)
            run_tool(
                [
                    'rgt-proc-raw-log',
                    f'--raw-log={raw_path}',
                    f'--json={out_dir}',
                    '--rgt-conv-incomplete-log',
                    '--no-sniff-log',
                ],
                'make the header of the log of the running test',
                config.int_setting('LIVE_LOGS_GENERATION_TIMEOUT'),
            )
            with open(os.path.join(out_dir, f'node_id{node}.json')) as page:
                block = _find_block(json.load(page).get('root'), HEADER_BLOCK)
    except (LogGenerationError, OSError, ValueError):
        return None
    if block is None or not isinstance(block.get('meta'), dict):
        return None
    # TE ends a node left open where it starts.
    block['meta'].update(end='', duration='')
    return block


def _find_block(blocks, kind: str) -> dict | None:
    """The first block of a type among the blocks of a JSON log page, nested ones included."""
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        if block.get('type') == kind:
            return block
        found = _find_block(block.get('content'), kind)
        if found is not None:
            return found
    return None


def page_rows(page: dict) -> list[dict]:
    """The rows of the log tables of a JSON log page, children after their parent, flat."""
    rows = []

    def flatten(row):
        children = row.pop('children', None) or []
        rows.append(row)
        for child in children:
            flatten(child)

    def walk(blocks):
        for block in blocks or []:
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'te-log-table':
                for row in block.get('data') or []:
                    flatten(row)
            walk(block.get('content'))

    walk(page.get('root'))
    return rows
