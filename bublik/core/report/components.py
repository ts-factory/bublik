# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2024 OKTET Labs Ltd. All rights reserved.

from bublik.core.measurement.representation import ReportRecordBuilder
from bublik.core.run.data import is_result_unexpected
from bublik.core.utils import parse_number, unordered_group_by


"""
The report has four levels of nesting:
1. Test level. It contains test common arguments and enabled views.
2. Arguments values level. It contains arguments with their values.
3. Measurement level. It contains measurement (combination of type, aggregation, keys and
   units of measurement).
4. Record level. It contains records (tables and/or charts with measurement results).
   The points in each record are grouped into series based on the values of specific
   arguments.
"""


class ReportPoint:
    """
    This class describes the points of records and the function that allows you to group
    them by the value of the passed attribute.
    """

    def __init__(self, mmr, common_args, axis_y_meas_positions, report_config):
        """
        Build the point object based on the measurement result
        according to report config.
        """
        # get test level data
        self.test_name = mmr.result.iteration.test.name
        self.test_config = report_config['tests'][self.test_name]

        # get argument values level data
        self.args_vals = {}

        # get series level data
        self.series_args_vals = {
            series_arg_config['arg']: None
            for series_arg_config in self.test_config.get('overlay_by', [])
        }

        # get measurements level data
        self.measurement = mmr.measurement
        self.measurement_key = mmr.measurement_group_key
        self.axis_y_position = axis_y_meas_positions[self.test_name][mmr.measurement_id]

        # get x-axis data
        self.axis_x_arg = self.test_config['axis_x']['arg']
        axis_x_value = None
        value = None

        # collect test argument values, value of series argument and the point
        for arg in mmr.result.iteration.test_arguments.all():
            if arg.name == self.axis_x_arg:
                axis_x_value = parse_number(arg.value)
                value = mmr.value
            elif arg.name in self.series_args_vals:
                self.series_args_vals[arg.name] = parse_number(arg.value)
            elif arg.name not in common_args[self.test_name]:
                self.args_vals[arg.name] = parse_number(arg.value)

        # check iteration
        warnings = []
        if axis_x_value is None:
            warnings.append(f'The test has no argument {self.axis_x_arg}')
        for series_arg, series_arg_value in self.series_args_vals.items():
            if series_arg_value is None:
                warnings.append(f'The test has no argument {series_arg}')
        if warnings:
            raise ValueError(warnings)

        # handle argument values (sort and build label)
        self.sort_arg_vals()
        self.arg_val_label = ' | '.join(
            [f'{arg}: {val}' for arg, val in self.args_vals.items()],
        )

        # set point
        self.point = {
            axis_x_value: {
                'y_value': value,
                'metadata': {
                    'iteration_id': mmr.result.iteration.id,
                    'result_id': mmr.result.id,
                    'has_error': is_result_unexpected(mmr.result),
                },
            },
        }

    def sort_arg_vals(self):
        """
        Sort object argument values according to the configuration.
        """
        records_order = self.test_config['records_order']
        if self.test_config['records_order']:
            args_vals_sorted = {
                arg: self.args_vals[arg] for arg in records_order if arg in self.args_vals
            }
            args_vals_sorted.update(self.args_vals)
            self.args_vals = args_vals_sorted
        else:
            self.args_vals = dict(sorted(self.args_vals.items()))

    @staticmethod
    def by_test_name_sort(by_test_name_points, ordered_test_names):
        """
        Return groups of points by name, sorted according to the configuration.
        """
        by_test_name_points_sorted = {
            test_name: by_test_name_points[test_name]
            for test_name in ordered_test_names
            if test_name in by_test_name_points
        }
        by_test_name_points_sorted.update(by_test_name_points)
        return by_test_name_points_sorted


class ReportMeasurementLevel:
    """
    This class describes the report blocks corresponding to the measurements.
    """

    def __init__(
        self,
        av_lvl_id,
        subtitle,
        records,
    ):
        self.type = 'measurement-block'
        self.label = subtitle
        self.id = '_'.join([av_lvl_id, '-'.join([str(record.id) for record in records])])
        self.content = []

        for record in records:
            record_data = record.representation()
            record_data.update({'id': '_'.join([self.id, str(record.id)])})
            self.content.append(record_data)


