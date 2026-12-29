# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The spool: where Bublik keeps the raw logs of runs in flight.

Each run has a directory at the path a TE log server stores its final logs
at (``TS_NAME/YYYY/MM/DD/CFG[-USER]-HH:MM:SS``, see :func:`run_subpath`),
under ``LIVE_LOGS_DIR``::

    meta_data.json   given at start
    store            JSON: where the run's chunks are kept (bublik.core.live_logs.store)
    chunks           one fixed-size entry per chunk of the log uploaded (CHUNK_ENTRY)
    log/             the chunks, if they are kept here (the local store)
    index            one fixed-size entry per complete record (INDEX_ENTRY)
    nodes            one fixed-size entry per TE node ID (NODE_ENTRY)
    state            JSON: how far the log is scanned, the live import state
    .lock            taken while an upload is processed
    .import.lock     taken while the uploads are imported (bublik.core.live_logs.imports)
    .import-pending  an import of the uploads is queued
    .index/ json/ html/   log pages and what they are made from (bublik.core.live_logs.pages)

``LIVE_LOGS_DIR/.runs/<run id>`` links a run in the database to its directory.

The log itself is kept as chunks, one per upload, gzip-compressed, in the
store ``LIVE_LOGS_STORAGE`` named when the run started: here, or in S3
(:mod:`.store`). The chunk table says which chunks there are and which
bytes of the log each holds; the log is the bytes of its chunks, end to
end, exactly as on the engine host.

An upload appends bytes at the offset the uploader names; any other offset
is refused with the right one, so an uploader that lost track resyncs. A
publisher may also put a chunk in S3 itself and then commit it here
(:meth:`Spool.commit`). Their import (:mod:`.imports`) then indexes the
complete records among the new bytes: each gets an entry with its offset,
length, time, level, log ID, and the node it is filed under. A record with
no log ID is filed, as TE files it, under the innermost node open at its
time, which may be one that has already ended: agents' messages reach the
log after the test's end message.
"""

from __future__ import annotations

import base64
from bisect import bisect_right
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field
import fcntl
import json
import os
import re
import shutil
import struct
import tempfile
import time
from typing import TYPE_CHECKING

from rest_framework import status

from bublik.core.exceptions import ImportrunsError
from bublik.core.live_logs import config, rawlog, store


if TYPE_CHECKING:
    from collections.abc import Iterator


META_DATA = 'meta_data.json'
LOCATION = 'store'
CHUNKS = 'chunks'
INDEX = 'index'
NODES = 'nodes'
STATE = 'state'
LOCK = '.lock'
IMPORT_LOCK = '.import.lock'
RUNS = '.runs'

# log offset, log bytes, stored (compressed) bytes
CHUNK_ENTRY = struct.Struct('>QII')
# offset, length, seconds, microseconds, level, log ID, node filed under
INDEX_ENTRY = struct.Struct('>QIIIHII')
# first and last index entry filed under the node, each plus one (0: none);
# the time of the node's end message (0: not ended)
NODE_ENTRY = struct.Struct('>QQd')

# How many ended nodes are remembered for filing late messages under.
RECENT_ENDED = 32
# How much of the unscanned log is read at once.
SCAN_CHUNK = 16 * 1024**2
# The largest record a scan reads; a bigger one stops the scan for good.
MAX_RECORD = 64 * 1024**2
# TE numbers nodes as it starts them. A node ID further than this above the
# highest one started is taken for garbage and filed under no node: the
# nodes file is indexed by node ID.
NODE_MARGIN = 1 << 16
# How long an upload waits for another one of the same run.
LOCK_TIMEOUT = 10.0
GONE = 'the live run is gone'

SUBPATH_RE = re.compile(r'^[-_:0-9a-zA-Z]+(?:/[-_:0-9a-zA-Z]+){4}$')
# The metas a run's path is made of, as test-environment's
# publish-logs-unpack.sh checks them; a name may be as long as a DNS label.
DATE_RE = re.compile(r'^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[1-2][0-9]|3[0-1])$')
NAME_RE = re.compile(r'^[-_:0-9a-zA-Z]{1,64}$')
# START_TIMESTAMP is ISO 8601; the path keeps its HH:MM:SS.
TIME_RE = re.compile(
    r'^(?:.*T)?(?P<time>([0-1][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9])(?:$|[.+\-Z])'
)


class LiveLogsError(ImportrunsError):
    """A live logs request that cannot be served; ``status_code`` says why."""

    status_code = status.HTTP_400_BAD_REQUEST


class SpoolNotFoundError(LiveLogsError):
    status_code = status.HTTP_404_NOT_FOUND


class OffsetMismatchError(LiveLogsError):
    """The upload's offset is not the log's size; ``offset`` is."""

    status_code = status.HTTP_409_CONFLICT

    def __init__(self, offset: int):
        super().__init__(message=f'the log has {offset} bytes; upload from there')
        self.offset = offset


class ChunkTooLargeError(LiveLogsError):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


class NoRoomError(LiveLogsError):
    """No room in the spool for now: it is full, or the disk is low; try later."""

    status_code = status.HTTP_507_INSUFFICIENT_STORAGE


class RunTooLargeError(LiveLogsError):
    """The run would be over its size cap: no more of it is taken."""

    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


class SpoolBusyError(LiveLogsError):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE


class StoreUnavailableError(SpoolBusyError):
    """The chunk store failed to take or give a chunk, for now: try later."""


class DatabaseBusyError(SpoolBusyError):
    """The database aborted an import of uploads, for now: import them again."""


class NoDirectUploadError(LiveLogsError):
    """The run's chunks cannot be put in its store but through Bublik."""

    status_code = status.HTTP_422_UNPROCESSABLE_ENTITY


