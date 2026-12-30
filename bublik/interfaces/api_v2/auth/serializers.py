# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from rest_framework import serializers

from bublik.data.serializers import UserSerializer


class AuthMessageResponseSerializer(serializers.Serializer):
    message = serializers.CharField()


class LoginResponseSerializer(serializers.Serializer):
    user = UserSerializer()


class AdminUpdateUserRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()
    first_name = serializers.CharField(required=False)
    last_name = serializers.CharField(required=False)
    password = serializers.CharField(write_only=True, required=False)


class UserPreferencesSerializer(serializers.Serializer):
    """One scope of the preferences of the current user."""

    project = serializers.IntegerField(
        allow_null=True,
        help_text='The project the preferences are limited to, null if they apply everywhere.',
    )
    ui = serializers.DictField(help_text='Preferences of the web interface, as it saved them.')
    updated_at = serializers.DateTimeField(
        allow_null=True,
        help_text='Null while nothing has been saved in the scope.',
    )


class UserPreferencesPatchRequestSerializer(serializers.Serializer):
    """The request body for changing the preferences of the current user."""

    ui = serializers.DictField(
        help_text=(
            'A JSON Merge Patch: objects are merged into the saved ones, '
            'a null removes the key, any other value replaces the saved one.'
        ),
    )

    def validate(self, attrs):
        # Dropped silently, a misspelt or not yet supported key would look saved.
        unknown = sorted(set(self.initial_data) - set(self.fields))
        if unknown:
            msg = f'Unknown preferences: {", ".join(unknown)}'
            raise serializers.ValidationError(msg)
        return attrs
