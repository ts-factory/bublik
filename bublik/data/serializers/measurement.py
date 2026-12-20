# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.


from django.db import transaction
from rest_framework.serializers import ModelSerializer

from bublik.core.hash_system import HashedModelSerializer
from bublik.core.logging import get_task_or_server_logger
from bublik.core.measurement.representation import MeasurementRepresentation
from bublik.core.meta.categorization import categorize_meta
from bublik.core.queries import get_first_or_create
from bublik.core.shortcuts import serialize
from bublik.data.models import Measurement, MeasurementResult, MeasurementResultList, View
from bublik.data.serializers.meta import MetaSerializer


__all__ = [
    'MeasurementResultSerializer',
    'MeasurementSerializer',
    'ViewSerializer',
]


class MeasurementSerializer(HashedModelSerializer):
    metas = MetaSerializer(required=True, many=True)

    class Meta:
        model = Measurement
        fields = model.hashable

    def get_or_create(self):
        measurement_hash = self.validated_data_and_hash.get('hash')
        measurement = self.get_or_none(hash=measurement_hash)
        if measurement:
            return measurement, False

        metas = self.validated_data_and_hash.pop('metas')
        # Created as a whole, so that no measurement is left without some of its metas
        with transaction.atomic():
            measurement = Measurement.objects.create(**self.validated_data_and_hash)

            for meta in metas:
                meta_serializer = serialize(MetaSerializer, meta)
                meta, created = meta_serializer.get_or_create()
                if created:
                    categorize_meta(meta)
                measurement.metas.add(meta)

        return measurement, True


class MeasurementResultCommonSerializer(ModelSerializer):
    def to_representation(self, instance):
        metas = instance.measurement.metas.all().values('name', 'type', 'value')
        mmr = MeasurementRepresentation(metas, instance.value)
        representation = mmr.get_dict(mmr.value)
        representation.update({'id': instance.id})
        return representation

    def get_or_create(self):
        logger = get_task_or_server_logger()
        model = self.Meta.model
        value = self.validated_data.pop('value')
        serial = self.validated_data.pop('serial')
        # A result may have repeated rows, left by the imports of earlier versions
        mmr, created = get_first_or_create(
            model.objects,
            **self.validated_data,
            defaults={'value': value, 'serial': serial},
        )
        if created:
            return mmr, created
        if mmr.value != value:
            logger.warning(
                'a new value was obtained from imported logs for the exist '
                f'{model.__name__} object (id = {mmr.id}). '
                f'Old value is {mmr.value}. New value is {value}.',
            )
            mmr.value = value
            mmr.save()
        return mmr, created


class MeasurementResultSerializer(MeasurementResultCommonSerializer):
    class Meta:
        model = MeasurementResult
        fields = ('id', 'measurement', 'result', 'serial', 'value')


class MeasurementResultListSerializer(MeasurementResultCommonSerializer):
    class Meta:
        model = MeasurementResultList
        fields = ('id', 'measurement', 'result', 'serial', 'value')


class ViewSerializer(HashedModelSerializer):
    metas = MetaSerializer(required=True, many=True)

    class Meta:
        model = View
        fields = model.hashable

    def get_or_create(self):
        view_hash = self.validated_data_and_hash.get('hash')
        view = self.get_or_none(hash=view_hash)
        if view:
            return view, False

        metas = self.validated_data_and_hash.pop('metas')
        # Created as a whole, so that no view is left without some of its metas
        with transaction.atomic():
            view = View.objects.create(**self.validated_data_and_hash)

            for meta in metas:
                meta_serializer = serialize(MetaSerializer, meta)
                meta, _ = meta_serializer.get_or_create()
                view.metas.add(meta)

        return view, True
