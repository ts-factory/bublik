# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

import typing

from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from bublik.core.config.services import ConfigServices
from bublik.core.dashboard import DashboardService
from bublik.core.log.s3_logs import browser_url
from bublik.core.report.services import ReportService
from bublik.core.run.external_links import get_sources_by_runs, is_http_url, shorten_url
from bublik.core.utils import get_difference
from bublik.data.models import ConfigTypes, GlobalConfigs, TestIterationResult
from bublik.interfaces.api_v2.dashboard.schemas import dashboard_viewset_schema
from bublik.interfaces.api_v2.dashboard.serializers import (
    DashboardDefaultModeResponseSerializer,
    DashboardResponseSerializer,
)


if typing.TYPE_CHECKING:
    from bublik.core.dashboard.dto import DashboardDTO, DashboardRowDTO


__all__ = [
    'DashboardPayload',
    'DashboardViewSet',
]


@dashboard_viewset_schema
class DashboardViewSet(GenericViewSet):
    filter_backends: typing.ClassVar[list] = []
    pagination_class = None
    available_column_modes: typing.ClassVar[dict] = {
        'one_day_one_column': {'days': 1, 'columns': 1},
        'one_day_two_columns': {'days': 1, 'columns': 2},
        'two_days_two_columns': {'days': 2, 'columns': 2},
    }

    @method_decorator(never_cache)
    def list(self, request):
        project_id = request.query_params.get('project')
        if not self.prepare_settings(project_id):
            raise ValidationError(self.errors)

        # Get date from request or use latest available
        date = request.GET.get('date')
        if not date:
            date = DashboardService.get_latest_dashboard_date(project_id)

        if not date:
            return Response(status=status.HTTP_204_NO_CONTENT)

        data = DashboardService.get_dashboard_data(
            date,
            project_id,
            columns=self.columns,
            sort_config=self.sort,
        )

        # Apply payload handlers for URL generation (UI-specific)
        self._apply_payload_to_dashboard_data(data)
        data.payload = self.payload.description

        return Response(data=DashboardResponseSerializer(data).data)

    @action(detail=False, methods=['get'])
    def default_mode(self, request):
        project_id = request.query_params.get('project')
        if not self.prepare_settings(project_id):
            raise ValidationError(self.errors)
        mode = self.available_column_modes.get(self.default_mode)
        if not mode:
            msg = 'Error in per-project configuration'
            raise APIException(msg)
        serializer = DashboardDefaultModeResponseSerializer(instance={'mode': mode})
        return Response(data=serializer.data)

    def prepare_settings(self, project_id):
        self.payload = DashboardPayload()
        return self.check_and_apply_settings(project_id)

    def check_and_apply_settings(self, project_id):
        # Use service validation for all dashboard settings
        validation = DashboardService.validate_dashboard_settings(
            project_id,
            raise_on_error=False,  # Get errors for ViewSet compatibility
        )

        if not validation.valid:
            self.errors = validation.errors
            return False

        # Load settings (now known to be valid)
        columns_config = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'DASHBOARD_COLUMNS',
            project_id,
        )
        self.columns = {item.pop('key'): item for item in columns_config}
        self.date_meta = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'DASHBOARD_DATE',
            project_id,
        )
        self.default_mode = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'DASHBOARD_DEFAULT_MODE',
            project_id,
        )

        # Load optional settings
        self.sort = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'DASHBOARD_RUNS_SORT',
            project_id,
            default=['start'],
        )

        # Initialize payload (remains in ViewSet - UI-specific)
        self.payload(self.columns)
        self.errors = self.payload.errors

        return bool(not self.errors)

    def _extract_payload(self, processed):
        """
        Extract payload from processed handler result.

        Args:
            processed: Result from payload handler (list or dict)

        Returns:
            Payload dict or None if no payload found
        """
        if isinstance(processed, list) and processed and 'payload' in processed[0]:
            return processed[0]['payload']
        if isinstance(processed, dict) and 'payload' in processed:
            return processed['payload']
        return None

    def _prepare_handler_data(self, cell_data):
        """
        Prepare cell data for payload handler consumption.

        Payload handlers expect data in specific formats (list of dicts
        or dict with 'value' key).
        This normalizes various cell_data formats into the expected structure.

        Args:
            cell_data: Raw cell data from dashboard

        Returns:
            Normalized data structure for payload handler
        """
        if isinstance(cell_data, dict):
            return [cell_data]
        if isinstance(cell_data, list):
            if cell_data and isinstance(cell_data[0], (str, int, float)):
                return [{'value': v} for v in cell_data]
            return cell_data
        # Single primitive value
        return {'value': cell_data}

    def _merge_payload_to_cell(self, row: DashboardRowDTO, key, cell_data, processed):
        """
        Merge payload from processed handler result back into cell data.

        Args:
            row: Dashboard row containing the cell
            key: Cell key within the row
            cell_data: Original cell data reference
            processed: Processed data from payload handler
        """
        payload = self._extract_payload(processed)
        if not payload:
            return

        if isinstance(cell_data, dict):
            cell_data['payload'] = payload
        elif isinstance(cell_data, (str, int, float)):
            row.row_cells[key] = {'value': cell_data, 'payload': payload}
        elif isinstance(cell_data, list) and cell_data:
            if isinstance(cell_data[0], dict):
                cell_data[0]['payload'] = payload
            elif isinstance(cell_data[0], (str, int, float)):
                cell_data[0] = {'value': cell_data[0], 'payload': payload}

    def _apply_payload_to_dashboard_data(self, data: DashboardDTO) -> None:
        """
        Apply payload handlers to dashboard cell data for URL generation.

        This is a UI-specific operation that adds navigation URLs to dashboard cells.
        The payload handlers in DashboardPayload generate URLs for run details,
        tree views, source links, etc.

        Args:
            data: Dashboard data whose rows are updated in-place.
        """
        if not hasattr(self, 'payload') or not self.payload.handlers:
            return

        run_ids = [row.context.run_id for row in data.rows]
        runs = TestIterationResult.objects.in_bulk(run_ids)
        self.payload.runs = list(runs.values())
        for row in data.rows:
            run = runs.get(row.context.run_id)

            for key, cell_data in row.row_cells.items():
                if key not in self.payload.handlers:
                    continue

                handler_data = self._prepare_handler_data(cell_data)

                # Apply payload handler
                processed = self.payload.handlers[key](handler_data, run)

                # Merge payload back into cell data
                self._merge_payload_to_cell(row, key, cell_data, processed)


