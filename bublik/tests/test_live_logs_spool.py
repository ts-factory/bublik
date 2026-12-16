# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import SimpleTestCase

from bublik.core.live_logs import rawlog
from bublik.tests import live_logs_fixtures as fx


class ScanTest(SimpleTestCase):
    def setUp(self):
        self.log, self.steps = fx.run_log()

    def test_finds_every_record_with_its_header(self):
        records, end = rawlog.scan(self.log, 1)
        self.assertEqual(end, len(self.log))
        self.assertEqual(len(records), len(self.steps))
        ends = [record.end for record in records]
        self.assertEqual(ends, list(self.steps.values()))
        row = records[list(self.steps).index('first_row1')]
        self.assertEqual((row.sec, row.usec, row.level, row.log_id), (102, 100000, 4, 2))
        self.assertIsNone(row.fields)

    def test_a_record_cut_off_waits(self):
        cut = self.steps['first_row1'] - 3
        records, end = rawlog.scan(self.log[:cut], 1)
        self.assertEqual(end, self.steps['first_start'])
        self.assertEqual(records[-1].end, self.steps['first_start'])
        # The rest arrives: scanning on from there finds the cut record once.
        more, end = rawlog.scan(self.log, end)
        self.assertEqual(more[0].offset, self.steps['first_start'])
        self.assertEqual(end, len(self.log))

    def test_offsets_are_file_offsets(self):
        start = self.steps['first_start']
        records, _ = rawlog.scan(self.log[start:], 0, base=start)
        self.assertEqual(records[0].offset, start)

    def test_mi_messages_are_read(self):
        records, _ = rawlog.scan(self.log, 1)
        plan = records[list(self.steps).index('plan')]
        self.assertTrue(plan.is_mi)
        self.assertEqual(plan.mi_message()['plan'], fx.PLAN)
        self.assertEqual(plan.user, b'Execution Plan')
        row = records[list(self.steps).index('first_row1')]
        self.assertIsNone(row.mi_message())

    def test_garbage_is_not_records(self):
        with self.assertRaises(rawlog.RawLogError):
            rawlog.scan(b'\x07' + self.log[1:], 0)
        with self.assertRaises(rawlog.RawLogError):
            rawlog.check_header(b'\x02rest')
