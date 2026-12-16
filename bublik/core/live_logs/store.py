# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Where the bytes of a live run's raw log are kept: the chunk stores.

A run's log is kept as chunks, one per upload, each gzip-compressed and
never changed once written. A chunk is named by the run and the log offset
it starts at; which chunks a run has, and the log bytes each holds, is in
the run's chunk table in the spool (:class:`.spool.Spool`), the only place
that says how far the log goes.

The only store so far, ``local`` (:class:`LocalStore`), keeps them as files
in the run's directory under ``LIVE_LOGS_DIR``, ``log/<offset>.gz``. A store
only puts, gets and deletes whole chunks: nothing in it is appended to,
renamed or locked, which any object storage does.

Where a run's chunks go is settled when its directory is made, and kept in
it (:class:`Location`): the store, and a random ID, which keeps the chunks
of a run whose directory was deleted and made again from mixing with the
new run's.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict, dataclass
import gzip
import json
import os
import secrets
import shutil
import threading
from typing import TYPE_CHECKING
import zlib

from bublik.core.live_logs import config


if TYPE_CHECKING:
    from bublik.core.live_logs.spool import Spool


LOCAL_DIR = 'log'
SUFFIX = '.gz'
STORAGES = ('local',)


class StoreError(Exception):
    """A chunk is not in the store, or is not gzip.

    The store's own failures (it is down, it refuses) are raised as they
    are: they may pass, and a chunk that is not there will not come.
    """


@dataclass(frozen=True)
class Location:
    """Where a run's chunks are: the store, and the run's ID in it."""

    storage: str
    id: str

    @classmethod
    def new(cls) -> Location:
        """Where the chunks of a run starting now go."""
        return cls(STORAGES[0], secrets.token_hex(8))

    def dumps(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def loads(cls, text: str) -> Location:
        """The location :meth:`dumps` wrote; :class:`StoreError` if it is not one."""
        try:
            location = cls(**json.loads(text))
        except (TypeError, ValueError) as error:
            msg = f'not a chunk location: {error}'
            raise StoreError(msg) from None
        if location.storage not in STORAGES:
            msg = f'not a chunk store: {location.storage!r}'
            raise StoreError(msg)
        return location


def chunk_name(offset: int) -> str:
    return f'{offset:016x}{SUFFIX}'


def compress(data: bytes) -> bytes:
    """A chunk's stored bytes: fast gzip, as a publisher's are."""
    return gzip.compress(data, compresslevel=1, mtime=0)


def decompress(stored: bytes) -> bytes:
    """A chunk's log bytes from its stored ones: every gzip member, in order."""
    out = bytearray()
    rest = stored
    while rest:
        decompressor = zlib.decompressobj(wbits=31)
        try:
            out += decompressor.decompress(rest)
            out += decompressor.flush()
        except zlib.error as error:
            msg = f'a stored chunk is not gzip: {error}'
            raise StoreError(msg) from None
        if not decompressor.eof:
            msg = 'a stored chunk is cut short'
            raise StoreError(msg)
        rest = decompressor.unused_data
    return bytes(out)


class Store:
    """Chunks of the runs' logs; see the module's description."""

    name = ''
    # Whether the chunks are kept on the spool's disk.
    on_disk = False

    def put(self, spool: Spool, offset: int, stored: bytes) -> None:
        raise NotImplementedError

    def get(self, spool: Spool, offset: int) -> bytes:
        """The stored (gzip) bytes of the chunk at ``offset``; :class:`StoreError` if none."""
        raise NotImplementedError

    def stored_size(self, spool: Spool, offset: int) -> int | None:
        """The stored size of the chunk at ``offset``; ``None`` if there is none."""
        raise NotImplementedError

    def delete(self, spool: Spool) -> None:
        """Delete every chunk of the run."""
        raise NotImplementedError

    def disk_bytes(self, spool: Spool) -> int:
        """Bytes the run's chunks take on the spool's disk."""
        return 0


class LocalStore(Store):
    """Chunks as files in the run's directory: ``log/<offset>.gz``."""

    name = 'local'
    on_disk = True

    @staticmethod
    def _path(spool: Spool, offset: int) -> str:
        return os.path.join(spool.dir, LOCAL_DIR, chunk_name(offset))

    def put(self, spool: Spool, offset: int, stored: bytes) -> None:
        path = self._path(spool, offset)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        partial = f'{path}.part'
        with open(partial, 'wb') as out:
            out.write(stored)
        os.replace(partial, path)

    def get(self, spool: Spool, offset: int) -> bytes:
        try:
            with open(self._path(spool, offset), 'rb') as chunk:
                return chunk.read()
        except FileNotFoundError:
            msg = f'no chunk at offset {offset} of {spool.subpath}'
            raise StoreError(msg) from None

    def stored_size(self, spool: Spool, offset: int) -> int | None:
        try:
            return os.path.getsize(self._path(spool, offset))
        except FileNotFoundError:
            return None

    def delete(self, spool: Spool) -> None:
        shutil.rmtree(os.path.join(spool.dir, LOCAL_DIR), ignore_errors=True)

    def disk_bytes(self, spool: Spool) -> int:
        total = 0
        with suppress(OSError):
            for entry in os.scandir(os.path.join(spool.dir, LOCAL_DIR)):
                with suppress(OSError):
                    stat = entry.stat()
                    total += min(stat.st_size, stat.st_blocks * 512)
        return total


_stores: dict[str, Store] = {}


def get_store(name: str) -> Store:
    """The store ``name`` names; a run's own is :meth:`.spool.Spool.store`."""
    if name not in _stores:
        _stores[name] = LocalStore()
    return _stores[name]


class ChunkCache:
    """The decompressed chunks a process has read lately, up to a byte budget.

    Chunks never change once written, and a run made again gets a new store
    ID, so an entry never goes stale.
    """

    def __init__(self):
        self._entries: OrderedDict[tuple, bytes] = OrderedDict()
        self._size = 0
        self._lock = threading.Lock()

    def get(self, key: tuple) -> bytes | None:
        with self._lock:
            data = self._entries.get(key)
            if data is not None:
                self._entries.move_to_end(key)
            return data

    def put(self, key: tuple, data: bytes) -> None:
        budget = config.int_setting('LIVE_LOGS_CHUNK_CACHE')
        if len(data) > budget:
            return
        with self._lock:
            if key in self._entries:
                return
            self._entries[key] = data
            self._size += len(data)
            while self._size > budget:
                _key, dropped = self._entries.popitem(last=False)
                self._size -= len(dropped)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._size = 0


chunk_cache = ChunkCache()
