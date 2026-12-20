# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.result.services import ResultService
from bublik.core.run.stats import generate_result_details
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class ResultDetailsTest(TestCase):
    """The details of a result."""

    def setUp(self):
        run_row = data.run(models.Project.objects.create(name='proj'))
        tree = data.TestTree()
        self.result_row = data.result(run_row, data.iteration(tree.ping))
        for serial, verdict in ((1, 'Second'), (0, 'First')):
            models.MetaResult.objects.create(
                result=self.result_row,
                meta=data.meta('verdict', verdict),
                serial=serial,
            )
        # The same verdicts of another result, in another order
        data.result(run_row, data.iteration(tree.reset), verdicts=['Second', 'First'])

    def test_verdicts_go_in_order_of_serials(self):
        details = generate_result_details(self.result_row)
        assert details['obtained_result']['verdicts'] == ['First', 'Second']

    def test_verdicts_given_with_artifacts_go_in_order_of_serials(self):
        metas = ResultService.get_result_artifacts_and_verdicts(self.result_row.id)
        assert [verdict['value'] for verdict in metas['verdicts']] == ['First', 'Second']
