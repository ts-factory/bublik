# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import io
from unittest import mock

from django.test import SimpleTestCase
import requests

from bublik.core import checks, url
from bublik.core.exceptions import ImportrunsError, URLFetchError
from bublik.core.importruns import import_run as module
from bublik.core.importruns.source import run_traversal
from bublik.data import models


def responses(available, missing_status=404, failing=()):
    """
    Answer the requests of the files at a URL: the available files are given, the
    failing ones fail with a server error, and the others with missing_status.
    """

    def get(url_str, **_kwargs):
        response = requests.Response()
        response.url = url_str
        file_name = url_str.rsplit('/', 1)[1]
        if file_name in available:
            response.status_code = 200
        elif file_name in failing:
            response.status_code = 500
        else:
            response.status_code = missing_status
        response.raw = io.BytesIO(b'{}')
        return response

    return get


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

    def _import(
        self,
        available,
        missing_status=404,
        failing=(),
        project_name='proj',
        force=False,
    ):
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=responses(available, missing_status, failing),
        ):
            # Without the import events, which need a job in the database
            module.import_run.__wrapped__(
                job_id=1,
                task_id='task',
                run_source_url='https://logs.example/run/',
                project_name=project_name,
                force=force,
            )

    def test_nothing_at_the_url_is_reported(self):
        for kwargs in ({}, {'project_name': None}, {'force': True}):
            with self.subTest(**kwargs), self.assertRaisesMessage(
                ImportrunsError,
                'no run data found',
            ):
                self._import(available=(), **kwargs)
        self.generate.assert_not_called()

    def test_project_is_needed_to_generate_metadata(self):
        with self.assertRaisesMessage(ImportrunsError, 'specify the project'):
            self._import(available=('bublik.json',), project_name=None)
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

    def test_import_fails_if_the_server_fails_to_give_a_log(self):
        with self.assertRaisesMessage(URLFetchError, '500'):
            self._import(available=('trc-brief.html',), failing=('bublik.json',))
        self.generate.assert_not_called()

    def test_metadata_is_not_generated_if_the_server_fails_to_give_its_files(self):
        with self.assertRaisesMessage(URLFetchError, '500'):
            self._import(available=('bublik.json',), failing=('trc-brief.html',))
        self.generate.assert_not_called()

    def test_metadata_is_not_generated_on_force_import(self):
        with self.assertRaisesMessage(ImportrunsError, 'not generated on a force import'):
            self._import(available=('bublik.json',), force=True)
        self.generate.assert_not_called()


class CheckRunFileTest(SimpleTestCase):
    """The file marking the completion of a run is looked for at its URL."""

    def _check(self, available=(), failing=()):
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=responses(available, failing=failing),
        ):
            return checks.check_run_file(
                'trc-brief.html',
                'https://logs.example/run/',
                raise_on_error=True,
            )

    def test_existing_file(self):
        assert self._check(available=('trc-brief.html',))

    def test_missing_file(self):
        assert not self._check()

    def test_server_error_is_not_taken_as_missing_file(self):
        with self.assertRaisesMessage(URLFetchError, '500'):
            self._check(failing=('trc-brief.html',))


class FindRunsTest(SimpleTestCase):
    """Runs are looked for at a URL by their meta_data.json."""

    def setUp(self):
        mock.patch.object(run_traversal, 'get_import_job_task').start()
        mock.patch.object(run_traversal, 'create_event').start()
        mock.patch.object(run_traversal, 'fetch_url', return_value='<html></html>').start()
        self.addCleanup(mock.patch.stopall)

    def _find(self, available=(), failing=()):
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=responses(available, failing=failing),
        ):
            traverser = run_traversal.HTTPDirectoryTraverser('https://logs.example/run/', 1)
            return list(traverser.find_runs())

    def test_run_is_found(self):
        assert self._find(available=('meta_data.json',)) == [
            ('https://logs.example/run/', None),
        ]

    def test_directory_without_runs(self):
        assert self._find() == []

    def test_server_error_is_not_taken_as_directory(self):
        with self.assertRaisesMessage(URLFetchError, '500'):
            self._find(failing=('meta_data.json',))
