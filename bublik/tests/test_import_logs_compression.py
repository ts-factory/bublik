# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from datetime import datetime, timedelta
import gzip
import json
import os
from pathlib import Path
import tempfile
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from bublik.core.logging import compress_old_local_logs, open_local_log
from bublik.core.utils import get_local_log


VIEWS = 'bublik.interfaces.api_v2.importruns.views'
LOG_MODE = 0o640

LOG_LINE = {
    'asctime': '2026-01-01 00:00:00,000',
    'levelname': 'INFO',
    'module': 'importruns',
    'message': 'imported',
}


def write_log(logdir, task_id, days_old):
    logpath = Path(logdir, 'runs_2026.01.01', task_id)
    logpath.parent.mkdir(exist_ok=True)
    logpath.write_text(f'{json.dumps(LOG_LINE)}\n')
    mtime = (datetime.now() - timedelta(days=days_old)).timestamp()
    os.utime(logpath, (mtime, mtime))
    return logpath


class ImportLogsCompressionTest(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logdir = tmp.name

    def test_only_old_logs_are_compressed(self):
        old_log = write_log(self.logdir, 'old', days_old=31)
        new_log = write_log(self.logdir, 'new', days_old=1)
        old_mtime = old_log.stat().st_mtime

        compressed, _, _, errors = compress_old_local_logs(30, self.logdir)

        assert compressed == 1
        assert errors == []
        assert not old_log.exists()
        assert new_log.exists()
        compressed_log = Path(f'{old_log}.gz')
        assert compressed_log.stat().st_mtime == old_mtime
        with gzip.open(compressed_log, 'rt') as f:
            assert json.loads(f.readline()) == LOG_LINE

    def test_compressed_logs_are_not_compressed_again(self):
        write_log(self.logdir, 'old', days_old=31)
        compress_old_local_logs(30, self.logdir)

        compressed, _, _, errors = compress_old_local_logs(30, self.logdir)

        assert compressed == 0
        assert errors == []

    def test_compressed_log_keeps_permissions(self):
        old_log = write_log(self.logdir, 'old', days_old=31)
        old_log.chmod(LOG_MODE)

        compress_old_local_logs(30, self.logdir)

        assert Path(f'{old_log}.gz').stat().st_mode & 0o777 == LOG_MODE

    def test_compressed_log_is_found_and_read(self):
        old_log = write_log(self.logdir, 'old', days_old=31)
        compress_old_local_logs(30, self.logdir)

        logpath = get_local_log('old', self.logdir)

        assert logpath == f'{old_log}.gz'
        with open_local_log(logpath) as f:
            assert json.loads(f.readline()) == LOG_LINE

    def test_log_is_found_if_compression_was_interrupted(self):
        old_log = write_log(self.logdir, 'old', days_old=31)
        with gzip.open(f'{old_log}.gz', 'wt') as f:
            f.write(old_log.read_text())

        assert get_local_log('old', self.logdir) == str(old_log)

    def test_command_compresses_old_logs(self):
        old_log = write_log(self.logdir, 'old', days_old=8)
        with override_settings(MANAGEMENT_COMMANDS_LOG=self.logdir):
            call_command('compress_import_logs', '--older-than-days', '7')

        assert not old_log.exists()
        assert Path(f'{old_log}.gz').exists()

    @override_settings(MANAGEMENT_COMMANDS_LOG='/nonexistent/bublik-management-commands')
    def test_command_rejects_missing_logs_directory(self):
        with self.assertRaises(CommandError):
            call_command('compress_import_logs')

    def test_command_rejects_non_positive_age(self):
        with self.assertRaises(CommandError):
            call_command('compress_import_logs', '--older-than-days', '0')


class CompressedImportLogTest(APITestCase):
    def test_compressed_log_lines_are_returned_as_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_log = write_log(tmp, 'task', days_old=31)
            compress_old_local_logs(30, tmp)
            compressed_log = f'{old_log}.gz'
            with mock.patch(f'{VIEWS}.get_local_log', return_value=compressed_log):
                response = self.client.get(
                    reverse('api-v2:importruns-log'),
                    {'task_id': 'task'},
                )
        assert response.status_code == status.HTTP_200_OK
        assert response.data == [LOG_LINE]
