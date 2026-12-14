# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from unittest import mock

from django.db import IntegrityError, transaction
from django.test.utils import override_settings
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase
from rest_framework_simplejwt.tokens import AccessToken

from bublik.core.user_preferences.services import (
    MAX_PATCH_DEPTH,
    UserPreferencesService,
    merge_patch,
)
from bublik.data.models import Project, User, UserPreferences


MAX_UI_BYTES = 'bublik.core.user_preferences.services.MAX_UI_BYTES'

_DUMMY = {'BACKEND': 'django.core.cache.backends.dummy.DummyCache'}
_LOCMEM = {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}


@override_settings(CACHES={'default': _DUMMY, 'run': _LOCMEM, 'project': _LOCMEM})
class UserPreferencesApiTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='a@example.com', password='pw12345!')
        self.other = User.objects.create_user(email='b@example.com', password='pw12345!')
        self.project = Project.objects.create(name='first')
        self.url = reverse('api-v2:profile-preferences')

    def _as(self, user):
        self.client.cookies['access_token'] = str(AccessToken.for_user(user))

    def _get(self, **params):
        return self.client.get(self.url, params)

    def _patch(self, ui, project=None):
        url = self.url if project is None else f'{self.url}?project={project}'
        return self.client.patch(url, {'ui': ui}, format='json')

    def test_nothing_saved_is_empty_and_never_updated(self):
        self._as(self.user)
        response = self._get()
        assert response.status_code == status.HTTP_200_OK
        assert response.data == {'project': None, 'ui': {}, 'updated_at': None}
        # Reading saves nothing.
        assert not UserPreferences.objects.exists()

    def test_patch_saves_and_get_returns_it(self):
        self._as(self.user)
        response = self._patch({'log': {'runsMode': 'log'}})
        assert response.status_code == status.HTTP_200_OK
        assert response.data['ui'] == {'log': {'runsMode': 'log'}}
        assert response.data['updated_at'] is not None

        assert self._get().data == response.data

    def test_patch_keeps_what_it_does_not_name(self):
        self._as(self.user)
        self._patch({'log': {'runsMode': 'log', 'preferLegacyLog': True}})
        self._patch({'log': {'runsMode': 'treeAndLog'}, 'dashboard': {'redNok': True}})

        assert self._get().data['ui'] == {
            'log': {'runsMode': 'treeAndLog', 'preferLegacyLog': True},
            'dashboard': {'redNok': True},
        }

    def test_null_removes_a_value(self):
        self._as(self.user)
        self._patch({'log': {'runsMode': 'log', 'preferLegacyLog': True}})
        response = self._patch({'log': {'runsMode': None}})
        assert response.data['ui'] == {'log': {'preferLegacyLog': True}}

    def test_values_are_stored_as_given(self):
        ui = {'list': [1, {'a': None}], 'flag': False, 'zero': 0, 'text': ''}
        self._as(self.user)
        assert self._patch(ui).data['ui'] == ui

    def test_users_do_not_see_each_other(self):
        self._as(self.user)
        self._patch({'dashboard': {'redNok': True}})

        self._as(self.other)
        assert self._get().data['ui'] == {}
        self._patch({'dashboard': {'redNok': False}})

        self._as(self.user)
        assert self._get().data['ui'] == {'dashboard': {'redNok': True}}

    def test_a_project_is_a_scope_of_its_own(self):
        self._as(self.user)
        self._patch({'history': {'defaultMode': 'linear'}})
        response = self._patch({'history': {'defaultMode': 'aggregation'}}, self.project.id)
        assert response.status_code == status.HTTP_200_OK
        assert response.data['project'] == self.project.id

        assert self._get().data['ui'] == {'history': {'defaultMode': 'linear'}}
        in_project = self._get(project=self.project.id).data
        assert in_project['ui'] == {'history': {'defaultMode': 'aggregation'}}

        # Scopes are not merged: another project has nothing of its own.
        another = Project.objects.create(name='second')
        assert self._get(project=another.id).data == {
            'project': another.id,
            'ui': {},
            'updated_at': None,
        }

    def test_an_unknown_project_is_not_found(self):
        self._as(self.user)
        for project in (self.project.id + 100, 'nope'):
            assert self._get(project=project).status_code == status.HTTP_404_NOT_FOUND
            assert self._patch({'a': 1}, project).status_code == status.HTTP_404_NOT_FOUND
        assert not UserPreferences.objects.exists()

    def test_deleting_a_project_drops_its_overrides_only(self):
        self._as(self.user)
        self._patch({'a': 1})
        self._patch({'a': 2}, self.project.id)

        self.project.delete()
        assert list(UserPreferences.objects.values_list('project', 'ui')) == [(None, {'a': 1})]

    def test_requires_authentication(self):
        assert self._get().status_code == status.HTTP_403_FORBIDDEN
        assert self._patch({'a': 1}).status_code == status.HTTP_403_FORBIDDEN
        assert not UserPreferences.objects.exists()

    def test_rejects_a_body_that_is_not_a_patch(self):
        self._as(self.user)
        for body in ({}, {'ui': None}, {'ui': 'dark'}, {'ui': [1]}, [], 'ui'):
            response = self.client.patch(self.url, body, format='json')
            assert response.status_code == status.HTTP_400_BAD_REQUEST, body
        assert not UserPreferences.objects.exists()

    def test_rejects_unknown_top_level_keys(self):
        self._as(self.user)
        response = self.client.patch(
            self.url,
            {'ui': {'a': 1}, 'settings': {'b': 2}},
            format='json',
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert 'settings' in str(response.data)
        assert not UserPreferences.objects.exists()

    def test_rejects_preferences_over_the_size_limit(self):
        self._as(self.user)
        self._patch({'kept': 'x'})
        with mock.patch(MAX_UI_BYTES, 64):
            response = self._patch({'big': 'x' * 64})
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            # The limit is on what is stored, so room can be made.
            assert self._patch({'kept': None, 'small': 'x'}).status_code == status.HTTP_200_OK
        assert self._get().data['ui'] == {'small': 'x'}

    def test_rejects_a_patch_nested_too_deep(self):
        def nested(depth):
            ui = {'leaf': True}
            for _ in range(depth - 1):
                ui = {'a': ui}
            return ui

        self._as(self.user)
        assert self._patch(nested(MAX_PATCH_DEPTH)).status_code == status.HTTP_200_OK
        response = self._patch(nested(MAX_PATCH_DEPTH + 1))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rejects_nul_characters(self):
        # PostgreSQL cannot store them in jsonb.
        self._as(self.user)
        self._patch({'kept': 'x'})
        for ui in (
            {'a': 'b\x00'},
            {'a\x00': 'b'},
            {'a': {'b': ['c', {'d\x00': 1}]}},
            {'a': [['b\x00']]},
        ):
            response = self._patch(ui)
            assert response.status_code == status.HTTP_400_BAD_REQUEST, ui
        assert self._get().data['ui'] == {'kept': 'x'}
        # The six characters of its escape are not one.
        assert self._patch({'a': '\\u0000'}).status_code == status.HTTP_200_OK

    def test_an_empty_project_is_no_project(self):
        self._as(self.user)
        response = self.client.patch(f'{self.url}?project=', {'ui': {'a': 1}}, format='json')
        assert response.status_code == status.HTTP_200_OK
        assert response.data['project'] is None

        response = self.client.get(f'{self.url}?project=')
        assert response.status_code == status.HTTP_200_OK
        assert response.data['ui'] == {'a': 1}

    def test_no_other_methods(self):
        self._as(self.user)
        for method in (self.client.post, self.client.put, self.client.delete):
            response = method(self.url, {'ui': {}}, format='json')
            assert response.status_code == status.HTTP_405_METHOD_NOT_ALLOWED


class UserPreferencesModelTest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='a@example.com', password='pw12345!')
        self.project = Project.objects.create(name='first')

    def test_one_row_per_scope(self):
        for project in (None, self.project):
            UserPreferences.objects.create(user=self.user, project=project)
            with self.assertRaises(IntegrityError), transaction.atomic():
                UserPreferences.objects.create(user=self.user, project=project)

    def test_patch_does_not_add_rows(self):
        for value in (1, 2):
            UserPreferencesService.patch(self.user, {'a': value})
            UserPreferencesService.patch(self.user, {'a': value}, self.project.id)
        scopes = UserPreferences.objects.order_by('project').values_list('project', 'ui')
        assert list(scopes) == [(self.project.id, {'a': 2}), (None, {'a': 2})]

    def test_deleting_a_user_drops_the_preferences(self):
        UserPreferencesService.patch(self.user, {'a': 1})
        self.user.delete()
        assert not UserPreferences.objects.exists()


