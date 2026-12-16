# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import io
from unittest import mock

from django.test import SimpleTestCase
import requests

from bublik.core import url
from bublik.core.exceptions import ImportrunsError, URLFetchError
from bublik.core.importruns import import_run as module
from bublik.data import models


class MetadataGeneratedError(Exception):
    """Stops an import as soon as it comes to generating metadata."""


class ImportWithoutMetadataTest(SimpleTestCase):
    """There is no meta_data.json at the URL a run is imported from."""

    def setUp(self):
        project = models.Project(id=1, name='proj')
        mock.patch.object(module.Project.objects, 'get', return_value=project).start()
        mock.patch.object(
            module.ConfigServices,
            'getattr_from_global',
            return_value=['trc-brief.html'],
        ).start()
        mock.patch.object(module.JSONLog, 'convert_from_dir', return_value=None).start()
        self.generate = mock.patch.object(
            module.MetaData,
            'generate',
            side_effect=MetadataGeneratedError,
        ).start()
        self.addCleanup(mock.patch.stopall)

    def _import(self, available, missing_status=404):
        def get(url_str, **_kwargs):
            response = requests.Response()
            response.url = url_str
            file_name = url_str.rsplit('/', 1)[1]
            response.status_code = 200 if file_name in available else missing_status
            response.raw = io.BytesIO(b'{}')
            return response

        with mock.patch.object(url.requests, 'get', side_effect=get):
            # Without the import events, which need a job in the database
            module.import_run.__wrapped__(
                job_id=1,
                task_id='task',
                run_source_url='https://logs.example/run/',
                project_name='proj',
                force=True,
            )

    def test_nothing_at_the_url_is_reported(self):
        with self.assertRaisesMessage(ImportrunsError, 'no run data found'):
            self._import(available=())
        self.generate.assert_not_called()

    def test_metadata_is_generated_from_what_is_available(self):
        for file_name in ('bublik.json', 'trc-brief.html'):
            with self.subTest(file_name=file_name), self.assertRaises(MetadataGeneratedError):
                self._import(available=(file_name,))

    def test_metadata_is_not_generated_if_the_server_fails_to_give_it(self):
        for status in (403, 500):
            with self.subTest(status=status), self.assertRaisesMessage(
                URLFetchError,
                str(status),
            ):
                self._import(available=('bublik.json',), missing_status=status)
        self.generate.assert_not_called()
