# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025-2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from dataclasses import asdict
from datetime import date, timedelta
import logging
from typing import TYPE_CHECKING

from asgiref.sync import sync_to_async

from bublik.core.dashboard import DashboardService
from bublik.core.history.services import HistoryService
from bublik.core.log.services import LogService
from bublik.core.pagination_helpers import PaginatedResult
from bublik.core.project import ProjectService
from bublik.core.project.dto import (
    ProjectDTO,  # noqa: TC001 - resolved eagerly by fastmcp/pydantic at @mcp.tool() registration time, not lazily
)
from bublik.core.report.services import ReportService
from bublik.core.result import ResultService
from bublik.core.run.services import RunService
from bublik.core.run.stats import generate_all_run_details, generate_runs_details, get_test_runs
from bublik.core.server import ServerService
from bublik.core.server.dto import RepoRevisionsDTO  # noqa: TC001
from bublik.core.tree.services import TreeService
from bublik.interfaces.api_v2.dashboard.serializers import DashboardResponseSerializer
from bublik.interfaces.api_v2.history.serializers import (
    HistoryGroupedResponseSerializer,
    HistoryListResponseSerializer,
)
from bublik.interfaces.api_v2.log.serializers import LogJsonResponseSerializer
from bublik.interfaces.api_v2.run.serializers import (
    serialize_paginated_run_summary_results,
)
from bublik.mcp import docs
from bublik.mcp.models import JsonLog
from bublik.mcp.processor import LogProcessor
from bublik.mcp.run import _get_run_leaf_results, render_run_leaf_results, render_run_overview


if TYPE_CHECKING:
    from fastmcp import FastMCP


logger = logging.getLogger(__name__)


def get_default_date_range():
    """
    Calculate default date range: 6 months ago to today.

    Returns:
        Tuple of (from_date, to_date) as ISO format strings (yyyy-mm-dd)
    """
    to_date = date.today()

    from_date = to_date - timedelta(days=180)
    return from_date.isoformat(), to_date.isoformat()


# Return format for log tools ('markdown' or 'dict').
LOG_RETURN_FORMAT: str = 'markdown'


async def get_run_overview(
    run_id: int,
    requirements: str | None = None,
    unexpected_only: bool = False,
) -> str:
    """
    Get a complete Markdown overview of a test run.

    The overview combines run metadata, status, conclusion, source,
    compromised details, and the aggregate result statistics tree. Each
    test row includes a Result ID that can be passed to
    get_run_leaf_results for concrete executions.

    Args:
        run_id: The ID of the test run
        requirements: Optional semicolon-separated requirements filter
        unexpected_only: Return only test leaves containing unexpected or
            abnormal results

    Returns:
        Markdown document containing run details and aggregate statistics
    """

    def load_overview():
        run = RunService.get_run(run_id)
        return (
            generate_all_run_details(run),
            RunService.get_run_source(run_id),
            RunService.get_run_stats(run_id, requirements),
            ReportService.get_configs_for_run_report(run),
        )

    details, source, stats, report_configs = await sync_to_async(load_overview)()

    return render_run_overview(
        details,
        source,
        stats,
        requirements,
        unexpected_only,
        report_configs=report_configs,
    )


