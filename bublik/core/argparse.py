# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from argparse import ArgumentTypeError
from datetime import datetime
import json
from urllib.parse import urlsplit

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from bublik.core.run.filter_expression import TestRunMeta


HOURS_IN_DAY = 24


def parser_type_date(s):
    for fmt in ['%Y', '%Y.%m', '%Y.%m.%d']:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass

    msg = f'Invalid date format: {s}'
    raise ArgumentTypeError(msg)


def parser_type_datetime(s):
    moment = parse_datetime(s)
    if moment is None:
        msg = f'Invalid date and time format: {s}'
        raise ArgumentTypeError(msg)
    # Without an offset, in UTC (TIME_ZONE)
    return moment if moment.tzinfo else timezone.make_aware(moment)


def parser_type_hours(s):
    try:
        start, end = (int(hour) for hour in s.split('-'))
    except ValueError:
        msg = f'Invalid hours format: {s}'
        raise ArgumentTypeError(msg) from None
    if not (0 <= start < HOURS_IN_DAY and 0 <= end < HOURS_IN_DAY) or start == end:
        msg = f'Invalid hours: {s}'
        raise ArgumentTypeError(msg)
    return start, end


def parser_type_url(s):
    u = urlsplit(s)

    if not u[0].startswith('http'):
        msg = f'Invalid URL format: {s}'
        raise ArgumentTypeError(msg)

    return s


def parser_type_force(s):
    s = json.loads(s.lower())
    if not isinstance(s, bool):
        msg = f'Invalid force parameter format: {s}'
        raise ArgumentTypeError(msg)

    return s


def parser_type_tags(param_tags):
    if not param_tags:
        return None

    param_tags_a = []
    param_tags = param_tags.split(',')
    for param_tag in [t for t in param_tags if t]:
        if '=' in param_tag:
            k, v = param_tag.split('=', 1)
            param_tags_a.append(TestRunMeta(k.strip(), v.strip()))
        else:
            param_tags_a.append(TestRunMeta(param_tag.strip()))

    return param_tags_a


def parser_type_str_or_none(s):
    if s.lower() == 'none':
        return None
    return str(s)


def parser_type_int_or_none(s):
    if s.lower() == 'none':
        return None
    return int(s)
