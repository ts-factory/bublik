# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)

from bublik.analytics.serializers import (
    AnalyticsCollectRequestSerializer,
    AnalyticsEventSerializer,
)
from bublik.interfaces.api_v2.analytics.serializers import (
    AnalyticsChartsResponseSerializer,
    AnalyticsCollectResponseSerializer,
    AnalyticsFacetsResponseSerializer,
    AnalyticsOverviewResponseSerializer,
)
from bublik.interfaces.api_v2.errors.serializers import ErrorResponseSerializer


ANALYTICS_TAG = 'Analytics'


ADMIN_REQUIRED_RESPONSE = OpenApiResponse(
    response=ErrorResponseSerializer,
    description='Authentication with administrator privileges is required',
)

INVALID_BEARER_RESPONSE = OpenApiResponse(
    response=ErrorResponseSerializer,
    description='The Bearer token is invalid or expired',
)

INVALID_DATETIME_RESPONSE = OpenApiResponse(
    response=ErrorResponseSerializer,
    description='The from or to query parameter has an invalid datetime format',
)


ANALYTICS_FILTER_PARAMETERS = [
    OpenApiParameter(
        name='event_type',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description='Match these event types. Separate multiple types with `;`.',
    ),
    OpenApiParameter(
        name='event_name',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description='Match these event names. Separate multiple names with `;`.',
    ),
    OpenApiParameter(
        name='path',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description='Match events on these paths. Separate multiple paths with `;`.',
    ),
    OpenApiParameter(
        name='anon_id',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description='Match these anonymous user IDs. Separate multiple IDs with `;`.',
    ),
    OpenApiParameter(
        name='app_version',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description='Match these app versions. Separate multiple versions with `;`.',
    ),
    OpenApiParameter(
        name='search',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description=(
            'Case-insensitive substring search in `event_name`, `path`, '
            '`event_type`, or `anon_id`.'
        ),
    ),
    OpenApiParameter(
        name='payload_search',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description='Case-insensitive substring search in the JSON text of `payload`.',
    ),
    OpenApiParameter(
        name='from',
        type=OpenApiTypes.DATETIME,
        location=OpenApiParameter.QUERY,
        description=(
            'Include events whose `occurred_at` is at or after this time. '
            'A datetime without a timezone uses the server timezone.'
        ),
    ),
    OpenApiParameter(
        name='to',
        type=OpenApiTypes.DATETIME,
        location=OpenApiParameter.QUERY,
        description=(
            'Include events whose `occurred_at` is at or before this time. '
            'A datetime without a timezone uses the server timezone.'
        ),
    ),
]

ANALYTICS_CHARTS_PARAMETERS = [
    *ANALYTICS_FILTER_PARAMETERS,
    OpenApiParameter(
        name='top_events_path',
        type=OpenApiTypes.STR,
        location=OpenApiParameter.QUERY,
        description=(
            'Limit only `top_events` to this path. If omitted or empty, use the '
            'first value of the `path` filter, if any.'
        ),
    ),
]


analytics_viewset_schema = extend_schema_view(
    list=extend_schema(
        summary='List analytics events',
        description="""
        Returns matching analytics events.
        Requires administrator's role.
        """,
        parameters=ANALYTICS_FILTER_PARAMETERS,
        responses={
            200: OpenApiResponse(
                response=AnalyticsEventSerializer(many=True),
                description='Analytics events were successfully retrieved',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=(
                    'The page query parameter is invalid, or the from or to query '
                    'parameter has an invalid datetime format'
                ),
            ),
            401: INVALID_BEARER_RESPONSE,
            403: ADMIN_REQUIRED_RESPONSE,
        },
        tags=[ANALYTICS_TAG],
    ),
    collect=extend_schema(
        summary='Collect analytics events',
        description="""
        Accepts a batch of analytics events and returns the number received.
        """,
        request=AnalyticsCollectRequestSerializer,
        responses={
            202: OpenApiResponse(
                response=AnalyticsCollectResponseSerializer,
                description='The batch was accepted',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Invalid analytics event data was provided',
            ),
            401: INVALID_BEARER_RESPONSE,
            429: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='The analytics collection rate limit was exceeded',
            ),
        },
        tags=[ANALYTICS_TAG],
    ),
    overview=extend_schema(
        summary='Retrieve analytics overview',
        description="""
        Returns summary metrics for matching events.
        Requires administrator's role.
        """,
        parameters=ANALYTICS_FILTER_PARAMETERS,
        responses={
            200: OpenApiResponse(
                response=AnalyticsOverviewResponseSerializer,
                description='The analytics overview was successfully retrieved',
            ),
            400: INVALID_DATETIME_RESPONSE,
            401: INVALID_BEARER_RESPONSE,
            403: ADMIN_REQUIRED_RESPONSE,
        },
        tags=[ANALYTICS_TAG],
    ),
    facets=extend_schema(
        summary='Retrieve analytics facets',
        description="""
        Returns filter values for matching events.
        Requires administrator's role.
        """,
        parameters=ANALYTICS_FILTER_PARAMETERS,
        responses={
            200: OpenApiResponse(
                response=AnalyticsFacetsResponseSerializer,
                description='Analytics facets were successfully retrieved',
            ),
            400: INVALID_DATETIME_RESPONSE,
            401: INVALID_BEARER_RESPONSE,
            403: ADMIN_REQUIRED_RESPONSE,
        },
        tags=[ANALYTICS_TAG],
    ),
    charts=extend_schema(
        summary='Retrieve analytics charts',
        description="""
        Returns chart data for matching events.
        Requires administrator's role.
        """,
        parameters=ANALYTICS_CHARTS_PARAMETERS,
        responses={
            200: OpenApiResponse(
                response=AnalyticsChartsResponseSerializer,
                description='Analytics chart data was successfully retrieved',
            ),
            400: INVALID_DATETIME_RESPONSE,
            401: INVALID_BEARER_RESPONSE,
            403: ADMIN_REQUIRED_RESPONSE,
        },
        tags=[ANALYTICS_TAG],
    ),
)
