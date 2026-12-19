# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from datetime import timezone

from django.core.management import call_command
from django.db import transaction

from bublik.core.datetime_formatting import get_run_tz, to_db_format, utc_ts_to_dt
from bublik.core.exceptions import ImportrunsError
from bublik.core.importruns import ImportMode, identify_run
from bublik.core.importruns.live.plan_tracking import PlanItem
from bublik.core.importruns.milog import HandlerArtifacts, results_with_measurements
from bublik.core.importruns.stats import collect_import_stats, counted
from bublik.core.importruns.utils import MeasureTime
from bublik.core.logging import get_task_or_server_logger
from bublik.core.run.objects import (
    add_iteration,
    add_iteration_result,
    add_meta_results,
    add_tags,
    add_test,
    clear_run_count,
    del_blank_iteration_results,
    del_unfilled_blank_iteration_results,
    get_blank_iteration_results,
    get_expectation,
    obtained_result_metas,
    replace_meta_results,
    replace_tags,
    set_run_count,
    set_run_import_mode,
)
from bublik.data.models import TestIterationResult


# The types of the metas of an item that come from its log
ITERATION_META_TYPES = (
    'objective',
    'requirement',
    'artifact',
    'count',
    'result',
    'verdict',
    'err',
)


@MeasureTime('handling iterations')
def handle_iterations(run_log, run, project_id, tests_nums_prologues, reimport):
    # Only the results having some may have measurements to remove on a reimport
    measured_results = results_with_measurements(run) if reimport else set()
    if measured_results and not any(item.get('measurements') for item in log_items(run_log)):
        # Such a log tells nothing about the measurements of a run imported before,
        # as it may have been generated without them
        logger = get_task_or_server_logger()
        logger.warning(
            'the log has no measurements, so the measurements and charts of the run '
            'saved before are kept',
        )
        measured_results = set()
    for iteration_data in run_log['iters']:
        handle_iteration(
            iteration_data,
            run,
            project_id,
            None,
            None,
            None,
            0,
            tests_nums_prologues,
            reimport,
            measured_results,
        )


def handle_iteration_metas(iteration_result, data, prologue_count, reimport):
    """
    Save the objective, requirements, artifacts, prologue count and obtained
    result of an item.

    An earlier import of the run may have had a different log, and its metas of
    the item must not stay next to the ones of this import.
    """
    obtained_result = data['obtained']['result']
    artifacts = obtained_result.get('artifacts') or []
    metas = [
        ('objective', None, data['objective'], 0),
        *(('requirement', None, requirement, 0) for requirement in data['reqs']),
        *(('artifact', None, artifact, 0) for artifact in artifacts),
        *obtained_result_metas(
            obtained_result['status'],
            obtained_result.get('verdicts'),
            data['err'],
        ),
    ]
    if prologue_count is not None:
        metas.append(('count', 'expected_items_prologue', str(prologue_count), 0))

    if reimport:
        replace_meta_results(iteration_result, ITERATION_META_TYPES, metas)
    else:
        add_meta_results(iteration_result, metas)


def handle_iteration_measurements(iteration_result, measurements, measured_results):
    """
    Save the measurements and charts of an item.

    An earlier import of the run may have had a different log, and its measurements
    and charts of the item must not stay next to the ones of this import. Only the
    measured results may have such ones.
    """
    handler = HandlerArtifacts(iteration_result)
    if iteration_result.id in measured_results:
        handler.replace_mi_artifacts(measurements)
    elif measurements:
        handler.handle_mi_artifacts(measurements)


