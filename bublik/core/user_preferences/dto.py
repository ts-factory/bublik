# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from datetime import datetime


@dataclass
class UserPreferencesDTO:
    """One scope of a user's preferences."""

    # The project the preferences are limited to, None for those applied everywhere.
    project: int | None
    ui: dict
    # None while the user has saved nothing in the scope.
    updated_at: datetime | None