class DashboardPayload:
    """
    Wraps dashboard data with the payload defined in DASHBOARD_PAYLOAD.

    Payload provides:
    - functional handlers used in DashboardView
      to have button-links for chosen columns;
    - per-project system for giving style to rows;
      style is controlled by css classes and can depend on data in rows.
    """

    handlers_available: typing.ClassVar[dict] = {
        item['const']: item['description']
        for item in ConfigServices.get_schema(
            ConfigTypes.GLOBAL,
            GlobalConfigs.PER_CONF.name,
        )['properties']['DASHBOARD_COLUMNS']['items']['properties']['payload']['oneOf']
    }

    def __init__(self):
        self.handlers = {}
        self.description = {}
        self.errors = []
        self.runs = []

    @cached_property
    def report_config_ids(self):
        # Got for all runs at once, and only if a column leads to the report
        return ReportService.get_most_recent_config_ids_by_runs(self.runs)

    @cached_property
    def sources(self):
        # Got for all runs at once, and only if a column leads to the sources
        return get_sources_by_runs(self.runs)

    def __call__(self, columns):
        if not self.__match_settings_to_methods(columns):
            return self.errors

        self.__prepare_handlers(columns)
        self.__prepare_payload_description(columns)

        return self

    def __match_settings_to_methods(self, columns):
        self.errors = []
        payloads = {column.get('payload') for column in columns.values() if 'payload' in column}
        diff = get_difference(payloads, self.handlers_available.keys())
        if diff:
            self.errors.append(
                f'Unknown value(s) in DASHBOARD_COLUMNS payload: {", ".join(diff)}',
            )
        return bool(not self.errors)

    def __prepare_handlers(self, columns):
        for key, col_settings in columns.items():
            if 'payload' in col_settings:
                method = getattr(self, col_settings['payload'])
                self.handlers[key] = method

    def __prepare_payload_description(self, columns):
        self.description = {}
        for key, col_settings in columns.items():
            if 'payload' in col_settings:
                self.description[key] = self.handlers_available[col_settings['payload']]

    def go_run(self, data, run):
        for item in data:
            item.update(
                {
                    'payload': {
                        'url': 'runs',
                        'params': run.id,
                    },
                },
            )
        return data

    def go_run_failed(self, data, run):
        # Should be updated, no link-functionality available.
        for item in data:
            item.update(
                {
                    'payload': {
                        'url': 'runs',
                        'params': run.id,
                    },
                },
            )
        return data

    def go_log(self, data, run):
        for item in data:
            item.update(
                {
                    'payload': {
                        'url': 'tree',
                        'params': run.id,
                    },
                },
            )
        return data

    def go_bug(self, data, run):
        # TODO: In the new interface bugs will be display in a different place.
        return data

    def go_source(self, data, run):
        for item in data:
            item.update(
                {
                    'payload': {
                        'url': browser_url(self.sources[run.id]),
                    },
                },
            )

    def go_report(self, data, run):
        cfg_id = self.report_config_ids[run.id]
        if cfg_id:
            for item in data:
                item.update(
                    {
                        'payload': {
                            'url': 'runs',
                            'params': f'{run.id}/report/?config={cfg_id}',
                        },
                    },
                )

    def go_url(self, data, run):
        # Cells with several values are rendered as plain text,
        # so they keep their full URLs.
        if len(data) != 1:
            return data
        for item in data:
            url = item.get('value')
            if is_http_url(url):
                item.update(
                    {
                        'value': shorten_url(url),
                        'payload': {
                            'url': url,
                        },
                    },
                )
        return data
