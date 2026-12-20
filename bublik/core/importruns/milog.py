# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from itertools import groupby
import json
from typing import ClassVar

from django.db import DatabaseError, InterfaceError

from bublik.core.exceptions import ImportrunsError
from bublik.core.importruns.stats import counted, current_stats, timed
from bublik.core.logging import get_task_or_server_logger
from bublik.core.queries import get_first_or_create
from bublik.core.run.objects import add_meta_result
from bublik.core.shortcuts import serialize
from bublik.data.models import (
    ChartView,
    ChartViewType,
    Measurement,
    MeasurementResult,
    MeasurementResultList,
    Meta,
)
from bublik.data.serializers import (
    MeasurementResultListSerializer,
    MeasurementResultSerializer,
    MeasurementSerializer,
    ViewSerializer,
)


# The models of the measurement data of an item
ITEM_MEASUREMENT_MODELS = (MeasurementResult, MeasurementResultList, ChartView)


class Saver:
    """If a class describes the last level of nesting, it probably wants
    to save data to the database.  This class must be a child of
    the Saver class, It should also implement the save() method.
    """

    single_measurements: ClassVar[list] = []
    list_measurements: ClassVar[list] = []

    def __init__(self, metas):
        self.metas = metas

    def save(self):
        msg = 'Subclass must implement abstract method'
        raise NotImplementedError(msg)

    @staticmethod
    def check_metas_in_measurement(measurement, metas_ids):
        is_exist = True
        for i in metas_ids:
            is_exist &= measurement.metas.filter(id=i).exists()
        return is_exist


class InstanceLevel:
    """The MI log consists of several levels of nesting. The nesting level
    is what is inside the parentheses.
    This class is the base class for describing the level.
    """

    def __init__(self, data, meta_type):
        self.data = []
        for key, value in data.items():
            self.process_value(key, value, meta_type)

    def process_value(self, key, value, meta_type):
        if not isinstance(value, (int, float, str)):
            msg = f'Unexpected value type for "{key}"'
            raise TypeError(msg)

        self.data.append({'name': key, 'type': meta_type, 'value': value})

    def process_dict(self, key, value, meta_type):
        if not isinstance(value, dict):
            msg = f'Unexpected value type for "{key}"'
            raise TypeError(msg)

        for k, v in value.items():
            self.process_value(k, v, meta_type)

    def get_list_of_meta_objects(self):
        metas = []
        for d in self.data:
            meta = Meta.objects.filter(**d)
            metas.append(meta)

        return metas

    @staticmethod
    def pop(data, key, required):
        try:
            value = data.pop(key)
            if value is None:
                msg = f'there is None value by key "{key}"'
                raise ValueError(msg)
            return value
        except KeyError:
            if required:
                msg = f'the required key "{key}" is missing'
                raise KeyError(msg) from KeyError

    def __str__(self):
        res_str = ''
        for d in self.data:
            if d['name'] == 'name':
                res_str += d['value']

        return res_str


class CommonLevel(InstanceLevel):
    key_dict_to_meta_type: ClassVar[dict] = {
        'keys': 'measurement_key',
        'comments': 'measurement_comment',
    }

    key_to_meta_type: ClassVar[dict] = {
        'tool': 'tool',
        'type': 'note',
        'version': 'note',
    }

    required_constants: ClassVar[dict] = {'type': 'measurement', 'version': '1'}

    def __init__(self, mi_log):
        self.is_mi_log_valid(mi_log)

        self.data = []
        for key, value in mi_log.items():
            if key in self.key_dict_to_meta_type:
                meta_type = self.key_dict_to_meta_type.get(key)
                self.process_dict(key, value, meta_type)
            elif key in self.key_to_meta_type:
                meta_type = self.key_to_meta_type.get(key)
                self.process_value(key, value, meta_type)
            else:
                msg = f'Unexpected key "{key}"'
                raise KeyError(msg)

    def is_mi_log_valid(self, mi_log):
        for key, value in self.required_constants.items():
            mi_log_value = mi_log.get(key, None)
            if mi_log_value is None:
                msg = f'There is no required key "{key}"'
                raise KeyError(msg)
            if str(mi_log_value) != value:
                msg = f'Unexpected value of "{mi_log_value}" by "{key}" key'
                raise ValueError(msg)


class ResultLevel(InstanceLevel):
    meta_type = 'measurement_subject'

    def __init__(self, result, parent: CommonLevel):
        self.parent = parent
        super().__init__(result, self.meta_type)