async def get_run_leaf_results(
    leaf_result_id: int,
    requirements: str | None = None,
    results: str | None = None,
    result_properties: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
    unexpected_only: bool = False,
) -> str:
    """
    Get paginated executions represented by a test leaf in a run overview.

    Pass the Result ID of a Type = 'test' row shown by get_run_overview -- not a
    'package' row (packages aggregate child tests and have no direct executions)
    and not an individual execution ID. For the common failure-investigation
    workflow, set
    unexpected_only to true to return only unexpected or abnormal executions.
    Use the advanced requirements, results, and result_properties filters to
    narrow further. requirements composes with unexpected_only; results and
    result_properties are mutually exclusive with it (they overlap with the
    unexpected/abnormal classification). With no toggle or filters, all
    executions represented by the leaf are returned.

    Args:
        leaf_result_id: Aggregate test Result ID shown by get_run_overview
        requirements: Optional semicolon-separated requirement names
        results: Optional semicolon-separated obtained result statuses
            (e.g., 'PASSED;FAILED;SKIPPED;KILLED;CORED;FAKED;INCOMPLETE')
        result_properties: Optional semicolon-separated result properties
            (e.g., 'expected;unexpected;not_run')
        page: Page number (default: 1)
        page_size: Items per page (default: 25, max: 10000)
        unexpected_only: Return only unexpected or abnormal executions.
            Can be combined with requirements; cannot be combined with
            results or result_properties

    Returns:
        Markdown table with the matching concrete executions and pagination
    """
    payload = await sync_to_async(_get_run_leaf_results)(
        leaf_result_id=leaf_result_id,
        requirements=requirements,
        results=results,
        result_properties=result_properties,
        page=page,
        page_size=page_size,
        unexpected_only=unexpected_only,
    )
    return render_run_leaf_results(payload)


async def get_result_details(result_id: int) -> dict:
    """
    Get detailed information about a test result.

    Args:
        result_id: The ID of the test result

    Returns:
        Dictionary with full result details
    """
    return await sync_to_async(ResultService.get_result_details)(result_id)


async def get_result_artifacts_and_verdicts(result_id: int) -> dict:
    """
    Get artifacts and verdicts for a test result.

    Args:
        result_id: The ID of the test result

    Returns:
        Dictionary with artifacts and verdicts lists
    """
    return await sync_to_async(ResultService.get_result_artifacts_and_verdicts)(result_id)


# Project tools


async def list_projects() -> list[ProjectDTO]:
    """
    List all available projects.

    Returns:
        List of ProjectDTOs
    """
    return await sync_to_async(ProjectService.list_projects)()


async def get_project(project_id: int) -> ProjectDTO:
    """
    Get details of a specific project.

    Args:
        project_id: The ID of the project

    Returns:
        ProjectDTO
    """
    return await sync_to_async(ProjectService.get_project)(project_id)


# Runs tools


