# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import fcntl
import json
import os
import signal
import subprocess
import tempfile
import time
from unittest import mock

from django.test import SimpleTestCase
from django.test.utils import override_settings

from bublik.core.exceptions import BublikAPIError, NotFoundError
from bublik.core.importruns import ImportMode
from bublik.core.live_logs import pages, rawlog
from bublik.core.live_logs.services import LiveLogsService
from bublik.core.live_logs.spool import _control_message
from bublik.core.log import tools
from bublik.core.log.services import LogService
from bublik.core.log.tools import LogGenerationError
from bublik.core.run.objects import set_run_import_mode
from bublik.core.run.services import RunService
from bublik.tests import live_logs_fixtures as fx
from bublik.tests.test_live_logs_feed import LiveFeedTestCase


LIVE_ROUTE = '/api/v2/logs/live/suite/2026/12/08/cfg-12:00:00/'


def te_index(path):
    """The index ``rgt-conv --mode=index`` writes of a raw log, as far as the pages need it.

    A record's third field is its log ID and its sixth whether it goes to the
    start fragment too (TRC tags, verdicts), as in TE's index_mode.c; the
    last line has no length and no line end, as TE leaves it.
    """
    with open(path, 'rb') as raw:
        records, _ = rawlog.scan(raw.read(), 1)
    lines, kinds = ['0.0 0 0 0 FIRST 4294967295 ROOT 1'], {}
    for record in records:
        when = f'{record.sec}.{record.usec:06d}'
        control = _control_message(record)
        if control is None:
            to_start = int(record.user == b'TRC tags')
            line = f'{when} {record.offset} {record.log_id} -1 REGULAR {to_start} UNDEF'
        else:
            message = record.mi_message()['msg']
            kind, node = control
            if kind == 'test_start':
                kinds[node] = {'pkg': 'PACKAGE'}.get(message['node_type'], 'TEST')
                line = f'{when} {record.offset} {message["parent"]} {node} START 4294967295'
            else:
                line = f'{when} {record.offset} {message["parent"]} {node} END -1'
            line += f' {kinds.get(node, "TEST")}'
        lines.append(f'{line} {record.length}')
    lines[-1] = lines[-1].rsplit(' ', 1)[0]
    return '\n'.join(lines)


class FakeTools:
    """TE's log tools, as far as the pages need them; records the calls."""

    RESOURCES = (
        'log_style.css',
        'jquery.min.js',
        'images/ftv2doc.gif',
        'index.html',
        'left_frame.html',
        'node_0_0_log_names.js',
        'node_1_0_log_names.js',
    )

    def __init__(self):
        self.calls = []
        self.fail = None
        # The index each split was given, as {offset in the whole log: line}.
        self.splits = []
        # The whole log as uploaded, which the records a split is given are found in.
        self.whole_log = bytes

    def whole_log_offset(self, raw_log, line):
        """Where in the whole log the record ``line`` names in ``raw_log`` is."""
        fields = line.split()
        offset, length = int(fields[1]), int(fields[7])
        if offset == 0:
            return 0
        with open(raw_log, 'rb') as raw:
            raw.seek(offset)
            data = raw.read(length)
        records, _consumed = rawlog.scan(data)
        assert len(records) == 1, f'no record of {length} bytes at {offset}: {line}'
        found = self.whole_log().find(data)
        assert found > 0, f'the record at {offset} is not in the log: {line}'
        return found

    def __call__(self, command, what, timeout, **kwargs):
        tool = command[0]
        self.calls.append(tool)
        if tool == self.fail:
            raise LogGenerationError(message=f'failed to {what}')
        args = dict(arg[2:].split('=', 1) for arg in command[1:] if '=' in arg)
        if tool == 'rgt-conv':
            with open(command[-1], 'w') as index:
                index.write(te_index(command[-2]))
        elif tool == 'sort':
            subprocess.run(command, check=True, **kwargs)
        elif tool == 'rgt-log-split':
            with open(args['log-index']) as index:
                lines = index.readlines()
            assert lines == sorted(lines, key=lambda line: (pages._time(line), line)), lines
            self.splits.append(
                {self.whole_log_offset(args['raw-log'], line): line for line in lines}
            )
            assert len(self.splits[-1]) == len(lines), 'a line is in the index twice'
            with open(os.path.join(args['output-dir'], 'frags_list'), 'w') as frags:
                frags.write('fragments\n')
        elif tool == 'rgt-log-merge':
            with open(args['output'], 'w') as merged:
                merged.write(args['filter'])
            with open(args['frags-count'], 'w') as count:
                count.write('3' if args['filter'] == 'id2' else '1')
        elif tool == 'rgt-proc-raw-log':
            kind = 'json' if 'json' in args else 'html'
            node = args[f'rgt-x2{kind}-single-node']
            selector = args.get(f'rgt-x2{kind}-page-selector')
            if selector == 'all':
                name = f'node_{node}_all'
            elif selector:
                page = selector.split('/')[0]
                name = f'node_{node}' if page == '1' else f'node_{node}_p{page}'
            else:
                name = f'node_{node}'
            with open(os.path.join(args[kind], f'{name}.{kind}'), 'w') as page_file:
                json.dump(
                    {'node': node, 'selector': selector, 'calls': len(self.calls)}, page_file
                )
            if kind == 'html' and not args['rgt-x2html-shared-url']:
                # With no shared URL, TE copies what the page loads beside it.
                os.mkdir(os.path.join(args[kind], 'images'))
                for resource in self.RESOURCES:
                    with open(os.path.join(args[kind], resource), 'w') as out:
                        out.write(f'{resource} {len(self.calls)}')


