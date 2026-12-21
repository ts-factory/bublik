# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import io
import tempfile
from unittest import mock

from django.test import SimpleTestCase
import requests

from bublik.core import checks, url
from bublik.core.exceptions import ImportrunsError, URLFetchError
from bublik.core.importruns import import_run as module
from bublik.core.importruns.source import run_traversal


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


class ImportRunTest(SimpleTestCase):
    """The files of a run are downloaded from the URL it is imported from."""

    def setUp(self):
        self.incremental_import = mock.patch.object(module, 'incremental_import').start()
        self.addCleanup(mock.patch.stopall)

    def _import(self, available=(), missing_status=404, failing=()):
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
            )

    def test_import_fails_if_the_server_fails_to_give_metadata(self):
        for status in (403, 500):
            with self.subTest(status=status), self.assertRaisesMessage(
                URLFetchError,
                str(status),
            ):
                self._import(available=('bublik.json',), missing_status=status)
        self.incremental_import.assert_not_called()

    def test_import_fails_if_metadata_is_lost_after_the_run_is_found(self):
        with self.assertRaisesMessage(ImportrunsError, 'now it is missing'):
            self._import(available=('bublik.json',))
        self.incremental_import.assert_not_called()

    def test_import_fails_if_the_server_fails_to_give_a_log(self):
        with self.assertRaisesMessage(URLFetchError, '500'):
            self._import(available=('meta_data.json',), failing=('bublik.json',))
        self.incremental_import.assert_not_called()

    def test_connection_error_is_reported(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            url.requests,
            'get',
            side_effect=requests.ConnectionError('proxy.internal refused'),
        ), self.assertRaisesMessage(
            URLFetchError,
            'failed to download bublik.json: failed to get a response from the server',
        ):
            url.save_url_to_dir(
                'https://logs.example/run/',
                directory,
                'bublik.json',
                raise_on_error=True,
            )


class ImportCompletionTest(SimpleTestCase):
    """The import checks whether the run is completed before importing it."""

    def setUp(self):
        mock.patch.object(module, 'load_schema', return_value=None).start()
        mock.patch.object(module.JSONLog, 'convert_from_dir', return_value=None).start()
        mock.patch.object(module.MetaData, 'load').start()
        mock.patch.object(module, 'extract_logs_base', return_value=('base', 'run/')).start()
        mock.patch.object(
            module.ConfigServices,
            'getattr_from_global',
            return_value='.done',
        ).start()
        self.incremental_import = mock.patch.object(module, 'incremental_import').start()
        self.addCleanup(mock.patch.stopall)

    def test_import_fails_if_the_server_fails_to_tell_whether_the_run_is_completed(self):
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=responses(('meta_data.json', 'bublik.json'), failing=('.done',)),
        ), self.assertRaisesMessage(URLFetchError, '500'):
            # Without the import events, which need a job in the database
            module.import_run.__wrapped__(
                job_id=1,
                task_id='task',
                run_source_url='https://logs.example/run/',
            )
        self.incremental_import.assert_not_called()

    def test_next_log_is_used_if_the_preferred_one_is_missing(self):
        # The import is stopped once the log is loaded by failing to check the completion
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=responses(('meta_data.json', 'log.json.xz'), failing=('.done',)),
        ), self.assertRaises(URLFetchError):
            # Without the import events, which need a job in the database
            module.import_run.__wrapped__(
                job_id=1,
                task_id='task',
                run_source_url='https://logs.example/run/',
            )
        module.JSONLog.convert_from_dir.assert_called_once()


