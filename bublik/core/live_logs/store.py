# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Where the bytes of a live run's raw log are kept: the chunk stores.

A run's log is kept as chunks, one per upload, each gzip-compressed and
never changed once written. A chunk is named by the run and the log offset
it starts at; which chunks a run has, and the log bytes each holds, is in
the run's chunk table in the spool (:class:`.spool.Spool`), the only place
that says how far the log goes.

``LIVE_LOGS_STORAGE`` picks the store of a new run:

- ``local`` (:class:`LocalStore`): files in the run's directory under
  ``LIVE_LOGS_DIR``, ``log/<offset>.gz``;
- ``s3`` (:class:`S3Store`): objects in ``LIVE_LOGS_S3_BUCKET`` of the
  S3 storage at ``S3_ENDPOINT_URL`` (the bundled SeaweedFS, or any other),
  ``[<LIVE_LOGS_S3_PREFIX>/]<run path>/<store ID>/<offset>.gz``.

A store only puts, gets and deletes whole chunks: nothing in it is
appended to, renamed or locked, which any object storage does. With S3, a
publisher may also put a chunk itself, at a URL Bublik signs for it
(:meth:`Store.upload_url`), when ``LIVE_LOGS_S3_UPLOAD_ENDPOINT`` says where
engine hosts reach the storage; the bytes then never pass through Bublik.

