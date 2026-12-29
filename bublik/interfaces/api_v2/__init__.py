# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from .auth.views import (
    AdminViewSet,
    PasswordResetViewSet,
    ProfileViewSet,
    RegistrationViewSet,
    SessionViewSet,
)
from .comments import TestCommentViewSet
from .config.views import ConfigViewSet
from .dashboard.views import (
    DashboardPayload,
    DashboardViewSet,
)
from .eventlog.views import ImportEventViewSet
from .history.views import HistoryViewSet
from .importruns.views import ImportrunsViewSet
from .index import render_docs, render_react
from .issue.views import (
    IssuePickerViewSet,
    IssueRuleViewSet,
    IssueViewSet,
    TestPickerViewSet,
)
from .job_task.views import JobTaskExecutionViewSet
from .log.views import LogViewSet, live_log, live_tail
from .management import clear_all_runs_stats_cache, local_logs, meta_categorization
from .measurement.views import MeasurementViewSet
from .outside_domains import OutsideDomainsViewSet
from .performance.views import PerformanceCheckView
from .project.views import ProjectViewSet
from .report.views import ReportViewSet
from .result.views import ResultViewSet
from .run.views import RunViewSet
from .server.views import ServerViewSet
from .tree.views import TreeViewSet
from .url_shortener.views import URLShortenerView
from .user_token.views import UserTokenViewSet


__all__ = [
    'AdminViewSet',
    'ConfigViewSet',
    'DashboardPayload',
    'DashboardViewSet',
    'HistoryViewSet',
    'ImportEventViewSet',
    'ImportrunsViewSet',
    'IssuePickerViewSet',
    'IssueRuleViewSet',
    'IssueViewSet',
    'JobTaskExecutionViewSet',
    'LogViewSet',
    'MeasurementViewSet',
    'OutsideDomainsViewSet',
    'PasswordResetViewSet',
    'PerformanceCheckView',
    'ProfileViewSet',
    'ProjectViewSet',
    'RegistrationViewSet',
    'ReportViewSet',
    'ResultViewSet',
    'RunViewSet',
    'ServerViewSet',
    'SessionViewSet',
    'TestCommentViewSet',
    'TestPickerViewSet',
    'TreeViewSet',
    'URLShortenerView',
    'UserTokenViewSet',
    'clear_all_runs_stats_cache',
    'live_log',
    'live_tail',
    'local_logs',
    'meta_categorization',
    'render_docs',
    'render_react',
]
