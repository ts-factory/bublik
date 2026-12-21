# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view

from bublik.data.serializers import IssueRuleSerializer, IssueSerializer
from bublik.interfaces.api_v2.errors.serializers import ErrorResponseSerializer
from bublik.interfaces.api_v2.issue.serializers import (
    ActionResultSerializer,
    BulkIdsRequestSerializer,
    IssueFacetsSerializer,
    IssueListQuerySerializer,
    IssuePickerOptionSerializer,
    IssuePickerQuerySerializer,
    IssueResultsFacetsSerializer,
    IssueResultsQuerySerializer,
    IssueResultsResponseSerializer,
    IssueRuleFacetsSerializer,
    IssueRuleListQuerySerializer,
    TestPickerOptionSerializer,
    TestPickerQuerySerializer,
)


ISSUE_TAG = 'Issues'
ISSUE_RULE_TAG = 'Issue Rules'
TEST_TAG = 'Tests'

_FORBIDDEN_DESCRIPTION = (
    'The user is not authenticated, or is authenticated but lacks admin '
    'privileges required to manage issues'
)


issue_viewset_schema = extend_schema_view(
    list=extend_schema(
        summary='List issues',
        description="""
        Returns issues filtered by state, project, category, search, and
        creation/update date range, each with its bug reference and
        active-rule category and rule counts. A page holds up to `page_size`
        issues of each project; `count` is the number of all of them.
        """,
        parameters=[IssueListQuerySerializer],
        responses={
            200: IssueSerializer,
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='A filter or page parameter is invalid',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    facets=extend_schema(
        summary='Count issues per filter value',
        description="""
        Returns, for each filter of the issue list (state, category, rules
        state, project), how many issues have each of its values. Takes the
        filters of the list; each filter is counted with itself left out and
        every other filter applied, over the whole filtered set.
        """,
        parameters=[IssueListQuerySerializer],
        responses={
            200: IssueFacetsSerializer,
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='A filter has an invalid value',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    retrieve=extend_schema(
        summary='Get issue details',
        responses={
            200: IssueSerializer,
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue was not found',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    results=extend_schema(
        summary='List results stamped under an issue',
        description="""
        Returns one page of the results classified under the issue, across
        every run, newest first, narrowed by the result table's filters.
        """,
        parameters=[IssueResultsQuerySerializer],
        responses={
            200: OpenApiResponse(
                response=IssueResultsResponseSerializer,
                description='Issue results were successfully retrieved',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='A filter or page parameter is invalid',
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue was not found',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    results_facets=extend_schema(
        summary="List the values an issue's result filters can take",
        description="""
        Returns every value each result filter can take over the issue's
        results, unfiltered, for the filter bar's option lists.
        """,
        responses={
            200: OpenApiResponse(
                response=IssueResultsFacetsSerializer,
                description='Facets were successfully retrieved',
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue was not found',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    create=extend_schema(
        summary='Create an issue',
        request=IssueSerializer,
        responses={
            201: OpenApiResponse(
                response=IssueSerializer,
                description='Issue was successfully created',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue validation failed',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
        },
        tags=[ISSUE_TAG],
    ),
    partial_update=extend_schema(
        summary='Update an issue',
        request=IssueSerializer,
        responses={
            200: OpenApiResponse(
                response=IssueSerializer,
                description='Issue was successfully updated',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=(
                    'Issue validation failed, e.g. changing the bug key of an '
                    'issue that already has classified results (one without a '
                    'bug key may still be given one)'
                ),
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue was not found',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    destroy=extend_schema(
        summary='Delete an issue',
        responses={
            204: OpenApiResponse(description='Issue was successfully deleted'),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue was not found',
            ),
        },
        tags=[ISSUE_TAG],
    ),
    close=extend_schema(
        summary='Close issues',
        description="""
        Closes any of the given issues that are currently open, deactivating
        their active rules.
        """,
        request=BulkIdsRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ActionResultSerializer,
                description='Issues were processed',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='No issue IDs were provided',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
        },
        tags=[ISSUE_TAG],
    ),
    reopen=extend_schema(
        summary='Reopen issues',
        description="""
        Reopens any of the given issues that are currently closed.
        """,
        request=BulkIdsRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ActionResultSerializer,
                description='Issues were processed',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='No issue IDs were provided',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
        },
        tags=[ISSUE_TAG],
    ),
)


issue_rule_viewset_schema = extend_schema_view(
    list=extend_schema(
        summary='List issue rules',
        description="""
        Returns issue rules filtered by project, issue, search, category,
        active state, expected value, issue state, captured tags and
        parameters, captured verdicts (the whole list, matched exactly), and
        creation date range. A page holds up to
        `page_size` rules of each project; `count` is the number of all of them.
        """,
        parameters=[IssueRuleListQuerySerializer],
        responses={
            200: IssueRuleSerializer,
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='A filter or page parameter is invalid',
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    facets=extend_schema(
        summary='Count issue rules per filter value',
        description="""
        Returns, for each filter of the rule list (active state, category,
        expected value, project, issue state, captured tags, verdict lists
        and parameters), how many rules have each of its values. Takes the
        filters of the list; each filter is counted with itself left out and
        every other filter applied, over the whole filtered set.
        """,
        parameters=[IssueRuleListQuerySerializer],
        responses={
            200: IssueRuleFacetsSerializer,
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='A filter has an invalid value',
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    retrieve=extend_schema(
        summary='Get issue rule details',
        responses={
            200: IssueRuleSerializer,
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue rule was not found',
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    create=extend_schema(
        summary='Create an issue rule',
        request=IssueRuleSerializer,
        responses={
            201: OpenApiResponse(
                response=IssueRuleSerializer,
                description='Issue rule was successfully created',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=(
                    'Issue rule validation failed, e.g. the test has no results '
                    "in the issue's project"
                ),
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    partial_update=extend_schema(
        summary='Update an issue rule',
        request=IssueRuleSerializer,
        responses={
            200: OpenApiResponse(
                response=IssueRuleSerializer,
                description='Issue rule was successfully updated',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=(
                    'Issue rule validation failed, e.g. changing matcher fields '
                    'on a rule that already has classified results'
                ),
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue rule was not found',
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    destroy=extend_schema(
        summary='Delete an issue rule',
        responses={
            204: OpenApiResponse(description='Issue rule was successfully deleted'),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Issue rule was not found',
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    activate=extend_schema(
        summary='Activate issue rules',
        description="""
        Activates any of the given issue rules that are currently inactive.
        Rules of closed issues cannot be activated: if any of the given rules
        belongs to a closed issue, the whole request is rejected.
        """,
        request=BulkIdsRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ActionResultSerializer,
                description='Issue rules were processed',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=(
                    'No issue rule IDs were provided, or some of the rules '
                    'belong to a closed issue'
                ),
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
    deactivate=extend_schema(
        summary='Deactivate issue rules',
        description="""
        Deactivates any of the given issue rules that are currently active.
        """,
        request=BulkIdsRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=ActionResultSerializer,
                description='Issue rules were processed',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='No issue rule IDs were provided',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description=_FORBIDDEN_DESCRIPTION,
            ),
        },
        tags=[ISSUE_RULE_TAG],
    ),
)


issue_picker_viewset_schema = extend_schema_view(
    list=extend_schema(
        summary='List issue picker options',
        description="""
        Returns compact issue options for a selection widget: up to 20
        title/bug-key matches for the given search text, or the 10 most
        recently used issues (by latest classified result) when no search
        text is given. Optionally scoped to a project, to issue states and to
        the issues having a rule for a given test.
        """,
        parameters=[IssuePickerQuerySerializer],
        responses={
            200: IssuePickerOptionSerializer(many=True),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='An unknown issue state was given',
            ),
        },
        tags=[ISSUE_TAG],
    ),
)


test_picker_viewset_schema = extend_schema_view(
    list=extend_schema(
        summary='List test picker options',
        description="""
        Returns compact test options for a selection widget: up to 20
        path matches for the given search text, or the 10 most recently
        ruled tests when no search text is given. Only tests that have
        results in the given project.
        """,
        parameters=[TestPickerQuerySerializer],
        responses={200: TestPickerOptionSerializer(many=True)},
        tags=[TEST_TAG],
    ),
)
