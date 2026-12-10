# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from bublik.mcp.models import JsonLog
from bublik.mcp.processor import LogProcessor


def _meta(data: dict) -> dict:
    return data['root'][0]['content'][0]['meta']


def test_unknown_keys_are_ignored(log_data: dict):
    header = log_data['root'][0]['content'][0]
    header['new_header_field'] = 1
    header['entity_model']['new_entity_field'] = 'x'
    _meta(log_data)['new_meta_field'] = {'a': 1}
    _meta(log_data)['parameters'][0]['new_parameter_field'] = 'x'
    log_data['root'][0]['content'][2]['data'][0]['new_line_field'] = True

    log = JsonLog.model_validate(log_data)

    assert LogProcessor(log).get_overview(include_scenario=False).parameters
