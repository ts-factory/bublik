# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Preferences a user keeps across browsers and devices.
"""

from typing import ClassVar

from django.db import models

from bublik.data.models.project import Project
from bublik.data.models.user import User


__all__ = ['UserPreferences']


class UserPreferences(models.Model):
    """
    One scope of a user's preferences: the row without a project holds the
    preferences that apply everywhere, a row with one holds what the user
    overrides for that project.

    Each row keeps only the values the user has set, so that defaults and
    wider scopes show through the rest.
    """

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='preferences',
        help_text='The user the preferences belong to.',
    )
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='+',
        help_text='The project the preferences are limited to, if any.',
    )
    ui = models.JSONField(
        default=dict,
        help_text='Preferences of the web interface. It owns their schema.',
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'bublik_user_preferences'
        constraints: ClassVar[list] = [
            models.UniqueConstraint(
                fields=['user', 'project'],
                name='uniq_user_preferences_per_project',
            ),
            # NULLs are distinct to the constraint above.
            models.UniqueConstraint(
                fields=['user'],
                condition=models.Q(project__isnull=True),
                name='uniq_user_preferences_without_project',
            ),
        ]

    def __repr__(self):
        return (
            f'UserPreferences(id={self.pk!r}, user={self.user_id!r}, '
            f'project={self.project_id!r})'
        )
