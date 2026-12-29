# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The import of a live run's uploads: indexing their records and feeding them.

By default (``LIVE_LOGS_IMPORT=background``) an upload only appends its
bytes to the spool and answers; the bytes are imported by a Celery task
(``live_logs.import``, on ``LIVE_LOGS_IMPORT_QUEUE``, Celery's default queue
if unset), which needs the spool mounted. A task imports everything received
since the last import, in passes of at most ``LIVE_LOGS_IMPORT_BATCH`` bytes,
each in one transaction (:func:`catch_up`), until it has caught up.

- **One import of a run at a time, in order.** An import holds the run's
  import lock, not its upload lock, so uploads never wait for one. Only
  what holds the import lock writes the run's state (an import, an abort,
  the sweep); an upload writes only the raw log, whose time is the time of
  the last upload (:meth:`.Spool.last_upload`).
- **One task queued per run.** An upload makes ``.import-pending`` in the
  run's directory and queues a task only if it was not there
  (:func:`wake`). The task removes it, holding the import lock, before it
  looks at how far the log goes: bytes appended after that queue another
  task, and none are left unimported.
- **Uploads go into one import.** A task starts ``LIVE_LOGS_IMPORT_DELAY``
  seconds after it is queued; the uploads that come meanwhile find the mark,
  queue nothing, and are imported by it. The cost of an import is mostly
  fixed, so this trades a few seconds of the results' age for CPU. While the
  workers do not keep up, the wait grows (:mod:`.pace`).
- **A lost task is queued again.** A task that is never run (a worker that
  died, a broker that lost it) leaves the mark behind; once it is older than
  :data:`PENDING_STALE` seconds, the next upload, or the sweep, queues a task
  again. A task too many finds nothing to import.

With ``LIVE_LOGS_IMPORT=inline`` an upload imports its bytes itself, holding
both locks, before it answers (:func:`import_inline`).
"""

from __future__ import annotations

from contextlib import suppress
import os
import time
from typing import TYPE_CHECKING

from bublik.core.live_logs import config, feed, pace, sweep
from bublik.core.live_logs.spool import LiveLogsError, Spool, SpoolBusyError, SpoolNotFoundError
from bublik.core.logging import get_task_or_server_logger


if TYPE_CHECKING:
    from bublik.core.live_logs.spool import SpoolState


BACKGROUND = 'background'
INLINE = 'inline'
# The Celery task that imports a run's uploads.
TASK = 'live_logs.import'
# In a run's directory: a task to import its uploads is queued.
PENDING = '.import-pending'
# A task queued this long ago and not started is taken for lost.
PENDING_STALE = 300


def inline() -> bool:
    """Whether uploads import their bytes themselves (LIVE_LOGS_IMPORT=inline)."""
    return str(config.setting('LIVE_LOGS_IMPORT')).strip().lower() == INLINE


def batch() -> int:
    return config.int_setting('LIVE_LOGS_IMPORT_BATCH')


def import_pass(spool: Spool, state: SpoolState, limit: int | None = None) -> bool:
    """Index and feed what the run received since the last pass; save ``state``.

    Call with the import lock held. Returns whether there is more to import:
    the pass stopped at ``limit`` bytes.
    """
    scan = spool.scan(state, limit)
    feed.feed(spool, state, scan)
    return scan.more


def catch_up(spool: Spool) -> SpoolState:
    """Import everything the run has received, pass by pass; return its state.

    Call with the import lock held and the pending mark removed.
    """
    limit = batch()
    while True:
        state = spool.read_state()
        if not import_pass(spool, state, limit):
            return state


def import_inline(spool: Spool, state: SpoolState) -> None:
    """Import an upload's bytes in its request, as before there were background imports.

    Call with both locks held.
    """
    import_pass(spool, state)


def mark_pending(spool: Spool) -> bool:
    """Mark the run's uploads to be imported; whether a task must be queued for them.

    One must if none is marked, or the mark is :data:`PENDING_STALE`. Call
    with the upload lock held: the mark is never made in a directory
    being deleted.
    """
    path = spool.path(PENDING)
    while True:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            pass
        else:
            return True
        try:
            if time.time() - os.stat(path).st_mtime <= PENDING_STALE:
                return False
            os.utime(path)
        except FileNotFoundError:
            # A task has just taken it: mark again.
            continue
        return True


def clear_pending(spool: Spool) -> None:
    with suppress(FileNotFoundError):
        os.unlink(spool.path(PENDING))


def pending_since(spool: Spool) -> float | None:
    """When a task was last queued for the run's uploads, if one is pending."""
    try:
        return os.stat(spool.path(PENDING)).st_mtime
    except FileNotFoundError:
        return None


def enqueue(spool: Spool) -> bool:
    """Queue a task to import the run's uploads; whether it is queued.

    A task that cannot be queued leaves no mark: the next upload, or the
    sweep, queues one.
    """
    # The tasks module imports the whole of Bublik's import code.
    from bublik.interfaces.celery.tasks import live_import  # noqa: PLC0415

    queue = config.setting('LIVE_LOGS_IMPORT_QUEUE') or None
    # Uploads that come while the task waits find the mark and queue none:
    # the task imports them too.
    delay = pace.delay()
    try:
        live_import.apply_async(
            (spool.subpath,), queue=queue, countdown=delay or None, retry=False
        )
    except Exception as error:
        clear_pending(spool)
        get_task_or_server_logger().warning(
            f'live run {spool.subpath}: cannot queue the import of its uploads: {error}',
        )
        return False
    return True


def wake(spool: Spool) -> bool:
    """Have the run's uploads imported in the background; whether a task was queued.

    Unlike :func:`mark_pending`, takes the upload lock itself.
    """
    try:
        with spool.lock():
            if not mark_pending(spool):
                return False
    except LiveLogsError:
        return False
    return enqueue(spool)


def behind(spool: Spool, state: SpoolState) -> bool:
    """Whether the run has bytes received and not imported that no task will import."""
    if state.scan_error or state.scanned >= spool.raw_size():
        return False
    since = pending_since(spool)
    return since is None or time.time() - since > PENDING_STALE


def run(subpath: str) -> None:
    """The task: import everything the run has received.

    Raises :class:`.SpoolBusyError` if another import of the run holds its
    import lock. A run that is gone is left, and the spool of a run its
    final import took over is deleted.
    """
    spool = Spool.from_subpath(subpath)
    if spool is None:
        get_task_or_server_logger().info(f'live run {subpath}: no spool here to import')
        return
    try:
        with spool.import_lock(timeout=0):
            clear_pending(spool)
            state = spool.read_state()
            if sweep.taken_over(spool, state.run_id):
                # An upload busy with it finds it taken over, and so does the sweep.
                with suppress(SpoolBusyError), spool.lock(timeout=0):
                    spool.delete()
                return
            catch_up(spool)
    except SpoolNotFoundError:
        return
