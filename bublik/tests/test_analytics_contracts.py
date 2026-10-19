# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from importlib import import_module
import json
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from rest_framework import status
from rest_framework.test import APIRequestFactory

from bublik.data.models import UserRoles


class AnalyticsContractsTest(SimpleTestCase):
    def setUp(self):
        apps = list(dict.fromkeys([*settings.INSTALLED_APPS, 'bublik.analytics']))
        self.enterContext(override_settings(INSTALLED_APPS=apps))

        # Import after enabling the optional app because bublik.core.analytics
        # imports AnalyticsService, which loads the analytics models.
        self.dto = import_module('bublik.core.analytics.dto')
        self.service = import_module('bublik.core.analytics.services').AnalyticsService
        views = import_module('bublik.interfaces.api_v2.analytics.views')
        self.viewset = views.AnalyticsViewSet

    def _get_json(self, action):
        request = APIRequestFactory().get(f'/api/v2/analytics/{action}/')
        view = self.viewset.as_view({'get': action})
        admin = SimpleNamespace(roles=UserRoles.ADMIN)
        user_patch = mock.patch('bublik.core.auth.get_request_user', return_value=admin)
        queryset_patch = mock.patch.object(
            self.viewset,
            'get_queryset',
            return_value=mock.sentinel.events,
        )
        with user_patch, queryset_patch:
            response = view(request)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return json.loads(response.render().content)

    def test_overview_response(self):
        result = self.dto.AnalyticsOverviewDTO(
            total_events=3,
            page_views=2,
            unique_anonymous_users=1,
            top_event_names=[self.dto.AnalyticsValueCountDTO('click', 1)],
            top_paths=[self.dto.AnalyticsValueCountDTO('/runs', 2)],
        )
        with mock.patch.object(self.service, 'get_overview', return_value=result):
            self.assertEqual(
                self._get_json('overview'),
                {
                    'total_events': 3,
                    'page_views': 2,
                    'unique_anonymous_users': 1,
                    'top_event_names': [{'event_name': 'click', 'count': 1}],
                    'top_paths': [{'path': '/runs', 'count': 2}],
                },
            )

    def test_facets_response(self):
        value_count = self.dto.AnalyticsValueCountDTO
        result = self.dto.AnalyticsFacetsDTO(
            event_types=[value_count('event', 1)],
            event_names=[value_count('click', 1)],
            paths=[value_count('/runs', 1)],
            anon_ids=[value_count('anon-1', 1)],
            app_versions=[value_count('2.20.0', 1)],
        )
        with mock.patch.object(self.service, 'get_facets', return_value=result):
            self.assertEqual(
                self._get_json('facets'),
                {
                    'event_types': [{'value': 'event', 'count': 1}],
                    'event_names': [{'value': 'click', 'count': 1}],
                    'paths': [{'value': '/runs', 'count': 1}],
                    'anon_ids': [{'value': 'anon-1', 'count': 1}],
                    'app_versions': [{'value': '2.20.0', 'count': 1}],
                },
            )

    def test_charts_response(self):
        result = self.dto.AnalyticsChartsDTO(
            top_events_path='/runs',
            top_paths=[self.dto.AnalyticsValueCountDTO('/history', 2)],
            top_events=[self.dto.AnalyticsValueCountDTO('click', 1)],
        )
        with mock.patch.object(self.service, 'get_charts_for_query', return_value=result):
            self.assertEqual(
                self._get_json('charts'),
                {
                    'top_events_path': '/runs',
                    'top_paths': [{'path': '/history', 'count': 2}],
                    'top_events': [{'event_name': 'click', 'count': 1}],
                },
            )

    def test_prune_events_result(self):
        with mock.patch('bublik.core.analytics.services.AnalyticsEvent.objects') as events:
            by_age = events.filter.return_value.order_by.return_value.values_list.return_value
            by_age.__getitem__.side_effect = [[1], []]
            oldest = events.order_by.return_value.values_list.return_value
            oldest.__getitem__.return_value = [2]
            events.filter.return_value.delete.return_value = (1, {})
            events.count.side_effect = [3, 2, 2]

            result = self.service.prune_events(retention_days=30, max_events=2)

        events.filter.assert_any_call(id__in=[1])
        events.filter.assert_any_call(id__in=[2])
        self.assertEqual(result, self.dto.AnalyticsPruneResultDTO(1, 1, 2))
