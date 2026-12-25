# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Making log pages with TE's tools in a folder of Bublik's own.

What serving pages Bublik generates itself needs: running TE's log tools,
one generation per run folder at a time across threads and worker processes,
a scratch folder that leaves nothing half made, and the URLs and content
types of what is served.
"""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import fcntl
import mimetypes
import os
import shutil
import signal
import subprocess
import tempfile
import time
from typing import IO

from django.conf import settings

from bublik.core.exceptions import BublikServerError
from bublik.core.logging import get_task_or_server_logger


# In a run's folder: the default lock.
LOCK = '.lock'
# In a run's folder: where a page is generated before it is moved into place.
SCRATCH = '.generating-'
# How long a request waits for a run's lock, and how often it tries it.
LOCK_WAIT = 1.0
LOCK_POLL = 0.05
# Seconds a client is told to wait before asking again for what a busy lock held up.
RETRY_AFTER = 2
# How much of a failed tool's output is kept for its error.
OUTPUT_KEPT = 2000


class LogGenerationError(BublikServerError):
    """A log item could not be generated."""


class LogBusyError(LogGenerationError):
    """Another request is generating in the run's folder; ask again in ``RETRY_AFTER`` s."""


@dataclass
class LogItem:
    """An open log item: a stream to copy to the client, and how to label it."""

    stream: IO[bytes]
    content_type: str
    length: int | None = None


def absolute_url(route: str, origin: str | None = None) -> str:
    """The URL of one of Bublik's own routes.

    Made absolute with ``origin``, the ``scheme://host`` of the request, or
    else with ``BUBLIK_FQDN``; with neither it is host-relative.
    """
    host = (origin or getattr(settings, 'BUBLIK_FQDN', '') or '').rstrip('/')
    prefix = f'/{settings.URL_PREFIX}' if settings.URL_PREFIX else ''
    return f'{host}{prefix}/{route}'


def content_type_of(name: str) -> str:
    content_type, _ = mimetypes.guess_type(name)
    if content_type in ('text/html', 'text/plain', 'application/json', 'text/css'):
        return f'{content_type}; charset=utf-8'
    return content_type or 'application/octet-stream'


def _same_file(opened: IO, path: str) -> bool:
    try:
        on_disk = os.stat(path)
    except FileNotFoundError:
        return False
    mine = os.fstat(opened.fileno())
    return (mine.st_dev, mine.st_ino) == (on_disk.st_dev, on_disk.st_ino)


@contextmanager
def run_lock(run_dir: str, name: str = LOCK, timeout: float = LOCK_WAIT):
    """Serialize work on one run's folder, across threads and worker processes.

    ``name`` is the lock file's, for more than one kind of work on a folder.
    A request waiting here holds up its worker's other requests, so the
    wait is short: :class:`LogBusyError` if the lock is not free within
    ``timeout`` seconds. ``FileNotFoundError`` if the folder is gone, or
    goes while this waits: it is never made anew.
    """
    lock_path = os.path.join(run_dir, name)
    deadline = time.monotonic() + timeout
    while True:
        lock_file = open(lock_path, 'a')  # noqa: SIM115
        try:
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LogBusyError(
                            message='another log page of this run is being made',
                        ) from None
                    time.sleep(LOCK_POLL)
        except BaseException:
            lock_file.close()
            raise
        if _same_file(lock_file, lock_path):
            break
        # Deleted while this waited: lock the new file, if there is one.
        lock_file.close()
    try:
        yield
    finally:
        fcntl.flock(lock_file, fcntl.LOCK_UN)
        lock_file.close()


@contextmanager
def scratch_dir(run_dir: str):
    """A fresh scratch folder in ``run_dir``, removed afterwards; call with the run's lock.

    Generate into it and move what is whole into place, so that a failed,
    timed out or killed generation leaves nothing that looks finished. The
    scratch folders of generations that died are removed first.
    """
    for entry in os.scandir(run_dir):
        if entry.name.startswith(SCRATCH):
            shutil.rmtree(entry.path, ignore_errors=True)
    scratch = tempfile.mkdtemp(dir=run_dir, prefix=SCRATCH)
    try:
        yield scratch
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def run_tool(command: list[str], what: str, timeout: float, **kwargs) -> None:
    """Run one of TE's log tools; raise :class:`LogGenerationError` if it fails to ``what``.

    The tool runs in a process group of its own: some are scripts, and on
    a timeout the whole group is killed, not just the script. Its output
    goes to a file, of which the end is kept for the error.
    """
    logger = get_task_or_server_logger()
    with tempfile.TemporaryFile() as output:
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                **kwargs,
            )
        except OSError as error:
            msg = f'failed to {what}: {error}'
            logger.error(msg)
            raise LogGenerationError(message=msg) from error
        try:
            returncode = process.wait(timeout=timeout)
        except BaseException as error:
            _kill_group(process)
            if not isinstance(error, subprocess.TimeoutExpired):
                raise
            msg = f'failed to {what}: timed out after {timeout:g} s'
            logger.error(msg)
            raise LogGenerationError(message=msg) from error
        if returncode != 0:
            size = output.seek(0, os.SEEK_END)
            output.seek(max(size - OUTPUT_KEPT, 0))
            details = output.read().decode(errors='replace').strip()
            msg = f'failed to {what}'
            logger.error(f'{msg}: {details}')
            raise LogGenerationError(message=msg, debug_details=[details])


def _kill_group(process: subprocess.Popen) -> None:
    """Kill a tool and whatever it started, and reap it."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