class EntryLevel(InstanceLevel, Saver):
    meta_type = 'measurement_subject'

    def __init__(self, entry, serial, parent: ResultLevel):
        value = InstanceLevel.pop(entry, 'value', True)
        self.serial = serial
        self.parent = parent
        self.value = value

        InstanceLevel.__init__(self, entry, self.meta_type)
        Saver.__init__(self, self.parent.parent.data + self.parent.data + self.data)

    @counted('meas_obj')
    def get_measurement(self):
        measure_serializer = serialize(MeasurementSerializer, {'metas': self.metas})
        measurement, _ = measure_serializer.get_or_create()
        return measurement

    def save(self, test_iter_result):
        measurement = self.get_measurement()
        if len(self.value) > 1:
            mmr_serializer = serialize(
                MeasurementResultListSerializer,
                {
                    'serial': self.serial,
                    'measurement': measurement.id,
                    'result': test_iter_result.id,
                    'value': self.value,
                },
            )
            if measurement not in self.list_measurements:
                self.list_measurements.append(measurement)
        else:
            mmr_serializer = serialize(
                MeasurementResultSerializer,
                {
                    'serial': self.serial,
                    'measurement': measurement.id,
                    'result': test_iter_result.id,
                    'value': self.value[0],
                },
            )
            if measurement not in self.single_measurements:
                self.single_measurements.append(measurement)
        mmr_serializer.is_valid(raise_exception=True)
        mmr, _ = mmr_serializer.get_or_create()
        return mmr


class ViewLevel(InstanceLevel):
    meta_type = 'measurement_view'

    def __init__(self, view):
        super().__init__(view, self.meta_type)


class ViewValueLevel(InstanceLevel, Saver):
    def __init__(self, value, parent: ViewLevel):
        self.find_measurement = None
        self.find_measurement_count = 0
        self.parent = parent

        InstanceLevel.__init__(self, value, 'measurement_subject')
        Saver.__init__(self, parent.data)

    def save(self, test_iter_result, view_type, allow_no_measurement=False):
        if self.find_measurement is None and not allow_no_measurement:
            msg = f'Failed to found result for {self.parent} for {view_type}'
            raise ValueError(msg)

        if self.find_measurement_count > 1:
            msg = f'More than one result found for {self.parent} for {view_type}'
            raise ValueError(msg)

        view_serializer = serialize(ViewSerializer, {'metas': self.metas})
        view, _ = view_serializer.get_or_create()

        chart_view, _ = get_first_or_create(
            ChartView.objects,
            view=view,
            measurement=self.find_measurement,
            result=test_iter_result,
            type=ChartViewType.conv(view_type),
        )
        return chart_view


class ViewAxisXLevel(ViewValueLevel):
    def save(self, test_iter_result):
        auto_seqno = len(self.data) == 1 and self.data[0]['value'] == 'auto-seqno'
        if not auto_seqno:
            metas = self.get_list_of_meta_objects()

            ids = [m.id for meta in metas for m in meta]
            for m in self.list_measurements[:]:
                if Saver.check_metas_in_measurement(m, ids):
                    self.find_measurement_count += 1
                    self.find_measurement = m
                    self.list_measurements_copy.remove(m)

        return ViewValueLevel.save(
            self,
            test_iter_result,
            'axis_x',
            allow_no_measurement=auto_seqno,
        )


class ViewAxisYLevel(ViewValueLevel):
    def __init__(self, value, parent: ViewLevel):
        if isinstance(value, Measurement):
            self.parent = parent
            self.find_measurement = value
            self.find_measurement_count = 1
            Saver.__init__(self, parent.data)
        else:
            super().__init__(value, parent)

    def save(self, test_iter_result):
        if self.find_measurement is None:
            metas = self.get_list_of_meta_objects()
            ids = [m.id for meta in metas for m in meta]
            for m in self.list_measurements:
                if Saver.check_metas_in_measurement(m, ids):
                    self.find_measurement = m
                    self.find_measurement_count += 1

        return ViewValueLevel.save(self, test_iter_result, 'axis_y')


class ViewPointLevel(ViewValueLevel):
    def save(self, test_iter_result):
        metas = self.get_list_of_meta_objects()
        ids = [m.id for meta in metas for m in meta]
        for m in self.single_measurements:
            if Saver.check_metas_in_measurement(m, ids):
                self.find_measurement = m
                self.find_measurement_count += 1

        return ViewValueLevel.save(self, test_iter_result, 'point')


