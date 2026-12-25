# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""The issue and rule management services, as the REST API and the MCP tools call them."""

from unittest import mock

from django.test import TestCase
import pytest
from rest_framework.exceptions import ValidationError

from bublik.core.exceptions import NotFoundError
from bublik.core.issue import IssueManagementService, IssueRuleManagementService
from bublik.data import models
from bublik.tests import classification_data as data


@data.isolated_caches
class IssueManagementServiceTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = models.Project.objects.create(name='proj')
        cls.tree = data.TestTree()
        cls.admin = data.admin()

    def setUp(self):
        self.issue = data.issue(self.project)
        self.rule = data.rule(self.issue, self.tree.ping)
        self.run_row = data.run(self.project)
        self.result = data.result(self.run_row, data.iteration(self.tree.ping))
        data.stamp(self.result, self.rule)

    def test_get_tells_a_missing_issue(self):
        assert IssueManagementService.get(self.issue.id) == self.issue
        with pytest.raises(NotFoundError):
            IssueManagementService.get(self.issue.id + 1000)
        with pytest.raises(NotFoundError):
            IssueManagementService.get('nope')

    def test_create_and_update_record_the_actor(self):
        serializer = IssueManagementService.validate(
            {'project': self.project.id, 'title': 'new'},
        )
        issue = IssueManagementService.create(serializer, self.admin)
        assert issue.created_by == self.admin

        serializer = IssueManagementService.validate({'title': 'renamed'}, issue)
        issue = IssueManagementService.update(serializer, self.admin)
        assert (issue.title, issue.updated_by) == ('renamed', self.admin)

    def _add_key_after(self, issue, added_meanwhile, bug_key='ref://JIRA/NET-2'):
        """Add `bug_key` to `issue`, another change adding one before it is written."""
        serializer = IssueManagementService.validate({'bug_key': bug_key}, issue)
        models.Issue.objects.filter(pk=issue.pk).update(bug_key=added_meanwhile)
        return IssueManagementService.update(serializer, self.admin)

    def test_a_key_added_meanwhile_is_not_replaced_on_a_classified_issue(self):
        # The issue has a stamp, so a key it gets cannot be changed any more.
        with pytest.raises(ValidationError, match='Cannot change the bug key'):
            self._add_key_after(self.issue, 'ref://JIRA/NET-1')
        self.issue.refresh_from_db()
        assert self.issue.bug_key == 'ref://JIRA/NET-1'

        # The same key from both is no change.
        other = data.issue(self.project, title='other')
        data.stamp(self.result, data.rule(other, self.tree.ping))
        self._add_key_after(other, 'ref://JIRA/NET-2')
        other.refresh_from_db()
        assert (other.bug_key, other.updated_by) == ('ref://JIRA/NET-2', self.admin)

    def test_a_key_added_meanwhile_is_replaced_before_any_result_is_classified(self):
        issue = data.issue(self.project, title='not classified')
        self._add_key_after(issue, 'ref://JIRA/NET-1')
        issue.refresh_from_db()
        assert issue.bug_key == 'ref://JIRA/NET-2'

    def test_update_tells_an_issue_deleted_meanwhile(self):
        issue = data.issue(self.project, title='gone')
        serializer = IssueManagementService.validate({'bug_key': 'ref://JIRA/NET-3'}, issue)
        models.Issue.objects.filter(pk=issue.pk).delete()
        with pytest.raises(NotFoundError):
            IssueManagementService.update(serializer, self.admin)
        assert not models.Issue.objects.filter(title='gone').exists()

    def test_close_deactivates_the_rules_and_drops_the_caches(self):
        with mock.patch('bublik.core.issue.services.RunCache') as cache:
            outcome = IssueManagementService.close(
                [self.issue.id, self.issue.id + 1000],
                self.admin,
            )
        assert (outcome.updated, outcome.unchanged, outcome.not_found) == (
            [self.issue.id],
            [],
            [self.issue.id + 1000],
        )
        self.issue.refresh_from_db()
        self.rule.refresh_from_db()
        assert self.issue.state == models.IssueState.CLOSED
        assert self.issue.closed_by == self.admin
        assert not self.rule.active
        assert self.rule.deactivated_by == self.admin
        cache.invalidate_classification_affected.assert_called_once_with([self.run_row.id])

        # Closing again changes nothing.
        assert IssueManagementService.close([self.issue.id], self.admin).unchanged == [
            self.issue.id,
        ]

    def test_reopen_leaves_the_rules_deactivated(self):
        IssueManagementService.close([self.issue.id], self.admin)
        outcome = IssueManagementService.reopen([self.issue.id], self.admin)
        assert outcome.updated == [self.issue.id]
        self.issue.refresh_from_db()
        self.rule.refresh_from_db()
        assert (self.issue.state, self.issue.closed_by) == (models.IssueState.OPEN, None)
        assert not self.rule.active

    def test_list_narrows_to_the_issues_of_a_test(self):
        data.issue(self.project, title='of no test')
        elsewhere = data.issue(models.Project.objects.create(name='other'))
        other_run = data.run(elsewhere.project)
        data.stamp(
            data.result(other_run, data.iteration(self.tree.ping)),
            data.rule(elsewhere, self.tree.ping),
        )

        def listed(**filters):
            return set(IssueManagementService.list_issues(filters, test_name='ping'))

        assert listed() == {self.issue, elsewhere}
        assert listed(project=self.project.id) == {self.issue}
        with pytest.raises(NotFoundError):
            IssueManagementService.list_issues({}, test_name='no such test')

    def test_delete_takes_the_stamps_and_drops_the_caches(self):
        with mock.patch('bublik.core.issue.services.RunCache') as cache:
            IssueManagementService.delete(self.issue)
        assert not models.RuleResult.objects.filter(result=self.result).exists()
        cache.invalidate_classification_affected.assert_called_once_with([self.run_row.id])


