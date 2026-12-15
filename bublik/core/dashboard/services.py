# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025-2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from django.db.models import F
from django.db.models.fields import DateField
from django.db.models.functions import Cast

from bublik.core.config.services import ConfigServices
from bublik.core.dashboard.dto import (
    DashboardColumnDTO,
    DashboardDTO,
    DashboardRowDTO,
    DashboardRunContextDTO,
    DashboardSettingsValidationDTO,
)
from bublik.core.datetime_formatting import date_str_to_db
from bublik.core.exceptions import UnprocessableEntityError
from bublik.core.importruns.live.check import livelog_check_run_timeout
from bublik.core.meta.categorization import group_by_runs_and_category
from bublik.core.run.stats import get_states_by_runs
from bublik.core.utils import get_difference
from bublik.data import models
from bublik.data.models import GlobalConfigs


class DashboardService:
    @staticmethod
    def get_dashboard_data(
        date: str,
        project_id: int | None = None,
        columns: dict | None = None,
        sort_config: list | None = None,
    ) -> DashboardDTO:
        """
        Get dashboard data for a specific date.

        Args:
            date: Date string in 'yyyy-mm-dd' format
            project_id: Optional project ID to filter by
            columns: Optional columns dict mapping keys to labels,
                     payloads and formatters (fetched from config if None)
            sort_config: Optional list of column keys to sort by

        Returns:
            Dashboard data with its date, rows and column headers

        Raises:
            UnprocessableEntityError: if date format is invalid or config missing
        """

        # Get dashboard columns configuration (required) if not provided
        if columns is None:
            columns_config = ConfigServices.getattr_from_global(
                GlobalConfigs.PER_CONF.name,
                'DASHBOARD_COLUMNS',
                project_id,
            )
            columns = {item.pop('key'): item for item in columns_config}

        # Get date meta setting (optional)
        date_meta = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'DASHBOARD_DATE',
            project_id,
        )

        # Get runs for the date
        if date_meta:
            runs = models.TestIterationResult.objects.filter(
                test_run=None,
                meta_results__meta__name=date_meta,
                meta_results__meta__value=date,
            )
        else:
            db_date = date_str_to_db(date)
            runs = models.TestIterationResult.objects.filter(
                test_run=None,
                start__date=db_date,
            )

        if project_id:
            runs = runs.filter(project_id=project_id)

        runs = list(runs.select_related('project').distinct())

        # Finish live runs that lost their import context before reading
        # their data, as finishing them sets their status
        for run in runs:
            livelog_check_run_timeout(run)

        states_by_runs = get_states_by_runs(runs)
        metas_by_runs = DashboardService.get_metas_by_runs(runs, columns)

        # Build rows
        rows_data = []
        for run in runs:
            run_state = states_by_runs[run.id]
            row_cells = DashboardService.prepare_row_data(
                metas_by_runs.get(run.id, {}),
                columns,
                run_state.stats,
            )
            rows_data.append(
                DashboardRowDTO(
                    row_cells=row_cells,
                    context=DashboardRunContextDTO(
                        run_id=run.id,
                        project_id=run.project.id,
                        project_name=run.project.name,
                        start=run.start.timestamp(),
                        status=run_state.status,
                        status_by_nok=run_state.status_by_nok,
                        conclusion=run_state.conclusion,
                        conclusion_reason=run_state.conclusion_reason,
                    ),
                ),
            )

        # Apply formatting
        DashboardService.apply_dashboard_formatting(rows_data, columns)

        # Apply sorting if provided
        if sort_config:
            DashboardService.sort_dashboard_rows(rows_data, sort_config)

        return DashboardDTO(
            date=date,
            rows=rows_data,
            header=[
                DashboardColumnDTO(key=key, name=column.get('label') or key)
                for key, column in columns.items()
            ],
        )

    @staticmethod
    def apply_dashboard_formatting(rows_data: list[DashboardRowDTO], columns: dict) -> None:
        """
        Apply formatting rules to dashboard row cells.

        Available formatters: 'percent'.

        Args:
            rows_data: Dashboard rows whose cells are formatted in-place
            columns: Columns dict mapping keys to labels, payloads
                     and formatters
        """
        for row in rows_data:
            for key, col_settings in columns.items():
                if key in row.row_cells:
                    cell_data = row.row_cells[key]
                    if col_settings.get('formatting') == 'percent':
                        DashboardService._format_percent(cell_data)

    @staticmethod
    def sort_dashboard_rows(rows_data: list[DashboardRowDTO], sort_config: list) -> None:
        """
        Sort dashboard rows in-place by the configured columns.

        Args:
            rows_data: Dashboard rows to sort
            sort_config: List of column keys to sort by (e.g., ['start', 'total'])

        The rows_data list is modified in-place.
        """

        def prepare_sort_key(row: DashboardRowDTO, key: str):
            if key == 'start':
                return row.context.start

            cell_data = row.row_cells.get(key)
            if cell_data and isinstance(cell_data, dict) and 'value' in cell_data:
                return cell_data['value']

            if isinstance(cell_data, list):
                values = []
                for item in cell_data:
                    if isinstance(item, dict) and 'value' in item:
                        values.append(item['value'])
                return ','.join(str(v) for v in values)

            return ''

        rows_data.sort(key=lambda row: [prepare_sort_key(row, key) for key in sort_config])

    @staticmethod
    def _format_percent(data):
        """
        Format a value as a percentage.

        Args:
            data: Cell data (dict or list of dicts) with 'value' key
        """

        def format_value(item):
            value = item.get('value')
            if isinstance(value, (int, float)):
                item['value'] = str(round(value * 100)) + '%'
            return item

        if isinstance(data, dict):
            format_value(data)
        elif isinstance(data, list):
            for item in data:
                format_value(item)

    @staticmethod
    def get_metas_by_runs(runs, columns):
        """
        Get the metas of the column categories for all runs at once.

        Args:
            runs: List of TestIterationResult instances
            columns: Dictionary mapping column keys to column label and payload

        Returns:
            Dictionary mapping run IDs to dictionaries mapping column keys
            to lists of meta values
        """

        metabased_data = (
            models.MetaResult.objects.filter(
                result__in=runs,
                meta__category__name__in=columns,
                meta__category__project_id=F('result__project_id'),
            )
            .annotate(category=F('meta__category__name'), value=F('meta__value'))
            .order_by('id')
            .values('result_id', 'category', 'value')
        )
        return group_by_runs_and_category(metabased_data, columns, format_fn=None)

    @staticmethod
    def prepare_row_data(metabased_dict, columns, stats):
        """
        Prepare row cells data for a run.

        Args:
            metabased_dict: Dictionary mapping column keys to lists of the run's
                            meta values, as get_metas_by_runs() returns it for the run
            columns: Dictionary mapping column keys to column label and payload
            stats: Run statistics, as get_run_stats() returns them

        Returns:
            Dictionary with row cells data
        """

        # Build cells
        row_data = {}
        extended_keys = ['total', 'total_expected', 'progress', 'unexpected']
        for key, _col_settings in columns.items():
            if key not in extended_keys:
                row_data[key] = metabased_dict.get(key, [])
            else:
                row_data[key] = [{'value': stats.get(key, '')}]

        # Normalize values (unwrap single-item lists)
        for key in list(row_data.keys()):
            data = row_data.get(key)
            if data and len(data) == 1:
                row_data[key] = data[0]

        return row_data

    @staticmethod
    def get_latest_dashboard_date(project_id: int | None = None) -> str | None:
        """
        Get the most recent date with dashboard data.

        Args:
            project_id: Optional project ID to filter by

        Returns:
            Date string in 'yyyy-mm-dd' format, or None
        """

        date_meta = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'DASHBOARD_DATE',
            project_id,
        )

        if date_meta:
            dates = models.Meta.objects.filter(name=date_meta)

            if project_id:
                dates = dates.filter(metaresult__result__project_id=project_id)

            date_result = (
                dates.annotate(date=Cast(F('value'), DateField()))
                .order_by('-date')
                .values_list(F('date'), flat=True)
                .first()
            )
            return date_result.isoformat() if date_result else None

        runs = models.TestIterationResult.objects.filter(test_run=None)

        if project_id:
            runs = runs.filter(project_id=project_id)

        latest = runs.order_by('-start').first()

        return latest.start.date().isoformat() if latest else None

    @staticmethod
    def validate_dashboard_settings(
        project_id: int | None = None,
        raise_on_error: bool = False,
    ) -> DashboardSettingsValidationDTO:
        """
        Validate all dashboard configuration settings.

        Args:
            project_id: Optional project ID for per-project config
            raise_on_error: If True, raise UnprocessableEntityError;
            if False, return the errors in the validation result

        Returns:
            Validation result containing the status and any error messages

        Raises:
            UnprocessableEntityError: if settings invalid and raise_on_error=True
        """
        errors = []

        # Get header (required setting)
        try:
            columns_config = ConfigServices.getattr_from_global(
                GlobalConfigs.PER_CONF.name,
                'DASHBOARD_COLUMNS',
                project_id,
            )
            columns = {item.pop('key'): item for item in columns_config}
        except Exception as e:
            errors.append(f'DASHBOARD_COLUMNS: {e}')

        if not errors:
            columns_keys = set(columns.keys())

            # Validate DASHBOARD_RUNS_SORT keys match header
            try:
                sort_config = ConfigServices.getattr_from_global(
                    GlobalConfigs.PER_CONF.name,
                    'DASHBOARD_RUNS_SORT',
                    project_id,
                    default=['start'],
                )
                sort_keys = set(sort_config) - {'start'}  # 'start' is always valid
                diff = get_difference(sort_keys, columns_keys)
                if diff:
                    errors.append(
                        f"DASHBOARD_RUNS_SORT doesn't match DASHBOARD_COLUMNS, "
                        f'mismatch: {diff}',
                    )
            except Exception as e:
                errors.append(f'DASHBOARD_RUNS_SORT: {e}')

        if errors and raise_on_error:
            raise UnprocessableEntityError(errors)
        return DashboardSettingsValidationDTO(valid=not errors, errors=errors)

    @staticmethod
    def get_latest_run_date(project_id: int | None = None) -> str | None:
        """
        Alias for get_latest_dashboard_date() for backward compatibility.

        Args:
            project_id: Optional project ID to filter by

        Returns:
            Date string in 'yyyy-mm-dd' format, or None
        """
        return DashboardService.get_latest_dashboard_date(project_id)
