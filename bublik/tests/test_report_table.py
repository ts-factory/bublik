# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import SimpleTestCase

from bublik.core.measurement.representation import ReportTableBuilder


def points(*y_values):
    return {x: {'y_value': y} for x, y in enumerate(y_values)}


class ReportTablePercentagesTest(SimpleTestCase):
    def get_percentages(self, base, other):
        table = ReportTableBuilder.__new__(ReportTableBuilder)
        series = {'base': points(*base), 'other': points(*other)}
        return table.get_percentages(series, 'base')['other gain']

    def test_gain_is_calculated(self):
        assert self.get_percentages([100, 200], [150, 100]) == points(50.0, -50.0)

    def test_gain_of_undefined_value_is_na(self):
        assert self.get_percentages([100, None, 0], [None, 100, 100]) == points(
            'N/A',
            'N/A',
            'N/A',
        )

    def test_point_absent_from_base_series_has_no_gain(self):
        series = {'base': {0: {'y_value': 100}}, 'other': points(150, 100)}
        table = ReportTableBuilder.__new__(ReportTableBuilder)
        assert table.get_percentages(series, 'base')['other gain'] == {0: {'y_value': 50.0}}
