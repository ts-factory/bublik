# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.

from rest_framework import serializers

from bublik.data.models import ResultType


class TreeNodeSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    start = serializers.DateTimeField(format=None, allow_null=True)
    name = serializers.CharField(allow_null=True, allow_blank=True)
    entity = serializers.ChoiceField(
        choices=tuple(ResultType.INV_SET.values()),
        allow_null=True,
    )
    has_error = serializers.BooleanField()
    skipped = serializers.BooleanField()
    running = serializers.BooleanField(
        help_text='Started and not finished, in a run that has not finished',
    )
    planned = serializers.BooleanField(
        help_text=(
            'In the execution plan of a run that has not finished, not started yet; '
            'its ID is below zero and it has no start, results or logs'
        ),
    )
    iterations = serializers.IntegerField(
        allow_null=True,
        help_text='A planned test: how many of its iterations in a row the node stands for',
    )
    children = serializers.ListField(
        child=serializers.IntegerField(),
        required=False,
        help_text='Child node IDs; omitted for leaf nodes',
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if data.get('children') is None:
            data.pop('children', None)
        return data


class TreeResponseSerializer(serializers.Serializer):
    tree = serializers.DictField(
        child=TreeNodeSerializer(),
        help_text='Nodes keyed by result ID; JSON object keys are strings',
    )
    main_package = serializers.IntegerField(
        allow_null=True,
        help_text=(
            'Main package ID, or the requested node ID for a subtree; null when unavailable'
        ),
    )


class PathTreeSerializer(serializers.Serializer):
    path = serializers.ListField(
        child=serializers.IntegerField(),
        help_text='Ancestor node IDs followed by the requested result ID',
    )