Where a run's chunks go is settled when its directory is made, and kept in
it (:class:`Location`): the store, a random ID, and for S3 the bucket and
key prefix. A change of the settings applies to new runs; the runs in
flight keep their chunks where they started them. The ID keeps the chunks
of a run whose directory was deleted and made again from mixing with the
new run's.
"""

from __future__ import annotations

from collections import OrderedDict
from contextlib import suppress
from dataclasses import asdict, dataclass
from functools import lru_cache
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
STORAGES = ('local', 's3')
# Seconds to wait for S3. A request of Bublik holds a web thread and a database
# connection while it waits: if S3 is gone, few must pile up on it (botocore
# waits a minute by default). What fails is done again later.
CONNECT_TIMEOUT = 2
READ_TIMEOUT = 10
ATTEMPTS = 2
POOL = 10
# The error codes of S3 for an object that is not there.
MISSING = ('404', 'NoSuchKey', 'NotFound')


class StoreError(Exception):
    """A chunk is not in the store, or is not gzip.

    The store's own failures (it is down, it refuses) are raised as they
    are: they may pass, and a chunk that is not there will not come.
    """


@dataclass(frozen=True)
class UploadUrl:
    """Where a publisher puts a chunk itself: ``PUT`` the gzip bytes to ``url``."""

    url: str
    expires_in: int


@dataclass(frozen=True)
class Location:
    """Where a run's chunks are: the store, the run's ID, and in S3 the bucket and prefix."""

    storage: str
    id: str
    bucket: str = ''
    # The key prefix of the run's chunks in the bucket, ending with '/'.
    prefix: str = ''

    @classmethod
    def new(cls, subpath: str) -> Location:
        """Where the chunks of a run starting now go, as the settings say."""
        storage = storage_name()
        run_id = secrets.token_hex(8)
        if storage != 's3':
            return cls(storage, run_id)
        prefix = config.setting('LIVE_LOGS_S3_PREFIX').strip('/')
        parts = [prefix] if prefix else []
        return cls(
            storage,
            run_id,
            bucket=config.setting('LIVE_LOGS_S3_BUCKET'),
            prefix='/'.join([*parts, subpath, run_id]) + '/',
        )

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

    def upload_url(self, spool: Spool, offset: int) -> UploadUrl | None:
        """A URL to put the chunk at ``offset`` at, or ``None``: upload through Bublik."""
        return None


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


class S3Store(Store):
    """Chunks as objects in ``LIVE_LOGS_S3_BUCKET``."""

    name = 's3'

    def __init__(self):
        self._buckets_ready: set[str] = set()
        self._lock = threading.Lock()

    @staticmethod
    def bucket(spool: Spool) -> str:
        return spool.location().bucket

    @staticmethod
    def run_prefix(spool: Spool) -> str:
        return spool.location().prefix

    def key(self, spool: Spool, offset: int) -> str:
        return self.run_prefix(spool) + chunk_name(offset)

    @staticmethod
    def _client():
        from bublik.core.s3 import s3_client  # noqa: PLC0415

        return s3_client(
            attempts=ATTEMPTS,
            connect_timeout=CONNECT_TIMEOUT,
            read_timeout=READ_TIMEOUT,
            max_pool_connections=POOL,
        )

    def _ensure_bucket(self, bucket: str) -> None:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        if bucket in self._buckets_ready:
            return
        with self._lock:
            if bucket in self._buckets_ready:
                return
            client = self._client()
            try:
                client.head_bucket(Bucket=bucket)
            except ClientError as error:
                if error.response.get('Error', {}).get('Code', '') not in (
                    '404',
                    'NoSuchBucket',
                ):
                    raise
                client.create_bucket(Bucket=bucket)
            self._buckets_ready.add(bucket)

    def put(self, spool: Spool, offset: int, stored: bytes) -> None:
        self._ensure_bucket(self.bucket(spool))
        self._client().put_object(
            Bucket=self.bucket(spool),
            Key=self.key(spool, offset),
            Body=stored,
        )

    def get(self, spool: Spool, offset: int) -> bytes:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        try:
            answer = self._client().get_object(
                Bucket=self.bucket(spool),
                Key=self.key(spool, offset),
            )
        except ClientError as error:
            # Anything but a missing chunk may pass: it is raised as it is.
            if error.response.get('Error', {}).get('Code', '') not in MISSING:
                raise
            msg = f'no chunk at offset {offset} of {spool.subpath}'
            raise StoreError(msg) from None
        return answer['Body'].read()

    def stored_size(self, spool: Spool, offset: int) -> int | None:
        from botocore.exceptions import ClientError  # noqa: PLC0415

        try:
            answer = self._client().head_object(
                Bucket=self.bucket(spool),
                Key=self.key(spool, offset),
            )
        except ClientError as error:
            if error.response.get('Error', {}).get('Code', '') in MISSING:
                return None
            raise
        return int(answer['ContentLength'])

    def delete(self, spool: Spool) -> None:
        client = self._client()
        paginator = client.get_paginator('list_objects_v2')
        bucket = self.bucket(spool)
        for page in paginator.paginate(Bucket=bucket, Prefix=self.run_prefix(spool)):
            objects = [{'Key': item['Key']} for item in page.get('Contents', [])]
            if objects:
                client.delete_objects(Bucket=bucket, Delete={'Objects': objects})

    def upload_url(self, spool: Spool, offset: int) -> UploadUrl | None:
        endpoint = config.setting('LIVE_LOGS_S3_UPLOAD_ENDPOINT')
        if not endpoint:
            return None
        self._ensure_bucket(self.bucket(spool))
        expires_in = config.int_setting('LIVE_LOGS_S3_UPLOAD_EXPIRY')
        url = _upload_client(endpoint).generate_presigned_url(
            'put_object',
            Params={'Bucket': self.bucket(spool), 'Key': self.key(spool, offset)},
            ExpiresIn=expires_in,
            HttpMethod='PUT',
        )
        return UploadUrl(url=url, expires_in=expires_in)


@lru_cache(maxsize=4)
def _upload_client(endpoint: str):
    """A client signing for ``endpoint``: SigV4 signs the host the publisher sends to."""
    import boto3  # noqa: PLC0415
    from botocore.client import Config  # noqa: PLC0415

    from bublik.core.ai_chat_storage import setting  # noqa: PLC0415

    return boto3.client(
        's3',
        endpoint_url=endpoint,
        aws_access_key_id=setting('S3_ACCESS_KEY'),
        aws_secret_access_key=setting('S3_SECRET_KEY'),
        region_name=setting('S3_REGION'),
        config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}),
    )


_stores: dict[str, Store] = {}


def storage_name() -> str:
    name = str(config.setting('LIVE_LOGS_STORAGE') or 'local').lower()
    if name not in STORAGES:
        msg = f'LIVE_LOGS_STORAGE must be one of {", ".join(STORAGES)}, not {name!r}'
        raise StoreError(msg)
    return name


def get_store(name: str | None = None) -> Store:
    """The store ``name`` names; by default the one of new runs, ``LIVE_LOGS_STORAGE``.

    A run's own is :meth:`.spool.Spool.store`.
    """
    name = name or storage_name()
    if name not in _stores:
        _stores[name] = LocalStore() if name == 'local' else S3Store()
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
