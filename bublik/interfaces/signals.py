# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from contextlib import contextmanager

from django.core.management import call_command
from django.db.models.signals import post_delete, post_save, pre_delete
from django.dispatch import receiver

from bublik.core.cache import ProjectCache, RunCache
from bublik.core.importruns.stats import current_stats
from bublik.data.models import (
    Config,
    ConfigTypes,
    ExpectMeta,
    GlobalConfigs,
    Measurement,
    MeasurementResult,
    MeasurementResultList,
    Meta,
    MetaResult,
    MetaTest,
    Project,
    Test,
    TestIteration,
    TestIterationResult,
    View,
)


@receiver(pre_delete)
def delete_run_cache(instance, sender, **kwargs):
    if sender == TestIterationResult and instance.test_run is None:
        RunCache.delete_data_for_obj(instance)


@receiver(post_save, sender=Config)
def update_config_cache(sender, instance, **kwargs):
    if instance.type == ConfigTypes.GLOBAL and instance.is_active:
        project_id = instance.project.id if instance.project else None
        ProjectCache(project_id).configs.set(instance.name, instance.content)


@receiver(post_delete, sender=Config)
def delete_config_cache(sender, instance, **kwargs):
    if instance.type == ConfigTypes.GLOBAL and instance.is_active:
        ProjectCache(instance.project_id).configs.delete(instance.name)


@receiver(post_save, sender=Test)
def delete_tests_cache(sender, instance, created, **kwargs):
    if not created:
        return
    ProjectCache(None).tests.clear_all()
    # Test is created before TestIterationResult, so it's impossible to determine
    # which projects are affected. Invalidate cache for all projects.
    for project_id in Project.objects.values_list('id', flat=True):
        ProjectCache(project_id).tests.clear_all()


@receiver(post_delete, sender=Config)
def activate_latest_after_delete(sender, instance, **kwargs):
    if instance.is_active:
        latest = Config.objects.get_latest(instance.type, instance.name, instance.project_id)
        if latest:
            latest.activate()


@receiver(post_save, sender=Config)
@receiver(post_delete, sender=Config)
def clear_ai_agent_cache(sender, instance, **kwargs):
    # The chat agent is cached per (provider, model, effort) and reads provider
    # urls/keys from the active `ai` config. Drop the cache on any `ai` config
    # change so edits go live without a worker restart.
    if instance.type == ConfigTypes.GLOBAL and instance.name == GlobalConfigs.AI.name:
        from bublik.ai import build_agent  # noqa: PLC0415

        build_agent.cache_clear()


@receiver(post_save, sender=Config)
def categorize_metas_on_config_change(sender, instance, **kwargs):
    if (
        instance.type == ConfigTypes.GLOBAL
        and instance.name == GlobalConfigs.META.name
        and instance.is_active
    ):
        project_name = instance.project.name if instance.project else None
        call_command('meta_categorization', project_name=project_name)


@receiver(post_delete, sender=MetaTest)
@receiver(post_delete, sender=MetaResult)
def delete_orphan_meta(sender, instance, **kwargs):
    # Categories are left out, as they are made of metas by their rules
    meta_id = instance.meta_id
    if not (
        MetaResult.objects.filter(meta_id=meta_id).exists()
        or MetaTest.objects.filter(meta_id=meta_id).exists()
        or ExpectMeta.objects.filter(meta_id=meta_id).exists()
        or Measurement.objects.filter(metas=meta_id).exists()
        or View.objects.filter(metas=meta_id).exists()
    ):
        Meta.objects.filter(id=meta_id).delete()


CREATED_OBJECTS_STATS_KEYS = {
    TestIteration: 'created_iter_obj',
    Measurement: 'created_meas_obj',
    MeasurementResult: 'created_meas_res_obj',
    MeasurementResultList: 'created_meas_res_obj',
}


@receiver(post_save, sender=TestIteration)
@receiver(post_save, sender=Measurement)
@receiver(post_save, sender=MeasurementResult)
@receiver(post_save, sender=MeasurementResultList)
def count_created_import_objects(sender, created, **kwargs):
    if created:
        current_stats().incr(CREATED_OBJECTS_STATS_KEYS[sender])


@contextmanager
def signal_disabled(signal, receiver, sender):
    signal.disconnect(receiver, sender=sender)
    try:
        yield
    finally:
        signal.connect(receiver, sender=sender)
