# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import datetime
import uuid

from django.test import TestCase
from django.utils import timezone

from bublik.core.importruns.force_import import last_import_times
from bublik.data.models import EventLog
from bublik.tests.fake_generator import gen_test_iteration_result_simple


RUN_SOURCE_URL = 'https://logs.example.com/ts/2025/08/01/host/'


def moment(date):
    return timezone.make_aware(datetime.fromisoformat(date))


class LastImportTimesTest(TestCase):
    def setUp(self):
        self.run = gen_test_iteration_result_simple('2025.08.01')

    def add_event(self, msg, date, facility=EventLog.FacilityChoices.IMPORTRUNS):
        event = EventLog.objects.create(
            facility=facility,
            severity=EventLog.SeverityChoices.INFO,
            msg=msg,
        )
        EventLog.objects.filter(id=event.id).update(timestamp=moment(date))

    def add_import(self, run_id, date, url=RUN_SOURCE_URL):
        self.add_event(
            f'successful import {url} -- run_id={run_id} '
            f'-- Celery task ID {uuid.uuid4()} -- runtime: 1 sec',
            date,
        )

    def test_import_of_the_run_is_found_by_its_id(self):
        self.add_import(self.run.id, '2025-08-02', url='https://other.example.com/logs/')
        assert last_import_times([self.run.id]) == {self.run.id: moment('2025-08-02')}

    def test_last_successful_import_is_taken(self):
        self.add_import(self.run.id, '2025-08-02')
        self.add_import(self.run.id, '2026-12-01')
        self.add_event(
            f'failed import {RUN_SOURCE_URL} -- Celery task ID {uuid.uuid4()} '
            '-- Error: run logs not found -- runtime: 1 sec',
            '2026-12-10',
        )
        assert last_import_times([self.run.id]) == {self.run.id: moment('2026-12-01')}

    def test_import_of_another_run_is_not_taken(self):
        self.add_import(f'{self.run.id}0', '2025-09-01')
        assert last_import_times([self.run.id]) == {}

    def test_celery_task_success_is_not_taken(self):
        self.add_event(
            f'successful import {RUN_SOURCE_URL} -- Celery task ID {uuid.uuid4()}',
            '2025-09-01',
            facility=EventLog.FacilityChoices.CELERY,
        )
        assert last_import_times([self.run.id]) == {}
