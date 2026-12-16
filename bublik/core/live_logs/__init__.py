# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Live logs: the logs and results of a TE run while it is still going.

The engine host uploads the run's raw log as it grows (``tmp_raw_log``, which
TE's Logger writes append-only), a few seconds' worth of bytes at a time,
over the ``importruns/live/`` API (see the importruns views). Bublik keeps
the bytes as compressed chunks (:mod:`.store`) and an index of their records
(:mod:`.rawlog`) in a spool (:mod:`.spool`).
"""