class BadChunkError(LiveLogsError):
    """A chunk of the log is missing from the store, or is not what the table says."""

    status_code = status.HTTP_500_INTERNAL_SERVER_ERROR


@dataclass(frozen=True)
class ChunkEntry:
    offset: int
    size: int
    stored: int

    @property
    def end(self) -> int:
        return self.offset + self.size


@dataclass(frozen=True)
class IndexEntry:
    offset: int
    length: int
    sec: int
    usec: int
    level: int
    log_id: int
    node: int

    @property
    def ts(self) -> float:
        return self.sec + self.usec / 1e6

    @property
    def end(self) -> int:
        return self.offset + self.length


@dataclass(frozen=True)
class NodeEntry:
    """Where a node's records lie in the index (positions, inclusive)."""

    first: int
    last: int
    end_ts: float | None


@dataclass
class SpoolState:
    """What a run's ``state`` file holds.

    Only what holds the run's import lock writes it: an upload in the
    background import mode writes only the raw log (see :meth:`Spool.last_upload`).
    """

    subpath: str
    created: float
    # Last append written with the state (inline import), or abort.
    updated: float
    # The log is scanned up to here: the end of the last complete record.
    scanned: int = 0
    # Index entries written.
    records: int = 0
    # The latest record time seen.
    last_ts: float = 0.0
    # Nodes started and not ended: [node, start time], outermost first.
    open: list = field(default_factory=list)
    # Recently ended nodes: [node, start time, end time].
    ended: list = field(default_factory=list)
    # The highest node ID started.
    nodes: int = 0
    scan_error: str | None = None
    # The run in the database and its project, once the feed made it.
    run_id: int | None = None
    project_id: int | None = None
    # pending (no test plan yet), running, failed or done.
    feed: str = 'pending'
    feed_error: str | None = None
    # The live import's state, pickled (bublik.core.live_logs.feed).
    context: str | None = None
    # TRC tags seen before the run was made.
    tags: list | None = None
    # The run is over: its root node ended, or it was aborted.
    finished: bool = False
    aborted: bool = False

    @classmethod
    def from_json(cls, data: dict) -> SpoolState:
        known = {name: data[name] for name in cls.__dataclass_fields__ if name in data}
        return cls(**known)

    def to_json(self) -> dict:
        return asdict(self)

    def ended_at(self, node: int) -> float | None:
        for node_id, _start, end in self.ended:
            if node_id == node:
                return end
        return None

    def node_id_ok(self, node: int) -> bool:
        """Whether ``node`` can be a node ID of the run, as far as it has gone."""
        return 0 < node <= self.nodes + NODE_MARGIN


@dataclass
class ScanResult:
    records: list[rawlog.Record]
    # The scan stopped at its byte limit, with complete records left.
    more: bool = False

    @property
    def mi_records(self) -> list[rawlog.Record]:
        return [record for record in self.records if record.is_mi]