@counted('iter_obj')
def handle_iteration(  # noqa: PLR0913, PLR0917
    data,
    run,
    project_id,
    parent_iteration,
    parent_package,
    parent_test,
    parent_depth,
    tests_nums_prologues,
    reimport,
    measured_results,
):
    if not data['name'] and data['type'] == 'session':
        data['name'] = 'session'

    test = add_test(data['name'], data['type'], parent_test)

    iteration = add_iteration(
        test,
        data['params'],
        data['hash'],
        parent_iteration,
        parent_depth,
    )

    start_ts, end_ts = (
        (
            utc_ts_to_dt(data[utc_ts_key], timezone.utc)
            if utc_ts_key in data
            else to_db_format(data[local_ts_key])
            .replace(tzinfo=get_run_tz(run))
            .astimezone(timezone.utc)
        )
        for utc_ts_key, local_ts_key in [('start_ts_utc', 'start_ts'), ('end_ts_utc', 'end_ts')]
    )

    iteration_result = add_iteration_result(
        project_id,
        start_ts,
        end_ts,
        iteration,
        run,
        parent_package,
        data['tin'],
        data['test_id'],
    )

    obtained = data['obtained']
    obtained_result = obtained['result']

    # Logs without an execution plan have no plan IDs
    plan_id = data.get('plan_id')
    prologue_count = (
        tests_nums_prologues[plan_id]
        if plan_id in tests_nums_prologues
        and obtained_result['status'] not in ['PASSED', 'FAKED']
        else None
    )
    handle_iteration_metas(iteration_result, data, prologue_count, reimport)

    expectations = []
    expected = data.get('expected')
    if expected:
        # Top-level key and notes apply to every expected result,
        # per-result ones apply only to the result they belong to.
        common_keys = [expected['key']] if 'key' in expected else []
        common_notes = [expected['notes']] if 'notes' in expected else []
        for expected_result in expected['results']:
            keys = common_keys.copy()
            if 'key' in expected_result:
                keys.append(expected_result['key'])
            notes = common_notes.copy()
            if 'notes' in expected_result:
                notes.append(expected_result['notes'])
            expectations.append(
                get_expectation(
                    iteration_result,
                    expected_result['status'],
                    expected_result.get('verdicts'),
                    expected.get('tag_expression'),
                    keys,
                    notes,
                ),
            )
    else:
        keys = [obtained['key']] if 'key' in obtained else []
        if 'key' in obtained_result:
            keys.append(obtained_result['key'])
        notes = [obtained['notes']] if 'notes' in obtained else []
        if 'notes' in obtained_result:
            notes.append(obtained_result['notes'])
        expectations.append(
            get_expectation(
                iteration_result,
                obtained_result['status'],
                obtained_result.get('verdicts'),
                obtained.get('tag_expression'),
                keys,
                notes,
            ),
        )

    if reimport:
        # An earlier import of the run may have had a different log, or the fix
        # for bug #318 may have changed the set of metas identifying an expectation
        # for the same data: only the expectations that differ are removed or added.
        iteration_result.expectations.set(expectations)
    else:
        iteration_result.expectations.add(*expectations)

    handle_iteration_measurements(
        iteration_result,
        data.get('measurements') or [],
        measured_results,
    )

    if not data['iters']:
        return
    for child_data in data['iters']:
        handle_iteration(
            child_data,
            run,
            project_id,
            iteration,
            iteration_result,
            test,
            parent_depth + 1,
            tests_nums_prologues,
            reimport,
            measured_results,
        )


def log_items(run_log):
    """Go through all the items of a log, including the nested ones."""
    items = list(run_log.get('iters') or [])
    while items:
        item = items.pop()
        yield item
        items.extend(item.get('iters') or [])


def check_log_is_of_run(run, run_log):
    """
    Make sure that the log imported again into a run is the log of that run.

    The log of a run may differ from the one imported before, but it still holds
    every item of the run that has been imported, with the same execution number,
    test and parameters. Otherwise it must not replace the data of the run: it is
    the log of another run, or the live import numbered the items differently
    because of lost events. The parameters are compared by the iteration hash, if
    both the log and the run have it. Runs of the same iterations in the same
    order are not told apart this way. The items that the live import made up for
    lost events (blank ones) are not checked: the log fills them in, and the ones
    that it does not are removed once the run is completed.
    """
    # Only sessions may have no name, they are imported as 'session'
    in_log = {
        int(item['test_id']): (item['name'] or 'session', item.get('hash'))
        for item in log_items(run_log)
    }

    imported = (
        TestIterationResult.objects.filter(test_run=run)
        .exclude(id__in=get_blank_iteration_results(run).values('id'))
        .values_list('exec_seqno', 'iteration__test__name', 'iteration__hash')
        .order_by('exec_seqno')
    )
    differing = []
    for exec_seqno, name, iteration_hash in imported:
        log_name, log_hash = in_log.get(exec_seqno, (None, None))
        if log_name is None:
            difference = 'missing'
        elif log_name != (name or 'session'):
            difference = f'{log_name} in the log'
        # Sessions and packages have no hash, and neither may tests of some logs
        elif log_hash and iteration_hash and log_hash != iteration_hash:
            difference = 'other parameters in the log'
        else:
            continue
        differing.append(f'{exec_seqno} ({name}): {difference}')
    if differing:
        msg = (
            'the log does not hold the items of the run imported before, so the run '
            'is left as it is: either it is not the log of this run, or the items '
            'were numbered differently because of events lost during the live import'
        )
        shown = 10
        raise ImportrunsError(
            message=msg,
            debug_details=[
                f'Run ID: {run.id}',
                f'Items missing or different in the log ({len(differing)}): '
                + '; '.join(differing[:shown])
                + ('; ...' if len(differing) > shown else ''),
            ],
        )


