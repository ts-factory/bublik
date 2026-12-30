# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    extend_schema,
    extend_schema_view,
)

from bublik.data.serializers import (
    LoginSerializer,
    PasswordChangeSerializer,
    PasswordResetSerializer,
    RegisterSerializer,
    UpdateProfileSerializer,
    UserEmailSerializer,
    UserSerializer,
)
from bublik.interfaces.api_v2.auth.serializers import (
    AdminUpdateUserRequestSerializer,
    AuthMessageResponseSerializer,
    LoginResponseSerializer,
    UserPreferencesPatchRequestSerializer,
    UserPreferencesSerializer,
)
from bublik.interfaces.api_v2.errors.serializers import ErrorResponseSerializer


AUTH_TAG = 'Authentication'

PREFERENCES_PROJECT_PARAMETER = OpenApiParameter(
    name='project',
    type=int,
    description='The project whose overrides to work with. Without it, the '
    'preferences applied everywhere.',
)


registration_viewset_schema = extend_schema_view(
    register=extend_schema(
        summary='Register user',
        description="""
        Create a pending user and send an email verification link
        to the passed email address. The user is activated once the link is followed.
        """,
        request=RegisterSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='User was created and the verification link was sent',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Invalid registration data was provided',
            ),
            502: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Verification link could not be sent, the user was not created',
            ),
        },
        tags=[AUTH_TAG],
    ),
    activate=extend_schema(
        summary='Activate user',
        description="""
        Verify the user's email address by the link sent on registration
        and activate the user.
        """,
        request=None,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='Email address was verified and the user was activated',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Email verification link is invalid',
            ),
        },
        tags=[AUTH_TAG],
    ),
)


session_viewset_schema = extend_schema_view(
    login=extend_schema(
        summary='Log in',
        description="""
        Authenticate the user by email and password and start a session:
        the access and refresh tokens are set in HttpOnly cookies.
        """,
        request=LoginSerializer,
        responses={
            200: OpenApiResponse(
                response=LoginResponseSerializer,
                description='User was successfully logged in',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Email or password is not a string',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Credentials are missing or invalid, or the email is not verified',
            ),
        },
        tags=[AUTH_TAG],
    ),
    refresh=extend_schema(
        summary='Refresh session tokens',
        description="""
        Issue new access and refresh tokens by the refresh token passed in the cookie.
        The passed refresh token is blacklisted, the new tokens are set in HttpOnly cookies.
        """,
        request=None,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='Tokens were successfully refreshed',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Refresh token is missing or invalid, or the user is deactivated',
            ),
        },
        tags=[AUTH_TAG],
    ),
    logout=extend_schema(
        summary='Log out',
        description="""
        End the session: the refresh token passed in the cookie is blacklisted,
        if it is still valid, and the token cookies are deleted.
        """,
        request=None,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='User was successfully logged out',
            ),
        },
        tags=[AUTH_TAG],
    ),
)


password_reset_viewset_schema = extend_schema_view(
    forgot_password=extend_schema(
        summary='Request password reset',
        description="""
        Send a password reset link to the passed email address.
        """,
        request=UserEmailSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='Password reset link was sent',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Email is invalid or no user with this email was found',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Password reset is not available for deactivated users',
            ),
            502: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Password reset link could not be sent',
            ),
        },
        tags=[AUTH_TAG],
    ),
    reset_password=extend_schema(
        summary='Reset password',
        description="""
        Set a new password for the user by the link sent on the password reset request.
        The sessions of the user can no longer be renewed
        and end when their access token expires. A user waiting for email
        verification is activated, since the link was sent to their email.
        """,
        request=PasswordResetSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='Password was successfully reset',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Passwords were not provided, are invalid or do not match',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Password reset link is invalid or the user is deactivated',
            ),
        },
        tags=[AUTH_TAG],
    ),
)