def key_of(subpath: str) -> str:
    """The opaque, URL-safe key uploads name a run's spool by."""
    return base64.urlsafe_b64encode(subpath.encode()).decode().rstrip('=')


def subpath_of(key: str) -> str | None:
    try:
        subpath = base64.urlsafe_b64decode(key + '=' * (-len(key) % 4)).decode()
    except (ValueError, UnicodeDecodeError):
        return None
    return subpath if SUBPATH_RE.fullmatch(subpath) else None


def run_subpath(metas: dict[str, str]) -> str:
    """The run's path: ``TS_NAME/YYYY/MM/DD/CFG[-USER]-HH:MM:SS``, as a log server has it.

    Raises :class:`LiveLogsError` if a meta it is made of is missing or invalid.
    """

    def meta(name: str, pattern: re.Pattern | None = None, *, required: bool = True) -> str:
        value = metas.get(name, '')
        if not value and required:
            msg = f'missing meta {name}'
            raise LiveLogsError(message=msg)
        if value and pattern is not None and not pattern.fullmatch(value):
            msg = f'invalid meta {name}: {value!r}'
            raise LiveLogsError(message=msg)
        return value

    campaign_date = meta('CAMPAIGN_DATE', DATE_RE)
    ts_name = meta('TS_NAME', NAME_RE)
    cfg = meta('CFG', NAME_RE)
    user = meta('USER', NAME_RE, required=False)
    time_match = TIME_RE.match(meta('START_TIMESTAMP'))
    if time_match is None:
        msg = f'unexpected START_TIMESTAMP format: {metas["START_TIMESTAMP"]!r}'
        raise LiveLogsError(message=msg)
    user_part = f'-{user}' if user else ''
    return (
        f'{ts_name}/{campaign_date.replace("-", "/")}/'
        f'{cfg}{user_part}-{time_match.group("time")}'
    )


