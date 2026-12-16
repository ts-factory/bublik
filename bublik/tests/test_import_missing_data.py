# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.test import SimpleTestCase

from bublik.core.exceptions import ImportrunsError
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

    def _import(self, available, project_name='proj'):
        with mock.patch.object(
            module,
            'save_url_to_dir',
            side_effect=lambda _url, _save_dir, file_name: file_name in available,
        ):
            # Without the import events, which need a job in the database
            module.import_run.__wrapped__(
                job_id=1,
                task_id='task',
                run_source_url='https://logs.example/run/',
                project_name=project_name,
                force=True,
            )

    def test_nothing_at_the_url_is_reported(self):
        for project_name in ('proj', None):
            with self.subTest(project_name=project_name), self.assertRaisesMessage(
                ImportrunsError,
                'no run data found',
            ):
                self._import(available=(), project_name=project_name)
        self.generate.assert_not_called()

    def test_project_is_needed_to_generate_metadata(self):
        with self.assertRaisesMessage(ImportrunsError, 'specify the project'):
            self._import(available=('bublik.json',), project_name=None)
        self.generate.assert_not_called()

    def test_metadata_is_generated_from_what_is_available(self):
        for file_name in ('bublik.json', 'trc-brief.html'):
            with self.subTest(file_name=file_name), self.assertRaises(MetadataGeneratedError):
                self._import(available=(file_name,))
