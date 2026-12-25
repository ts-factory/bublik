# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The execution plan of a run that is still going.
"""

from django.db import models

from bublik.data.models.result import TestIterationResult


__all__ = ['RunPlan']


class RunPlan(models.Model):
    """
    The execution plan of a run still going, and how far the run has got
    through it: what is in the plan and has not started yet is shown with
    what has. The run's final import drops it.
    """

    run = models.OneToOneField(
        TestIterationResult,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name='run_plan',
        help_text='The run.',
    )
    plan = models.JSONField(help_text='The execution plan, as the Tester logged it.')
    groups = models.JSONField(
        default=dict,
        help_text='Result IDs of the packages and sessions started, by plan ID.',
    )
    last_plan_id = models.IntegerField(
        default=-1,
        help_text='The highest plan ID started so far.',
    )

    class Meta:
        db_table = 'bublik_runplan'

    def __repr__(self):
        return f'RunPlan(run={self.run_id!r}, last_plan_id={self.last_plan_id!r})'
