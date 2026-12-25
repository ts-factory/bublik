# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
The live upload API: start a live run, append to its raw log, abort it.

An uploader on the engine host starts a run with its ``meta_data.json``,
learns the key and the offset to upload from, then sends the bytes the
raw log has grown by every few seconds: to Bublik, which keeps them in its
chunk store (:mod:`.store`), or, when the store is S3 and Bublik says so,
straight to S3 at a URL Bublik signs, and then commits them to Bublik.
See the importruns views for the calls. An upload is imported after it
is answered, by a Celery task, or before, with ``LIVE_LOGS_IMPORT=inline``
(:mod:`.imports`).
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
import time
import zlib

from bublik.core.exceptions import get_safe_error_message
from bublik.core.live_logs import config, feed, imports, store, sweep
from bublik.core.live_logs.spool import (
    ChunkTooLargeError,
    LiveLogsError,
    Spool,
    SpoolBusyError,
    SpoolNotFoundError,
    SpoolState,
    run_subpath,
)
from bublik.core.live_logs.sweep import maybe_sweep
from bublik.core.run.metadata import MetaData
from bublik.data.models import Project


ENCODINGS = ('gzip',)
# How a publisher may send the log: through Bublik, or straight to S3.
UPLOAD_BUBLIK = 'bublik'
UPLOAD_S3 = 's3'
# The version of meta_data.json that TE writes.
META_VERSION = 1


@dataclass
class LiveCapabilitiesDTO:
    enabled: bool
    chunk_max: int | None = None
    interval: int | None = None
    encodings: list[str] = field(default_factory=list)
    # Where the log's chunks are kept: local or s3.
    storage: str | None = None
    # How a publisher may send them: bublik, and s3 if it may put them in S3 itself.
    uploads: list[str] = field(default_factory=list)


@dataclass
class LiveStartDTO:
    key: str
    offset: int
    run_path: str
    # The run in Bublik; None until the uploaded log has started it.
    run_id: int | None = None


@dataclass
class LiveUploadUrlDTO:
    # PUT the chunk, gzip-compressed, to this URL, then commit it.
    url: str
    expires_in: int


@dataclass
class LiveAppendDTO:
    offset: int
    # The run in Bublik as far as the import has got: None until the
    # import of the uploaded log has started it.
    run_id: int | None = None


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


def _check_not_taken_over(spool: Spool, state: SpoolState, *, import_locked: bool) -> None:
    """Delete the spool of a run its final import took over, and say so; hold the upload lock.

    Without the import lock it is deleted only if no import holds it; the
    import, or the sweep, deletes it otherwise.
    """
    if sweep.taken_over(spool, state.run_id):
        if import_locked:
            spool.delete()
        else:
            with suppress(SpoolBusyError), spool.import_lock(timeout=0):
                spool.delete()
        msg = 'the final logs of this run are imported; live uploads are over'
        raise SpoolNotFoundError(message=msg)


def _add(spool: Spool, add) -> LiveAppendDTO:
    """Add a chunk to the run's log with ``add``, holding the locks it needs; import it."""
    maybe_sweep()
    if imports.inline():
        with spool.import_lock(), spool.lock():
            state = spool.read_state()
            _check_not_taken_over(spool, state, import_locked=True)
            before = spool.raw_size()
            size = add()
            if size > before:
                state.updated = time.time()
                imports.import_inline(spool, state)
        return LiveAppendDTO(offset=size, run_id=state.run_id)
    with spool.lock():
        state = spool.read_state()
        _check_not_taken_over(spool, state, import_locked=False)
        size = add()
        # The chunk table's time is the time of the upload: the state is the import's.
        wake = size > state.scanned and imports.mark_pending(spool)
    if wake:
        imports.enqueue(spool)
    return LiveAppendDTO(offset=size, run_id=state.run_id)


class LiveLogsService:
    @staticmethod
    def capabilities() -> LiveCapabilitiesDTO:
        if not config.enabled():
            return LiveCapabilitiesDTO(enabled=False)
        storage = store.storage_name()
        uploads = [UPLOAD_BUBLIK]
        if storage == 's3' and config.setting('LIVE_LOGS_S3_UPLOAD_ENDPOINT'):
            uploads.append(UPLOAD_S3)
        return LiveCapabilitiesDTO(
            enabled=True,
            chunk_max=chunk_max(),
            interval=config.int_setting('LIVE_LOGS_INTERVAL'),
            encodings=list(ENCODINGS),
            storage=storage,
            uploads=uploads,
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
            run_id=spool.read_state().run_id,
        )

    @staticmethod
    def append(
        key: str, offset: int, body: bytes, encoding: str | None = None
    ) -> LiveAppendDTO:
        """Append a chunk of the run's raw log at ``offset``; return the new size.

        The chunk is imported in the background, or before this returns with
        ``LIVE_LOGS_IMPORT=inline``. Raises the :class:`LiveLogsError`
        subclasses whose status codes the API answers with: a wrong offset,
        no room, a busy run.
        """
        spool = _spool(key)
        data = decode_body(body, encoding)
        # A gzip body is kept as it came: it is the chunk, compressed.
        stored = body if data and (encoding or '').lower() == 'gzip' else None
        return _add(spool, lambda: spool.append(offset, data, stored))

    @staticmethod
    def upload_url(key: str, offset: int, size: int) -> LiveUploadUrlDTO:
        """Where to put the chunk of ``size`` log bytes at ``offset`` in S3 oneself.

        Then :meth:`commit` it. Raises :class:`LiveLogsError` if the store
        takes no such uploads, and as :meth:`append` does for an offset or a
        size it would refuse.
        """
        spool = _spool(key)
        if size > chunk_max():
            msg = f'the chunk is over the {chunk_max()} byte limit'
            raise ChunkTooLargeError(message=msg)
        with spool.lock():
            _check_not_taken_over(spool, spool.read_state(), import_locked=False)
            url = spool.upload_url(offset, size)
        return LiveUploadUrlDTO(url=url.url, expires_in=url.expires_in)

    @staticmethod
    def commit(key: str, offset: int, size: int, stored: int) -> LiveAppendDTO:
        """Append the chunk a publisher put in S3 itself, as :meth:`append` appends one."""
        spool = _spool(key)
        if size > chunk_max():
            msg = f'the chunk is over the {chunk_max()} byte limit'
            raise ChunkTooLargeError(message=msg)
        return _add(spool, lambda: spool.commit(offset, size, stored))

    @staticmethod
    def abort(key: str) -> None:
        """The uploader says the run will not go on: the run is over, interrupted.

        What it has uploaded is imported first. Its open results are then
        closed as the live import closes them after a fatal error, and the
        run is marked INTERRUPTED; its logs stay.
        """
        spool = _spool(key)
        with spool.import_lock(), spool.lock():
            state = spool.read_state()
            _check_not_taken_over(spool, state, import_locked=True)
            if not imports.inline():
                imports.clear_pending(spool)
                state = imports.catch_up(spool)
            feed.abort(spool, state)
            state.updated = time.time()
            spool.write_state(state)
