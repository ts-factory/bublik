# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The end of a live run's spool: hand-over, abandoned runs, caches.

**Hand-over.** The final import of a run (by URL through
``importruns/source/``) finds the live run by its key metas and takes it
over: it completes the run, points it at its final logs and makes
it a run imported from source. Once its transaction commits, the run's spool
is deleted (:func:`hand_over`). The import may run where the spool is not
mounted (a Celery worker in Docker); the run is no longer live all the same,
so nothing serves the spool, and the sweep deletes it.

**Sweep** (:func:`sweep`), run by requests every few minutes and by the
``prune_live_logs`` command:

- the spool of a run that is no longer live, or no longer exists, goes;
- a run with no upload for ``LIVE_LOGS_STALE_AFTER`` seconds is abandoned:
  marked INTERRUPTED as an abort marks it;
- the spool of a run that is over and has had no upload for
  ``LIVE_LOGS_RETENTION`` seconds goes;
- the pages of a run unused for ``LIVE_LOGS_CACHE_TTL`` seconds go; they
  are made again when asked for. Its index stays: made again, it would
  cost an indexing of the whole log;
- a run with uploads not imported and no import task queued for them (one
  was lost) gets one (:mod:`.imports`).

Deleting a spool and marking a run abandoned hold both of its locks, so
that neither an upload nor an import is busy with it.

Each abandoned run and each spool deleted for its age gets an import event.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
import fcntl
import os
import shutil
import threading
import time

from bublik.core.importruns import ImportMode, identify_run
from bublik.core.live_logs import config, feed, imports, pages
from bublik.core.live_logs.spool import (
    RUNS,
    LiveLogsError,
    Spool,
    SpoolBusyError,
    SpoolNotFoundError,
    SpoolState,
)
from bublik.core.logging import get_task_or_server_logger
from bublik.core.run.metadata import MetaData
from bublik.data.models import EventLog, TestIterationResult


# How often requests sweep the spool, at most.
SWEEP_INTERVAL = 300
# In the spool's root: the last sweep's time.
SWEPT = '.swept'
# Scratch folders older than this were left by a process that died.
SCRATCH_AGE = 3600
SCRATCH_PREFIXES = ('.tail-', '.generating-', '.state-')

_sweeping = threading.Lock()


@dataclass
class SweepReport:
    handed_over: int = 0
    abandoned: int = 0
    expired: int = 0
    caches: int = 0
    woken: int = 0


def hand_over(run_id: int) -> bool:
    """Delete the spool of a run its final import took over; whether it is deleted.

    A spool an upload or an import is busy with is left: the next upload,
    import or sweep finds the run taken over and deletes it.
    """
    try:
        spool = Spool.for_run(run_id)
        if spool is None:
            return False
        with spool.import_lock(timeout=0), spool.lock(timeout=0):
            spool.delete()
    except (OSError, LiveLogsError) as error:
        get_task_or_server_logger().warning(
            f'run {run_id}: the live logs spool is left for the sweep: '
            f'{getattr(error, "message", None) or error}',
        )
        return False
    get_task_or_server_logger().info(f'run {run_id}: live logs handed over to the final logs')
    return True


def _run_of(spool: Spool, run_id: int | None) -> TestIterationResult | None:
    """The run of a spool: linked, or, before the feed made one, found by its key metas."""
    if run_id is not None:
        return TestIterationResult.objects.filter(id=run_id).first()
    try:
        found = identify_run(MetaData(spool.meta_data()).key_metas)
    except Exception:
        return None
    return TestIterationResult.objects.filter(id=found).first() if found else None


def taken_over(spool: Spool, run_id: int | None) -> bool:
    """Whether the spool's run is gone, or no longer live: its final import took it."""
    run = _run_of(spool, run_id)
    if run_id is not None and run is None:
        return True
    return run is not None and run.import_mode != ImportMode.LIVE


def sweep(now: float | None = None) -> SweepReport:
    """Sweep the whole spool once; see the module's description."""
    now = time.time() if now is None else now
    report = SweepReport()
    for spool in list(Spool.all()):
        try:
            _sweep_spool(spool, now, report)
        except (SpoolBusyError, SpoolNotFoundError):
            continue
        except Exception:
            get_task_or_server_logger().exception(f'live run {spool.subpath}: sweep failed')
    _drop_dead_links()
    return report