class Spool:
    """A run's directory in the spool."""

    def __init__(self, subpath: str, root: str | None = None):
        if not SUBPATH_RE.fullmatch(subpath):
            msg = f'not a run path: {subpath!r}'
            raise LiveLogsError(message=msg)
        self.root = root or config.spool_root()
        self.subpath = subpath
        self.dir = os.path.join(self.root, *subpath.split('/'))
        self._location: store.Location | None = None

    def __repr__(self):
        return f'Spool({self.subpath!r})'

    @property
    def key(self) -> str:
        return key_of(self.subpath)

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def exists(self) -> bool:
        return os.path.isfile(self.path(STATE))

    def location(self) -> store.Location:
        """Where the run's chunks are kept: settled when the run started (see :mod:`.store`)."""
        if self._location is None:
            try:
                with open(self.path(LOCATION)) as location_file:
                    self._location = store.Location.loads(location_file.read())
            except FileNotFoundError:
                raise SpoolNotFoundError(message=GONE) from None
        return self._location

    def store_id(self) -> str:
        """The ID the run's chunks are kept under."""
        return self.location().id

    def store(self) -> store.Store:
        """The store the run's chunks are kept in."""
        return store.get_store(self.location().storage)

    @classmethod
    def from_key(cls, key: str) -> Spool | None:
        subpath = subpath_of(key)
        if subpath is None:
            return None
        spool = cls(subpath)
        return spool if spool.exists() else None

    @classmethod
    def from_subpath(cls, subpath: str) -> Spool | None:
        if not SUBPATH_RE.fullmatch(subpath):
            return None
        spool = cls(subpath)
        return spool if spool.exists() else None

    @classmethod
    def for_run(cls, run_id: int) -> Spool | None:
        """The spool linked to a run in the database, if any."""
        root = config.spool_root()
        try:
            target = os.readlink(os.path.join(root, RUNS, str(int(run_id))))
        except (OSError, ValueError):
            return None
        subpath = os.path.normpath(target).removeprefix('..' + os.sep).replace(os.sep, '/')
        spool = cls.from_subpath(subpath)
        if spool is None or spool.read_state().run_id != int(run_id):
            return None
        return spool

    @classmethod
    def all(cls) -> Iterator[Spool]:
        """Every run directory in the spool."""
        root = config.spool_root()
        if not os.path.isdir(root):
            return
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
            if STATE in filenames:
                dirnames.clear()
                subpath = os.path.relpath(dirpath, root).replace(os.sep, '/')
                if SUBPATH_RE.fullmatch(subpath):
                    yield cls(subpath)

    # -- state ---------------------------------------------------------------

    def read_state(self) -> SpoolState:
        with open(self.path(STATE)) as state_file:
            return SpoolState.from_json(json.load(state_file))

    def write_state(self, state: SpoolState) -> None:
        """Replace the state file whole, so a reader never sees half of it."""
        self.commit_state(self.stage_state(state))

    def stage_state(self, state: SpoolState) -> str:
        """Write ``state`` aside, for :meth:`commit_state`; return where.

        What can fail in saving the state fails here, so that it can be done
        before a database transaction the state goes with commits.
        """
        fd, partial = tempfile.mkstemp(dir=self.dir, prefix='.state-')
        try:
            with os.fdopen(fd, 'w') as state_file:
                json.dump(state.to_json(), state_file)
        except BaseException:
            self.discard_state(partial)
            raise
        return partial

    def commit_state(self, staged: str) -> None:
        """Make the state :meth:`stage_state` wrote the run's state."""
        try:
            os.replace(staged, self.path(STATE))
        except BaseException:
            self.discard_state(staged)
            raise

    @staticmethod
    def discard_state(staged: str) -> None:
        with suppress(FileNotFoundError):
            os.unlink(staged)

    def meta_data(self) -> dict:
        with open(self.path(META_DATA)) as meta_file:
            return json.load(meta_file)

    def create(self, meta_data: dict) -> SpoolState:
        """Make the run's directory, or find it made; return its state."""
        if self.exists():
            return self.read_state()
        os.makedirs(self.dir, exist_ok=True)
        with open(self.path(META_DATA), 'w') as meta_file:
            json.dump(meta_data, meta_file)
        for name in (CHUNKS, INDEX, NODES, LOCK, IMPORT_LOCK):
            open(self.path(name), 'ab').close()
        if not os.path.exists(self.path(LOCATION)):
            location = store.Location.new(self.subpath)
            with open(self.path(LOCATION), 'w') as location_file:
                location_file.write(location.dumps())
        now = time.time()
        state = SpoolState(subpath=self.subpath, created=now, updated=now)
        self.write_state(state)
        return state

    def link_run(self, run_id: int) -> None:
        """Make ``.runs/<run id>`` point at this directory."""
        runs = os.path.join(self.root, RUNS)
        os.makedirs(runs, exist_ok=True)
        link = os.path.join(runs, str(run_id))
        target = os.path.relpath(self.dir, runs)
        fd, partial = tempfile.mkstemp(dir=runs, prefix='.link-')
        os.close(fd)
        os.unlink(partial)
        os.symlink(target, partial)
        os.replace(partial, link)

    def delete(self) -> None:
        """Remove the run's chunks, its directory and its link, and empty parents.

        Raises :class:`StoreUnavailableError`, leaving the directory, if
        the store fails to delete the chunks: the sweep tries again.
        """
        with suppress(SpoolNotFoundError, store.StoreError):
            run_store = self.store()
            try:
                run_store.delete(self)
            except Exception as error:
                msg = f'cannot delete the chunks of {self.subpath}: {error}'
                raise StoreUnavailableError(message=msg) from error
        with suppress(FileNotFoundError):
            run_id = self.read_state().run_id
            if run_id is not None:
                with suppress(FileNotFoundError):
                    os.unlink(os.path.join(self.root, RUNS, str(run_id)))
        shutil.rmtree(self.dir, ignore_errors=True)
        parent = os.path.dirname(self.dir)
        while parent != self.root and parent.startswith(self.root + os.sep):
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)

    # -- locking -------------------------------------------------------------

    @contextmanager
    def lock(self, timeout: float | None = None):
        """Hold the run's upload lock: one upload of a run at a time, across processes.

        Raises :class:`SpoolBusyError` if it is not free within ``timeout``,
        and :class:`SpoolNotFoundError` if the run's directory is deleted
        (which is done holding both locks).
        """
        with self._flock(LOCK, timeout, 'another upload of this run is being processed'):
            yield

    @contextmanager
    def import_lock(self, timeout: float | None = None):
        """Hold the run's import lock: one import of a run's uploads at a time.

        Whoever writes the state holds it: an import, an abort, the sweep.
        Whoever needs both locks takes this one first; an upload in the
        background import mode takes only the upload lock, so it never
        waits for an import. Raises as :meth:`lock` does.
        """
        if not os.path.exists(self.path(IMPORT_LOCK)) and self.exists():
            # A spool made before there was an import lock.
            with suppress(FileNotFoundError):
                open(self.path(IMPORT_LOCK), 'ab').close()
        with self._flock(IMPORT_LOCK, timeout, 'the uploads of this run are being imported'):
            yield

    @contextmanager
    def _flock(self, name: str, timeout: float | None, busy: str):
        try:
            # Made with the directory: opening it never makes it again in
            # a directory being deleted.
            lock_file = open(self.path(name), 'rb')  # noqa: SIM115
        except FileNotFoundError:
            raise SpoolNotFoundError(message=GONE) from None
        with lock_file:
            deadline = time.monotonic() + (LOCK_TIMEOUT if timeout is None else timeout)
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise SpoolBusyError(message=busy) from None
                    time.sleep(0.05)
            try:
                if not self.exists():
                    raise SpoolNotFoundError(message=GONE)
                yield
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    # -- the raw log ---------------------------------------------------------

    def chunks(self) -> list[ChunkEntry]:
        """The chunk table: the log's chunks, in order."""
        try:
            with open(self.path(CHUNKS), 'rb') as table:
                data = table.read()
        except FileNotFoundError:
            return []
        usable = len(data) - len(data) % CHUNK_ENTRY.size
        return [ChunkEntry(*fields) for fields in CHUNK_ENTRY.iter_unpack(data[:usable])]

    def raw_size(self) -> int:
        chunks = self.chunks()
        return chunks[-1].end if chunks else 0

    def last_upload(self, state: SpoolState) -> float:
        """When the run last had an upload (or an abort).

        The chunk table's time, or the state's if it has no chunks.
        """
        try:
            appended = os.stat(self.path(CHUNKS)).st_mtime
        except FileNotFoundError:
            appended = 0.0
        return max(state.updated, appended)

    def _index_bytes(self) -> int:
        """Bytes the run's index and its pages' index take on the spool's disk."""
        total = 0
        for name in (INDEX, NODES):
            with suppress(FileNotFoundError):
                total += _disk_bytes(os.stat(self.path(name)))
        with suppress(OSError):
            for entry in os.scandir(os.path.join(self.dir, '.index')):
                with suppress(OSError):
                    total += _disk_bytes(entry.stat())
        return total

    def disk_size(self) -> int:
        """Bytes the run takes on the spool's disk: its chunks if kept here, its index."""
        try:
            chunks = self.store().disk_bytes(self)
        except (SpoolNotFoundError, store.StoreError):
            chunks = 0
        return chunks + self._index_bytes()

    def size(self) -> int:
        """Bytes the run takes in all: its chunks as stored, wherever kept, and its index."""
        return sum(chunk.stored for chunk in self.chunks()) + self._index_bytes()

    def _check_append(self, offset: int, size: int, stored: int) -> int:
        """Check that ``size`` log bytes can go at ``offset``; return the log's size."""
        current = self.raw_size()
        if offset != current:
            raise OffsetMismatchError(current)
        if size:
            check_room(self, current + size, stored)
        return current

    def _add_chunk(self, offset: int, size: int, stored: int) -> None:
        with open(self.path(CHUNKS), 'ab') as table:
            table.write(CHUNK_ENTRY.pack(offset, size, stored))

    def append(self, offset: int, data: bytes, stored: bytes | None = None) -> int:
        """Append ``data`` at ``offset``, which must be the log's size; return the new size.

        ``stored``, if given, is ``data`` gzip-compressed, as it was
        uploaded. Call with the lock held. Raises :class:`OffsetMismatchError`
        with the right offset if ``offset`` is not the size, the errors of
        :func:`check_room` if there is no room for the bytes, and
        :class:`StoreUnavailableError` if the store fails.
        """
        if stored is None and data:
            stored = store.compress(data)
        size = self._check_append(offset, len(data), len(stored or b''))
        if not data:
            return size
        if size == 0:
            try:
                rawlog.check_header(data)
            except rawlog.RawLogError as error:
                raise LiveLogsError(message=str(error)) from None
        try:
            self.store().put(self, offset, stored)
        except Exception as error:
            msg = f'cannot keep the upload: {error}'
            raise StoreUnavailableError(message=msg) from error
        self._add_chunk(offset, len(data), len(stored))
        return size + len(data)

    def upload_url(self, offset: int, size: int) -> store.UploadUrl:
        """Where to put the chunk of ``size`` log bytes at ``offset`` in the store oneself.

        Call with the lock held. Raises as :meth:`append` does, and
        :class:`LiveLogsError` if the store takes no uploads but through Bublik.
        """
        self._check_append(offset, size, 0)
        try:
            url = self.store().upload_url(self, offset)
        except store.StoreError as error:
            raise LiveLogsError(message=str(error)) from None
        except Exception as error:
            msg = f'cannot sign the upload: {error}'
            raise StoreUnavailableError(message=msg) from error
        if url is None:
            msg = 'this run takes its log only through Bublik: PUT it to the run'
            raise NoDirectUploadError(message=msg)
        return url

    def commit(self, offset: int, size: int, stored: int) -> int:
        """Add the chunk a publisher put in the store itself; return the new size.

        The chunk holds ``size`` log bytes at ``offset``, compressed to
        ``stored`` bytes. Call with the lock held. Raises as :meth:`append`
        does, and :class:`LiveLogsError` if the store has no such chunk.
        """
        if size <= 0 or stored <= 0:
            msg = 'a chunk has its size and stored size, both above 0'
            raise LiveLogsError(message=msg)
        current = self._check_append(offset, size, stored)
        try:
            found = self.store().stored_size(self, offset)
        except Exception as error:
            msg = f'cannot look the chunk up: {error}'
            raise StoreUnavailableError(message=msg) from error
        if found != stored:
            what = 'no chunk' if found is None else f'a chunk of {found} bytes'
            msg = f'the store has {what} at offset {offset}, not one of {stored} bytes'
            raise LiveLogsError(message=msg)
        if current == 0:
            entry = ChunkEntry(offset, size, stored)
            try:
                rawlog.check_header(self._chunk_data(entry))
            except rawlog.RawLogError as error:
                raise LiveLogsError(message=str(error)) from None
        self._add_chunk(offset, size, stored)
        return current + size

    def _chunk_data(self, entry: ChunkEntry) -> bytes:
        """The log bytes of a chunk.

        Raises :class:`BadChunkError` if it is missing or bad, and
        :class:`StoreUnavailableError` if the store fails to say.
        """
        key = (self.subpath, self.store_id(), entry.offset)
        data = store.chunk_cache.get(key)
        if data is not None:
            return data
        try:
            data = store.decompress(self.store().get(self, entry.offset))
        except store.StoreError as error:
            raise BadChunkError(message=str(error)) from None
        except FileNotFoundError:
            raise
        except Exception as error:
            msg = f'cannot read the log: {error}'
            raise StoreUnavailableError(message=msg) from error
        if len(data) != entry.size:
            msg = (
                f'the chunk at offset {entry.offset} has {len(data)} bytes of log, '
                f'not {entry.size}'
            )
            raise BadChunkError(message=msg)
        store.chunk_cache.put(key, data)
        return data

    def read_raw(
        self, offset: int, length: int, chunks: list[ChunkEntry] | None = None
    ) -> bytes:
        """The log's bytes from ``offset``, ``length`` of them, or fewer at its end."""
        if chunks is None:
            chunks = self.chunks()
        out = bytearray()
        stop = offset + length
        at = bisect_right([chunk.offset for chunk in chunks], offset) - 1
        position = offset
        for chunk in chunks[max(at, 0) :]:
            if chunk.offset >= stop:
                break
            if chunk.end <= position:
                continue
            data = self._chunk_data(chunk)
            out += data[max(position - chunk.offset, 0) : stop - chunk.offset]
            position = chunk.end
        return bytes(out)

    def copy_raw(
        self, out, start: int, stop: int, chunks: list[ChunkEntry] | None = None
    ) -> int:
        """Write the log's bytes from ``start`` to ``stop`` to ``out``; return how many."""
        if chunks is None:
            chunks = self.chunks()
        written = 0
        position = start
        while position < stop:
            data = self.read_raw(position, min(stop - position, SCAN_CHUNK), chunks)
            if not data:
                break
            out.write(data)
            written += len(data)
            position += len(data)
        return written

    # -- scanning and the index ------------------------------------------------

    def scan(self, state: SpoolState, limit: int | None = None) -> ScanResult:
        """Index the complete records appended since the last scan; update ``state``.

        With ``limit``, stop once about that many bytes are scanned (a whole
        read more at most), and say whether there is more. Call with the
        import lock held, then save ``state``. An index entry written by a
        scan whose state was never saved is written again.
        """
        if state.scan_error:
            return ScanResult(records=[])
        chunks = self.chunks()
        size = chunks[-1].end if chunks else 0
        found = []
        base = min(SCAN_CHUNK, max(limit, 1)) if limit else SCAN_CHUNK
        chunk = base
        more = False
        if state.scanned == 0 and size > 0:
            state.scanned = 1
        stop = state.scanned + limit if limit else None
        while state.scanned < size:
            if stop is not None and state.scanned >= stop:
                more = True
                break
            try:
                buf = self.read_raw(state.scanned, chunk, chunks)
            except BadChunkError as error:
                state.scan_error = error.message
                break
            try:
                records, consumed = rawlog.scan(buf, 0, state.scanned)
            except rawlog.RawLogError as error:
                state.scan_error = str(error)
                break
            if not records:
                if len(buf) < chunk:
                    # The record is not all here yet.
                    break
                if chunk >= MAX_RECORD:
                    state.scan_error = (
                        f'the record at offset {state.scanned} is over {MAX_RECORD} bytes'
                    )
                    break
                # A record bigger than a chunk: read more of it.
                chunk = min(chunk * 4, MAX_RECORD)
                continue
            chunk = base
            self._index(state, records)
            found.extend(records)
            state.scanned += consumed
        return ScanResult(records=found, more=more)

    def _index(self, state: SpoolState, records: list[rawlog.Record]) -> None:
        entries = bytearray()
        # node: [first, last, end time], as in the nodes file
        spans: dict[int, list] = {}

        def span_of(node):
            if node not in spans:
                entry = self.node(node)
                spans[node] = (
                    [entry.first, entry.last if entry.last >= 0 else None, entry.end_ts or 0.0]
                    if entry
                    else [None, None, 0.0]
                )
            return spans[node]

        position = state.records
        for record in records:
            node = 0
            control = _control_message(record)
            if control is not None and not state.node_id_ok(control[1]):
                control = None
            if control is not None:
                kind, control_node = control
                span = span_of(control_node)
                if kind == 'test_start':
                    state.open.append([control_node, record.ts])
                    state.nodes = max(state.nodes, control_node)
                    if span[0] is None:
                        span[0] = position
                else:
                    start = next((s for n, s in state.open if n == control_node), record.ts)
                    state.open = [entry for entry in state.open if entry[0] != control_node]
                    state.ended.append([control_node, start, record.ts])
                    del state.ended[:-RECENT_ENDED]
                    span[2] = record.ts
            elif not (record.is_mi and record.entity == rawlog.TESTER):
                node = _file_under(state, record)
            entries += INDEX_ENTRY.pack(
                record.offset,
                record.length,
                record.sec,
                record.usec,
                record.level,
                record.log_id,
                node,
            )
            if node:
                span = span_of(node)
                if span[0] is None:
                    span[0] = position
                span[1] = position
            state.last_ts = max(state.last_ts, record.ts)
            position += 1

        with open(self.path(INDEX), 'r+b') as index:
            index.truncate(state.records * INDEX_ENTRY.size)
            index.seek(state.records * INDEX_ENTRY.size)
            index.write(entries)
        with open(self.path(NODES), 'r+b') as table:
            for node, (first, last, end) in sorted(spans.items()):
                table.seek(node * NODE_ENTRY.size)
                table.write(
                    NODE_ENTRY.pack(
                        0 if first is None else first + 1,
                        0 if last is None else last + 1,
                        end,
                    ),
                )
        state.records = position

    def index_entries(self, start: int, stop: int) -> list[IndexEntry]:
        """Index entries at positions ``start`` to ``stop - 1``."""
        if stop <= start:
            return []
        with open(self.path(INDEX), 'rb') as index:
            index.seek(start * INDEX_ENTRY.size)
            data = index.read((stop - start) * INDEX_ENTRY.size)
        usable = len(data) - len(data) % INDEX_ENTRY.size
        return [IndexEntry(*fields) for fields in INDEX_ENTRY.iter_unpack(data[:usable])]

    def node(self, node: int) -> NodeEntry | None:
        """Where the node's records are; ``None`` if none is indexed and it has not ended."""
        if node < 0:
            return None
        try:
            with open(self.path(NODES), 'rb') as table:
                table.seek(node * NODE_ENTRY.size)
                data = table.read(NODE_ENTRY.size)
        except FileNotFoundError:
            return None
        if len(data) < NODE_ENTRY.size:
            return None
        first, last, end = NODE_ENTRY.unpack(data)
        if not first and not end:
            return None
        return NodeEntry(
            first=first - 1 if first else 0,
            last=last - 1 if last else -1,
            end_ts=end or None,
        )

    def start_record(self, node: int) -> tuple[bytes, int] | None:
        """The raw record of a node's start message, and the ID of the node it runs in.

        ``None`` if the node's first indexed record is not its start: no
        start scanned yet, or a record with its log ID came before it.
        """
        entry = self.node(node)
        entries = self.index_entries(entry.first, entry.first + 1) if entry else []
        if not entries:
            return None
        data = self.read_raw(entries[0].offset, entries[0].length)
        try:
            records, _consumed = rawlog.scan(data, 0, entries[0].offset)
        except rawlog.RawLogError:
            return None
        if not records or _control_message(records[0]) != ('test_start', node):
            return None
        parent = records[0].mi_message()['msg'].get('parent')
        if not isinstance(parent, int) or isinstance(parent, bool):
            parent = 0
        return data, parent


