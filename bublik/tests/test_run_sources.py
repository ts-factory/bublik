# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.db import InterfaceError
from django.test import TestCase

from bublik.core.run.external_links import find_sources, get_sources
from bublik.data import models
from bublik.tests.fake_generator import gen_test_iteration_result_simple


class RunSourcesErrorsTest(TestCase):
    """Errors are raised by find_sources(), and taken for no source by get_sources()."""

    def setUp(self):
        self.run_id = gen_test_iteration_result_simple('2026.01.01').id
        self.lost = mock.patch.object(
            models.TestIterationResult.objects,
            'select_related',
            side_effect=InterfaceError('connection already closed'),
        )

    def test_lost_connection_is_raised(self):
        with self.lost, self.assertRaises(InterfaceError):
            find_sources(self.run_id)

    def test_lost_connection_is_taken_for_no_source(self):
        with self.lost:
            assert get_sources(self.run_id) is None

    def test_missing_run_has_no_source(self):
        assert find_sources(0) is None
