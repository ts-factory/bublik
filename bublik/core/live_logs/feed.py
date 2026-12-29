# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Results of a live run, from the Tester's messages in its uploaded log.

The Tester logs the execution plan, the TRC tags and every test's start and
end as MI messages; tests log their artifacts the same way. These are the
events TE's live listener sends to ``importruns/init|feed|finish``, so they
are fed to the same live import (:class:`LiveLogContext`), by the import of
the uploads (:mod:`.imports`): the plan starts the run in the database, each
start and end adds a result, artifacts land on their results, and the end of
the root node finishes the run.

The live import's state is kept in the spool's state file, saved with the
offset the log is scanned to, rather than in the cache.

A failed feed never fails an upload or its import: the run's results stop
updating, an import event says why, and the logs stay readable. The final
import repairs the results.
"""

from __future__ import annotations

import base64
from datetime import timedelta
import pickle
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from bublik.core.exceptions import get_safe_error_message
from bublik.core.hash_system import query_cache_disabled
from bublik.core.importruns import ImportMode
from bublik.core.importruns.live.context import LiveLogContext, LiveLogError
from bublik.core.live_logs import config, rawlog
from bublik.core.live_logs.spool import DatabaseBusyError
from bublik.core.logging import get_task_or_server_logger
from bublik.core.run.objects import (
    add_obtained_result,
    add_tags,
    remembered_objects,
    set_run_status,
)
from bublik.core.run.plan import advance_plan, drop_plan, save_plan
from bublik.core.utils import create_event, create_import_job, get_import_job_task
from bublik.data.models import EventLog, TestIterationResult


if TYPE_CHECKING:
    from bublik.core.live_logs.spool import ScanResult, Spool, SpoolState


FEED_PENDING = 'pending'
FEED_RUNNING = 'running'
FEED_FAILED = 'failed'
FEED_DONE = 'done'

ARTIFACT = b'Artifact'
# A session has no name in TE's messages; imports call it this.
SESSION_NAME = 'session'


def load_context(state: SpoolState) -> LiveLogContext | None:
    if not state.context:
        return None
    context = pickle.loads(base64.b64decode(state.context))
    context.deserialize()
    return context


def dump_context(context: LiveLogContext, *, keep: bool = True) -> str:
    """The live import's state, for the spool's state file.

    Unless ``keep``, ``context`` is left deflated, as no use: inflating it
    again costs queries.
    """
    context.serialize()
    try:
        return base64.b64encode(pickle.dumps(context)).decode()
    finally:
        if keep:
            context.deserialize()


def _name_sessions(plan_item: dict) -> dict:
    """The plan with nameless sessions named as their start messages will be."""
    item = dict(plan_item)
    if item.get('type') == 'session' and not item.get('name'):
        item['name'] = SESSION_NAME
    for key in ('prologue', 'epilogue', 'keepalive'):
        if isinstance(item.get(key), dict):
            item[key] = _name_sessions(item[key])
    if isinstance(item.get('children'), list):
        item['children'] = [_name_sessions(child) for child in item['children']]
    return item


def _event(kind: str, message: dict, record: rawlog.Record) -> dict:
    event = {**(message.get('msg') or {}), 'type': kind, 'ts': record.ts}
    if event.get('node_type') == 'session' and not event.get('name'):
        event['name'] = SESSION_NAME
    return event


def _tags(tags: list) -> dict:
    return {
        tag['name']: tag.get('value') for tag in tags if isinstance(tag, dict) and 'name' in tag
    }


class Feed:
    """Feeding one import pass's records to the live import of a run."""

    def __init__(self, spool: Spool, state: SpoolState, shared: dict):
        self.spool = spool
        self.state = state
        self.context = load_context(state)
        self.run_id = state.run_id
        # The objects shared by results looked up so far (remembered_objects())
        self.shared = shared
        # Packages and sessions started by plan ID, and the highest plan ID
        # started, in this pass: the run's plan is advanced once with them.
        self.plan_groups: dict[int, int] = {}
        self.last_plan_id = -1

    def handle(self, record: rawlog.Record) -> None:
        if not record.is_mi:
            return
        message = record.mi_message()
        if message is None:
            return
        kind = message.get('type')
        if record.entity != rawlog.TESTER:
            if record.user == ARTIFACT and self.context is not None:
                self.artifact(record)
            return
        if kind == 'test_plan':
            self.start_run(message.get('plan'), record)
        elif kind == 'trc_tags':
            tags = message.get('tags') or []
            if self.context is None:
                self.state.tags = tags
            else:
                add_tags(self.context.run, _tags(tags))
        elif kind in ('test_start', 'test_end'):
            if self.context is None:
                msg = f'{kind} before the execution plan'
                raise ValueError(msg)
            event = _event(kind, message, record)
            self.context.feed([event])
            if kind == 'test_start':
                self.started(event)
            if kind == 'test_end' and not self.context.executing_something():
                self.context.finish({'ts': record.ts})
                self.state.feed = FEED_DONE

    def start_run(self, plan, record: rawlog.Record) -> None:
        if self.context is not None or self.state.run_id is not None:
            msg = 'a second execution plan'
            raise ValueError(msg)
        if not isinstance(plan, dict):
            msg = 'the execution plan is not an object'
            raise ValueError(msg)
        plan = _name_sessions(plan)
        self.context = LiveLogContext(
            {
                'meta_data': self.spool.meta_data(),
                'plan': plan,
                'tags': self.state.tags,
                'interval': config.int_setting('LIVE_LOGS_INTERVAL'),
                'ts': record.ts,
            },
        )
        self.run_id = self.context.run.id
        save_plan(self.context.run, plan)
        self.state.tags = None
        self.state.feed = FEED_RUNNING

    def started(self, event: dict) -> None:
        """Note how far a test, package or session that has just started
        takes the run through its plan."""
        top = self.context.test_stack[-1] if self.context.test_stack else None
        if top is None or top.plan_id != event.get('plan_id'):
            return
        self.last_plan_id = max(self.last_plan_id, top.plan_id)
        if event.get('node_type') in ('pkg', 'session'):
            self.plan_groups[top.plan_id] = top.result.id

    def artifact(self, record: rawlog.Record) -> None:
        """Attach an artifact to its test's result; one that cannot be is skipped."""
        if self.context.node_conv.get_result_id(record.log_id) is None:
            return
        event = {
            'type': 'artifact',
            'test_id': record.log_id,
            'body': b''.join(record.fields[3:]).decode(),
        }
        try:
            with transaction.atomic():
                self.context.feed([event])
        except Exception as error:
            if is_passing(error):
                raise
            # Those made for the artifact are gone with it.
            self.shared.clear()
            get_task_or_server_logger().warning(
                f'live run {self.run_id}: artifact skipped: {get_safe_error_message(error)}',
            )