class LivePagesTestCase(LiveFeedTestCase):
    def setUp(self):
        super().setUp()
        self.tools = FakeTools()
        self.tools.whole_log = lambda: self.spool.read_raw(0, self.spool.raw_size())
        patcher = mock.patch.object(pages, 'run_tool', self.tools)
        patcher.start()
        self.addCleanup(patcher.stop)

    def read(self, item):
        page = pages.open_page(self.spool, item)
        try:
            return json.loads(page.stream.read())
        finally:
            page.stream.close()

    def offset(self, step):
        """Where the record of a step of the fixture log starts."""
        names = list(self.steps)
        index = names.index(step)
        return self.steps[names[index - 1]] if index else 1

    def split_records(self, *steps):
        """Which of ``steps`` the index of the last split had."""
        split = self.tools.splits[-1]
        return {step for step in steps if self.offset(step) in split}


class LiveLogUrlsTest(LivePagesTestCase):
    def test_json_urls_point_at_the_live_route(self):
        self.upload_to('first_row1')
        first = self.results()['first']
        urls = LogService.get_json_log_urls(first.id, request_origin='bublik.example')
        self.assertEqual(urls.url, f'http://bublik.example{LIVE_ROUTE}json/node_id2.json')
        self.assertIsNone(urls.attachments_url)
        for page, name in ((0, 'node_id2_all'), (2, 'node_id2_p2'), (None, 'node_id2')):
            urls = LogService.get_json_log_urls(first.id, page, request_origin='h')
            self.assertTrue(urls.url.endswith(f'/json/{name}.json'), urls.url)
        run_urls = LogService.get_json_log_urls(self.live_run().id, request_origin='h')
        self.assertTrue(run_urls.url.endswith('/json/node_1_0.json'))

    def test_html_url(self):
        self.upload_to('first_row1')
        first = self.results()['first']
        url = LogService.get_html_log_url(first.id, 'https://bublik.example')
        self.assertEqual(url, f'https://bublik.example{LIVE_ROUTE}html/node_id2.html')

    def test_run_details_say_live_logs(self):
        self.upload_to('first_row1')
        self.assertTrue(RunService.get_run_details(self.live_run().id).live_logs)
        response = self.client.get(f'/api/v2/runs/{self.live_run().id}/details/')
        self.assertIs(response.json()['live_logs'], True)

    def test_a_handed_over_run_is_not_live(self):
        self.upload_to('first_row1')
        run = self.live_run()
        set_run_import_mode(run, ImportMode.SOURCE)
        self.assertFalse(RunService.get_run_details(run.id).live_logs)
        first = self.results()['first']
        urls = LogService.get_json_log_urls(first.id, request_origin='h')
        self.assertIsNone(urls.url)

    def test_log_json_of_a_live_result(self):
        self.upload(len(self.log))
        first = self.results()['first']
        content = LogService.get_log_json(first.id)
        self.assertEqual(content.log['node'], 'id2')
        self.assertIsNone(content.attachments)