class ReportArgsValsLevel:
    """
    This class describes the report blocks corresponding to the test arguments
    and their values.
    """

    def __init__(
        self,
        test_name,
        common_args,
        test_lvl_id,
        arg_val_label,
        arg_val_points,
        report_config,
    ):
        test_config = report_config['tests'][test_name]

        self.type = 'arg-val-block'
        self.args_vals = arg_val_points[0].args_vals
        self.label = arg_val_label
        self.id = '_'.join([test_lvl_id, self.label.replace(' ', '')])
        self.content = []

        # create measurement records in the order of the axis y config
        records = []
        points_by_measurements = unordered_group_by(arg_val_points, 'measurement_key')
        for points in sorted(
            points_by_measurements.values(),
            key=lambda points: points[0].axis_y_position,
        ):
            records.append(
                ReportRecordBuilder(
                    next(iter(points)).measurement,
                    test_config,
                    points,
                ),
            )

        # group measurement records by measurement chart labels
        records_by_subtitles = ReportRecordBuilder.group_by_subtitle(records)
        for subtitle, records in records_by_subtitles.items():
            self.content.append(ReportMeasurementLevel(self.id, subtitle, records).__dict__)

        # move the series argument alongside the other arguments if it has the same value
        # across all results within the corresponding block and is not present in the common
        # arguments
        series_config = test_config.get('overlay_by', None)
        if series_config and test_config['chart_view']:
            self.move_series_args_to_args_vals(series_config, common_args)

    def move_series_args_to_args_vals(self, series_config, common_args):
        """
        Move the series arguments alongside the other arguments of the block if they have
        the same values across all its results and are not present in the common arguments.
        """
        series_label = self.content[0]['content'][0]['chart']['series_label']
        series_val = self.content[0]['content'][0]['chart']['data'][0]['series']
        if not all(
            len(rec_block['chart']['data']) == 1
            and rec_block['chart']['data'][0]['series'] == series_val
            for meas_block in self.content
            for rec_block in meas_block['content']
        ):
            return

        # remove all series labels from the data
        for meas_block in self.content:
            for rec_block in meas_block['content']:
                rec_block['chart'].pop('series_label')
                rec_block['chart']['data'][0].pop('series')
                if 'table' in rec_block:
                    rec_block['table']['data'][0].pop('series')
                    rec_block['table']['labels'].pop('series')

        # get a dictionary of series arguments and their values
        series_args = []
        for series_arg_label in series_label.split(','):
            for series_arg_config in series_config:
                if 'arg_label' in series_arg_config:
                    if series_arg_label == series_arg_config['arg_label']:
                        series_args.append(series_arg_config['arg'])
                elif series_arg_label == series_arg_config['arg']:
                    series_args.append(series_arg_config['arg'])
        series_args_vals = dict(zip(series_args, series_val.split(',')))

        # if the series argument is not common, add it to the list of arguments
        # and their values, as well as to the IDs and labels of the current level and
        # all sublevels
        for series_arg, series_val in series_args_vals.items():
            if series_arg not in common_args:
                series_param = f'{series_arg}: {series_val}'
                arg_val_id = '|'.join([self.id, series_param.replace(' ', '')])
                for meas_block in self.content:
                    meas_id = arg_val_id + meas_block['id'][len(self.id) :]
                    for rec_block in meas_block['content']:
                        rec_block['id'] = meas_id + rec_block['id'][len(meas_block['id']) :]
                    meas_block['id'] = meas_id

                self.args_vals.update(
                    {
                        series_arg: parse_number(series_val),
                    },
                )
                self.id = arg_val_id
                self.label = f'{self.label} | {series_param}'


class ReportTestLevel:
    """
    This class describes the report blocks corresponding to the tests.
    """

    def __init__(self, test_name, common_args, test_points, report_config):
        test_config = report_config['tests'][test_name]

        self.type = 'test-block'
        self.id = test_name
        self.label = test_name
        self.enable_table_view = test_config['table_view']
        self.enable_chart_view = test_config['chart_view']
        self.common_args = common_args[test_name]
        self.content = []

        points_by_argvals = unordered_group_by(test_points, 'arg_val_label')

        for arg_val_label, points in points_by_argvals.items():
            arg_val_record = ReportArgsValsLevel(
                test_name,
                self.common_args,
                self.id,
                arg_val_label,
                points,
                report_config,
            )
            self.content.append(arg_val_record.__dict__)