def feed(spool: Spool, state: SpoolState, scan: ScanResult) -> None:
    """Feed the records of one import pass to the run's live import; save ``state``.

    The state is saved with the import's transaction: written before it
    commits and put in place right after, so that records fed are not fed
    again for want of a saved state. A run its final import has taken over
    is fed no more.

    Call with the run's import lock held. A failed feed does not raise: it
    is recorded in ``state`` and as an import event, and nothing it did is
    kept. Raises :class:`OSError` if the state cannot be saved, and
    :class:`.DatabaseBusyError` if the database dropped the import for no
    fault of its own; nothing is fed then, and it is to be done again.
    """
    records = scan.mi_records
    if state.feed in (FEED_FAILED, FEED_DONE) or state.aborted or not records:
        spool.write_state(state)
        return
    linked = state.run_id
    finished = state.finished
    staged = None
    try:
        # django-cachalot costs an import more than it saves: each write drops
        # what it keeps of the table. It is still told of the writes.
        with query_cache_disabled(), transaction.atomic():
            if linked is None or _lock_live_run(linked):
                _feed(spool, state, records)
            if state.feed == FEED_DONE:
                state.finished = True
            try:
                if state.run_id is not None and state.run_id != linked:
                    # Linked before the run is committed, so that the run is
                    # never seen without it (livelog_check_run_timeout).
                    spool.link_run(state.run_id)
                staged = spool.stage_state(state)
            except OSError as error:
                raise _StateNotSavedError from error
    except _StateNotSavedError as error:
        raise error.__cause__ from None
    except Exception as error:
        if staged is not None:
            spool.discard_state(staged)
        if is_passing(error):
            # Nothing is saved: the records are fed again, from the same place.
            msg = f'the database aborted the import: {get_safe_error_message(error)}'
            raise DatabaseBusyError(message=msg) from error
        message = error_message(error)
        get_task_or_server_logger().exception(f'live run {spool.subpath}: feed failed')
        state.feed = FEED_FAILED
        state.feed_error = message
        state.context = None
        state.run_id = linked
        state.finished = finished
        record_event(
            spool.subpath,
            EventLog.SeverityChoices.ERR,
            f'live run {spool.subpath}: results stop updating until the final import -- '
            f'Error: {message}',
        )
        spool.write_state(state)
        return
    spool.commit_state(staged)


