# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from functools import lru_cache

from django.conf import settings
from django.utils import timezone
import pendulum
import pytz
from rest_framework.exceptions import ValidationError


"""
Use these (or create new for upcoming needs) functions
whenever you need any datetime formattings.

param ds: datetime string.
param dt: datetime object.
param date_str: date string.
"""


DISPLAY = settings.DATETIME_FORMATS['display']
DB_DATE_FORMAT = settings.DATETIME_FORMATS['db']
INPUT_DATE_FORMATS = settings.DATETIME_FORMATS['input']['date']


def to_db_format(ds):
    return datetime.strptime(ds, DB_DATE_FORMAT['default'])


def to_date(ds):
    return datetime.strptime(ds, DISPLAY['to_date_in_numbers'])


def date_str_to_date(ds):
    for parse_format in INPUT_DATE_FORMATS:
        try:
            return datetime.strptime(ds, parse_format).date()
        except ValueError:
            continue
    return None


def date_str_to_db(ds):
    dt = date_str_to_date(ds)
    return dt.strftime(DB_DATE_FORMAT['iso_date'])


def parse_date_param(ds, field_name='date'):
    """
    Parse a date string from a query parameter (any of INPUT_DATE_FORMATS).

    Args:
        ds: The date string to parse
        field_name: Field name to report in the raised ValidationError

    Returns:
        A date object

    Raises:
        ValidationError: if ds doesn't match any of INPUT_DATE_FORMATS
    """
    parsed = date_str_to_date(ds)
    if parsed is None:
        expected = ', '.join(
            parse_format.replace('%Y', 'YYYY').replace('%m', 'MM').replace('%d', 'DD')
            for parse_format in INPUT_DATE_FORMATS
        )
        msg = f'Invalid date format, expected one of: {expected}.'
        raise ValidationError({field_name: msg})
    return parsed


def display_to_date_in_numbers(dt):
    return dt.strftime(DISPLAY['to_date_in_numbers']) if dt else None


def display_to_date_in_words(dt):
    return dt.strftime(DISPLAY['to_date_in_words']) if dt else None


def display_to_milliseconds(dt):
    return dt.strftime(DISPLAY['to_microseconds'])[:-3] if dt else None


def get_duration(dt_start, dt_finish):
    return str(dt_finish - dt_start)[:-3]


def utc_ts_to_dt(ts, tz=None):
    if tz is None:
        tz = timezone.get_current_timezone()
    return datetime.fromtimestamp(ts, tz)


@lru_cache(maxsize=1)
def get_run_tz(run):
    start_timestamp = run.meta_results.get(meta__name='START_TIMESTAMP').meta.value
    start_timestamp_offset = pendulum.parse(start_timestamp).utcoffset()
    return (
        dt_timezone(start_timestamp_offset)
        if start_timestamp_offset is not None
        else dt_timezone.utc
    )


def localize_date(date):
    current_tz = timezone.get_current_timezone()
    if not isinstance(date, datetime):
        date = to_db_format(date)
    # No need to localize an aware datetime (may have been passed by user)
    if date.tzinfo is None or date.tzinfo.utcoffset(date) is None:
        date = pytz.timezone(str(current_tz)).localize(date)
    return date


def period_to_str(period):
    """
    Period represents a tuple of 2 datetime objects.
    To use it as an ID for html objects it should be a str without extra symbols.

    An example is bellow.

    input: (
        datetime.datetime(2020, 2, 26, 23, 10, 7, 271000),
        datetime.datetime(2020, 2, 26, 23, 25, 13, 437000)
    )

    output: "1582758607ms271-1582759513ms437"
    ('ms' is TIMESTAMP_DELIMITER defined in settings.py)

    Note: Even microseconds are important for grouping test results,
          so they shouldn't be just rounded.
    """

    def to_str(dt):
        if dt is None:
            return 'None'
        return str(dt.timestamp()).replace('.', settings.TIMESTAMP_DELIMITER)

    return f'{to_str(period[0])}{settings.PERIOD_DELIMITER}{to_str(period[1])}'


def _parse_period_timestamps(string):
    """
    Split a 'period_to_str()' string into (start, finish) POSIX timestamps.
    A missing bound is returned as None.
    """

    def to_timestamp(ds):
        if ds == 'None':
            return None
        return float(ds.replace(settings.TIMESTAMP_DELIMITER, '.'))

    return tuple(map(to_timestamp, string.split(settings.PERIOD_DELIMITER)))


def parse_period(string):
    """
    This is an inverse function to 'period_to_str()'.
    """
    return tuple(
        datetime.fromtimestamp(ts) if ts is not None else None
        for ts in _parse_period_timestamps(string)
    )


def get_period_duration(string):
    """
    Get the duration of a 'period_to_str()' string,
    or None if the period is not finished.

    Computed from raw timestamps, so it is not affected by DST shifts
    of the naive datetimes returned by 'parse_period()'.
    """
    start, finish = _parse_period_timestamps(string)
    if start is None or finish is None:
        return None
    return timedelta(seconds=finish - start)
