# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
How many requests run TE's log tools at once, over all runs and processes.

The log pages and rows of live runs are made in the web server's requests.
A run makes one page at a time, but many runs read at once would take all
of the host's CPU, and the rest of Bublik would wait. So a page is made
holding one of ``LIVE_LOGS_PAGE_SLOTS`` slots, and the newest rows of a
test one of ``LIVE_LOGS_TAIL_SLOTS``: they have slots of their own, as they
take milliseconds and a page may take seconds. A request that finds no slot
free soon is told to ask again.

A slot is a locked file under ``LIVE_LOGS_DIR/.slots``: the slots of a
process that dies are free again at once.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import os
import time

from bublik.core.live_logs import config
from bublik.core.log.tools import LOCK_POLL, LOCK_WAIT, LogBusyError


SLOTS = '.slots'
PAGE = 'page'
TAIL = 'tail'
SETTINGS = {PAGE: 'LIVE_LOGS_PAGE_SLOTS', TAIL: 'LIVE_LOGS_TAIL_SLOTS'}


def _take(folder: str, kind: str, count: int):
    """An open, locked file of a free slot; ``None`` if all are taken."""
    for number in range(count):
        slot = open(os.path.join(folder, f'{kind}-{number}'), 'a')  # noqa: SIM115
        try:
            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            slot.close()
        except BaseException:
            slot.close()
            raise
        else:
            return slot
    return None


@contextmanager
def slot(kind: str, timeout: float = LOCK_WAIT):
    """Hold a slot for work of ``kind``, :data:`PAGE` or :data:`TAIL`.

    Raises :class:`LogBusyError` if none is free within ``timeout`` seconds.
    With the setting at 0, there is no limit.
    """
    count = config.int_setting(SETTINGS[kind])
    if count <= 0:
        yield
        return
    folder = os.path.join(config.spool_root(), SLOTS)
    os.makedirs(folder, exist_ok=True)
    deadline = time.monotonic() + timeout
    while (taken := _take(folder, kind, count)) is None:
        if time.monotonic() >= deadline:
            raise LogBusyError(message='too many logs of live runs are being made')
        time.sleep(LOCK_POLL)
    # Closing the file unlocks it.
    with taken:
        yield
