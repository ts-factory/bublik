# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import json
import os
import struct
from unittest import mock

from django.test.utils import override_settings

from bublik.core.importruns import ImportMode
from bublik.core.live_logs import rawlog
from bublik.core.live_logs import tail as tail_module
from bublik.core.live_logs.spool import LiveLogsError, SpoolNotFoundError
from bublik.core.live_logs.tail import page_rows, tail
from bublik.core.log.tools import LogGenerationError
from bublik.core.run.objects import set_run_import_mode
from bublik.data.models import TestIterationResult
from bublik.tests import live_logs_fixtures as fx
from bublik.tests.test_live_logs_feed import LiveFeedTestCase


TAIL_URL = '/api/v2/logs/live/tail/'


def read_records(data):
    """(log ID, entity, user, format) of each record of a raw log."""
    records = []
    pos = 1
    while pos < len(data):
        log_id = struct.unpack_from('>I', data, pos + 11)[0]
        pos += 15
        fields = []
        while True:
            (length,) = struct.unpack_from('>H', data, pos)
            pos += 2
            if length == rawlog.END_OF_RECORD:
                break
            fields.append(data[pos : pos + length].decode())
            pos += length
        records.append((log_id, *fields[:3]))
    return records


class FakeProcRawLog:
    """``rgt-proc-raw-log --json``: one row per record, rows after a Step nested in it.

    As TE's tool does, it breaks on a SubStep that no Step comes before: it
    leaves an empty page and reports nothing.
    """

    def __init__(self):
        self.log_ids = []
        # The nodes whose start messages each header was made from.
        self.header_nodes = []

    def __call__(self, command, what, timeout, **kwargs):
        args = dict(arg[2:].split('=', 1) for arg in command[1:] if '=' in arg)
        with open(args['raw-log'], 'rb') as raw:
            data = raw.read()
        if 'header' in what:
            self.header(data, args['json'])
            return
        records = read_records(data)
        rows, step = [], None
        for number, (log_id, entity, user, fmt) in enumerate(records, 1):
            self.log_ids.append(log_id)
            row = {
                'line_number': number,
                'level': 'RING',
                'entity_name': entity,
                'user_name': user,
                'timestamp': {'timestamp': 0, 'formatted': '00:00:00.000'},
                'log_content': [{'type': 'te-log-table-content-text', 'content': fmt}],
            }
            if user == 'SubStep' and step is None:
                open(os.path.join(args['json'], 'node_1_0.json'), 'w').close()
                return
            if user == 'Step':
                step = row
                rows.append(row)
            elif step is not None:
                step.setdefault('children', []).append(row)
            else:
                rows.append(row)
        page = {
            'version': 'v1',
            'root': [{'type': 'te-log', 'content': [{'type': 'te-log-table', 'data': rows}]}],
        }
        with open(os.path.join(args['json'], 'node_1_0.json'), 'w') as out:
            json.dump(page, out)

    def header(self, data, out_dir):
        """A page of the innermost node started, with the header TE gives a node left open."""
        starts = [record.mi_message()['msg'] for record in rawlog.scan(data, 1)[0]]
        self.header_nodes.append([start['name'] for start in starts])
        node = starts[-1]
        block = {
            'type': 'te-log-meta',
            'entity_model': {
                'id': str(node['id']),
                'name': node['name'],
                'result': 'INCOMPLETE',
            },
            'meta': {'start': '10:00:00.000', 'end': '10:00:00.000', 'duration': '0:0:0.000'},
        }
        page = {'version': 'v1', 'root': [{'type': 'te-log', 'content': [block]}]}
        with open(os.path.join(out_dir, f'node_id{node["id"]}.json'), 'w') as out:
            json.dump(page, out)


class LiveTailTestCase(LiveFeedTestCase):
    def setUp(self):
        super().setUp()
        self.tool = FakeProcRawLog()
        patcher = mock.patch.object(tail_module, 'run_tool', self.tool)
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def texts(answer):
        return [row['log_content'][0]['content'] for row in answer.rows]