class _StateNotSavedError(Exception):
    pass


def _lock_live_run(run_id: int) -> bool:
    """Lock the run till the transaction ends; whether it is still live.

    It is not once its final import has taken it over (or it is deleted).
    """
    run = TestIterationResult.objects.select_for_update().filter(id=run_id).first()
    return run is not None and run.import_mode == ImportMode.LIVE


def _feed(spool: Spool, state: SpoolState, records: list[rawlog.Record]) -> None:
    with remembered_objects() as shared:
        work = Feed(spool, state, shared)
        for record in records:
            work.handle(record)
            if state.feed == FEED_DONE:
                break
    state.run_id = work.run_id
    done = state.feed == FEED_DONE
    if work.run_id is not None:
        if done:
            drop_plan(work.run_id)
        elif work.last_plan_id >= 0:
            advance_plan(work.run_id, work.plan_groups, work.last_plan_id)
    if work.context is not None:
        state.project_id = work.context.project.id
    # The context is done with: it is not inflated again.
    going = work.context is not None and not done
    state.context = dump_context(work.context, keep=False) if going else None


def is_passing(error: Exception) -> bool:
    """Whether the same records may well be fed next time: the database
    was gone, or broke a deadlock of two imports at the cost of this one."""
    # The tasks module imports the whole of Bublik's import code.
    from bublik.interfaces.celery import tasks  # noqa: PLC0415

    return tasks.is_transaction_conflict(error) or tasks.is_database_connection_lost(error)


def error_message(error: Exception) -> str:
    """What to tell about a failed feed; the live import's errors say it themselves."""
    if isinstance(error, LiveLogError):
        return str(error.data.get('message'))
    if isinstance(error, ValueError) and not getattr(error, 'message', None):
        return str(error)
    return get_safe_error_message(error)


def interrupt(state: SpoolState) -> None:
    """The run will not go on: close its open results as lost and mark it INTERRUPTED.

    As the live import does after a fatal error. A run whose feed failed has
    no live import state any more; its open results are closed the same way.
    """
    if state.run_id is None or state.feed == FEED_DONE:
        return
    with transaction.atomic():
        if not _lock_live_run(state.run_id):
            # Its final import has taken it over: it is not the spool's to close.
            return
        context = load_context(state)
        if context is not None:
            context.fatal_error()
        else:
            interrupt_run(state.run_id)
        # The run has ended: what it had yet to run never will.
        drop_plan(state.run_id)
    state.context = None
    if state.feed != FEED_FAILED:
        state.feed = FEED_DONE


def abort(spool: Spool, state: SpoolState) -> None:
    """The run will not go on: interrupt it, unless it is over; mark it over in ``state``.

    Never raises. If its live import state cannot close the run, it is
    closed from the database alone; if that fails too, it is left as it is
    and its feed marked failed. It is over for the spool all the same.
    """
    if not state.finished:
        try:
            interrupt(state)
        except Exception as error:
            get_task_or_server_logger().exception(
                f'live run {spool.subpath}: failed to interrupt',
            )
            state.feed = FEED_FAILED
            state.feed_error = error_message(error)
            state.context = None
            try:
                interrupt(state)
            except Exception:
                get_task_or_server_logger().exception(
                    f'live run {spool.subpath}: failed to interrupt from the database',
                )
    state.aborted = True
    state.finished = True


def interrupt_run(run_id: int) -> None:
    """Close the open results of a run, latest first, as lost; mark it INTERRUPTED."""
    run = TestIterationResult.objects.filter(id=run_id, test_run__isnull=True).first()
    if run is None or run.finish is not None:
        return
    open_results = list(
        TestIterationResult.objects.filter(test_run=run, finish__isnull=True).order_by('start'),
    )
    last = max([result.start for result in open_results] + [run.start])
    for result in reversed(open_results):
        last += timedelta(microseconds=1)
        result.finish = last
        result.save()
        add_obtained_result(result, 'LOST')
    run.finish = last + timedelta(microseconds=1)
    run.save()
    set_run_status(run, 'RUN_STATUS_INTERRUPTED')


def record_event(subpath: str, severity, msg: str) -> None:
    """An import event about a live run, shown with the other import events."""
    job = create_import_job(f'live:{subpath}')
    create_event(
        facility=EventLog.FacilityChoices.IMPORTRUNS,
        severity=severity,
        msg=msg,
        job_task_execution=get_import_job_task(job.id),
    )
    job.finished_at = timezone.now()
    job.save()