class LivePagesTest(LivePagesTestCase):
    ALL = (
        'versions',
        'plan',
        'tags',
        'engine',
        'suite_start',
        'first_start',
        'first_row1',
        'first_agent',
        'first_row2',
        'first_end',
        'first_late',
        'second_start',
        'second_row1',
        'second_artifact',
        'second_end',
        'suite_end',
    )

    def test_page_of_a_finished_test_is_kept(self):
        self.upload_to('second_row1')
        with override_settings(LIVE_LOGS_GRACE=0):
            page = self.read('json/node_id2.json')
            self.assertEqual(page['node'], 'id2')
            self.assertEqual(page['selector'], '1/3')
            calls = len(self.tools.calls)
            self.assertEqual(self.read('json/node_id2.json'), page)
            self.assertEqual(len(self.tools.calls), calls)
        self.assertTrue(os.path.isfile(os.path.join(self.spool.dir, 'json', 'node_id2.json')))

    def test_pages_and_all(self):
        self.upload(len(self.log))
        self.assertEqual(self.read('json/node_id2_p2.json')['selector'], '2/3')
        self.assertEqual(self.read('json/node_id2_all.json')['selector'], 'all')
        self.assertEqual(self.read('html/node_id2.html')['node'], 'id2')

    def test_page_of_a_running_test_is_made_again_as_the_log_grows(self):
        self.upload_to('first_row1')
        first = self.read('json/node_id2.json')
        self.assertEqual(self.read('json/node_id2.json'), first)
        self.upload_to('first_row2')
        second = self.read('json/node_id2.json')
        self.assertNotEqual(first['calls'], second['calls'])
        self.assertEqual(self.read('json/node_id2.json'), second)
        self.assertFalse(os.path.exists(os.path.join(self.spool.dir, 'json', 'node_id2.json')))
        # Only the newest snapshot is left.
        self.assertEqual(len(os.listdir(os.path.join(self.spool.dir, 'json', '.live'))), 1)

    def shut_down(self, ts):
        """Upload a record of TE's shutdown, after the root package has ended."""
        self.log += fx.record(ts, 'Configurator', 'Self', 'shutting down')
        self.upload(len(self.log))

    def test_the_end_of_the_run_does_not_complete_its_last_test(self):
        self.upload(len(self.log))
        self.assertTrue(self.state().finished)
        kept = os.path.join(self.spool.dir, 'json', 'node_id3.json')
        before = self.read('json/node_id3.json')
        self.assertFalse(os.path.exists(kept))
        # A late message of the test, uploaded after the run's end, reaches its page.
        self.shut_down(107.0)
        self.assertNotEqual(self.read('json/node_id3.json'), before)
        self.assertFalse(os.path.exists(kept))
        self.shut_down(108.5)
        self.read('json/node_id3.json')
        self.assertTrue(os.path.exists(kept))

    def test_the_run_log_is_made_again_after_the_end_of_the_run(self):
        self.upload(len(self.log))
        before = self.read('json/node_1_0.json')
        self.assertEqual(self.read('json/node_1_0.json'), before)
        self.shut_down(107.0)
        self.assertNotEqual(self.read('json/node_1_0.json'), before)
        self.assertFalse(os.path.exists(os.path.join(self.spool.dir, 'json', 'node_1_0.json')))

    def test_pages_of_an_aborted_run_are_kept(self):
        self.upload(self.steps['second_end'])
        LiveLogsService.abort(self.key)
        self.read('json/node_id3.json')
        self.assertTrue(os.path.isfile(os.path.join(self.spool.dir, 'json', 'node_id3.json')))

    def test_a_test_ended_moments_ago_is_not_kept_yet(self):
        # Late agent messages may still come within LIVE_LOGS_GRACE.
        self.upload_to('first_end')
        self.read('json/node_id2.json')
        self.assertFalse(os.path.exists(os.path.join(self.spool.dir, 'json', 'node_id2.json')))

    def test_a_test_is_split_from_its_own_records(self):
        self.upload(len(self.log))
        self.read('json/node_id2.json')
        self.assertEqual(
            self.split_records(*self.ALL),
            {
                'suite_start',
                'first_start',
                'first_row1',
                'first_agent',
                'first_row2',
                'first_end',
                'first_late',
            },
        )
        self.assertIn(0, self.tools.splits[-1])

    def test_a_package_is_split_without_its_tests_records(self):
        self.upload(len(self.log))
        self.read('json/node_id1.json')
        self.assertEqual(
            self.split_records(*self.ALL),
            {
                'suite_start',
                'first_start',
                'first_end',
                'second_start',
                'second_end',
                'suite_end',
            },
        )

    def test_the_run_log_is_split_from_records_out_of_its_packages(self):
        self.upload(len(self.log))
        self.read('json/node_1_0.json')
        self.assertEqual(
            self.split_records(*self.ALL),
            {'versions', 'plan', 'tags', 'engine', 'suite_start', 'suite_end'},
        )

    def test_a_running_test_is_split_up_to_the_end_of_the_log(self):
        self.upload_to('first_row2')
        self.read('json/node_id2.json')
        self.assertEqual(
            self.split_records(*self.ALL),
            {'suite_start', 'first_start', 'first_row1', 'first_agent', 'first_row2'},
        )

    def test_other_nodes_are_split_from_the_whole_index(self):
        self.upload(len(self.log))
        self.read('json/node_2_0.json')
        self.assertEqual(self.split_records(*self.ALL), set(self.ALL))

    def test_the_index_grows_with_the_log(self):
        # first_late is older than first_end: it goes in before the index's last line.
        for step in ('first_start', 'first_row2', 'first_end', 'first_late', 'second_row1'):
            self.upload_to(step)
            self.read('json/node_id2.json')
        self.upload(len(self.log))
        self.read('json/node_1_0.json')
        self.assertEqual(self.tools.calls.count('rgt-conv'), 6)
        # The index of the whole log, with the last length TE leaves out.
        with tempfile.NamedTemporaryFile(suffix='.raw') as raw:
            raw.write(self.log)
            raw.flush()
            whole = te_index(raw.name)
        whole += f' {len(self.log) - self.offset("suite_end")}\n'
        expected = sorted(whole.splitlines(True), key=lambda line: (pages._time(line), line))
        with open(os.path.join(self.spool.dir, '.index', 'index')) as index:
            self.assertEqual(index.readlines(), expected)

    def test_records_are_split_by_their_log_id_whatever_their_time(self):
        extra = {
            # Logged while first runs, dated before it started: another clock.
            'first_row1': ('early', fx.record(101.5, 'suite/first', 'Self', 'early', log_id=2)),
            # The package's own, logged while first runs.
            'first_row2': ('package', fx.record(102.5, 'suite', 'Self', 'own', log_id=1)),
            # Dated after first ended.
            'first_late': ('late', fx.record(103.5, 'suite/first', 'Self', 'late', log_id=2)),
            # Second's, dated while first ran.
            'second_row1': ('second', fx.record(102.6, 'suite/second', 'Self', 'x', log_id=3)),
        }
        log, offsets, previous = bytearray(b'\x01'), {}, 1
        for step, end in self.steps.items():
            log += self.log[previous:end]
            previous = end
            if step in extra:
                name, data = extra[step]
                offsets[name] = len(log)
                log += data
        self.log = bytes(log)

        def split(item):
            self.read(item)
            return {name for name, offset in offsets.items() if offset in self.tools.splits[-1]}

        # In two uploads: the index is updated in two parts.
        self.upload(offsets['package'] + len(extra['first_row2'][1]))
        self.assertEqual(split('json/node_id2.json'), {'early', 'package'})
        self.upload(len(self.log))
        # Records of other nodes in the test's time stay in its index: TE
        # files them under their nodes, as in the whole log's split.
        self.assertEqual(split('json/node_id2.json'), {'early', 'late', 'package', 'second'})
        self.assertEqual(split('json/node_id1.json'), {'early', 'late', 'package'})
        self.assertEqual(split('json/node_id3.json'), {'second'})

    def test_an_index_cut_short_is_made_again(self):
        self.upload_to('first_row2')
        self.read('json/node_id2.json')
        with open(os.path.join(self.spool.dir, '.index', 'index'), 'a') as index:
            index.write('half a line')
        self.upload(len(self.log))
        self.read('json/node_id2.json')
        with open(os.path.join(self.spool.dir, '.index', 'index')) as index:
            self.assertNotIn('half', index.read())
        self.assertEqual(
            self.split_records(*self.ALL),
            {
                'suite_start',
                'first_start',
                'first_row1',
                'first_agent',
                'first_row2',
                'first_end',
                'first_late',
            },
        )

    def test_unknown_nodes_and_names(self):
        self.upload_to('first_row1')
        for item in (
            'json/node_id9.json',
            'json/node_id2.html',
            'json/../state',
            'json/whatever.json',
            'log.raw',
        ):
            self.assertIsNone(pages.open_page(self.spool, item), item)

    def test_a_failed_tool(self):
        self.upload_to('first_row1')
        self.tools.fail = 'rgt-proc-raw-log'
        with self.assertRaises(LogGenerationError):
            pages.open_page(self.spool, 'json/node_id2.json')
        self.assertEqual(
            [e for e in os.listdir(self.spool.dir) if e.startswith('.generating')], []
        )


