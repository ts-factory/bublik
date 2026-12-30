# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from concurrent.futures import ThreadPoolExecutor
import time

from django.db import OperationalError, connection, transaction
from django.test import TransactionTestCase

from bublik.core.run.objects import set_run_import_mode
from bublik.data.models import MetaResult, Project
from bublik.tests.classification_data import run


class MetaResultLockTest(TransactionTestCase):
    """
    Two imports updating the same meta of their own runs at once, as every
    import does with ``import_mode``: neither waits for the other to commit.
    """

    def setUp(self):
        project = Project.objects.create(name='locks')
        self.first = run(project)
        self.second = run(project)
        # Both runs point at the one Meta row of import_mode=source.
        set_run_import_mode(self.first, 'source')
        set_run_import_mode(self.second, 'source')

    def update_elsewhere(self, run_row, import_mode, lock_timeout='2s'):
        """Update a run's import mode on a connection of its own, waiting lock_timeout."""
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(
                        'SELECT set_config(%s, %s, true)',
                        ['lock_timeout', lock_timeout],
                    )
                set_run_import_mode(run_row, import_mode)
        finally:
            connection.close()

    def wait_until_another_connection_waits(self):
        """Return once another connection waits for a lock this one holds."""
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with connection.cursor() as cursor:
                # Unlike pg_stat_activity, pg_locks is not a snapshot taken
                # once per transaction. Waits of the other databases of
                # the server are left out: this connection blocks none.
                cursor.execute(
                    'SELECT count(*) FROM pg_locks WHERE NOT granted '
                    'AND pg_backend_pid() = ANY(pg_blocking_pids(pid))',
                )
                if cursor.fetchone()[0]:
                    return
            time.sleep(0.05)
        self.fail('the other connection never waited for this one')

    def import_modes(self, run_row):
        return list(
            MetaResult.objects.filter(
                result=run_row,
                meta__name='import_mode',
            ).values_list('meta__value', flat=True),
        )

    def test_updating_a_run_meta_does_not_lock_other_runs(self):
        with transaction.atomic(), ThreadPoolExecutor(max_workers=1) as pool:
            set_run_import_mode(self.first, 'source')
            # The first import has not committed yet.
            try:
                pool.submit(self.update_elsewhere, self.second, 'live').result()
            except OperationalError as error:
                self.fail(f'the second import waited for the first one: {error}')

        modes = dict(
            MetaResult.objects.filter(
                result__in=[self.first, self.second],
                meta__name='import_mode',
            ).values_list('result_id', 'meta__value'),
        )
        self.assertEqual(modes, {self.first.id: 'source', self.second.id: 'live'})

    def test_a_run_keeps_one_meta_result_per_name(self):
        set_run_import_mode(self.first, 'live')
        set_run_import_mode(self.first, 'source')
        self.assertEqual(self.import_modes(self.first), ['source'])

    def test_a_run_with_several_meta_results_for_a_name_is_left_with_one(self):
        # As two updates of the run could leave it before they took turns.
        source = MetaResult.objects.get(result=self.first, meta__name='import_mode')
        MetaResult.objects.create(result=self.first, meta=source.meta)

        set_run_import_mode(self.first, 'live')

        self.assertEqual(self.import_modes(self.first), ['live'])
        # The other run sharing the Meta keeps its meta result.
        self.assertEqual(self.import_modes(self.second), ['source'])

    def test_an_update_waiting_for_another_finds_the_meta_it_made(self):
        # The first import points the run at a Meta of its own making; the
        # second, updating the same run, has to find that meta result once
        # the first commits, rather than add a second one.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                set_run_import_mode(self.first, 'made-meanwhile')
                waiting = pool.submit(self.update_elsewhere, self.first, 'live', '10s')
                self.wait_until_another_connection_waits()
            waiting.result()

        self.assertEqual(self.import_modes(self.first), ['live'])
