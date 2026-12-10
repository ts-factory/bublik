# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from bublik.mcp.models import JsonLog
from bublik.mcp.processor import LogProcessor


def _meta(data: dict) -> dict:
    return data['root'][0]['content'][0]['meta']


def _overview_markdown(data: dict) -> str:
    log = JsonLog.model_validate(data)
    return LogProcessor(log).get_overview(include_scenario=False).to_markdown()


def test_unknown_keys_are_ignored(log_data: dict):
    header = log_data['root'][0]['content'][0]
    header['new_header_field'] = 1
    header['entity_model']['new_entity_field'] = 'x'
    _meta(log_data)['new_meta_field'] = {'a': 1}
    _meta(log_data)['parameters'][0]['new_parameter_field'] = 'x'
    log_data['root'][0]['content'][2]['data'][0]['new_line_field'] = True

    log = JsonLog.model_validate(log_data)

    assert LogProcessor(log).get_overview(include_scenario=False).parameters


def test_parameter_descriptions_are_shown(log_data: dict):
    _meta(log_data)['parameters'][0]['description'] = 'Network driver | under test'

    markdown = _overview_markdown(log_data)

    assert '| Name | Value | Description |' in markdown
    assert '| driver | virtio | Network driver \\| under test |' in markdown
    assert '| mode | async |  |' in markdown


def test_parameters_without_descriptions_keep_two_columns(log_data: dict):
    markdown = _overview_markdown(log_data)

    assert '| Name | Value |' in markdown
    assert 'Description |' not in markdown


def test_parameter_name_is_escaped(log_data: dict):
    _meta(log_data)['parameters'][0]['name'] = 'a|b'

    assert '| a\\|b | virtio |' in _overview_markdown(log_data)
