# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""
Live logs: the logs and results of a TE run while it is still going.

The engine host uploads the run's raw log as it grows (``tmp_raw_log``, which
TE's Logger writes append-only), a few seconds' worth of bytes at a time,
with TE's ``scripts/te_live_publish`` or anything speaking the same API
(``importruns/live/``, see the importruns views), through Bublik or
straight to S3. Bublik keeps the bytes as compressed chunks, on its disk or
in S3 (:mod:`.store`), with each run's index in a spool of its own
(:mod:`.spool`), and answers;
a Celery task then indexes their records (:mod:`.rawlog`) and feeds the test
start and end messages among them to the live import, so results appear as
tests finish (:mod:`.imports`, :mod:`.feed`). It serves the logs: the
newest rows of a test (:mod:`.tail`) and its proper log pages, made with
TE's tools from the spool (:mod:`.pages`). When the run's final logs are
imported, the spool is dropped (:mod:`.sweep`).
"""