async def list_runs(  # noqa: PLR0913, PLR0917
    start_date: str | None = None,
    finish_date: str | None = None,
    project_id: int | None = None,
    run_status: str | None = None,
    run_metas: str | None = None,
    tag_expr: str | None = None,
    label_expr: str | None = None,
    revision_expr: str | None = None,
    branch_expr: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """
    List test runs with comprehensive filtering.

    Args:
        start_date: Start date in yyyy-mm-dd format (e.g., '2024-01-01')
        finish_date: Finish date in yyyy-mm-dd format (e.g., '2024-01-31')
        project_id: Optional project ID to filter results
        run_status: Optional run status filter
        run_metas: Semicolon-separated metadata (tags, labels, revisions, branches)
        tag_expr: Tag expression filter (supports boolean logic: &, |, !)
        label_expr: Label expression filter (supports boolean logic: &, |, !)
        revision_expr: Revision expression filter (supports boolean logic: &, |, !)
        branch_expr: Branch expression filter (supports boolean logic: &, |, !)
        page: Page number (default: 1)
        page_size: Items per page (default: 25, max: 10000)

    Returns:
        Dictionary with pagination metadata and run details
    """
    queryset = await sync_to_async(RunService.list_runs_queryset)(
        start_date=start_date,
        finish_date=finish_date,
        project_id=project_id,
        run_status=run_status,
        run_metas=run_metas,
        tag_expr=tag_expr,
        label_expr=label_expr,
        revision_expr=revision_expr,
        branch_expr=branch_expr,
    )
    runs_details = await sync_to_async(generate_runs_details)(queryset)
    return serialize_paginated_run_summary_results(
        await sync_to_async(PaginatedResult.paginate_queryset)(
            runs_details,
            page,
            page_size,
        ),
    )


async def list_runs_today(
    project_id: int | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """
    List test runs for today.

    Args:
        project_id: Optional project ID to filter results
        page: Page number (default: 1)
        page_size: Items per page (default: 25, max: 10000)

    Returns:
        Dictionary with pagination metadata and today's run details
    """
    date_str = await sync_to_async(DashboardService.get_latest_dashboard_date)(
        project_id=project_id,
    )
    queryset = (
        await sync_to_async(RunService.list_runs_by_dashboard_date_queryset)(
            date=date_str,
            project_id=project_id,
        )
        if date_str
        else []
    )
    runs_details = await sync_to_async(generate_runs_details)(queryset) if date_str else []
    return serialize_paginated_run_summary_results(
        await sync_to_async(PaginatedResult.paginate_queryset)(
            runs_details,
            page,
            page_size,
        ),
    )


async def get_latest_run_date(project_id: int | None = None) -> str | None:
    """
    Get the most recent run date.

    Args:
        project_id: Optional project ID to filter by

    Returns:
        Date string in yyyy-mm-dd format, or None if no runs exist
    """

    def _get_latest_date():
        runs = get_test_runs(order_by='-start')
        if project_id:
            runs = runs.filter(project_id=project_id)
        latest = runs.first()
        return latest.start.date().isoformat() if latest else None

    return await sync_to_async(_get_latest_date)()


# Dashboard tools


async def get_dashboard(
    date: str,
    project_id: int | None = None,
    sort_by: str | None = None,
    validate: bool = False,
) -> dict:
    """
    Get dashboard data for a specific date (structured format).

    Returns the dashboard data with:
    - date: The dashboard date
    - rows: List of {row_cells, context} for each run
    - header: Column definitions
    - payload: Empty mapping (UI handlers are applied only in the API)

    Args:
        date: Date in yyyy-mm-dd format (e.g., '2024-01-15')
        project_id: Optional project ID to filter results
        sort_by: Optional comma-separated column keys to sort by (e.g., 'start,total')
        validate: If True, validate dashboard settings before returning
                  (useful for debugging config issues)

    Returns:
        Dictionary with dashboard structure

    Raises:
        ValidationError: if validate=True and settings are invalid
    """
    # Optional validation (useful for debugging config issues)
    if validate:
        await sync_to_async(DashboardService.validate_dashboard_settings)(
            project_id,
            raise_on_error=True,
        )

    sort_config = sort_by.split(',') if sort_by else None
    data = await sync_to_async(DashboardService.get_dashboard_data)(
        date=date,
        project_id=project_id,
        sort_config=sort_config,
    )
    return dict(DashboardResponseSerializer(data).data)


async def get_dashboard_today(
    project_id: int | None = None,
    sort_by: str | None = None,
) -> dict:
    """
    Get dashboard data for today (structured format).

    Args:
        project_id: Optional project ID to filter results
        sort_by: Optional comma-separated column keys to sort by (e.g., 'start,total')

    Returns:
        Dictionary with the latest dashboard structure
    """
    date_str = await sync_to_async(DashboardService.get_latest_dashboard_date)(
        project_id=project_id,
    )

    if not date_str:
        return {'date': None, 'rows': [], 'header': [], 'payload': {}}

    sort_config = sort_by.split(',') if sort_by else None
    data = await sync_to_async(DashboardService.get_dashboard_data)(
        date=date_str,
        project_id=project_id,
        sort_config=sort_config,
    )
    return DashboardResponseSerializer(data).data


async def get_latest_dashboard_date(project_id: int | None = None) -> str | None:
    """
    Get the most recent date with dashboard data.

    Args:
        project_id: Optional project ID to filter by

    Returns:
        Date string in yyyy-mm-dd format, or None if no data
    """
    return await sync_to_async(DashboardService.get_latest_dashboard_date)(
        project_id=project_id,
    )


# Log tools


async def get_log_urls(result_id: int, page: int | None = None) -> dict:
    """
    Get log URLs for a test result (without fetching content).

    Args:
        result_id: The ID of the test result
        page: Optional page number (0 for all pages combined, >0 for specific page)

    Returns:
        Dictionary with 'url' and 'attachments_url' keys
    """
    urls = await sync_to_async(LogService.get_json_log_urls)(
        result_id,
        page,
        request_origin=None,
    )
    return dict(LogJsonResponseSerializer(urls).data)


async def get_log_html_url(result_id: int) -> str | None:
    """
    Get HTML log URL for a test result.

    Args:
        result_id: The ID of the test result

    Returns:
        URL string or None if not available
    """
    return await sync_to_async(LogService.get_html_log_url)(result_id)


async def get_log_overview(
    result_id: int,
    page: int | None = None,
    include_scenario: bool = True,
    max_content_length: int | None = 200,
) -> dict | str:
    """
    Get structured log overview with metadata and optional scenario logs.

    Extracts comprehensive log header information including test metadata,
    parameters, verdicts, artifacts, requirements, authors, and statistics.

    Args:
        result_id: Test result ID
        page: Optional page number (0 for all pages combined, >0 for specific page)
        include_scenario: Include scenario-related log lines in overview
        max_content_length: Maximum content length per scenario line. If specified,
            content exceeding this length will be truncated and marked with
            content_truncated=True. Use get_log_line to retrieve full content.

    Returns:
        LogOverview as dictionary or markdown string

    Raises:
        ValueError: If no header block is found in the log
    """

    def _get_overview():
        log_data = LogService.get_log_json(result_id, page)
        validated_log = JsonLog.model_validate(log_data.log)

        processor = LogProcessor(validated_log)
        overview = processor.get_overview(
            include_scenario=include_scenario,
            max_content_length=max_content_length,
        )

        if LOG_RETURN_FORMAT == 'markdown':
            return overview.to_markdown()
        return overview.model_dump()

    return await sync_to_async(_get_overview)()


async def get_log_lines(  # noqa: PLR0913, PLR0917
    result_id: int,
    page: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
    levels: list[str] | None = None,
    entity_names: list[str] | None = None,
    user_names: list[str] | None = None,
    entity_user_pairs: list[str] | None = None,
    table_index: int = 0,
    max_content_length: int | None = 200,
) -> dict | str:
    """
    Extract and filter log lines.

    Retrieves log lines with optional range-based and content-based filtering.
    All filters are AND-combined. Supports truncating content for display.

    Args:
        result_id: Test result ID
        page: Optional page number (0 for all pages combined, >0 for specific page)
        start_line: Starting line number (inclusive), None for start
        end_line: Ending line number (inclusive), None for end
        levels: Filter by log levels (ERROR, WARN, INFO, VERB, PACKET, RING)
        entity_names: Filter by entity names
        user_names: Filter by user names
        entity_user_pairs: Filter by "entity:user" combinations (e.g., ["Tester:Run"])
        table_index: Log table block index (default: 0)
        max_content_length: Maximum content length per line. If specified,
            content exceeding this length will be truncated and marked with
            content_truncated=True. Use get_log_line to retrieve full content.

    Returns:
        LogLinesResult as dictionary or markdown string. When truncated,
        lines will have content_truncated=True and original_content_length set.
    """

    def _get_lines():
        log_data = LogService.get_log_json(result_id, page)
        validated_log = JsonLog.model_validate(log_data.log)

        processor = LogProcessor(validated_log)
        result = processor.get_lines(
            start_line=start_line,
            end_line=end_line,
            levels=levels,
            entity_names=entity_names,
            user_names=user_names,
            entity_user_pairs=entity_user_pairs,
            table_index=table_index,
            max_content_length=max_content_length,
        )

        if LOG_RETURN_FORMAT == 'markdown':
            return result.to_markdown(max_content_length=None)
        return result.model_dump()

    return await sync_to_async(_get_lines)()


async def get_log_line(
    result_id: int,
    line_number: int,
    page: int | None = None,
) -> dict | str:
    """
    Get a single log line with full, untruncated content.

    Use this tool to retrieve the complete content of a specific line
    after using get_log_lines with truncation.

    Args:
        result_id: Test result ID
        line_number: Line number to retrieve
        page: Optional page number (0 for all pages combined, >0 for specific page)

    Returns:
        Single LogLine as dictionary or markdown string with full content

    Raises:
        ValueError: If line_number is not found
    """

    def _get_line():
        log_data = LogService.get_log_json(result_id, page)
        validated_log = JsonLog.model_validate(log_data.log)

        processor = LogProcessor(validated_log)

        result = processor.get_lines(
            start_line=line_number,
            end_line=line_number,
            max_content_length=None,
        )

        if not result.lines:
            msg = f'Line {line_number} not found in result {result_id}'
            raise ValueError(msg)

        line = next(
            (line for line in result.lines if line.line_number == line_number),
            result.lines[0],
        )

        if LOG_RETURN_FORMAT == 'markdown':
            return line.to_markdown(max_content_length=None)
        return line.model_dump()

    return await sync_to_async(_get_line)()


async def get_tree_path(result_id: int) -> list[int]:
    """
    Get path to a specific test result in the tree.

    Args:
        result_id: The ID of the test result

    Returns:
        List of node IDs from root to the specified result
    """
    return await sync_to_async(TreeService.get_tree_path)(result_id)


# History tools


async def get_history(  # noqa: PLR0913, PLR0917
    test_name: str,
    project_id: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    result_statuses: str | None = None,
    branches: str | None = None,
    labels: str | None = None,
    tags: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """
    Get test history (linear format).

    Args:
        test_name: Name of the test to get history for
        project_id: Optional project ID to filter by
        from_date: Start date in yyyy-mm-dd format (default: 6 months ago)
        to_date: End date in yyyy-mm-dd format (default: today)
        result_statuses: Semicolon-separated result statuses (e.g., 'PASSED;FAILED')
        branches: Semicolon-separated branch names
        labels: Semicolon-separated labels
        tags: Semicolon-separated tags
        page: Page number (default: 1)
        page_size: Items per page (default: 25, max: 10000)

    Returns:
        Dictionary with history results, counts, date range, and pagination
    """
    # Set default date range if not provided
    if from_date is None and to_date is None:
        from_date, to_date = get_default_date_range()

    filters = {
        'project_id': project_id,
        'from_date': from_date or '',
        'to_date': to_date or '',
        'result_statuses': result_statuses or '',
        'branches': branches or '',
        'labels': labels or '',
        'tags': tags or '',
        'page': page,
        'page_size': page_size,
    }
    data = await sync_to_async(HistoryService.get_history)(test_name, **filters)
    return dict(HistoryListResponseSerializer(data).data)


async def get_history_grouped(  # noqa: PLR0913, PLR0917
    test_name: str,
    project_id: int | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    result_statuses: str | None = None,
    branches: str | None = None,
    labels: str | None = None,
    tags: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
) -> dict:
    """
    Get test history grouped by iteration.

    Args:
        test_name: Name of the test to get history for
        project_id: Optional project ID to filter by
        from_date: Start date in yyyy-mm-dd format (default: 6 months ago)
        to_date: End date in yyyy-mm-dd format (default: today)
        result_statuses: Semicolon-separated result statuses (e.g., 'PASSED;FAILED')
        branches: Semicolon-separated branch names
        labels: Semicolon-separated labels
        tags: Semicolon-separated tags
        page: Page number (default: 1)
        page_size: Items per page (default: 25, max: 10000)

    Returns:
        Dictionary with grouped history results, counts, date range, and pagination
    """
    # Set default date range if not provided
    if from_date is None and to_date is None:
        from_date, to_date = get_default_date_range()

    filters = {
        'project_id': project_id,
        'from_date': from_date or '',
        'to_date': to_date or '',
        'result_statuses': result_statuses or '',
        'branches': branches or '',
        'labels': labels or '',
        'tags': tags or '',
        'page': page,
        'page_size': page_size,
    }
    data = await sync_to_async(HistoryService.get_history_grouped)(test_name, **filters)
    return dict(HistoryGroupedResponseSerializer(data).data)


# Run extension tools


async def get_run_requirements(run_id: int) -> list[str]:
    """
    Get requirements for a run.

    Args:
        run_id: The ID of the test run

    Returns:
        Sorted list of requirement strings
    """
    return await sync_to_async(RunService.get_run_requirements)(run_id)


async def get_run_comment(run_id: int) -> str | None:
    """
    Get comment for a run.

    Args:
        run_id: The ID of the test run

    Returns:
        Comment string or None if no comment exists
    """
    return await sync_to_async(RunService.get_run_comment)(run_id)


async def get_run_report_configs(run_id: int) -> list[dict]:
    """
    Get available report configurations for a run.

    The configs list being non-empty means the run has report data and a
    report page at ``/runs/{run_id}/report`` can be generated.

    Args:
        run_id: The ID of the test run

    Returns:
        List of report config dicts with id, name, description, version and project
    """
    run = await sync_to_async(RunService.get_run)(run_id)
    configs = await sync_to_async(ReportService.get_configs_for_run_report)(run)
    return [asdict(cfg) for cfg in configs]


# Server tools


async def get_server_version() -> RepoRevisionsDTO:
    """
    Get server version information.

    Returns:
        RepoRevisionsDTO with repository revision information
    """
    return await sync_to_async(ServerService.get_version)()


# Documentation tools


async def search_docs(query: str, limit: int = 10, scope: str = 'docs') -> dict:
    """
    Search the Bublik documentation for pages matching a query.

    Use this when the question is about Bublik itself rather than about test
    data: how a feature or page works, project and report configuration,
    deployment and Docker setup, importing logs, management commands, MCP or
    chat setup, or what changed in a release. Follow up with ``get_doc`` to
    read the matching page or section, and cite the returned ``url``.

    Args:
        query: Free-text search terms (plain words, setting names, identifiers)
        limit: Maximum number of pages to return (1-50)
        scope: 'docs' for the user guide (default), 'blog' for release notes,
            'all' for both

    Returns:
        Dictionary with ranked ``hits`` (path, title, best matching heading,
        anchor, snippet, score, url pointing at that heading), the number of
        pages searched, and a ``message`` when nothing matched or documentation
        is not deployed
    """
    return await sync_to_async(docs.search_docs)(query=query, limit=limit, scope=scope)


async def get_doc(path: str, heading: str | None = None) -> dict:
    """
    Read one documentation page, or one section of it, as Markdown.

    Args:
        path: Page path as returned by ``search_docs`` or ``list_docs``,
            e.g. ``configuration/mcp`` (the page ``url``, a leading ``/docs/``
            or a ``.md`` suffix is accepted too)
        heading: Optional section heading (text or anchor) to return only that
            section and its subsections instead of the whole page

    Returns:
        Dictionary with path, title, url, the page's headings and ``markdown``,
        or a ``message`` when documentation is not deployed
    """
    return await sync_to_async(docs.get_doc)(path=path, heading=heading)


async def list_docs(scope: str = 'docs') -> dict:
    """
    List the documentation table of contents.

    Args:
        scope: 'docs' for the user guide (default), 'blog' for release notes
            (newest first), 'all' for both

    Returns:
        Dictionary with ``pages`` (path, title, summary, category, url) and a
        ``message`` when documentation is not deployed
    """
    return await sync_to_async(docs.list_docs)(scope=scope)


# Shared registry of Bublik tool callables. Consumed both by the FastMCP HTTP
# server (see register_tools) and directly by the in-process chat agent
# (see bublik.ai.agent), so both expose exactly the same tools.
MCP_TOOLS = [
    get_run_overview,
    get_run_leaf_results,
    get_result_details,
    get_result_artifacts_and_verdicts,
    list_projects,
    get_project,
    list_runs,
    list_runs_today,
    get_latest_run_date,
    get_dashboard,
    get_dashboard_today,
    get_latest_dashboard_date,
    get_log_urls,
    get_log_html_url,
    get_log_overview,
    get_log_lines,
    get_log_line,
    get_tree_path,
    get_history,
    get_history_grouped,
    get_run_requirements,
    get_run_comment,
    get_run_report_configs,
    get_server_version,
    search_docs,
    get_doc,
    list_docs,
]


def register_tools(mcp: FastMCP) -> None:
    """
    Register all shared Bublik tools with the FastMCP server.
    """
    for tool in MCP_TOOLS:
        mcp.tool(tool)