class CheckRunFileTest(SimpleTestCase):
    """The file marking the completion of a run is looked for at its URL."""

    def _check(self, available=(), missing_status=404, failing=()):
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=responses(available, missing_status, failing),
        ):
            return checks.check_run_file('trc-brief.html', 'https://logs.example/run/')

    def test_existing_file(self):
        assert self._check(available=('trc-brief.html',))

    def test_missing_file(self):
        assert not self._check()

    def test_server_error_is_not_taken_as_missing_file(self):
        with self.assertRaisesMessage(URLFetchError, '500'):
            self._check(failing=('trc-brief.html',))

    def test_only_not_found_is_taken_as_missing_file(self):
        for status in (204, 304, 403):
            with self.subTest(status=status), self.assertRaisesMessage(
                URLFetchError,
                str(status),
            ):
                self._check(missing_status=status)

    def test_connection_error_is_not_taken_as_missing_file(self):
        with mock.patch.object(
            url.requests,
            'get',
            side_effect=requests.ConnectionError('proxy.internal refused'),
        ), self.assertRaisesMessage(
            URLFetchError,
            'failed to check trc-brief.html: failed to get a response from the server',
        ):
            checks.check_run_file('trc-brief.html', 'https://logs.example/run/')


class FindRunsTest(SimpleTestCase):
    """Runs are looked for in the directories at a URL by their meta_data.json."""

    URL = 'https://logs.example/runs/'

    def setUp(self):
        mock.patch.object(run_traversal, 'get_import_job_task').start()
        mock.patch.object(run_traversal, 'create_event').start()
        self.addCleanup(mock.patch.stopall)

    def _find(self, available=(), failing=(), pages=None):
        """
        Find runs, given the files available, the files the server fails to give,
        and the directory pages by their URLs relative to the URL the runs are
        looked for at.
        """
        pages = {'': '<html></html>', **(pages or {})}

        def check(file, url):
            path = url.removeprefix(self.URL) + file
            if path in failing:
                raise URLFetchError(message=f'500 for {path}')
            return path in available

        with mock.patch.object(
            run_traversal,
            'fetch_url',
            side_effect=lambda url, **_kwargs: pages[url.removeprefix(self.URL)],
        ), mock.patch.object(
            run_traversal,
            'check_run_file',
            side_effect=check,
        ):
            return list(run_traversal.HTTPDirectoryTraverser(self.URL, 1).find_runs())

    def test_run_is_found(self):
        assert self._find(available=('meta_data.json',)) == [(self.URL, None)]

    def test_runs_are_found_in_nested_directories(self):
        runs = self._find(
            available=('1/meta_data.json', '2/meta_data.json'),
            pages={
                '': '<a href="1/">1/</a><a href="2/">2/</a><a href="3/">3/</a>',
                '1/': '<html></html>',
                '2/': '<html></html>',
                '3/': '<html></html>',
            },
        )
        assert runs == [(self.URL + '1/', None), (self.URL + '2/', None)]

    def test_directory_without_runs(self):
        assert self._find(available=('trc-brief.html',)) == []

    def test_server_error_is_reported(self):
        ((url, error),) = self._find(failing=('meta_data.json',))
        assert url == self.URL
        assert isinstance(error, URLFetchError)

    def test_details_of_unexpected_error_are_only_logged(self):
        # There is no page for the subdirectory, so getting it raises KeyError
        with self.assertLogs(run_traversal.logger, 'ERROR'):
            self._find(pages={'': '<a href="1/">1/</a>'})
        assert run_traversal.create_event.call_args.kwargs['msg'] == (
            f'no import is started for {self.URL}1/ '
            '-- Error: unexpected KeyError, see the server error log for details'
        )

    def test_runs_are_found_in_subdirectories_despite_server_error(self):
        runs = self._find(
            available=('1/2/meta_data.json', '3/meta_data.json'),
            failing=('meta_data.json', '1/meta_data.json'),
            pages={
                '': '<a href="1/">1/</a><a href="3/">3/</a>',
                '1/': '<a href="2/">2/</a>',
                '1/2/': '<html></html>',
                '3/': '<html></html>',
            },
        )
        assert [(url, type(error)) for url, error in runs] == [
            (self.URL, URLFetchError),
            (self.URL + '1/', URLFetchError),
            (self.URL + '1/2/', type(None)),
            (self.URL + '3/', type(None)),
        ]
