# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2024 OKTET Labs Ltd. All rights reserved.
from __future__ import annotations

from collections import defaultdict

from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count, Q, Subquery
from rest_framework.exceptions import ValidationError

from bublik.core.exceptions import NotFoundError
from bublik.core.report.components import ReportPoint, ReportTestLevel
from bublik.core.report.dto import (
    ReportConfigContentDTO,
    ReportConfigDTO,
    ReportDTO,
    ReportUnprocessedIterDTO,
    RunReportConfigDTO,
)
from bublik.core.run.services import RunService
from bublik.core.utils import parse_number, unordered_group_by
from bublik.data.models import (
    Config,
    Measurement,
    MeasurementResult,
    TestArgument,
    TestIterationResult,
)
from bublik.data.models.result import ResultType
from bublik.data.serializers import ConfigSerializer


def get_common_args(mmrs_test_ids):
    """
    Collect arguments that have the same values for all iterations of the test
    with the passed name within the passed package.
    """
    return dict(
        TestArgument.objects.filter(
            test_iterations__testiterationresult__measurement_results__id__in=mmrs_test_ids,
        )
        .annotate(
            test_arg_count=Count(
                'test_iterations',
                filter=Q(
                    test_iterations__testiterationresult__measurement_results__id__in=mmrs_test_ids,
                ),
            ),
        )
        .filter(test_arg_count=len(mmrs_test_ids))
        .values_list('name', 'value'),
    )


def _measurement_meta_positions(meta_name, meta_type, meta_values, mmrs_test_meas_ids):
    """
    Return ids of measurements, limited to mmrs_test_meas_ids, that have
    a meta name/type with a value from meta_values, mapped to the position
    of that value in meta_values.
    """
    return {
        meas_id: meta_values.index(meta_value)
        for meas_id, meta_value in Measurement.objects.filter(
            id__in=mmrs_test_meas_ids,
            metas__name=meta_name,
            metas__type=meta_type,
            metas__value__in=meta_values,
        ).values_list('id', 'metas__value')
    }


def filter_by_axis_y(mmrs_test, axis_y):
    """
    Filter passed measurement result queryset by axis y value from config.
    Returns a plain list of ids and a dict mapping each matching measurement id
    to its position in the config: the index of the first axis y item it matches,
    followed by the positions of its values in the lists of that item.
    """
    if not axis_y:
        return [], {}

    mmrs_test_meas_ids = set(mmrs_test.values_list('measurement_id', flat=True).distinct())
    if not mmrs_test_meas_ids:
        return [], {}

    axis_y_meas_positions = {}

    for axis_y_index, measurement in enumerate(axis_y):
        params_positions = []

        for param, param_values in measurement.items():
            # filter by keys
            if param == 'keys':
                keys_positions = {}
                for key_name, key_vals in param_values.items():
                    for meas_id, position in _measurement_meta_positions(
                        key_name,
                        'measurement_key',
                        key_vals,
                        mmrs_test_meas_ids,
                    ).items():
                        keys_positions.setdefault(meas_id, position)
                params_positions.append(keys_positions)
            # filter by tool or measurement subjects (type, name, aggr)
            else:
                params_positions.append(
                    _measurement_meta_positions(
                        param,
                        'tool' if param == 'tool' else 'measurement_subject',
                        param_values,
                        mmrs_test_meas_ids,
                    ),
                )

        if params_positions:
            for meas_id in set.intersection(*map(set, params_positions)):
                axis_y_meas_positions.setdefault(
                    meas_id,
                    (axis_y_index, *(positions[meas_id] for positions in params_positions)),
                )

    if not axis_y_meas_positions:
        return [], {}

    return list(
        mmrs_test.filter(measurement_id__in=axis_y_meas_positions.keys()).values_list(
            'id',
            flat=True,
        ),
    ), axis_y_meas_positions


