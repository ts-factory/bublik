# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The live upload API: start a live run, append to its raw log, abort it.

An uploader on the engine host starts a run with its ``meta_data.json``,
learns the key and the offset to upload from, then sends the bytes the
raw log has grown by every few seconds, which Bublik keeps in its chunk
store (:mod:`.store`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import time
import zlib

from bublik.core.exceptions import get_safe_error_message
from bublik.core.live_logs import config
from bublik.core.live_logs.spool import (
    ChunkTooLargeError,
    LiveLogsError,
    Spool,
    SpoolNotFoundError,
    run_subpath,
)
from bublik.core.run.metadata import MetaData
from bublik.data.models import Project


ENCODINGS = ('gzip',)
# The version of meta_data.json that TE writes.
META_VERSION = 1


@dataclass
class LiveCapabilitiesDTO:
    enabled: bool
    chunk_max: int | None = None
    interval: int | None = None
    encodings: list[str] = field(default_factory=list)


@dataclass
class LiveStartDTO:
    key: str
    offset: int
    run_path: str


@dataclass
class LiveAppendDTO:
    offset: int


def chunk_max() -> int:
    return config.int_setting('LIVE_LOGS_CHUNK_MAX')


def _require_enabled() -> None:
    if not config.enabled():
        msg = 'live logs are off on this Bublik'
        raise SpoolNotFoundError(message=msg)


def _spool(key: str) -> Spool:
    _require_enabled()
    spool = Spool.from_key(key)
    if spool is None:
        msg = 'no live run with this key'
        raise SpoolNotFoundError(message=msg)
    return spool


def _metas(meta_data: dict) -> dict[str, str]:
    metas = {}
    for meta in meta_data.get('metas') or []:
        if isinstance(meta, dict) and isinstance(meta.get('name'), str):
            metas.setdefault(meta['name'], str(meta.get('value', '')))
    return metas


def _with_project(meta_data: dict, project_name: str | None) -> dict:
    """``meta_data`` with its PROJECT meta set to the project asked for, which must exist."""
    metas = _metas(meta_data)
    name = project_name or metas.get('PROJECT')
    if not name:
        msg = 'no project given: pass "project", or set the PROJECT meta in meta_data'
        raise LiveLogsError(message=msg)
    if not Project.objects.filter(name=name).exists():
        msg = f'project {name!r} does not exist'
        raise LiveLogsError(message=msg)
    if project_name and metas.get('PROJECT') != project_name:
        others = [
            meta
            for meta in meta_data.get('metas') or []
            if not (isinstance(meta, dict) and meta.get('name') == 'PROJECT')
        ]
        meta_data = {
            **meta_data,
            'metas': [*others, {'name': 'PROJECT', 'type': 'label', 'value': project_name}],
        }
    return meta_data


def decode_body(body: bytes, encoding: str | None) -> bytes:
    """The bytes of an append's body, decompressed; at most ``LIVE_LOGS_CHUNK_MAX``."""
    limit = chunk_max()
    encoding = (encoding or '').strip().lower()
    if encoding in ('', 'identity'):
        data = body
    elif encoding == 'gzip':
        data = _gunzip(body, limit)
    else:
        msg = f'unsupported Content-Encoding {encoding!r} (supported: {", ".join(ENCODINGS)})'
        raise LiveLogsError(message=msg)
    if len(data) > limit:
        msg = f'the chunk is over the {limit} byte limit'
        raise ChunkTooLargeError(message=msg)
    return data


def _gunzip(body: bytes, limit: int) -> bytes:
    """Every gzip member of ``body``, decompressed; stops past ``limit`` bytes."""
    data = bytearray()
    rest = body
    while True:
        decompressor = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
        try:
            data += decompressor.decompress(rest, limit + 1 - len(data))
        except zlib.error as error:
            what = 'the body is not valid gzip' if not data else 'after a gzip member'
            msg = f'{what}: {error}'
            raise LiveLogsError(message=msg) from None
        if len(data) > limit:
            return bytes(data)
        if not decompressor.eof:
            msg = 'the gzip body is cut short'
            raise LiveLogsError(message=msg)
        rest = decompressor.unused_data
        if not rest:
            return bytes(data)


class LiveLogsService:
    @staticmethod
    def capabilities() -> LiveCapabilitiesDTO:
        if not config.enabled():
            return LiveCapabilitiesDTO(enabled=False)
        return LiveCapabilitiesDTO(
            enabled=True,
            chunk_max=chunk_max(),
            interval=config.int_setting('LIVE_LOGS_INTERVAL'),
            encodings=list(ENCODINGS),
        )

    @staticmethod
    def start(meta_data: dict, project_name: str | None = None) -> LiveStartDTO:
        """Start a live run, or find it started; return where to upload from.

        Raises :class:`LiveLogsError` if ``meta_data`` cannot name a run.
        """
        _require_enabled()
        if not isinstance(meta_data, dict) or meta_data.get('version') != META_VERSION:
            msg = f'meta_data must be a meta_data.json object of version {META_VERSION}'
            raise LiveLogsError(message=msg)
        meta_data = _with_project(meta_data, project_name)
        try:
            subpath = run_subpath(_metas(meta_data))
        except LiveLogsError as error:
            raise LiveLogsError(message=f'meta_data: {error.message}') from None
        try:
            MetaData(meta_data)
        except Exception as error:
            msg = f'meta_data: {get_safe_error_message(error)}'
            raise LiveLogsError(message=msg) from None
        spool = Spool(subpath)
        spool.create(meta_data)
        return LiveStartDTO(
            key=spool.key,
            offset=spool.raw_size(),
            run_path=subpath,
        )

    @staticmethod
    def append(
        key: str, offset: int, body: bytes, encoding: str | None = None
    ) -> LiveAppendDTO:
        """Append a chunk of the run's raw log at ``offset``; return the new size.

        Raises the :class:`LiveLogsError` subclasses whose status codes the
        API answers with: a wrong offset, no room, a busy run.
        """
        spool = _spool(key)
        data = decode_body(body, encoding)
        # A gzip body is kept as it came: it is the chunk, compressed.
        stored = body if data and (encoding or '').lower() == 'gzip' else None
        with spool.lock():
            return LiveAppendDTO(offset=spool.append(offset, data, stored))

    @staticmethod
    def abort(key: str) -> None:
        """The uploader says the run will not go on: it is over; its logs stay."""
        spool = _spool(key)
        with spool.import_lock(), spool.lock():
            state = spool.read_state()
            state.aborted = True
            state.finished = True
            state.updated = time.time()
            spool.write_state(state)