@MeasureTime('incremental import')
@transaction.atomic
def incremental_import(run_log, project_id, meta_data, run_completed, force):
    logger = get_task_or_server_logger()

    run_start = meta_data.run_start
    run_finish = meta_data.run_finish if run_completed else None

    force_update = False
    run_id = identify_run(meta_data.key_metas)

    if run_id:
        run = TestIterationResult.objects.get(id=run_id)
        was_online = run.import_mode == ImportMode.LIVE
        # It's always OK to add to imports that were originally online
        if run.finish and not was_online and not force:
            return run, False
        # Without its log, only the metadata of the run could be imported again, and
        # what came from the log and is stored next to it would be lost
        if (
            not (run_log and run_log.get('iters'))
            and TestIterationResult.objects.filter(test_run=run).exists()
        ):
            msg = (
                'run logs not found or have no items, so the run already having '
                'results is left as it is'
            )
            raise ImportrunsError(message=msg, debug_details=[f'Run ID: {run.id}'])
        # The log replaces what came from the log imported before, so it must not
        # be the log of another run, with the same key metas
        if run_log:
            check_log_is_of_run(run, run_log)
        if run_completed:
            run.start = run_start
            run.finish = run_finish
            run.project_id = project_id
            run.save()
            force_update = True
            if was_online:
                logger.info('this is a reupload of an online import')
                del_blank_iteration_results(run_id)
            if force:
                logger.info('this is a re-import of an already imported run')
                del_blank_iteration_results(run_id)
            logger.info(f'the run will be fully added, finish timestamp - {run_finish}')
    else:
        run_data = {'test_run': None, 'start': run_start}
        if run_completed:
            run_data['finish'] = run_finish
            logger.info(f'the run will be fully added, finish timestamp - {run_finish}')
        else:
            force_update = True
            logger.info('the run will be partially added')

        run = TestIterationResult.objects.create(**run_data, project_id=project_id)

    set_run_import_mode(run, ImportMode.SOURCE)

    meta_data.handle(run, force_update, run_existed=bool(run_id))

    if not run_log:
        return run, True

    tests_nums_prologues = {}

    if run_log.get('plan'):
        plan_root = PlanItem(run_log['plan'])
        set_run_count(run, 'expected_items', plan_root.tests_num())
        plan_root.tests_num_prologue(tests_nums_prologues, plan_id=0)
    else:
        logger.warning('the execution plan is missing in MI log, or its version is unknown')
        clear_run_count(run, 'expected_items')

    if run_log.get('iters') is not None:
        with collect_import_stats() as stats:
            handle_iterations(
                run_log,
                run,
                project_id,
                tests_nums_prologues,
                reimport=bool(run_id),
            )
        logger.info(f'the number of handled iterations is {stats.counts["iter_obj"]}')
        logger.info(
            f'the number of created iteration objects is {stats.counts["created_iter_obj"]}',
        )
        logger.info(
            'handling measurements during handling iterations took '
            f'[{stats.duration("measurements")}]',
        )
        logger.info(f'the number of handled measurements is {stats.counts["meas_obj"]}')
        logger.info(
            f'the number of created measurement objects is {stats.counts["created_meas_obj"]}',
        )
        logger.info(
            'the number of created measurement result objects is '
            f'{stats.counts["created_meas_res_obj"]}',
        )
        logger.info(
            'the number of deleted measurement result and chart view objects is '
            f'{stats.counts["deleted_meas_res_obj"]}',
        )
    else:
        logger.info('there is no iterations in this run. Skip handling.')

    if run_id and run_completed:
        del_unfilled_blank_iteration_results(run)

    tags = run_log.get('tags') or {}
    if run_id and tags:
        # An earlier import of the run may have had a different log, and its tags
        # must not stay next to the ones of this import
        replace_tags(run, tags)
    else:
        # A log without tags tells nothing about the tags of a run imported before:
        # they may have come from elsewhere, such as the add_tags command. Some
        # logs have an empty set of tags in this case
        add_tags(run, tags)
    logger.info(f'the number of tags in the log is {len(tags)}')

    # Lazy import: a top-level import would pull core.run.classification in
    # during bublik.data.models init, causing a circular import.
    from bublik.core.run.classification import ClassificationService  # noqa: PLC0415

    ClassificationService.apply_rules_after_import(run)

    call_command('run_cache', 'delete', '-i', run.id, '--logger_out', True)

    return run, True
