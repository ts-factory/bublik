# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.


from __future__ import annotations

from dataclasses import asdict, is_dataclass
import json
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from bublik.core.report.dto import RunReportConfigDTO
    from bublik.core.run.dto import (
        RunDetailsResult,
        RunSpecialCategoryValue,
        RunStatsComment,
        RunStatsResult,
        RunStatsValues,
    )

    from .models import (
        RunLeafResultIssue,
        RunLeafResultsPayload,
    )


def _cell(value: Any) -> str:
    if value is None or value == '' or (isinstance(value, (dict, list, tuple)) and not value):
        return '-'
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)
    if isinstance(value, (dict, list, tuple)):
        value = json.dumps(
            value,
            default=lambda item: (
                asdict(item) if is_dataclass(item) and not isinstance(item, type) else str(item)
            ),
            ensure_ascii=True,
            sort_keys=True,
        )
    return str(value).replace('|', '\\|').replace('\n', '<br>')


def _flatten_stats(node: RunStatsResult | None) -> list[RunStatsResult]:
    if not node:
        return []
    descendants = (item for child in node.children for item in _flatten_stats(child))
    return [node, *descendants]


def _comments_text(comments: list[RunStatsComment]) -> str:
    values = [f'[{comment.comment_id}] {comment.comment}' for comment in comments]
    return '<br>'.join(values) if values else '-'


def _stats_total(stats: RunStatsValues) -> int:
    return sum(
        (
            stats.passed,
            stats.failed,
            stats.passed_unexpected,
            stats.failed_unexpected,
            stats.skipped,
            stats.skipped_unexpected,
            stats.abnormal,
        ),
    )


def _stats_unexpected(stats: RunStatsValues) -> int:
    return sum(
        (
            stats.passed_unexpected,
            stats.failed_unexpected,
            stats.skipped_unexpected,
            stats.abnormal,
        ),
    )


def _special_categories(
    details: RunDetailsResult,
) -> dict[str, list[RunSpecialCategoryValue]]:
    return {category.name: category.values for category in details.special_categories}


def render_run_overview(
    details: RunDetailsResult,
    source: str | None,
    stats: RunStatsResult | None,
    requirements: str | None,
    unexpected_only: bool = False,
    report_configs: list[RunReportConfigDTO] | None = None,
) -> str:
    compromised = details.compromised
    rows = [
        ('Run ID', details.id),
        ('Project', details.project_name),
        ('Project ID', details.project_id),
        ('Status', details.status),
        ('Status by NOK', details.status_by_nok),
        ('Conclusion', details.conclusion),
        ('Conclusion reason', details.conclusion_reason),
        ('Start', details.start),
        ('Finish', details.finish),
        ('Duration', details.duration),
        ('Main package', details.main_package),
        ('Source', source),
        ('Requirements', requirements or 'none'),
        ('Result view', 'unexpected leaves' if unexpected_only else 'all results'),
        ('Compromised', compromised.status if compromised is not None else None),
        ('Compromised comment', compromised.comment if compromised is not None else None),
        (
            'Compromised bug',
            (compromised.bug_url or compromised.bug_id) if compromised is not None else None,
        ),
        ('Important tags', details.important_tags),
        ('Relevant tags', details.relevant_tags),
        ('Branches', details.branches),
        ('Revisions', details.revisions),
        ('Labels', details.labels),
        ('Configuration', details.configuration),
        ('Special categories', _special_categories(details)),
    ]
    lines = [
        f'# Run {_cell(details.id)} Overview',
        '',
        '| Field | Value |',
        '|---|---|',
        *(f'| {_cell(name)} | {_cell(value)} |' for name, value in rows),
        '',
        '## Result Statistics',
        '',
        (
            '| Result ID | Test ID | Type | Path | Objective | Comments | Passed | Failed | '
            'Passed NOK | Failed NOK | Skipped | Skipped NOK | Abnormal | Total | NOK |'
        ),
        '|---:|---:|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|',
    ]

    stat_nodes = _flatten_stats(stats)
    if unexpected_only:
        stat_nodes = [
            node
            for node in stat_nodes
            if not node.children and _stats_unexpected(node.stats) > 0
        ]

    for node in stat_nodes:
        node_stats = node.stats
        result_type = {'pkg': 'package', 'session': 'session', 'test': 'test'}.get(
            node.type,
            node.type,
        )
        lines.append(
            '| {result_id} | {test_id} | {result_type} | {path} | {objective} | {comments} | '
            '{passed} | {failed} | '
            '{passed_nok} | {failed_nok} | {skipped} | {skipped_nok} | '
            '{abnormal} | {total} | {nok} |'.format(
                result_id=_cell(node.result_id),
                test_id=_cell(node.test_id),
                result_type=_cell(result_type),
                path=_cell(' / '.join(node.path)),
                objective=_cell(node.objective),
                comments=_cell(_comments_text(node.comments)),
                passed=node_stats.passed,
                failed=node_stats.failed,
                passed_nok=node_stats.passed_unexpected,
                failed_nok=node_stats.failed_unexpected,
                skipped=node_stats.skipped,
                skipped_nok=node_stats.skipped_unexpected,
                abnormal=node_stats.abnormal,
                total=_stats_total(node_stats),
                nok=_stats_unexpected(node_stats),
            ),
        )

    if not stat_nodes:
        lines.append(
            '| - | - | - | - | - | - | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |',
        )
        if unexpected_only:
            lines.extend(
                [
                    '',
                    '*No unexpected or abnormal result leaves found.*',
                ],
            )

    if report_configs:
        lines.extend(
            [
                '',
                '## Report Configurations',
                '',
                '| Report ID | Name | Description |',
                '|---:|---|---|',
            ],
        )
        for cfg in report_configs:
            lines.append(
                f'| {_cell(cfg.id)} | {_cell(cfg.name)} | {_cell(cfg.description)} |',
            )

    lines.extend(
        [
            '',
            (
                '*Only rows with Type = `test` (not `package`) have concrete '
                'executions -- pass their Result ID to `get_run_leaf_results`.*'
            ),
            (
                '*Comments are shown as `[comment_id] text`. To add or change one, '
                "pass the row's Test ID and the Project ID above to "
                '`edit_test_comment`; `delete_test_comment` removes one.*'
            ),
        ],
    )
    return '\n'.join(lines)


