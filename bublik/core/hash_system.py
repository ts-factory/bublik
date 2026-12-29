# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from collections import OrderedDict
from contextlib import nullcontext
import copy

from deepdiff import DeepDiff, DeepHash
from django.conf import settings
from django.db import IntegrityError, connections, router, transaction
from django_bulk_update.helper import bulk_update
from rest_framework.serializers import ModelSerializer

from bublik.core.shortcuts import serialize


def query_cache_disabled():
    """Reads past django-cachalot, which caches a transaction's own queries."""
    if 'cachalot' not in settings.INSTALLED_APPS:
        return nullcontext()
    from cachalot.api import cachalot_disabled  # noqa: PLC0415

    return cachalot_disabled()


def get_or_create(manager, **kwargs):
    """
    Django's get_or_create(), which after another import has committed the
    same object meanwhile reads that one, and past django-cachalot: it would
    serve the transaction's lookup that found none.
    """
    try:
        return manager.get_or_create(**kwargs)
    except IntegrityError:
        with query_cache_disabled():
            return manager.get(**kwargs), False


def lock_object(model, key):
    """Take the lock on making the object of a key, held until the transaction ends."""
    with connections[router.db_for_write(model)].cursor() as cursor:
        cursor.execute(
            'SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))',
            [f'{model._meta.db_table} {key}'],
        )


def get_or_create_locked(manager, **kwargs):
    """
    get_or_create() for a model with no unique constraint to stop two imports
    from making the same object: they take turns. The one making it is waited
    for until its transaction ends. Of objects made twice before, the first
    is taken.
    """

    def find():
        return manager.filter(**kwargs).order_by('id').first()

    obj = find()
    if obj is not None:
        return obj, False
    key = ' '.join(f'{k}={getattr(v, "pk", v)}' for k, v in sorted(kwargs.items()))
    lock_object(manager.model, key)
    with query_cache_disabled():
        obj = find()
    if obj is not None:
        return obj, False
    return manager.create(**kwargs), True


def get_or_create_hashed_locked(serializer_class, data):
    """get_or_create_locked() for a model with a hash that is not unique."""
    serializer = serialize(serializer_class, data)
    hash_value = serializer.validated_data_and_hash['hash']
    obj = serializer.get_or_none(hash=hash_value)
    if obj is not None:
        return obj, False
    lock_object(serializer_class.Meta.model, hash_value)
    with query_cache_disabled():
        # Serialized again, as that is when the object is looked up
        return serialize(serializer_class, data).get_or_create()


# Force using SHA256 hex hash by default
DEFAULT_HASHER = DeepHash.sha256hex


