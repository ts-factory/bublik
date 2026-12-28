# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from datetime import datetime

from django.db.models import Exists, Manager, OuterRef, Q, QuerySet

from bublik.core.config.services import ConfigServices
from bublik.data.managers.utils import create_metas_query
from bublik.data.models import GlobalConfigs
from bublik.data.models.meta import Meta


"""
A custom QuerySet allows to do:

>>> test_self = TestIterationResult.objects.filter(test_run=1)
>>> test_results.filter_by_result_classification(properties)

A custom Manager method can return anything you want.
It doesn`t have to return a QuerySet.

[1] https://docs.djangoproject.com/en/dev/topics/db/managers/#custom-managers
[2] https://docs.djangoproject.com/en/dev/topics/db/managers/#calling-custom-queryset-methods-from-the-manager
[3] https://docs.djangoproject.com/en/dev/topics/db/managers/#creating-a-manager-with-queryset-methods
"""


class TestIterationResultQuerySet(QuerySet):
    def filter_by_run_status(self, run_status, project_id):
        status_meta_name = ConfigServices.getattr_from_global(
            GlobalConfigs.PER_CONF.name,
            'RUN_STATUS_META',
            project_id,
        )
        return self.filter(
            meta_results__meta__name=status_meta_name,
            meta_results__meta__value=run_status,
        )

    def filter_by_run_classification(self, properties):
        compromised_meta_ids = list(
            Meta.objects.filter(name='compromised').values_list('id', flat=True),
        )
        compromised_query = Q(meta_results__meta__in=compromised_meta_ids)

        if ('compromised' in properties) ^ ('notcompromised' in properties):
            if 'compromised' in properties:
                return self.filter(compromised_query)
            return self.exclude(compromised_query)

        return self

    def stamped_under(self, issue_ids=None, categories=None):
        """
        Results carrying a stamp of a rule of any of the given issues, in any
        of the given categories. Both hold for the same stamp: a stamp of the
        issue in one of the categories, not a stamp of the issue and another
        one of the category. A result carrying several such stamps comes
        once for each of them.
        """
        stamp = {}
        if issue_ids is not None:
            stamp['rule_results__issue_rule__issue_id__in'] = issue_ids
        if categories is not None:
            stamp['rule_results__issue_rule__category__in'] = categories
        return self.filter(**stamp) if stamp else self

    def untriaged(self):
        """
        Failed results nobody has classified: with an `err` meta and no stamp
        of any rule, whatever the rule decides.
        """
        # Imported lazily: the models import this manager.
        from bublik.data.models.issue import RuleResult  # noqa: PLC0415
        from bublik.data.models.result import MetaResult  # noqa: PLC0415

        return self.filter(
            Exists(MetaResult.objects.filter(result_id=OuterRef('id'), meta__type='err')),
            ~Exists(RuleResult.objects.filter(result_id=OuterRef('id'))),
        )

    def filter_by_result_classification(self, properties):
        if 'expected' in properties and 'unexpected' in properties:
            return self

        # Imported lazily: bublik.core.classification imports data models, which
        # import this manager -> a top-level import would be circular.
        from bublik.core.classification import suppressed_subquery  # noqa: PLC0415
        from bublik.data.models.result import MetaResult  # noqa: PLC0415

        has_err = Exists(MetaResult.objects.filter(result_id=OuterRef('id'), meta__type='err'))
        not_suppressed = ~Exists(suppressed_subquery())

        # Effectively unexpected = has an err meta AND is not suppressed.
        if 'expected' in properties:
            return self.exclude(has_err & not_suppressed)
        if 'unexpected' in properties:
            return self.filter(has_err & not_suppressed)
        return self

    def filter_by_run_metas(self, metas, meta_types=None):
        if meta_types is None:
            meta_types = ['tag', 'label', 'revision', 'branch']
        if not metas:
            return self

        # Find all meta objects by metas parameter
        query, count = create_metas_query(metas, types=meta_types)
        metas_filter = Meta.objects.filter(query)
        if len(metas_filter) == 0 or count != len(metas_filter):
            # Here a custom exception could be raised
            return self.model.objects.none()

        # Apply filter by run metas
        runs = self
        for meta in metas_filter:
            runs = runs.filter(meta_results__meta=meta)
        return runs

    def filter_runs_by_date(self, from_d: datetime, to_d: datetime) -> QuerySet:
        """
        This method returns a TestIterationResultsQuerySet which contains
        TestIterationResults which were executed during the specified
        period of time.
        """

        return self.filter(start__gte=from_d, start__lte=to_d)


class TestIterationResultManager(Manager.from_queryset(TestIterationResultQuerySet)):
    """The queryset's filters are callable on `TestIterationResult.objects` too."""