def _control_message(record: rawlog.Record) -> tuple[str, int] | None:
    """``('test_start' | 'test_end', node)`` for the Tester's test start and end messages."""
    if not (record.is_mi and record.entity == rawlog.TESTER and record.user == rawlog.CONTROL):
        return None
    message = record.mi_message() or {}
    body = message.get('msg')
    if message.get('type') not in ('test_start', 'test_end') or not isinstance(body, dict):
        return None
    node = body.get('id')
    if not isinstance(node, int) or isinstance(node, bool) or node <= 0:
        return None
    return message['type'], node


def _file_under(state: SpoolState, record: rawlog.Record) -> int:
    """The node a record is filed under: its own, or the innermost open at its time.

    A record whose log ID cannot be a node's is filed under none.
    """
    if record.log_id != rawlog.NO_TEST:
        return record.log_id if state.node_id_ok(record.log_id) else 0
    ts = record.ts
    best, best_start = 0, None
    for node, start in state.open:
        if start <= ts and (best_start is None or start >= best_start):
            best, best_start = node, start
    for node, start, end in state.ended:
        if start <= ts < end and (best_start is None or start > best_start):
            best, best_start = node, start
    return best


def _disk_bytes(stat: os.stat_result) -> int:
    """The bytes a file takes on disk: the holes of a sparse file take none."""
    return min(stat.st_size, stat.st_blocks * 512)