class MergePatchTest(APITestCase):
    def test_follows_rfc_7386(self):
        cases = [
            ({'a': 'b'}, {'a': 'c'}, {'a': 'c'}),
            ({'a': 'b'}, {'b': 'c'}, {'a': 'b', 'b': 'c'}),
            ({'a': 'b'}, {'a': None}, {}),
            ({'a': 'b', 'b': 'c'}, {'a': None}, {'b': 'c'}),
            ({'a': ['b']}, {'a': 'c'}, {'a': 'c'}),
            ({'a': 'c'}, {'a': ['b']}, {'a': ['b']}),
            ({'a': {'b': 'c'}}, {'a': {'b': 'd', 'c': None}}, {'a': {'b': 'd'}}),
            ({'a': [{'b': 'c'}]}, {'a': [1]}, {'a': [1]}),
            ({'e': None}, {'a': 1}, {'e': None, 'a': 1}),
            ({}, {'a': {'bb': {'ccc': None}}}, {'a': {'bb': {}}}),
            ({'a': 'b'}, {'a': {'c': None}}, {'a': {}}),
        ]
        for target, patch, expected in cases:
            assert merge_patch(target, patch) == expected, (target, patch)

    def test_leaves_the_target_untouched(self):
        target = {'a': {'b': 1}}
        merge_patch(target, {'a': {'b': 2, 'c': 3}})
        assert target == {'a': {'b': 1}}