def filter_by_not_show_args(mmrs_test, not_show_args):
    """
    Drop ids of measurement results corresponding to iterations with the
    passed arguments values. Returns a plain list of ids.
    """
    if not not_show_args:
        return list(mmrs_test.values_list('id', flat=True))

    not_show_args_q = Q()
    for arg, vals in not_show_args.items():
        arg_vals_mmrs_ids = mmrs_test.filter(
            result__iteration__test_arguments__name=arg,
            result__iteration__test_arguments__value__in=vals,
        ).values('pk')
        not_show_args_q |= Q(pk__in=Subquery(arg_vals_mmrs_ids))

    return list(mmrs_test.exclude(not_show_args_q).values_list('id', flat=True))


class ReportService:
    @staticmethod
    def get_report_config(config_id: int) -> ReportConfigContentDTO:
        """
        Get and validate a report configuration.

        Args:
            config_id: The ID of the report config

        Returns:
            ReportConfigContentDTO

        Raises:
            NotFoundError: if config not found
            ValidationError: if config ID or content is invalid
        """
        try:
            report_config_obj = Config.objects.get(id=config_id)
        except ValueError as e:
            msg = f'Invalid config ID: {config_id}'
            raise ValidationError(msg) from e
        except ObjectDoesNotExist as e:
            msg = f'Config {config_id} not found'
            raise NotFoundError(msg) from e

        report_config_content = report_config_obj.content

        # Validate config content
        serializer = ConfigSerializer(
            report_config_obj, data={'content': report_config_content}
        )
        serializer.validate_content(report_config_content)

        return ReportConfigContentDTO(
            config=ReportConfigDTO(
                name=report_config_obj.name,
                description=report_config_obj.description,
                version=report_config_obj.version,
            ),
            content=report_config_content,
        )

    @staticmethod
    def get_configs_by_runs(runs) -> dict[int, list[RunReportConfigDTO]]:
        """
        Get available report configurations for several runs at once.

        Args:
            runs: TestIterationResult instances of the runs

        Returns:
            Dictionary mapping run IDs to lists of available report
            configuration DTOs.
        """
        configs_by_projects = defaultdict(list)
        for report_config in Config.objects.filter(
            type='report',
            project_id__in={run.project_id for run in runs},
            is_active=True,
        ):
            configs_by_projects[report_config.project_id].append(report_config)

        # Only the tests the configs configure can make one of them applicable,
        # so the runs are not searched for any other test
        configured_test_names = {
            test_name
            for report_configs in configs_by_projects.values()
            for report_config in report_configs
            for test_name in report_config.content.get('tests', {})
        }
        test_names_by_runs = defaultdict(set)
        for run_id, test_name in (
            TestIterationResult.objects.filter(
                test_run__in=runs,
                iteration__test__result_type=ResultType.conv(ResultType.TEST),
                iteration__test__name__in=configured_test_names,
            )
            .values_list('test_run_id', 'iteration__test__name')
            .distinct()
        ):
            test_names_by_runs[run_id].add(test_name)

        return {
            run.id: [
                RunReportConfigDTO(
                    id=report_config.id,
                    name=report_config.name,
                    version=report_config.version,
                    project=report_config.project_id,
                    description=report_config.description,
                )
                for report_config in configs_by_projects[run.project_id]
                # a config is applicable to a run if it configures at least
                # one test that actually ran
                if test_names_by_runs[run.id].intersection(
                    report_config.content.get('tests', {}),
                )
            ]
            for run in runs
        }

    @staticmethod
    def get_configs_for_run_report(run) -> list[RunReportConfigDTO]:
        """
        Get available report configurations for a run.

        Args:
            run: TestIterationResult instance

        Returns:
            List of available report configuration DTOs.
        """
        return ReportService.get_configs_by_runs([run])[run.id]

    @staticmethod
    def get_most_recent_config_ids_by_runs(runs) -> dict[int, int | None]:
        """
        Get the IDs of the most recent available report configurations for
        several runs at once.

        Args:
            runs: TestIterationResult instances of the runs

        Returns:
            Dictionary mapping run IDs to IDs of the most recent report
            configs, None for runs with no available configs.
        """
        return {
            run_id: max((report_config.id for report_config in report_configs), default=None)
            for run_id, report_configs in ReportService.get_configs_by_runs(runs).items()
        }

    @staticmethod
    def generate_report(run_id: int, config_id: int) -> ReportDTO:
        """
        Generate full report for a run using specified config.

        Args:
            run_id: The ID of the test run
            config_id: The ID of the report config

        Returns:
            ReportDTO with warnings, config, content, unprocessed_iters

        Raises:
            NotFoundError: if run not found or config not found
        """
        warnings = []

        # Get run
        run = RunService.get_run(run_id)
        main_pkg = run.root

        # Get and validate config
        report_config_dto = ReportService.get_report_config(config_id)
        report_config = report_config_dto.content

        # Get measurement results
        mmrs_run = (
            MeasurementResult.objects.filter(result__test_run=main_pkg)
            .select_related('measurement', 'result__iteration__test')
            .prefetch_related(
                'result__iteration__test_arguments',
                'measurement__metas',
            )
        )

        # Process tests in config
        common_args = {}
        axis_y_meas_positions = {}
        report_q = Q()

        for test_name, test_config in report_config['tests'].items():
            # Filter by test name
            mmrs_test = mmrs_run.filter(result__iteration__test__name=test_name)
            mmrs_test_ids = list(mmrs_test.values_list('id', flat=True))
            if not mmrs_test_ids:
                continue

            # Filter by axis_y
            axis_y = test_config['axis_y']
            mmrs_test_ids, axis_y_meas_positions[test_name] = filter_by_axis_y(
                mmrs_test,
                axis_y,
            )
            if not mmrs_test_ids:
                msg = (
                    f'{test_name} test: no results after filtering by axis_y value. '
                    'Fix report configuration'
                )
                warnings.append(msg)
                continue
            mmrs_test = mmrs_run.filter(id__in=mmrs_test_ids)

            # Filter by not_show_args
            not_show_args = test_config['not_show_args']
            mmrs_test_ids = filter_by_not_show_args(mmrs_test, not_show_args)
            if not mmrs_test_ids:
                msg = (
                    f'{test_name} test: no results after filtering by not_show_args value. '
                    'Fix report configuration'
                )
                warnings.append(msg)
                test_names_order = report_config.get('test_names_order')
                if test_names_order and test_name in test_names_order:
                    report_config['test_names_order'].remove(test_name)
                continue

            # Collect common args
            common_args[test_name] = get_common_args(mmrs_test_ids)

            report_q |= Q(id__in=mmrs_test_ids)

        mmrs_report = (
            mmrs_run.filter(report_q).order_by('id')
            if report_q
            else MeasurementResult.objects.none()
        )

        # Build report points
        points = []
        unprocessed_iters = []

        for mmr in mmrs_report:
            try:
                points.append(
                    ReportPoint(mmr, common_args, axis_y_meas_positions, report_config),
                )
            except ValueError as ve:
                test_name = mmr.result.iteration.test.name
                common_test_args = common_args[test_name]
                invalid_iteration = ReportUnprocessedIterDTO(
                    test_name=test_name,
                    common_args=common_test_args,
                    args_vals={
                        arg.name: parse_number(arg.value)
                        for arg in mmr.result.iteration.test_arguments.all()
                        if arg.name not in common_test_args
                    },
                    reasons=ve.args[0],
                )
                if invalid_iteration not in unprocessed_iters:
                    unprocessed_iters.append(invalid_iteration)

        # Group points into records
        content = []
        points_by_test_names = unordered_group_by(points, 'test_name')
        if report_config.get('test_names_order'):
            points_by_test_names = ReportPoint.by_test_name_sort(
                points_by_test_names,
                report_config['test_names_order'],
            )

        for test_name, test_points in points_by_test_names.items():
            test = ReportTestLevel(test_name, common_args, list(test_points), report_config)
            content.append(test.__dict__)

        return ReportDTO(
            warnings=warnings,
            config=report_config_dto.config,
            content=content,
            unprocessed_iters=unprocessed_iters,
        )
