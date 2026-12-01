# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from bublik.core.datetime_formatting import (
    get_period_duration,
    parse_date_param,
    period_to_str,
)


class ParseDateParamTest(SimpleTestCase):
    def test_accepted_formats(self):
        for value in ('2026-10-16', '2026/10/16', '2026.10.16'):
            assert parse_date_param(value) == date(2026, 10, 16), value

    def test_invalid_date_names_the_parameter(self):
        for value in ('2026-13-01', '16.10.2026', 'today'):
            with self.assertRaises(ValidationError) as context:
                parse_date_param(value, 'created_after')
            assert 'created_after' in context.exception.detail, value


class GetPeriodDurationTest(SimpleTestCase):
    def test_finished_period(self):
        start = datetime(2020, 2, 26, 23, 10, 7, 271000, tzinfo=dt_timezone.utc)
        finish = start + timedelta(minutes=15, seconds=6, milliseconds=166)
        duration = get_period_duration(period_to_str((start, finish)))
        assert abs(duration - (finish - start)) < timedelta(milliseconds=1)

    def test_unfinished_period(self):
        start = datetime(2020, 2, 26, 23, 10, 7, tzinfo=dt_timezone.utc)
        assert get_period_duration(period_to_str((start, None))) is None