def _sweep_spool(spool: Spool, now: float, report: SweepReport) -> None:
    state = spool.read_state()
    if taken_over(spool, state.run_id):
        with spool.import_lock(timeout=0), spool.lock(timeout=0):
            spool.delete()
        report.handed_over += 1
        return

    if _stale(spool, state, now):
        with spool.import_lock(timeout=0), spool.lock(timeout=0):
            # An upload, an abort or another sweep may have come first.
            state = spool.read_state()
            if not _stale(spool, state, now):
                return
            feed.abort(spool, state)
            spool.write_state(state)
        report.abandoned += 1
        hours = config.int_setting('LIVE_LOGS_STALE_AFTER') / 3600
        feed.record_event(
            spool.subpath,
            EventLog.SeverityChoices.WARNING,
            f'live run {spool.subpath}: no upload for {hours:g} h, marked interrupted; '
            'its logs are kept for LIVE_LOGS_RETENTION',
        )
        return

    if _expired(spool, state, now):
        with spool.import_lock(timeout=0), spool.lock(timeout=0):
            if not _expired(spool, spool.read_state(), now):
                return
            spool.delete()
        report.expired += 1
        feed.record_event(
            spool.subpath,
            EventLog.SeverityChoices.INFO,
            f'live run {spool.subpath}: no final logs came; its live logs are deleted',
        )
        return

    if _prune_caches(spool, now):
        report.caches += 1

    if not imports.inline() and imports.behind(spool, state) and imports.wake(spool):
        report.woken += 1


def _stale(spool: Spool, state: SpoolState, now: float) -> bool:
    """Whether the run is abandoned: not over, with no upload for LIVE_LOGS_STALE_AFTER."""
    return not state.finished and now - spool.last_upload(state) > config.int_setting(
        'LIVE_LOGS_STALE_AFTER'
    )


def _expired(spool: Spool, state: SpoolState, now: float) -> bool:
    """Whether the run's spool goes: over, with no upload for LIVE_LOGS_RETENTION."""
    return state.finished and now - spool.last_upload(state) > config.int_setting(
        'LIVE_LOGS_RETENTION'
    )


def _prune_caches(spool: Spool, now: float) -> bool:
    """Drop the run's pages if unused for LIVE_LOGS_CACHE_TTL; whether they went."""
    for entry in os.scandir(spool.dir):
        if entry.name.startswith(SCRATCH_PREFIXES):
            with suppress(OSError):
                if now - entry.stat().st_mtime > SCRATCH_AGE:
                    if entry.is_dir():
                        shutil.rmtree(entry.path, ignore_errors=True)
                    else:
                        os.unlink(entry.path)
    cached = [
        os.path.join(spool.dir, name)
        for name in ('json', 'html')
        if os.path.isdir(os.path.join(spool.dir, name))
    ]
    if not cached:
        return False
    used = pages.last_used(spool)
    if used is not None and now - used <= config.int_setting('LIVE_LOGS_CACHE_TTL'):
        return False
    with open(os.path.join(spool.dir, pages.PAGES_LOCK), 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        for path in cached:
            shutil.rmtree(path, ignore_errors=True)
    return True


def _drop_dead_links() -> None:
    runs = os.path.join(config.spool_root(), RUNS)
    with suppress(FileNotFoundError):
        for entry in os.scandir(runs):
            if not os.path.exists(entry.path):
                with suppress(FileNotFoundError):
                    os.unlink(entry.path)


def maybe_sweep() -> threading.Thread | None:
    """Start :func:`sweep` in the background, at most every SWEEP_INTERVAL seconds."""
    root = config.spool_root()
    marker = os.path.join(root, SWEPT)
    now = time.time()
    try:
        if now - os.stat(marker).st_mtime < SWEEP_INTERVAL:
            return None
    except FileNotFoundError:
        pass
    if not os.path.isdir(root) or not _sweeping.acquire(blocking=False):
        return None
    try:
        with open(marker, 'a'):
            pass
        os.utime(marker, (now, now))
    except OSError:
        _sweeping.release()
        return None

    def run():
        # A thread of its own: close its database connection when done.
        from django.db import connection  # noqa: PLC0415

        try:
            sweep(now)
        except Exception:
            get_task_or_server_logger().exception('live logs sweep failed')
        finally:
            _sweeping.release()
            connection.close()

    thread = threading.Thread(target=run, name='sweep-live-logs', daemon=True)
    thread.start()
    return thread
