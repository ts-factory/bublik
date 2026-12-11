# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from bublik.mcp.models import JsonLog
from bublik.mcp.processor import LogProcessor


SCENARIO = [
    {'depth': 1, 'text': 'Create a socket'},
    {'depth': 2, 'text': 'Bind it to `addr`'},
    {'depth': 1, 'text': 'Send the data'},
    {'depth': 2, 'text': 'Check the result'},
    {'depth': 3, 'text': 'It must be zero'},
]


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


def test_scenario_outline_is_shown(log_data: dict):
    _meta(log_data)['scenario'] = SCENARIO

    log = JsonLog.model_validate(log_data)
    overview = LogProcessor(log).get_overview()

    assert [step.text for step in overview.scenario_outline] == [s['text'] for s in SCENARIO]
    assert (
        '## Scenario Outline\n'
        '\n'
        '1. Create a socket\n'
        '   - Bind it to `addr`\n'
        '2. Send the data\n'
        '   - Check the result\n'
        '      - It must be zero\n'
    ) in overview.to_markdown()


def test_scenario_outline_does_not_depend_on_include_scenario(log_data: dict):
    _meta(log_data)['scenario'] = SCENARIO

    log = JsonLog.model_validate(log_data)
    overview = LogProcessor(log).get_overview(include_scenario=False)

    assert not overview.scenario_lines
    assert len(overview.scenario_outline) == len(SCENARIO)


def test_scenario_depth_jump_stays_a_list(log_data: dict):
    _meta(log_data)['scenario'] = [
        {'depth': 1, 'text': 'Top'},
        {'depth': 4, 'text': 'Deep'},
    ]

    assert '1. Top\n   - Deep\n' in _overview_markdown(log_data)


def _measurement(data: dict) -> dict:
    return data['root'][0]['content'][3]['data'][0]['log_content'][0]['content']


def _measurement_line(data: dict) -> str:
    lines = LogProcessor(JsonLog.model_validate(data)).flat_lines
    return next(line.content for line in lines if line.content_type == 'measurement')


def test_measurement_shows_only_its_name(log_data: dict):
    entries = _measurement(log_data)['results'][0]['entries']
    entries.append({'aggr': 'single', 'values': [123456.789] * 10000})

    assert _measurement_line(log_data) == '[MEASUREMENT: throughput]'


def test_measurement_without_a_name(log_data: dict):
    del _measurement(log_data)['name']

    assert _measurement_line(log_data) == '[MEASUREMENT]'


def test_measurement_of_any_shape_is_read(log_data: dict):
    log_data['root'][0]['content'][3]['data'][0]['log_content'][0]['content'] = {
        'name': 'raw',
        'results': 'not a list',
    }

    assert _measurement_line(log_data) == '[MEASUREMENT: raw]'