class LiveLogRouteTest(LivePagesTestCase):
    def test_the_page(self):
        self.upload(len(self.log))
        response = self.client.get(f'{LIVE_ROUTE}json/node_id2.json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(b''.join(response.streaming_content))['node'], 'id2')
        self.assertIn('no-cache', response['Cache-Control'])

    def test_not_found(self):
        self.upload_to('first_row1')
        for path in (
            f'{LIVE_ROUTE}json/node_id7.json',
            '/api/v2/logs/live/suite/2026/12/08/cfg-11:00:00/json/node_id2.json',
            f'{LIVE_ROUTE}state',
            f'{LIVE_ROUTE}log.raw',
        ):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_what_html_pages_load_is_served(self):
        self.upload(len(self.log))
        for path in ('log_style.css', 'images/ftv2doc.gif'):
            self.assertEqual(self.client.get(f'{LIVE_ROUTE}html/{path}').status_code, 404)
        self.assertEqual(self.client.get(f'{LIVE_ROUTE}html/node_id2.html').status_code, 200)
        style = self.client.get(f'{LIVE_ROUTE}html/log_style.css')
        self.assertEqual(style.status_code, 200)
        self.assertTrue(style['Content-Type'].startswith('text/css'))
        made = b''.join(style.streaming_content)
        self.assertTrue(made.startswith(b'log_style.css '))
        image = self.client.get(f'{LIVE_ROUTE}html/images/ftv2doc.gif')
        self.assertEqual(image['Content-Type'], 'image/gif')
        self.assertEqual(self.client.get(f'{LIVE_ROUTE}html/jquery.min.js').status_code, 200)
        for path in (
            'html/index.html',
            'html/left_frame.html',
            'html/node_0_0_log_names.js',
            'html/.resources',
            'html/images',
            'json/log_style.css',
            'html/../state',
        ):
            self.assertEqual(self.client.get(f'{LIVE_ROUTE}{path}').status_code, 404, path)
        # Kept once: the next page leaves them be.
        self.client.get(f'{LIVE_ROUTE}html/node_id3.html')
        style = self.client.get(f'{LIVE_ROUTE}html/log_style.css')
        self.assertEqual(b''.join(style.streaming_content), made)

    def test_handed_over_run_is_not_served(self):
        self.upload_to('first_row1')
        set_run_import_mode(self.live_run(), ImportMode.SOURCE)
        response = self.client.get(f'{LIVE_ROUTE}json/node_id2.json')
        self.assertEqual(response.status_code, 404)

    def hold_pages_lock(self):
        lock = open(os.path.join(self.spool.dir, pages.PAGES_LOCK), 'a')  # noqa: SIM115
        self.addCleanup(lock.close)
        fcntl.flock(lock, fcntl.LOCK_EX)

    def test_busy_while_another_request_makes_a_page(self):
        self.upload_to('first_row2')
        self.hold_pages_lock()
        response = self.client.get(f'{LIVE_ROUTE}json/node_id2.json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response['Retry-After'], str(tools.RETRY_AFTER))
        with self.assertRaises(BublikAPIError) as raised:
            LogService.get_log_json(self.results()['first'].id)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.wait, tools.RETRY_AFTER)

    def test_a_kept_page_is_served_while_another_is_made(self):
        self.upload(len(self.log))
        self.read('json/node_id2.json')
        self.hold_pages_lock()
        response = self.client.get(f'{LIVE_ROUTE}json/node_id2.json')
        self.assertEqual(response.status_code, 200)

    def test_a_run_handed_over_while_its_page_is_made(self):
        self.upload_to('first_row2')
        first = self.results()['first']

        update_index = pages.update_index

        def hand_over(spool, scratch):
            spool.delete()
            return update_index(spool, scratch)

        with mock.patch.object(pages, 'update_index', side_effect=hand_over):
            response = self.client.get(f'{LIVE_ROUTE}json/node_id2.json')
            self.assertEqual(response.status_code, 404)
            self.assertFalse(os.path.exists(self.spool.dir))
        gone = mock.patch.object(pages, 'open_page', side_effect=FileNotFoundError)
        with gone, self.assertRaises(NotFoundError):
            LogService.fetch_live_log_content(self.spool, first.id)

    def test_the_lock_does_not_make_a_deleted_run_folder(self):
        self.upload_to('first_row1')
        self.spool.delete()
        with self.assertRaises(FileNotFoundError), tools.run_lock(self.spool.dir):
            pass
        self.assertFalse(os.path.exists(self.spool.dir))


def running(pid):
    """Whether a process is running: a zombie is not.

    Where PID 1 does not reap orphans, as in a container without an init,
    a killed orphan stays a zombie, to which signals still go.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        with open(f'/proc/{pid}/stat') as stat:
            return stat.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except FileNotFoundError:
        # No procfs (macOS): the signal went to a live process.
        return True


class RunToolTest(SimpleTestCase):
    def test_a_timeout_kills_what_the_tool_started(self):
        with tempfile.TemporaryDirectory() as scratch:
            pid_file = os.path.join(scratch, 'pid')
            script = f'sleep 30 & echo $! > {pid_file}; wait'
            with self.assertRaises(LogGenerationError) as raised:
                tools.run_tool(['sh', '-c', script], 'wait', 0.5)
            self.assertIn('timed out', raised.exception.message)
            with open(pid_file) as pid:
                child = int(pid.read())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not running(child):
                break
            time.sleep(0.05)
        else:
            os.kill(child, signal.SIGKILL)
            self.fail('the tool left its child running')

    def test_output_that_is_not_utf8(self):
        script = "printf 'one\\377\\376two' >&2; exit 3"
        with self.assertRaises(LogGenerationError) as raised:
            tools.run_tool(['sh', '-c', script], 'complain', 5)
        self.assertEqual(raised.exception.debug_details, ['one��two'])

    def test_only_the_end_of_the_output_is_kept(self):
        script = f"head -c {tools.OUTPUT_KEPT * 3} /dev/zero | tr '\\0' x; echo end; exit 1"
        with self.assertRaises(LogGenerationError) as raised:
            tools.run_tool(['sh', '-c', script], 'complain', 5)
        (details,) = raised.exception.debug_details
        self.assertLessEqual(len(details), tools.OUTPUT_KEPT)
        self.assertTrue(details.endswith('xend'))

    def test_a_missing_tool(self):
        with self.assertRaises(LogGenerationError):
            tools.run_tool(['/nonexistent/rgt-tool'], 'run it', 5)