def total_size() -> int:
    """Bytes all live runs take, as :meth:`Spool.size` counts them."""
    return sum(spool.size() for spool in Spool.all())


def check_room(spool: Spool, size_after: int, incoming: int) -> None:
    """Refuse a chunk that would break a cap or the free-disk floor.

    ``size_after`` is the log's size with the chunk, ``incoming`` the bytes
    the chunk takes stored. Raises :class:`RunTooLargeError` past the run's
    cap, for good, and :class:`NoRoomError` past the cap of all runs or the
    floor, for now. The floor counts the chunk only if it is kept on the
    spool's disk.
    """
    max_run = config.int_setting('LIVE_LOGS_MAX_RUN_SIZE')
    if max_run and size_after > max_run:
        msg = f'the run would have {size_after} bytes, over its {max_run} byte cap'
        raise RunTooLargeError(message=msg)
    max_total = config.int_setting('LIVE_LOGS_MAX_TOTAL_SIZE')
    if max_total and total_size() + incoming > max_total:
        msg = f'the live logs spool is full (cap {max_total} bytes)'
        raise NoRoomError(message=msg)
    min_free = config.int_setting('LIVE_LOGS_MIN_FREE')
    on_disk = incoming if spool.store().on_disk else 0
    if min_free and shutil.disk_usage(spool.dir).free - on_disk < min_free:
        msg = f'less than {min_free} bytes would be left free on the spool disk'
        raise NoRoomError(message=msg)
