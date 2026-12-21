# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025 OKTET Labs Ltd. All rights reserved.

from enum import Enum
import logging
import traceback

from django.db import transaction
from django.db.models.signals import post_save

from bublik.core.config.reformatting.piplines import (
    MetaConfigReformatPipeline,
    PerConfConfigReformatPipeline,
    ReferencesConfigReformatPipeline,
    ReportConfigReformatPipeline,
)
from bublik.core.queries import get_or_none
from bublik.data.models import Config, ConfigTypes, GlobalConfigs
from bublik.data.serializers import ConfigSerializer
from bublik.interfaces.signals import categorize_metas_on_config_change, signal_disabled


logger = logging.getLogger('colored')


def get_config_data_type(config):
    if config.type == ConfigTypes.REPORT:
        return config.type
    if config.type == ConfigTypes.GLOBAL:
        return config.name
    msg = f'Unknown config data type for config: {config}'
    raise ValueError(msg)


@transaction.atomic
def update_config(reformatted_config):
    # only content is reformatted, so validate content only
    serializer = ConfigSerializer(
        instance=reformatted_config,
        data={'content': reformatted_config.content},
        partial=True,
    )
    serializer.is_valid(raise_exception=True)

    # keep only one of the versions with the same content, the active one if any
    duplicate_version = get_or_none(
        Config.objects.exclude(id=reformatted_config.id),
        type=reformatted_config.type,
        name=reformatted_config.name,
        project=reformatted_config.project,
        content=reformatted_config.content,
    )
    if duplicate_version:
        # deleting the active version would activate the latest one, which may differ
        removed_version, kept_version = (
            (duplicate_version, reformatted_config)
            if reformatted_config.is_active
            else (reformatted_config, duplicate_version)
        )
        kept_version_label = (
            f'{kept_version.name} ({kept_version.type}, '
            f'{kept_version.project.name if kept_version.project else "default"}, '
            f'v{kept_version.version})'
        )
        logger.warning(
            f'\tConfiguration v{removed_version.version} removed: '
            f'duplicate of {kept_version_label}',
        )
        removed_version.delete()
        if removed_version is reformatted_config:
            return

    with signal_disabled(post_save, categorize_metas_on_config_change, sender=Config):
        reformatted_config.save()


class ConfigReformatStatuses(str, Enum):
    """
    All available config reformatting statuses.
    """

    SUCCESS = 'success'
    SKIPPED = 'skipped'
    FAILED = 'failed'

    def __str__(self):
        return self.value


class ConfigReformatDispatcher:
    def __init__(self):
        self.pipelines = {
            ConfigTypes.REPORT: ReportConfigReformatPipeline(),
            GlobalConfigs.PER_CONF.name: PerConfConfigReformatPipeline(),
            GlobalConfigs.REFERENCES.name: ReferencesConfigReformatPipeline(),
            GlobalConfigs.META.name: MetaConfigReformatPipeline(),
        }

    def reformat_config(self, config):
        config_data_type = get_config_data_type(config)
        if config_data_type not in self.pipelines:
            logger.warning(f'No pipeline defined for config data type: {config_data_type}')
            return ConfigReformatStatuses.SKIPPED

        pipeline = self.pipelines[config_data_type]

        try:
            reformatted_config, reformatted = pipeline.run(config)
            if reformatted:
                update_config(reformatted_config)
                return ConfigReformatStatuses.SUCCESS
            return ConfigReformatStatuses.SKIPPED
        except Exception:
            tb = traceback.format_exc()
            indented_tb = '\t' + '\t'.join(tb.splitlines(True))
            logger.error(indented_tb)
            return ConfigReformatStatuses.FAILED