class HandlerArtifacts:
    def __init__(self, test_iter_result):
        self.test_iter_result = test_iter_result
        # The measurement results and chart views saved by this handler
        self.saved = []
        # Whether some of the measurements or charts failed to be saved
        self.failed = False

    def handle(self, artifacts):
        #
        # After fix in script/xml_log_parse
        # this function will be changed.
        #
        for artifact in artifacts:
            try:
                mi_log = json.loads(artifact)
                self.handle_mi_artifact(mi_log)
            except json.decoder.JSONDecodeError:
                self.handle_artifact(artifact)

    def handle_artifact(self, artifact):
        add_meta_result(
            m_data={'type': 'artifact', 'value': artifact},
            mr_data={'result': self.test_iter_result},
        )

    def handle_views(self, views):
        logger = get_task_or_server_logger()
        try:
            for view in views:
                view_type = view.get('type')
                if view_type == 'point':
                    value = InstanceLevel.pop(view, 'value', True)
                elif view_type == 'line-graph':
                    axis_x = InstanceLevel.pop(view, 'axis_x', True)
                    axis_y = InstanceLevel.pop(view, 'axis_y', False)
                else:
                    msg = (
                        f'Unsupported view type: {view_type}. Possible are: point, line-graph.'
                    )
                    raise ImportrunsError(msg)

                viewlvl = ViewLevel(view)
                if view_type == 'point':
                    point_lvl = ViewPointLevel(value, viewlvl)
                    self.saved.append(point_lvl.save(self.test_iter_result))
                else:
                    axis_x_lvl = ViewAxisXLevel(axis_x, viewlvl)
                    Saver.list_measurements_copy = Saver.list_measurements.copy()
                    self.saved.append(axis_x_lvl.save(self.test_iter_result))
                    if axis_y is not None:
                        for y in axis_y:
                            axis_y_lvl = ViewAxisYLevel(y, viewlvl)
                            self.saved.append(axis_y_lvl.save(self.test_iter_result))
                    else:
                        for y in Saver.list_measurements_copy:
                            axis_y_lvl = ViewAxisYLevel(y, viewlvl)
                            self.saved.append(axis_y_lvl.save(self.test_iter_result))
        except (DatabaseError, InterfaceError):
            raise
        except Exception as e:
            self.failed = True
            logger.error(e)
            logger.error('Failed to process views')

    @timed('measurements')
    def handle_mi_artifact(self, artifact):
        logger = get_task_or_server_logger()
        try:
            results = InstanceLevel.pop(artifact, 'results', True)
            views = InstanceLevel.pop(artifact, 'views', False)
            commonlvl = CommonLevel(artifact)

            for result in results:
                entries = InstanceLevel.pop(result, 'entries', True)
                resultlvl = ResultLevel(result, commonlvl)

                def entries_by_measurements(entry):
                    return [entry['aggr'], entry['base_units'], entry['multiplier']]

                entries = sorted(entries, key=entries_by_measurements)
                serial = -1
                for _, entries_group in groupby(entries, key=entries_by_measurements):
                    serial += 1
                    entries_group = list(entries_group)
                    values = []
                    for entry in entries_group:
                        if 'values' in entry:
                            values += entry['values']
                        else:
                            values += [entry['value']]
                    entry = entries_group[0]
                    entry.pop('values', None)
                    entry['value'] = values
                    try:
                        entrylvl = EntryLevel(entry, serial, resultlvl)
                        self.saved.append(entrylvl.save(self.test_iter_result))
                    except KeyError as ke:
                        self.failed = True
                        ke = str(ke).replace("'", '')
                        logger.error(f'invalid MI log format: {ke}')
                    except ValueError as ve:
                        self.failed = True
                        ve = str(ve).replace("'", '')
                        logger.warning(f'{ve}. Check your MI logs.')

            if views is not None:
                self.handle_views(views)

        except (DatabaseError, InterfaceError):
            raise
        except Exception as e:
            self.failed = True
            e = str(e).replace("'", '')
            logger.error(
                f'invalid MI log format: {e}. Handling of the current MI log is completed '
                f'without saving.',
            )
        finally:
            Saver.single_measurements.clear()
            Saver.list_measurements.clear()

    def handle_mi_artifacts(self, artifacts):
        for artifact in artifacts:
            self.handle_mi_artifact(artifact)

    def replace_mi_artifacts(self, artifacts):
        """
        Make the measurement results and chart views of the iteration result the
        ones of the given MI artifacts. The ones that the artifacts still give are
        left as they are, as most items of a run imported again have not changed
        since, and the others are removed, along with repeated rows. If some of them
        fail to be saved, the ones saved before are all kept, as they may be the ones
        that failed.
        """
        self.handle_mi_artifacts(artifacts)
        if self.failed:
            logger = get_task_or_server_logger()
            logger.warning(
                'some measurements or charts of the test iteration result failed to '
                'be saved, so the ones saved before are kept',
            )
            return

        for model in ITEM_MEASUREMENT_MODELS:
            saved_ids = [obj.id for obj in self.saved if isinstance(obj, model)]
            deleted, _ = (
                model.objects.filter(result=self.test_iter_result)
                .exclude(id__in=saved_ids)
                .delete()
            )
            current_stats().incr('deleted_meas_res_obj', deleted)


def results_with_measurements(run):
    """The IDs of the results of a run having measurement results or chart views."""
    ids = set()
    for model in ITEM_MEASUREMENT_MODELS:
        ids.update(
            model.objects.filter(result__test_run=run)
            .values_list('result_id', flat=True)
            .distinct(),
        )
    return ids
