# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
How long imports of live runs wait for more uploads: longer under load.

An import costs about the same however little it takes, so imports that
take more uploads each cost less. Imports wait ``LIVE_LOGS_IMPORT_DELAY``
seconds. When they start late, as the workers do not keep up, the delay
grows, up to ``LIVE_LOGS_IMPORT_DELAY_MAX``: results get older instead of
the host busier. It shrinks back once they start on time.

The delay is kept in ``LIVE_LOGS_DIR/.import-delay`` for all processes. It
changes at most once in :data:`SETTLE` seconds, or one late moment would
count once for every run.
"""

from __future__ import annotations

from contextlib import suppress
import os
import tempfile
import time

from bublik.core.live_logs import config


DELAY = '.import-delay'
# An import this many seconds late is one the workers did not keep up with...
LATE = 2.0
# ...and one no later than this started on time.
ON_TIME = 0.5
# Seconds between two changes of the delay.
SETTLE = 5.0
# The delay grows by this factor, and shrinks by this many seconds.
GROW = 1.5
SHRINK = 1.0
# A delay not changed for this many seconds is from a load long gone.
FORGET = 300.0


def _path() -> str:
    return os.path.join(config.spool_root(), DELAY)


def _bounds() -> tuple[float, float]:
    least = config.int_setting('LIVE_LOGS_IMPORT_DELAY')
    return least, max(least, config.int_setting('LIVE_LOGS_IMPORT_DELAY_MAX'))


def _read() -> tuple[float, float] | None:
    """The delay kept, and how many seconds ago it was; ``None`` if none is."""
    try:
        with open(_path()) as kept:
            return float(kept.read()), time.time() - os.fstat(kept.fileno()).st_mtime
    except (OSError, ValueError):
        return None


def delay() -> float:
    """Seconds an import queued now waits for more uploads."""
    least, most = _bounds()
    kept = _read()
    if not least or kept is None or kept[1] > FORGET:
        return least
    return min(max(kept[0], least), most)


def started(late: float) -> None:
    """An import started ``late`` seconds after it was due: set the delay by it."""
    least, most = _bounds()
    if not least or most == least:
        return
    kept = _read()
    if kept is not None and 0 <= kept[1] < SETTLE:
        return
    now = delay()
    if late >= LATE:
        new = min(now * GROW, most)
    elif late <= ON_TIME:
        new = max(now - SHRINK, least)
    else:
        new = now
    if new == least:
        if kept is not None:
            with suppress(OSError):
                os.unlink(_path())
        return
    # Written even if it is the same: it is still the delay the load needs.
    with suppress(OSError):
        fd, partial = tempfile.mkstemp(dir=config.spool_root(), prefix=DELAY)
        with os.fdopen(fd, 'w') as out:
            out.write(f'{new:.1f}')
        os.replace(partial, _path())