class HashedModelSerializer(ModelSerializer):
    """
    Allows validating and creating hashed instances.

    The order of data items as well as its nested list items order
    does not influence the hash produced by DeepHash class.
    """

    def hashable_data(self, data):
        hashable_fields = self.Meta.model.hashable
        return OrderedDict((k, v) for k, v in data.items() if k in hashable_fields)

    def is_valid(self, *args, **kwargs):
        status_valid = super().is_valid(*args, **kwargs)
        if status_valid:
            self._validated_data_and_hash = copy.deepcopy(self._validated_data)
            self._validated_data_and_hash.update(
                {'hash': self.create_hash(self._validated_data)},
            )
        return status_valid

    def create_hash(self, data, hasher=DEFAULT_HASHER):
        """
        Getting an object by its hash this function checks if its fields
        are equal to the fields accepted for a hash creation.
        If they aren't, that's means a hash collision. To solve that
        HASH_SALT will be applied to the created hash until it's OK.
        """

        hashable_data = self.hashable_data(data)
        salted_data = {'data': copy.deepcopy(hashable_data)}

        while True:
            data_hash = DeepHash(salted_data, hasher=hasher)[salted_data]
            obj = self.get_or_none(hash=data_hash)

            if not obj:
                return data_hash

            hashable_data = OrderedDict(hashable_data)
            obj_data = OrderedDict(self.__class__(instance=obj).data)
            hashable_obj_data = self.hashable_data(obj_data)
            diff = DeepDiff(hashable_data, hashable_obj_data, ignore_order=True)
            if not diff:
                """Just Get the same object"""
                return data_hash

            """
            This code may be executed in the following cases:
            - creating new object a hash collision occurred;
            - there is a difference between the data passed for validation
              (which is used for a hash generation) and - for creation an instance.

            TODO: msg should be added to the internal logger
            model_name = self.Meta.model._meta.object_name
            msg = (
                f"Hash collision occurred for {model_name} instance "
                f"with data: {data}. The following hash were produced: "
                f"{data_hash}, but it represents different data: {obj_data}."
                f"The diff is: {diff}. This is {salted_data['salt']} collision."
            )
            """
            salted_data['salt'] = salted_data.get('salt', 0) + 1

    def get_or_none(self, **kwargs):
        # Of objects concurrent imports made twice, the first is taken
        return self.Meta.model.objects.filter(**kwargs).order_by('id').first()

    def create(self):
        return super().create(self.validated_data_and_hash)

    def get_or_create(self):
        hash_value = self.validated_data_and_hash.get('hash')
        obj = self.get_or_none(hash=hash_value)

        if obj:
            return obj, False

        return self.create_or_take(self.validated_data_and_hash)

    def create_or_take(self, data, add_related=None):
        """
        Create the object from data, and its related objects by
        add_related(obj), or take the object with the same hash another
        import committed since this one looked it up.
        """
        obj = self._insert_unless_hash_taken(data)
        if obj is None:
            # The lookup may be cached for this transaction, so read past it.
            with query_cache_disabled():
                obj = self.get_or_none(hash=data['hash'])
            if obj is None:
                msg = f'{self.Meta.model.__name__} with hash {data["hash"]} vanished'
                raise IntegrityError(msg)
            return obj, False
        if add_related is not None:
            add_related(obj)
        return obj, True

    def _insert_unless_hash_taken(self, data):
        """
        Insert the object, or return None if an object with its hash is there.

        An object another import has inserted but not committed holds this
        insert until that import ends, and is then taken. ON CONFLICT does so
        without failing the statement, so no savepoint is needed to keep the
        import's transaction usable, and a savepoint costs several times the
        insert: django-cachalot does its own bookkeeping on each one.

        Two imports each waiting on an insert of the other one end in a
        deadlock instead, which the database breaks by aborting one of them.

        The insert goes past Model.save(), so post_save is not sent.
        """
        model = self.Meta.model
        opts = model._meta
        obj = model(**data)
        fields = [field for field in opts.local_concrete_fields if not field.primary_key]
        connection = connections[router.db_for_write(model)]
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            cursor.execute(
                f'INSERT INTO {quote(opts.db_table)} '
                f'({", ".join(quote(field.column) for field in fields)}) '
                f'VALUES ({", ".join(["%s"] * len(fields))}) '
                f'ON CONFLICT ({quote(opts.get_field("hash").column)}) DO NOTHING '
                f'RETURNING {quote(opts.pk.column)}',
                [
                    field.get_db_prep_save(field.pre_save(obj, add=True), connection)
                    for field in fields
                ],
            )
            row = cursor.fetchone()
        if row is None:
            return None
        obj.pk = row[0]
        obj._state.adding = False
        obj._state.db = connection.alias
        return obj

    @property
    def validated_data_and_hash(self):
        if not hasattr(self, '_validated_data_and_hash'):
            msg = 'You must call `.is_valid()` before accessing `.validated_data_and_hash`.'
            raise AssertionError(msg)
        return self._validated_data_and_hash

    def update_hash(self, hasher=DEFAULT_HASHER):
        if self.instance is None:
            msg = (
                'You can call `.update_hash()` only if '
                'an `instance` keyword argument is passed to a serializer.'
            )
            raise AssertionError(msg)

        return self.update(self.instance, {'hash': self.create_hash(self.data, hasher=hasher)})

    @transaction.atomic
    def update(self, instance, validated_data, hasher=DEFAULT_HASHER):
        instance = super().update(instance, validated_data)
        if 'hash' not in validated_data:
            return self.update_hash(hasher=hasher)
        return instance

    @classmethod
    def update_hash_for_many(cls, instances=None):
        if instances is None:
            instances = []
        if not instances:
            instances = cls.Meta.model.objects.all()

        for instance in instances:
            cls(instance=instance).update_hash()

        # TODO: with Django 2.2+
        return bulk_update(instances, update_fields=['hash'])