class LiveTailTest(LiveTailTestCase):
    def test_rows_of_the_running_test(self):
        self.upload_to('first_row2')
        first = self.results()['first']
        answer = tail(self.live_run().id)
        self.assertEqual(answer.result, first.id)
        self.assertEqual(answer.running_result, first.id)
        self.assertEqual(
            self.texts(answer),
            ['first says one', 'agent during first', 'first says two'],
        )
        self.assertEqual([row['line_number'] for row in answer.rows], [1, 2, 3])
        self.assertFalse(any('children' in row for row in answer.rows))
        self.assertFalse(answer.complete)
        self.assertFalse(answer.more)
        # The records went to the tool without their test ID.
        self.assertEqual(set(self.tool.log_ids), {0})

    def test_the_cursor_goes_on_from_where_it_was(self):
        self.upload_to('first_agent')
        run = self.live_run().id
        answer = tail(run)
        self.assertEqual(self.texts(answer), ['first says one', 'agent during first'])
        again = tail(run, after=answer.cursor)
        self.assertEqual(again.rows, [])
        self.assertEqual(again.cursor, answer.cursor)
        self.upload_to('first_row2')
        more = tail(run, after=answer.cursor)
        self.assertEqual(self.texts(more), ['first says two'])
        self.assertEqual(more.rows[0]['line_number'], 3)

    def test_limit(self):
        self.upload_to('first_row2')
        run = self.live_run().id
        answer = tail(run, limit=2)
        self.assertEqual(len(answer.rows), 2)
        self.assertTrue(answer.more)
        rest = tail(run, after=answer.cursor, limit=2)
        self.assertEqual(self.texts(rest), ['first says two'])
        self.assertEqual(rest.rows[0]['line_number'], 3)
        self.assertFalse(rest.more)

    def test_a_late_message_and_complete(self):
        self.upload_to('first_end')
        first = self.results()['first']
        run = self.live_run().id
        answer = tail(run, first.id)
        self.assertFalse(answer.complete)
        self.assertIsNone(answer.running_result)
        self.upload_to('second_row1')
        rest = tail(run, first.id, answer.cursor)
        self.assertEqual(self.texts(rest), ['late agent message of first'])
        with override_settings(LIVE_LOGS_GRACE=1):
            rest = tail(run, first.id, rest.cursor)
            self.assertTrue(rest.complete)
            self.assertEqual(rest.rows, [])

    def test_following_the_running_test(self):
        self.upload_to('first_row2')
        run = self.live_run().id
        answer = tail(run)
        self.upload_to('second_row1')
        second = self.results()['second']
        moved = tail(run, after=answer.cursor)
        self.assertEqual(moved.result, second.id)
        self.assertEqual(moved.running_result, second.id)
        self.assertEqual(self.texts(moved), ['second says one'])
        self.assertEqual(moved.rows[0]['line_number'], 1)

    def test_artifacts_are_rows_of_their_test(self):
        self.upload_to('second_end')
        second = self.results()['second']
        answer = tail(self.live_run().id, second.id)
        self.assertEqual(self.texts(answer), ['second says one', '%s'])

    def test_nothing_running(self):
        self.upload(len(self.log))
        answer = tail(self.live_run().id)
        self.assertIsNone(answer.result)
        self.assertIsNone(answer.running_result)
        self.assertEqual(answer.rows, [])
        self.assertTrue(tail(self.live_run().id, self.results()['first'].id).complete)

    def test_a_test_without_rows_yet(self):
        self.upload_to('first_start')
        answer = tail(self.live_run().id)
        self.assertEqual(answer.result, self.results()['first'].id)
        self.assertEqual(answer.rows, [])

    def test_the_first_answer_has_the_header_of_the_log(self):
        self.upload_to('first_start')
        run = self.live_run().id
        answer = tail(run)
        self.assertEqual(answer.rows, [])
        self.assertEqual(answer.header['type'], 'te-log-meta')
        self.assertEqual(answer.header['entity_model']['name'], 'first')
        # A test still running has not ended.
        self.assertEqual(
            answer.header['meta'],
            {'start': '10:00:00.000', 'end': '', 'duration': ''},
        )
        # Made from the start of the test after those of what it runs in.
        self.assertEqual(self.tool.header_nodes, [['suite', 'first']])
        self.upload_to('first_row2')
        self.assertIsNone(tail(run, after=answer.cursor).header)
        self.assertEqual(len(self.tool.header_nodes), 1)

    def test_each_test_followed_has_its_header(self):
        self.upload_to('first_row2')
        run = self.live_run().id
        answer = tail(run)
        self.upload_to('second_row1')
        moved = tail(run, after=answer.cursor)
        self.assertEqual(moved.header['entity_model']['name'], 'second')
        first = self.results()['first']
        self.assertEqual(tail(run, first.id).header['entity_model']['name'], 'first')

    def test_rows_come_without_a_header_that_cannot_be_made(self):
        self.upload_to('first_row2')

        def no_header(command, what, timeout, **kwargs):
            if 'header' in what:
                raise LogGenerationError(message='the tool failed')
            return self.tool(command, what, timeout, **kwargs)

        with mock.patch.object(tail_module, 'run_tool', side_effect=no_header):
            answer = tail(self.live_run().id)
        self.assertIsNone(answer.header)
        self.assertEqual(len(answer.rows), 3)

    def test_rows_that_start_within_a_step(self):
        # The step is read with one answer, the sub-step in it with the next.
        log = self.log[: self.steps['first_row1']] + b''.join(
            (
                fx.record(102.15, 'suite/first', 'SubStep', 'a sub-step', log_id=2),
                fx.record(102.16, 'suite/first', 'Self', 'in the sub-step', log_id=2),
            )
        )
        self.upload_to('first_row1')
        run = self.live_run().id
        answer = tail(run)
        self.assertEqual(self.texts(answer), ['first says one'])
        self.upload(len(log), log)
        more = tail(run, after=answer.cursor)
        self.assertEqual(self.texts(more), ['a sub-step', 'in the sub-step'])
        self.assertEqual([row['line_number'] for row in more.rows], [2, 3])
        self.assertEqual([row['user_name'] for row in more.rows], ['SubStep', 'Self'])

    def test_a_page_the_tool_left_empty_is_an_error(self):
        self.upload_to('first_row2')

        def broken(command, what, timeout, **kwargs):
            args = dict(arg[2:].split('=', 1) for arg in command[1:] if '=' in arg)
            open(os.path.join(args['json'], 'node_1_0.json'), 'w').close()

        patched = mock.patch.object(tail_module, 'run_tool', side_effect=broken)
        with patched, self.assertRaises(LogGenerationError):
            tail(self.live_run().id)

    def test_errors(self):
        self.upload_to('first_row2')
        run = self.live_run()
        other = TestIterationResult.objects.create(
            test_run=None, start=run.start, project=self.project
        )
        with self.assertRaises(SpoolNotFoundError):
            tail(other.id)
        with self.assertRaises(SpoolNotFoundError):
            tail(self.results()['first'].id)
        for kwargs in (
            {'result_id': other.id},
            {'after': 'x.y'},
            {'after': '1.-1.0'},
            {'limit': 0},
            {'limit': 5001},
            {'limit': 'many'},
        ):
            with self.subTest(**kwargs), self.assertRaises(LiveLogsError) as caught:
                tail(run.id, **kwargs)
            self.assertEqual(caught.exception.status_code, 400)
        set_run_import_mode(run, ImportMode.SOURCE)
        with self.assertRaises(SpoolNotFoundError):
            tail(run.id)


