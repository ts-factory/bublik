# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Records of a TE raw log, read without TE's tools.

A raw log is a version byte, ``0x01``, followed by records. A record is a
header -- version (1 byte), seconds and microseconds (4 bytes each), level
(2 bytes) and log ID (4 bytes), all big-endian -- then its fields: entity,
user, format and the format's arguments, each prefixed by its 2-byte length,
the last one followed by the length value ``0xFFFF``. The log ID is the TE
node ID of the test that logged the record; 0 means no test (the engine and
agents), and TE files such records under the test open at the time.

Only the framing is read here: where records are, when, at what level and
from which test. Expanding a record's format into text stays with TE's tools.
The exception is the machine interface (MI) messages the Tester logs (test
plan, test start and end, TRC tags) and tests log (artifacts): their format
is ``%s`` and their one argument a JSON object, read as such.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import struct


VERSION = 1
HEADER = struct.Struct('>BIIHI')
FIELD_LENGTH = struct.Struct('>H')
END_OF_RECORD = 0xFFFF
# TE_LL_MI: a machine interface message.
LEVEL_MI = 0x0080
NO_TEST = 0
MI_FORMAT = b'%s'
# An MI record's fields: entity, user, format, the JSON (at least).
MI_FIELDS = 4
TESTER = b'Tester'
# The user of the Tester's MI messages on test starts and ends.
CONTROL = b'Control'
# The users of the records that open a step of a test and a step within it:
# TE nests the rows after one in it, and a sub-step in the step before it.
STEP = b'Step'
SUBSTEP = b'SubStep'


class RawLogError(Exception):
    """The bytes are not a TE raw log."""


@dataclass(frozen=True)
class Record:
    """A record's place in the log and its header.

    ``fields`` (entity, user, format, arguments...) are kept for MI records
    only; nothing else needs them.
    """

    offset: int
    length: int
    sec: int
    usec: int
    level: int
    log_id: int
    fields: tuple[bytes, ...] | None = None

    @property
    def ts(self) -> float:
        return self.sec + self.usec / 1e6

    @property
    def end(self) -> int:
        return self.offset + self.length

    @property
    def is_mi(self) -> bool:
        return bool(self.level & LEVEL_MI)

    @property
    def entity(self) -> bytes:
        return self.fields[0] if self.fields else b''

    @property
    def user(self) -> bytes:
        return self.fields[1] if self.fields and len(self.fields) > 1 else b''

    def mi_message(self) -> dict | None:
        """The JSON object of an MI record; ``None`` if it is not one.

        The format is ``%s`` and its argument the JSON, or ``%s`` repeated
        with the JSON cut into as many arguments.
        """
        if not self.is_mi or not self.fields or len(self.fields) < MI_FIELDS:
            return None
        args = self.fields[3:]
        if self.fields[2] != MI_FORMAT * len(args):
            return None
        try:
            message = json.loads(b''.join(args))
        except (ValueError, UnicodeDecodeError):
            return None
        return message if isinstance(message, dict) else None


def user_field(record: bytes | bytearray) -> tuple[int, int] | None:
    """Where the user name is in the bytes of a record: its offset and length."""
    pos = HEADER.size
    try:
        (length,) = FIELD_LENGTH.unpack_from(record, pos)
        if length == END_OF_RECORD:
            return None
        pos += FIELD_LENGTH.size + length
        (length,) = FIELD_LENGTH.unpack_from(record, pos)
    except struct.error:
        return None
    pos += FIELD_LENGTH.size
    if length == END_OF_RECORD or pos + length > len(record):
        return None
    return pos, length


def with_user(record: bytes | bytearray, user: bytes, like: bytes | bytearray) -> bytes:
    """A copy of a record under another user name, with the time of the record ``like``."""
    where = user_field(record)
    if where is None:
        return bytes(record)
    pos, length = where
    version, _sec, _usec, level, log_id = HEADER.unpack_from(record)
    _version, sec, usec, _level, _log_id = HEADER.unpack_from(like)
    return b''.join(
        (
            HEADER.pack(version, sec, usec, level, log_id),
            record[HEADER.size : pos - FIELD_LENGTH.size],
            FIELD_LENGTH.pack(len(user)),
            user,
            record[pos + length :],
        )
    )


def check_header(data: bytes) -> None:
    """Check the first bytes of a raw log: its version byte."""
    if data and data[0] != VERSION:
        msg = f'not a TE raw log: version byte {data[0]:#04x}, expected {VERSION:#04x}'
        raise RawLogError(msg)


def scan(buf: bytes | memoryview, start: int = 0, base: int = 0) -> tuple[list[Record], int]:
    """Find the complete records in ``buf[start:]``.

    ``base`` is the file offset of ``buf[0]``; records carry file offsets.
    Returns the records and the position in ``buf`` just after the last one:
    a record cut off at the end of ``buf`` is left for a later call. Raises
    :class:`RawLogError` at a record with an unknown version, which means
    the bytes are not records (or not from where a record starts).
    """
    size = len(buf)
    pos = start
    records = []
    header_size = HEADER.size
    while pos + header_size <= size:
        version, sec, usec, level, log_id = HEADER.unpack_from(buf, pos)
        if version != VERSION:
            msg = f'unknown record version {version:#04x} at offset {base + pos}'
            raise RawLogError(msg)
        keep = bool(level & LEVEL_MI)
        fields = [] if keep else None
        cursor = pos + header_size
        complete = False
        while cursor + 2 <= size:
            (length,) = FIELD_LENGTH.unpack_from(buf, cursor)
            cursor += 2
            if length == END_OF_RECORD:
                complete = True
                break
            if cursor + length > size:
                break
            if keep:
                fields.append(bytes(buf[cursor : cursor + length]))
            cursor += length
        if not complete:
            break
        records.append(
            Record(
                offset=base + pos,
                length=cursor - pos,
                sec=sec,
                usec=usec,
                level=level,
                log_id=log_id,
                fields=tuple(fields) if keep else None,
            ),
        )
        pos = cursor
    return records, pos
