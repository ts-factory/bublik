# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""Synthetic TE raw logs for the live logs tests."""

from __future__ import annotations

import json
import struct


def eager_imports(test_case) -> None:
    """Run the live import tasks an upload queues in the upload's call, until the test ends.

    As a worker would run them just after: the tests see the run imported.
    """
    from bublik.interfaces.celery import app  # noqa: PLC0415

    saved = (app.conf.task_always_eager, app.conf.task_eager_propagates)
    app.conf.task_always_eager = True
    app.conf.task_eager_propagates = True

    def restore():
        app.conf.task_always_eager, app.conf.task_eager_propagates = saved

    test_case.addCleanup(restore)


RING = 0x0004
MI = 0x0080
CONTROL_MI = 0x8080


def record(ts, entity, user, fmt='%s', *args, level=RING, log_id=0):
    """One raw log record, bytes."""
    sec = int(ts)
    usec = round((ts - sec) * 1e6)
    out = bytearray(struct.pack('>BIIHI', 1, sec, usec, level, log_id))
    for value in (entity, user, fmt, *args):
        data = value if isinstance(value, bytes) else value.encode()
        out += struct.pack('>H', len(data)) + data
    out += b'\xff\xff'
    return bytes(out)


def mi(ts, message, user='Control', entity='Tester', log_id=0):
    return record(ts, entity, user, '%s', json.dumps(message), level=CONTROL_MI, log_id=log_id)


PLAN = {
    'type': 'pkg',
    'name': 'suite',
    'children': [
        {'type': 'test', 'name': 'first'},
        {'type': 'test', 'name': 'second'},
    ],
}


def start_message(ts, node, parent, plan_id, name, node_type='test', **extra):
    msg = {
        'id': node,
        'parent': parent,
        'plan_id': plan_id,
        'name': name,
        'node_type': node_type,
        'params': [['x', str(node)]] if node_type == 'test' else None,
        'hash': f'{node:032x}' if node_type == 'test' else None,
        **extra,
    }
    return mi(ts, {'type': 'test_start', 'version': 2, 'msg': msg})


def end_message(ts, node, parent, plan_id, status='PASSED', error=None):
    msg = {
        'id': node,
        'parent': parent,
        'plan_id': plan_id,
        'error': error,
        'obtained': {'status': status, 'verdicts': None},
        'tags_expr': None,
        'exp_key': None,
        'exp_notes': None,
        'expected': None,
    }
    return mi(ts, {'type': 'test_end', 'version': 2, 'msg': msg})


def run_log():
    """A run of PLAN: (raw log bytes, {step name: offset just after it}).

    Package ``suite`` (node 1) holds tests ``first`` (node 2) and ``second``
    (node 3). An agent message of ``first`` (no test ID) reaches the log
    after ``first`` has ended, as agents' messages do.
    """
    steps = {}
    out = bytearray(b'\x01')

    def add(name, data):
        out.extend(data)
        steps[name] = len(out)

    add('versions', mi(100.0, {'type': 'tester_mi_versions', 'test_start': 2, 'test_end': 2}))
    add('plan', mi(100.1, {'type': 'test_plan', 'version': 1, 'plan': PLAN}, 'Execution Plan'))
    add(
        'tags',
        mi(100.2, {'type': 'trc_tags', 'version': 1, 'tags': [{'name': 'linux'}]}, 'TRC tags'),
    )
    add('engine', record(100.3, 'Configurator', 'Self', 'engine before tests'))
    add('suite_start', start_message(101.0, 1, 0, 0, 'suite', 'pkg'))
    add('first_start', start_message(102.0, 2, 1, 1, 'first'))
    add('first_row1', record(102.1, 'suite/first', 'Step', 'first says one', log_id=2))
    add('first_agent', record(102.2, 'Agt_A', 'RCF', 'agent during first'))
    add('first_row2', record(102.3, 'suite/first', 'Self', 'first says two', log_id=2))
    add('first_end', end_message(103.0, 2, 1, 1))
    add('first_late', record(102.9, 'Agt_A', 'RCF', 'late agent message of first'))
    add('second_start', start_message(104.0, 3, 1, 2, 'second'))
    add('second_row1', record(104.1, 'suite/second', 'Self', 'second says one', log_id=3))
    add(
        'second_artifact',
        mi(104.2, {'type': 'measurement', 'version': 1}, 'Artifact', 'suite/second', 3),
    )
    add('second_end', end_message(105.0, 3, 1, 2, status='FAILED'))
    add('suite_end', end_message(106.0, 1, 0, 0))
    return bytes(out), steps