class LiveTailApiTest(LiveTailTestCase):
    def test_tail(self):
        self.upload_to('first_row2')
        first = self.results()['first']
        response = self.client.get(TAIL_URL, {'run': self.live_run().id, 'limit': 2})
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(
            sorted(data),
            ['complete', 'cursor', 'header', 'more', 'result', 'rows', 'running_result'],
        )
        self.assertEqual(data['result'], first.id)
        self.assertEqual(data['header']['entity_model']['name'], 'first')
        self.assertEqual(len(data['rows']), 2)
        self.assertTrue(data['more'])
        self.assertIn('no-cache', response['Cache-Control'])
        response = self.client.get(
            TAIL_URL,
            {'run': self.live_run().id, 'result': first.id, 'after': data['cursor']},
        )
        self.assertEqual(response.json()['rows'][0]['line_number'], 3)

    def test_statuses(self):
        self.upload_to('first_row2')
        self.assertEqual(self.client.get(TAIL_URL).status_code, 400)
        response = self.client.get(TAIL_URL, {'run': self.live_run().id, 'limit': 0})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.client.get(TAIL_URL, {'run': 999999}).status_code, 404)

    def test_a_run_handed_over_while_its_rows_are_read(self):
        self.upload_to('first_row2')
        run = self.live_run().id

        def hand_over(*args):
            self.spool.delete()
            return self.tool(*args)

        with mock.patch.object(tail_module, 'run_tool', side_effect=hand_over):
            response = self.client.get(TAIL_URL, {'run': run})
        self.assertEqual(response.status_code, 404)


class PageRowsTest(LiveTailTestCase):
    def test_flattens_children_in_order(self):
        page = {
            'root': [
                {
                    'type': 'te-log',
                    'content': [
                        {'type': 'te-log-meta'},
                        {
                            'type': 'te-log-table',
                            'data': [
                                {'line_number': 1, 'children': [{'line_number': 2}]},
                                {'line_number': 3},
                            ],
                        },
                    ],
                },
            ],
        }
        self.assertEqual(
            page_rows(page),
            [{'line_number': 1}, {'line_number': 2}, {'line_number': 3}],
        )
