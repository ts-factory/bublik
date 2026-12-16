# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""What keeps live logs from taking the host from the rest of Bublik."""

from datetime import datetime, timedelta, timezone
import os
import tempfile
import time
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase
from django.test.utils import override_settings

from bublik.core.live_logs import imports, pace, slots
from bublik.core.live_logs import tail as tail_module
from bublik.core.log import tools
from bublik.interfaces.celery import tasks as celery_tasks

# Modules, not their test classes: a class imported here would run here too.
from bublik.tests import test_live_logs_pages as pages_tests
from bublik.tests import test_live_logs_tail as tail_tests


class SpoolRootTestCase(SimpleTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = override_settings(LIVE_LOGS_DIR=folder.name)
        root.enable()
        self.addCleanup(root.disable)
        self.root = folder.name


@override_settings(LIVE_LOGS_PAGE_SLOTS=2, LIVE_LOGS_TAIL_SLOTS=1)
class SlotTest(SpoolRootTestCase):
    def test_no_more_than_there_are_slots(self):
        with slots.slot(slots.PAGE, 0), slots.slot(slots.PAGE, 0):
            with self.assertRaises(tools.LogBusyError), slots.slot(slots.PAGE, 0):
                self.fail('a third page')
            # The rows have slots of their own.
            with slots.slot(slots.TAIL, 0):
                pass
        with slots.slot(slots.PAGE, 0), slots.slot(slots.PAGE, 0):
            pass

    def test_a_failure_frees_the_slot(self):
        for _ in range(3):
            with self.assertRaises(ValueError), slots.slot(slots.TAIL, 0):
                raise ValueError

    @override_settings(LIVE_LOGS_TAIL_SLOTS=0)
    def test_no_limit(self):
        with slots.slot(slots.TAIL, 0), slots.slot(slots.TAIL, 0):
            self.assertFalse(os.path.exists(os.path.join(self.root, slots.SLOTS)))


@override_settings(LIVE_LOGS_IMPORT_DELAY=5, LIVE_LOGS_IMPORT_DELAY_MAX=10)
class PaceTest(SpoolRootTestCase):
    def age(self, seconds):
        """Make the delay kept ``seconds`` old."""
        then = time.time() - seconds
        os.utime(os.path.join(self.root, pace.DELAY), (then, then))

    def test_the_delay_grows_while_imports_are_late_and_shrinks_back(self):
        self.assertEqual(pace.delay(), 5)
        delays = []
        for late in (3, 3, 3, 1, 0, 0, 0, 0, 0):
            pace.started(late)
            delays.append(pace.delay())
            if delays[-1] > settings.LIVE_LOGS_IMPORT_DELAY:
                self.age(pace.SETTLE + 1)
        self.assertEqual(delays, [7.5, 10, 10, 10, 9, 8, 7, 6, 5])
        self.assertEqual(os.listdir(self.root), [])

    def test_a_late_moment_counts_once_for_all_runs(self):
        for _ in range(5):
            pace.started(3)
        self.assertEqual(pace.delay(), 7.5)

    def test_an_old_delay_is_forgotten(self):
        pace.started(3)
        self.age(pace.FORGET + 1)
        self.assertEqual(pace.delay(), 5)

    @override_settings(LIVE_LOGS_IMPORT_DELAY_MAX=0)
    def test_a_fixed_delay(self):
        pace.started(60)
        self.assertEqual(pace.delay(), 5)

    @override_settings(LIVE_LOGS_IMPORT_DELAY=0)
    def test_no_delay(self):
        pace.started(60)
        self.assertEqual(pace.delay(), 0)

    def test_the_task_says_how_late_it_started(self):
        due = datetime.now(timezone.utc) - timedelta(seconds=4)
        for retries, calls in ((0, 1), (1, 0)):
            celery_tasks.live_import.push_request(eta=due.isoformat(), retries=retries)
            self.addCleanup(celery_tasks.live_import.pop_request)
            run = mock.patch.object(imports, 'run')
            with run, mock.patch.object(pace, 'started') as started:
                celery_tasks.live_import.run('a/run')
            self.assertEqual(started.call_count, calls)
            if calls:
                self.assertAlmostEqual(started.call_args.args[0], 4, delta=1)


class BusyPageTest(pages_tests.LivePagesTestCase):
    @override_settings(LIVE_LOGS_PAGE_SLOTS=1)
    def test_a_page_with_no_slot_free_is_asked_for_again(self):
        self.upload_to('first_row2')
        page = f'{pages_tests.LIVE_ROUTE}json/node_id2.json'
        with slots.slot(slots.PAGE):
            response = self.client.get(page)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response['Retry-After'], str(tools.RETRY_AFTER))
        self.assertEqual(self.client.get(page).status_code, 200)
        # A page already made needs no slot.
        with slots.slot(slots.PAGE):
            self.assertEqual(self.client.get(page).status_code, 200)


class BusyTailTest(tail_tests.LiveTailTestCase):
    @override_settings(LIVE_LOGS_TAIL_SLOTS=1)
    def test_rows_with_no_slot_free_are_asked_for_again(self):
        self.upload_to('first_row2')
        run = self.live_run().id
        route = f'/api/v2/logs/live/tail/?run={run}'
        with slots.slot(slots.TAIL):
            response = self.client.get(route)
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response['Retry-After'], str(tools.RETRY_AFTER))
        rows = self.client.get(route).json()
        self.assertTrue(rows['rows'])
        # With nothing new to make, no slot is needed.
        with slots.slot(slots.TAIL):
            answer = tail_module.tail(run, rows['result'], rows['cursor'])
        self.assertEqual(answer.rows, [])
