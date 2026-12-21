# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

import io

from django.core.management import call_command
from django.test import TestCase, override_settings

from bublik.data.models import Config, ConfigTypes, GlobalConfigs, Project


_LOCMEM = {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}
_DUMMY = {'BACKEND': 'django.core.cache.backends.dummy.DummyCache'}

CONTENT = {'UI_VERSION': 2}
OTHER_CONTENT = {'UI_VERSION': 2, 'RUN_COMPLETE_FILE': 'other'}
# Reformatting removes the settings missing from the schema
UNSUPPORTED = {'UNSUPPORTED_SETTING': []}


@override_settings(CACHES={'default': _DUMMY, 'run': _LOCMEM, 'project': _LOCMEM})
class ReformatDuplicatesTest(TestCase):
    """Reformatting may make the content of config versions the same."""

    def setUp(self):
        self.project = Project.objects.create(name='project')

    def _reformat(self, *contents, active):
        """
        Reformat the versions with the given contents, and return the contents
        and the activity of those left by their numbers.
        """
        for version, content in enumerate(contents):
            Config.objects.create(
                type=ConfigTypes.GLOBAL,
                name=GlobalConfigs.PER_CONF.name,
                project=self.project,
                version=version,
                is_active=version == active,
                content=content,
            )
        call_command('reformat_configs', stdout=io.StringIO())
        return {
            config.version: (config.content, config.is_active)
            for config in Config.objects.filter(project=self.project)
        }

    def test_active_version_is_kept_instead_of_its_duplicate(self):
        versions = self._reformat(
            CONTENT,
            {**CONTENT, **UNSUPPORTED},
            OTHER_CONTENT,
            active=1,
        )
        assert versions == {1: (CONTENT, True), 2: (OTHER_CONTENT, False)}

    def test_active_version_is_kept_if_the_latest_one_is_reformatted_too(self):
        versions = self._reformat(
            CONTENT,
            {**CONTENT, **UNSUPPORTED},
            {**OTHER_CONTENT, **UNSUPPORTED},
            active=1,
        )
        assert versions == {1: (CONTENT, True), 2: (OTHER_CONTENT, False)}

    def test_inactive_version_is_removed_if_it_duplicates_the_active_one(self):
        versions = self._reformat(
            CONTENT,
            {**CONTENT, **UNSUPPORTED},
            active=0,
        )
        assert versions == {0: (CONTENT, True)}
