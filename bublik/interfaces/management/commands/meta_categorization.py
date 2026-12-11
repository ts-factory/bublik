# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from datetime import datetime

from django.core.exceptions import ObjectDoesNotExist
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from bublik.core.argparse import parser_type_str_or_none
from bublik.core.cache import ProjectCache
from bublik.core.logging import get_task_or_server_logger
from bublik.data.models import (
    Config,
    GlobalConfigs,
    Meta,
    MetaCategory,
    MetaPattern,
    Project,
)


class Command(BaseCommand):
    """
    Example of config content handled by the command:
    [
        "Configuration": {
            "type": "label",
            "set-comment": "Label with category Configuration",
            "set-patterns": ["CFG"]
        },
        "linux": {
            "type": "tag",
            "set-comment": "Linux major-minor version",
            "set-patterns": ["linux-mm$"],
            "set-priority": 3
        },
        "irrelevant_tag": {
            "type": "tag",
            "set-priority": 10
        }
    ]
    """

    help = 'Assign a class and a priority to the metas in the database'

    DEFAULT_META_PRIORITY = 4

    def add_arguments(self, parser):
        parser.add_argument(
            '--project_name',
            type=parser_type_str_or_none,
            default=None,
            choices=[*Project.objects.values_list('name', flat=True), None],
            help='The name of the project or None (default)',
        )

    @transaction.atomic
    def update_meta_categories(self, meta_categories, project_id):
        """
        Bring the categories of the project to those of the configuration.

        A category the configuration still has is updated, not made again:
        an import going on links the metas it makes to the categories it
        finds, and fails to commit if one of them is gone by then.
        """
        logger = get_task_or_server_logger()

        kept = {}
        removed = []
        for category_obj in MetaCategory.objects.filter(project_id=project_id).order_by('id'):
            # A name is not unique among the default categories.
            if category_obj.name in meta_categories and category_obj.name not in kept:
                kept[category_obj.name] = category_obj
            else:
                removed.append(category_obj.id)
        if removed:
            logger.info(
                f'[project id={project_id}] removing {len(removed)} meta categories '
                'missing from the configuration',
            )
            MetaCategory.objects.filter(id__in=removed).delete()

        for category, category_data in meta_categories.items():
            logger.debug(f'[project id={project_id}] item: {{{category}: {category_data}}}')

            type = category_data.get('type', None)
            priority = category_data.get('set-priority', None)
            comment = category_data.get('set-comment', None)
            patterns = category_data.get('set-patterns', [])

            logger.debug(f'[project id={project_id}] category: {category}')
            logger.debug(f'[project id={project_id}] type: {type}')
            logger.debug(f'[project id={project_id}] set_priority: {priority}')
            logger.debug(f'[project id={project_id}] set_comment: {comment}')
            logger.debug(f'[project id={project_id}] set_patterns: {patterns}')

            if comment:
                comment = comment.strip()

            if not priority:
                priority = self.DEFAULT_META_PRIORITY
                logger.info(
                    f'[project id={project_id}] no priority is specified for {category}, '
                    f'defaulting to {self.DEFAULT_META_PRIORITY}',
                )

            fields = {'priority': priority, 'comment': comment, 'type': type}
            category_obj = kept.get(category)
            if category_obj is None:
                logger.debug(f'[project id={project_id}] creating category: {category}')
                category_obj = MetaCategory.objects.create(
                    name=category,
                    project_id=project_id,
                    **fields,
                )
            else:
                changed = [
                    field
                    for field, value in fields.items()
                    if getattr(category_obj, field) != value
                ]
                if changed:
                    logger.debug(
                        f'[project id={project_id}] updating category {category}: {changed}',
                    )
                    for field in changed:
                        setattr(category_obj, field, fields[field])
                    category_obj.save(update_fields=changed)

            current_patterns = set(category_obj.pattern.values_list('pattern', flat=True))
            category_obj.pattern.exclude(pattern__in=patterns).delete()
            metas_query = Q(type=type)
            if patterns:
                patterns_query = Q()
                for pattern in patterns:
                    if pattern not in current_patterns:
                        logger.debug(
                            f'[project id={project_id}] creating category pattern: {pattern}',
                        )
                        MetaPattern.objects.create(
                            pattern=pattern,
                            category=category_obj,
                        )
                    patterns_query |= Q(name__regex=pattern)
                metas_query &= patterns_query

            logger.debug(
                f'[project id={project_id}] assigning metas to {category} '
                f'using filter: {metas_query}',
            )
            metas = Meta.objects.filter(metas_query)
            # The metas no longer of the category are told in the statement
            # removing them: a meta committed with its link between two
            # statements would be taken for one of them.
            category_obj.metas.through.objects.filter(metacategory=category_obj).exclude(
                meta__in=metas,
            ).delete()
            category_obj.metas.add(*metas)

    def handle(self, *args, **options):
        logger = get_task_or_server_logger()

        start_time = datetime.now()

        config_name = GlobalConfigs.META.name

        project_name = options['project_name']
        project = Project.objects.get(name=project_name) if project_name else None
        project_id = project.id if project else None

        # When running categorization with the default configuration,
        # categories need to be updated for all projects, since the default categories
        # apply to each project.
        project_ids = (
            [project_id]
            if project_id
            else [None, *Project.objects.values_list('id', flat=True)]
        )

        def get_meta_content(pid):
            try:
                content = Config.objects.get_global(config_name, pid).content
                if not content:
                    logger.warning(
                        f'[project id={pid}] {config_name} configuration is empty',
                    )
                    return {}
                return content
            except ObjectDoesNotExist:
                logger.warning(
                    f'[project id={pid}] {config_name} configuration is missing',
                )
                return {}

        meta_categories = get_meta_content(None)

        for pid in project_ids:
            logger.debug(f'[project id={pid}] retrieving categories from config')
            # Retrieve the categories for a project as a combination
            # of the default categories and the project-specific categories.
            if pid is not None:
                meta_categories.update(get_meta_content(pid))

            # Update the meta categories of the project and assign metas to them
            if not meta_categories:
                logger.warning(
                    f'[project id={pid}] no meta categories are left due to empty '
                    'configuration content',
                )
            try:
                logger.debug(
                    f'[project id={pid}] update and assign meta categories',
                )
                self.update_meta_categories(meta_categories, pid)
            except Exception as e:
                logger.critical(
                    f'[project id={pid}] failed to update and assign meta categories: {e}',
                )
            else:
                ProjectCache(pid).metas.load()
                logger.debug(f'[project id={pid}] metas categories cache was updated')

        logger.debug(f'completed in [{datetime.now() - start_time}]')