@data.isolated_caches
class IssueRuleManagementServiceTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.project = models.Project.objects.create(name='proj')
        cls.tree = data.TestTree()
        cls.admin = data.admin()

    def setUp(self):
        self.issue = data.issue(self.project)
        self.rule = data.rule(self.issue, self.tree.ping)

    def test_activate_refuses_the_rules_of_a_closed_issue(self):
        IssueManagementService.close([self.issue.id], self.admin)
        with pytest.raises(ValidationError, match='reopen the issue first'):
            IssueRuleManagementService.activate([self.rule.id], self.admin)
        IssueManagementService.reopen([self.issue.id], self.admin)
        outcome = IssueRuleManagementService.activate([self.rule.id], self.admin)
        assert outcome.updated == [self.rule.id]
        self.rule.refresh_from_db()
        assert self.rule.active
        assert self.rule.deactivated_by is None

    def test_deactivate_records_the_actor(self):
        outcome = IssueRuleManagementService.deactivate(
            [self.rule.id, self.rule.id + 1000],
            self.admin,
        )
        assert (outcome.updated, outcome.not_found) == ([self.rule.id], [self.rule.id + 1000])
        self.rule.refresh_from_db()
        assert not self.rule.active
        assert self.rule.deactivated_by == self.admin

    def test_only_a_changed_disposition_drops_the_caches(self):
        run_row = data.run(self.project)
        data.stamp(data.result(run_row, data.iteration(self.tree.ping)), self.rule)
        with mock.patch('bublik.core.issue.services.RunCache') as cache:
            serializer = IssueRuleManagementService.validate(
                {'expected': self.rule.expected},
                self.rule,
            )
            IssueRuleManagementService.update(serializer, self.admin)
            cache.invalidate_classification_affected.assert_not_called()

            serializer = IssueRuleManagementService.validate(
                {'expected': not self.rule.expected},
                self.rule,
            )
            IssueRuleManagementService.update(serializer, self.admin)
            cache.invalidate_classification_affected.assert_called_once_with([run_row.id])

    def test_of_issue_lists_every_rule_the_oldest_first(self):
        later = data.rule(self.issue, self.tree.ping, active=False)
        data.rule(data.issue(self.project, title='another'), self.tree.ping)

        assert list(IssueRuleManagementService.of_issue(self.issue.id)) == [self.rule, later]

    def test_projects_of_skips_missing_rules(self):
        assert IssueRuleManagementService.projects_of([self.rule.id, self.rule.id + 1000]) == [
            self.project.id,
        ]