def _expected_result_text(expected_results) -> str:
    values = [item.result_type for item in expected_results if item.result_type]
    return ', '.join(values) if values else '-'


def _bug_text(issue: RunLeafResultIssue) -> str:
    """The issue's bug with its tracker and link, or that it has none."""
    if issue.bug_key is None:
        return 'no bug key'
    return f'bug {issue.bug_key} ({issue.bug_url or "tracker not configured, no link"})'


def _issues_text(issues: list[RunLeafResultIssue]) -> str:
    """
    One line per stamp: the issue and its bug, the rule's category and
    disposition, and the IDs. The issue's ID is named as such: a bare `#12`
    reads as the number of a bug in a tracker.
    """
    lines = []
    for issue in issues:
        disposition = {True: 'expected', False: 'unexpected', None: 'no disposition'}
        lines.append(
            f'{issue.issue_title} ({issue.issue_state}), {_bug_text(issue)} '
            f'[{issue.category}, {disposition[issue.expected]}; '
            f'issue_id {issue.issue_id}; stamp {issue.rule_result_id}]',
        )
    return '<br>'.join(lines) if lines else '-'


def render_run_leaf_results(payload: RunLeafResultsPayload) -> str:
    leaf = payload.leaf
    pagination = payload.pagination
    lines = [
        f'# Leaf Results: {_cell(leaf.test_name)}',
        '',
        f'Path: `{_cell(" / ".join(leaf.path))}`',
        f'Aggregate leaf: `{_cell(leaf.result_id)}`',
        f'Run: `{_cell(leaf.run_id)}`',
        f'Requirements: `{_cell(payload.requirements or "none")}`',
        '',
        (
            '| Result ID | Parameters | Start | Obtained | Expected | '
            'Classification | Issues | Verdicts | Artifacts |'
        ),
        '|---:|---|---|---|---|---|---|---|---|',
    ]
    for result in payload.results:
        obtained = result.obtained_result
        lines.append(
            f'| {_cell(result.result_id)} | '
            f'{_cell("<br>".join(result.parameters))} | '
            f'{_cell(result.start)} | '
            f'{_cell(obtained.result_type)} | '
            f'{_cell(_expected_result_text(result.expected_results))} | '
            f'{_cell(result.classification)} | '
            f'{_cell(_issues_text(result.issues))} | '
            f'{_cell("<br>".join(obtained.verdicts))} | '
            f'{_cell("<br>".join(result.artifacts))} |',
        )
    if not payload.results:
        lines.append('| - | - | - | - | - | - | - | - | - |')

    lines.extend(
        [
            '',
            (
                f'*Page {pagination.page} | {pagination.count} results | '
                f'previous: {pagination.previous or "-"} | '
                f'next: {pagination.next or "-"}*'
            ),
        ],
    )
    return '\n'.join(lines)
