# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from django.db import transaction
from rest_framework.exceptions import ValidationError

from bublik.core.project import ProjectService
from bublik.core.user_preferences.dto import UserPreferencesDTO
from bublik.data.models import UserPreferences


if TYPE_CHECKING:
    from bublik.data.models import User


# The size of one scope's preferences, as compact JSON.
MAX_UI_BYTES = 16 * 1024
# How deep the objects of a patch may nest.
MAX_PATCH_DEPTH = 16


def _check_patch_depth(patch: dict) -> None:
    level = [patch]
    for _ in range(MAX_PATCH_DEPTH):
        level = [value for obj in level for value in obj.values() if isinstance(value, dict)]
        if not level:
            return
    msg = f'Preferences can nest at most {MAX_PATCH_DEPTH} levels deep'
    raise ValidationError(msg)


def _check_storable(patch: dict) -> None:
    """Refuse what PostgreSQL cannot keep in jsonb: a NUL character in a text."""
    pending = [patch]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.keys())
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and '\x00' in value:
            msg = 'Preferences cannot contain NUL characters'
            raise ValidationError(msg)


def merge_patch(target: dict, patch: dict) -> dict:
    """
    Apply a JSON Merge Patch (RFC 7386) to an object.

    Args:
        target: The object to patch, left untouched
        patch: The object naming what changes: its objects are merged into
            those of the target, a null removes the key, any other value
            takes the place of the target's

    Returns:
        The patched object
    """
    merged = dict(target)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict):
            current = merged.get(key)
            merged[key] = merge_patch(current if isinstance(current, dict) else {}, value)
        else:
            merged[key] = value
    return merged


class UserPreferencesService:
    """
    Reading and changing the preferences a user keeps on the server.

    The preferences of the web interface are stored as given: their schema
    and defaults belong to the interface, so that a new preference needs
    no change here.
    """

    @staticmethod
    def to_dto(preferences: UserPreferences) -> UserPreferencesDTO:
        """
        Convert a preferences model instance into a DTO.

        Args:
            preferences: The preferences model instance

        Returns:
            UserPreferencesDTO
        """
        return UserPreferencesDTO(
            project=preferences.project_id,
            ui=preferences.ui,
            updated_at=preferences.updated_at,
        )

    @staticmethod
    def get(user: User, project_id: int | str | None = None) -> UserPreferencesDTO:
        """
        The preferences a user has saved in one scope. Scopes are not merged.

        Args:
            user: The owner
            project_id: The project whose overrides to return, None for the
                preferences applied everywhere

        Returns:
            UserPreferencesDTO, empty and without `updated_at` if nothing is saved

        Raises:
            NotFoundError: if the project does not exist
        """
        if project_id is not None:
            project_id = ProjectService.get_project_instance(project_id).id

        preferences = UserPreferences.objects.filter(user=user, project=project_id).first()
        if preferences is None:
            return UserPreferencesDTO(project=project_id, ui={}, updated_at=None)
        return UserPreferencesService.to_dto(preferences)

    @staticmethod
    def patch(
        user: User,
        ui: dict,
        project_id: int | str | None = None,
    ) -> UserPreferencesDTO:
        """
        Change the preferences of one scope, keeping what the patch does not name.

        Args:
            user: The owner
            ui: A JSON Merge Patch for the preferences of the web interface,
                see :func:`merge_patch`
            project_id: The project whose overrides to change, None for the
                preferences applied everywhere

        Returns:
            UserPreferencesDTO of the scope after the change

        Raises:
            NotFoundError: if the project does not exist
            ValidationError: if the patch nests too deep or has a NUL
                character in it, or the preferences would outgrow the size limit
        """
        _check_patch_depth(ui)
        _check_storable(ui)
        if project_id is not None:
            project_id = ProjectService.get_project_instance(project_id).id

        with transaction.atomic():
            preferences, _ = UserPreferences.objects.get_or_create(
                user=user,
                project_id=project_id,
            )
            # Two patches at once must both land.
            preferences = UserPreferences.objects.select_for_update().get(pk=preferences.pk)

            merged = merge_patch(preferences.ui, ui)
            size = len(json.dumps(merged, separators=(',', ':')).encode())
            if size > MAX_UI_BYTES:
                msg = f'Preferences can take at most {MAX_UI_BYTES} bytes'
                raise ValidationError(msg)

            preferences.ui = merged
            preferences.save()

        return UserPreferencesService.to_dto(preferences)
