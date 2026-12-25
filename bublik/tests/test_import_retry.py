# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock
import uuid

from django.db import DatabaseError, OperationalError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from bublik.core.exceptions import ImportrunsError, RunAlreadyExistsError
from bublik.core.importruns.import_run import import_run
from bublik.data.models import Project, TestIterationResult
from bublik.interfaces.celery.tasks import is_database_connection_lost, is_transaction_conflict


class ImportRetryTest(TestCase):
    """Which database errors abort an import that is then done again."""

    def database_error(self, sqlstate):
        """The error Django raises for a statement failing with sqlstate."""
        statement = f"DO $$ BEGIN RAISE EXCEPTION 'failed' USING ERRCODE = '{sqlstate}'; END $$"
        with self.assertRaises(DatabaseError) as raised, transaction.atomic():
            connection.cursor().execute(statement)
        return raised.exception

    def test_a_deadlock_is_retried_as_a_conflict(self):
        error = self.database_error('40P01')
        self.assertTrue(is_transaction_conflict(error))
        self.assertFalse(is_database_connection_lost(error))

    def test_a_serialization_failure_is_retried_as_a_conflict(self):
        self.assertTrue(is_transaction_conflict(self.database_error('40001')))

    def test_a_conflict_an_error_was_raised_from_is_retried(self):
        deadlock = self.database_error('40P01')
        msg = 'the import failed'
        with self.assertRaises(ImportrunsError) as raised:
            raise ImportrunsError(message=msg) from deadlock
        self.assertTrue(is_transaction_conflict(raised.exception))

    def test_other_database_errors_are_no_conflict(self):
        for sqlstate in ('23505', '57P01', '42P01'):
            with self.subTest(sqlstate=sqlstate):
                self.assertFalse(is_transaction_conflict(self.database_error(sqlstate)))
        self.assertFalse(is_transaction_conflict(ValueError('not a database error')))


class ImportAttemptedAgainTest(TestCase):
    """
    An import task that failed after its run was imported finishes the import
    of the run on its next attempt.
    """

    def setUp(self):
        self.task_id = str(uuid.uuid4())
        self.project = Project.objects.create(name='attempts')
        self.run = TestIterationResult.objects.create(
            start=timezone.now(),
            project=self.project,
        )
        # All but what follows the import of the run is left out.
        patcher = mock.patch.multiple(
            'bublik.core.importruns.import_run',
            save_url_to_dir=mock.Mock(return_value=True),
            JSONLog=mock.DEFAULT,
            load_schema=mock.Mock(return_value=None),
            MetaData=mock.DEFAULT,
            extract_logs_base=mock.Mock(return_value=('base', 'suffix')),
            check_run_file=mock.Mock(return_value=True),
            ConfigServices=mock.DEFAULT,
            incremental_import=mock.DEFAULT,
            add_run_log=mock.DEFAULT,
            categorization=mock.DEFAULT,
            prepare_cache_for_completed_run=mock.DEFAULT,
            call_command=mock.DEFAULT,
        )
        self.mocks = patcher.start()
        self.addCleanup(patcher.stop)
        self.categorize_metas = self.mocks['categorization'].categorize_metas

    def attempt(self, task_id, created):
        """Attempt the import, in which the run is created or found."""
        self.mocks['incremental_import'].return_value = (self.run, created)
        # Without the import events, which need the task in the database.
        return import_run.__wrapped__(
            job_id=None,
            task_id=task_id,
            run_source_url='https://logs.example.com/run/',
            project_name=self.project.name,
        )

    def test_the_next_attempt_finishes_the_import(self):
        self.categorize_metas.side_effect = OperationalError('deadlock detected')
        with self.assertRaises(OperationalError):
            self.attempt(self.task_id, created=True)
        self.mocks['prepare_cache_for_completed_run'].assert_not_called()

        self.categorize_metas.side_effect = None
        self.assertEqual(self.attempt(self.task_id, created=False), self.run)

        self.assertEqual(self.categorize_metas.call_count, 2)
        self.mocks['prepare_cache_for_completed_run'].assert_called_once_with(self.run)
        self.mocks['call_command'].assert_called_once_with(
            'fix_result_timestamps',
            '-i',
            self.run.id,
        )

    def test_a_run_of_another_task_already_exists(self):
        self.attempt(self.task_id, created=True)
        self.mocks['prepare_cache_for_completed_run'].reset_mock()

        with self.assertRaises(RunAlreadyExistsError):
            self.attempt(str(uuid.uuid4()), created=False)
        self.mocks['prepare_cache_for_completed_run'].assert_not_called()

    def test_a_run_imported_by_no_task_already_exists(self):
        self.attempt(None, created=True)

        with self.assertRaises(RunAlreadyExistsError):
            self.attempt(None, created=False)
