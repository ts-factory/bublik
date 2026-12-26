# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from django.test import TestCase

from bublik.core.result.services import ResultService
from bublik.core.run.stats import generate_result_details, generate_results_details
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

    def add_objectives(self, *objectives):
        # More than one is what a reimport leaves: the objectives of the
        # earlier imports stay next to the one of the last
        for objective in objectives:
            models.MetaResult.objects.create(
                result=self.result_row,
                meta=data.meta('objective', objective),
            )

    def test_verdicts_go_in_order_of_serials(self):
        details = generate_result_details(self.result_row)
        assert details['obtained_result']['verdicts'] == ['First', 'Second']

    def test_objective_is_given_as_saved(self):
        objective = 'Ping the peer.\n\n- direct \u2014 `ping`;\n- routed.'
        self.add_objectives(objective)
        details = ResultService.get_result_details(self.result_row.id)
        assert details['objective'] == objective

    def test_objective_is_empty_for_result_without_one(self):
        details = ResultService.get_result_details(self.result_row.id)
        assert details['objective'] == ''

    def test_objective_is_newest_one(self):
        self.add_objectives(None, 'Ping the peer.', 'Ping the peer twice.')
        details = ResultService.get_result_details(self.result_row.id)
        assert details['objective'] == 'Ping the peer twice.'

    def test_objective_is_empty_when_newest_one_is(self):
        self.add_objectives('Ping the peer.', None)
        details = ResultService.get_result_details(self.result_row.id)
        assert details['objective'] == ''

    def test_objective_is_not_given_in_list_of_results(self):
        self.add_objectives('Ping the peer.')
        (details,) = generate_results_details([self.result_row])
        assert 'objective' not in details

    def test_verdicts_given_with_artifacts_go_in_order_of_serials(self):
        metas = ResultService.get_result_artifacts_and_verdicts(self.result_row.id)
        assert [verdict['value'] for verdict in metas['verdicts']] == ['First', 'Second']