profile_viewset_schema = extend_schema_view(
    info=extend_schema(
        summary='Get current user',
        description="""
        Return the information about the user authenticated by the access token cookie.
        """,
        responses={
            200: OpenApiResponse(
                response=UserSerializer,
                description='User information was successfully retrieved',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='User is not authenticated',
            ),
        },
        tags=[AUTH_TAG],
    ),
    password_reset=extend_schema(
        summary='Change current user password',
        description="""
        Change the password of the current user, which requires their current password.
        Other sessions of the user can no longer be renewed and end when their
        access token expires, the current one gets new tokens set in HttpOnly cookies.
        """,
        request=PasswordChangeSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='Password was successfully changed',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Passwords were not provided, are invalid or do not match',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='User is not authenticated or the current password is invalid',
            ),
        },
        tags=[AUTH_TAG],
    ),
    update_info=extend_schema(
        summary='Update current user',
        description="""
        Update the first name and last name of the current user by the passed data.
        Other fields are rejected.
        """,
        request=UpdateProfileSerializer,
        responses={
            200: OpenApiResponse(
                response=UserSerializer,
                description='User was successfully updated',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Invalid user data was provided',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='User is not authenticated',
            ),
        },
        tags=[AUTH_TAG],
    ),
    preferences=[
        extend_schema(
            methods=['get'],
            summary='Get preferences of current user',
            description="""
            Return the preferences the current user has saved in one scope:
            those applied everywhere or, with `project`, the ones overriding
            them for that project. Scopes are not merged, and only the values
            the user has set are returned.
            """,
            parameters=[PREFERENCES_PROJECT_PARAMETER],
            responses={
                200: OpenApiResponse(
                    response=UserPreferencesSerializer,
                    description='Preferences were successfully retrieved',
                ),
                403: OpenApiResponse(
                    response=ErrorResponseSerializer,
                    description='User is not authenticated',
                ),
                404: OpenApiResponse(
                    response=ErrorResponseSerializer,
                    description='Project was not found',
                ),
            },
            tags=[AUTH_TAG],
        ),
        extend_schema(
            methods=['patch'],
            summary='Update preferences of current user',
            description="""
            Change the preferences of one scope by a JSON Merge Patch, keeping
            the values it does not name. A null removes a value, so that the
            default or the wider scope applies again.
            """,
            parameters=[PREFERENCES_PROJECT_PARAMETER],
            request=UserPreferencesPatchRequestSerializer,
            responses={
                200: OpenApiResponse(
                    response=UserPreferencesSerializer,
                    description='Preferences were successfully updated',
                ),
                400: OpenApiResponse(
                    response=ErrorResponseSerializer,
                    description='Invalid or too large preferences were provided',
                ),
                403: OpenApiResponse(
                    response=ErrorResponseSerializer,
                    description='User is not authenticated',
                ),
                404: OpenApiResponse(
                    response=ErrorResponseSerializer,
                    description='Project was not found',
                ),
            },
            tags=[AUTH_TAG],
        ),
    ],
)


admin_viewset_schema = extend_schema_view(
    list=extend_schema(
        summary='List users',
        description="""
        Return all users, except the system user. Requires administrator's role.
        """,
        responses={
            200: OpenApiResponse(
                response=UserSerializer(many=True),
                description='Users were successfully retrieved',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Not authenticated, authenticated with a token, or not an admin',
            ),
        },
        tags=[AUTH_TAG],
    ),
    create_user=extend_schema(
        summary='Create user',
        description="""
        Create a pending user and send an email verification link
        to the user's email address. The user is activated once the link is followed.
        Requires administrator's role.
        """,
        request=RegisterSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='User was created and the verification link was sent',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Invalid user data was provided',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Not authenticated, authenticated with a token, or not an admin',
            ),
            502: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Verification link could not be sent, the user was not created',
            ),
        },
        tags=[AUTH_TAG],
    ),
    update_user=extend_schema(
        summary='Update user',
        description="""
        Update the first name, last name and password of the user
        identified by the passed email by the passed data.
        If the password is changed, the sessions of the user can no longer be renewed
        and end when their access token expires.
        Requires administrator's role.
        """,
        request=AdminUpdateUserRequestSerializer,
        responses={
            200: OpenApiResponse(
                response=UserSerializer,
                description='User was successfully updated',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Invalid user data was provided',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Not authenticated, authenticated with a token, or not an admin',
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='No user found with the passed email, or no email was passed',
            ),
        },
        tags=[AUTH_TAG],
    ),
    activate_user=extend_schema(
        summary='Reactivate user',
        description="""
        Let the deactivated user identified by the passed email in again:
        as a newly registered user, they wait for email verification,
        and a verification link is sent to their email address.
        Requires administrator's role.
        """,
        request=UserEmailSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='User was reactivated and the verification link was sent',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='The user is not deactivated',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Not authenticated, authenticated with a token, or not an admin',
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='No user found with the passed email, or no email was passed',
            ),
            502: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Verification link could not be sent, the user stays deactivated',
            ),
        },
        tags=[AUTH_TAG],
    ),
    deactivate_user=extend_schema(
        summary='Deactivate user',
        description="""
        Deactivate the user identified by the passed email and end all their sessions.
        Requires administrator's role.
        """,
        request=UserEmailSerializer,
        responses={
            200: OpenApiResponse(
                response=AuthMessageResponseSerializer,
                description='User was successfully deactivated',
            ),
            400: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Users cannot deactivate themselves',
            ),
            403: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='Not authenticated, authenticated with a token, or not an admin',
            ),
            404: OpenApiResponse(
                response=ErrorResponseSerializer,
                description='No user found with the passed email, or no email was passed',
            ),
        },
        tags=[AUTH_TAG],
    ),
)
