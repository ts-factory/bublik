# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.
from collections import Counter, OrderedDict, defaultdict
from dataclasses import asdict, fields
import json

from django.conf import settings
from django.contrib.postgres.aggregates import ArrayAgg
from django.core.exceptions import ObjectDoesNotExist
from django.db import models
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    Value,
    When,
    prefetch_related_objects,
)
from django.db.models.functions import Concat

from bublik.core.cache import RunCache
from bublik.core.classification import build_rule_result_info, suppressed_subquery
from bublik.core.config.services import ConfigServices
from bublik.core.datetime_formatting import (
    get_period_duration,
    period_to_str,
)
from bublik.core.logging import get_task_or_server_logger
from bublik.core.meta.categorization import get_metas_by_category
from bublik.core.meta.match_references import build_revision_references
from bublik.core.queries import MetaResultsQuery
from bublik.core.references import REF_PATTERN, resolve_ref
from bublik.core.run.compromised import get_compromised_details
from bublik.core.run.data import (
    get_comments_by_runs,
    get_metadata_by_runs,
    get_status_metas_by_runs,
    get_tags_by_runs,
)
from bublik.core.run.dto import (
    RunCompromisedDetails,
    RunDetailsResult,
    RunRevision,
    RunSpecialCategory,
    RunSpecialCategoryValue,
    RunState,
    RunStatsComment,
    RunStatsResult,
    RunStatsValues,
    RunSummaryResult,
    RunSummaryStats,
)
from bublik.core.run.external_links import is_http_url, shorten_url
from bublik.core.run.filter_expression import filter_by_expression
from bublik.core.run.tests_organization import build_test_paths
from bublik.core.utils import key_value_dict_transforming, key_value_list_transforming
from bublik.data.models import (
    GlobalConfigs,
    MeasurementResult,
    Meta,
    MetaResult,
    MetaTest,
    ResultType,
    RuleResult,
    RunConclusion,
    RunStatusByUnexpected,
    TestIterationResult,
)


logger = get_task_or_server_logger()


def get_children(parent, test_results=TestIterationResult.objects, q=None):
    query = Q(parent_package=parent)
    if q:
        query &= q
    return test_results.filter(query).order_by('start')


def passed(results):
    return results.filter(meta_results__meta=Meta.passed)


def failed(results):
    return results.filter(meta_results__meta=Meta.failed)


def skipped(results):
    return results.filter(meta_results__meta__in=Meta.skipped)


def abnormal(results):
    return results.filter(meta_results__meta__in=Meta.abnormal)


def generate_result(
    test_iter_res,
    parent,
    period,
    path,
    info,
    objectives,
    run_results,
    available_req_metas,
):
    test = test_iter_res.iteration.test
    test_name = test.name
    path = [*path, test_name]
    parent_id = test_iter_res.parent_package.id if test_iter_res.parent_package else None

    test_iter_res_info = {
        'result_id': test_iter_res.id,
        'exec_seqno': test_iter_res.exec_seqno,
        'parent_id': parent_id,
        'type': test.get_result_type_display(),
        'test_id': test.id,
        'test_name': test_name,
        'period': period_to_str(period),
        'path': path,
        'objective': objectives.get(test_iter_res.id, ''),
        'children': [],
        'stats': {
            'passed': 0,
            'failed': 0,
            'passed_unexpected': 0,
            'failed_unexpected': 0,
            'skipped': 0,
            'skipped_unexpected': 0,
            'abnormal': 0,
            # The failures nobody has classified. Not one more kind of result:
            # they are counted above too, but for those with a status of no
            # group (UNSPEC), which are counted here only.
            'untriaged': 0,
        },
    }

    if ResultType.inv(test_iter_res.iteration.test.result_type) == ResultType.TEST:
        finish_filter = {}
        if period[1] is not None:
            finish_filter['finish__lte'] = period[1]

        test_iterations = run_results.filter(
            iteration__test__name=test_iter_res.iteration.test.name,
            parent_package=parent,
            start__gte=period[0],
            **finish_filter,
        )

        # filter tests by requirements
        for req_meta in available_req_metas:
            test_iterations = test_iterations.filter(meta_results__meta=req_meta)

        if not test_iterations:
            test_iter_res_info = None
        else:
            all_passed = passed(test_iterations).count()
            all_failed = failed(test_iterations).count()
            all_skipped = skipped(test_iterations).count()
            all_abnormal = abnormal(test_iterations).count()

            # Subtract effectively-expected results (stamped by an expected rule
            # on an open issue) from the unexpected set.
            unexpected = (
                test_iterations.filter(meta_results__meta__type='err')
                .exclude(Exists(suppressed_subquery()))
                .distinct()
            )

            passed_unexpected = passed(unexpected).distinct().count()
            failed_unexpected = failed(unexpected).distinct().count()
            skipped_unexpected = skipped(unexpected).distinct().count()

            test_iter_res_info['stats']['passed'] = all_passed - passed_unexpected
            test_iter_res_info['stats']['failed'] = all_failed - failed_unexpected
            test_iter_res_info['stats']['passed_unexpected'] = passed_unexpected
            test_iter_res_info['stats']['failed_unexpected'] = failed_unexpected
            test_iter_res_info['stats']['skipped'] = all_skipped - skipped_unexpected
            test_iter_res_info['stats']['skipped_unexpected'] = skipped_unexpected
            test_iter_res_info['stats']['abnormal'] = all_abnormal
            test_iter_res_info['stats']['untriaged'] = test_iterations.untriaged().count()

    else:
        children = run_results.filter(parent_package=test_iter_res)

        prev_child = None
        for child in children:
            if prev_child:
                prev_child_name = prev_child['test_iter_obj'].iteration.test.name
                child_name = child.iteration.test.name
                child_result_type = child.iteration.test.result_type
                if prev_child_name == child_name and child_result_type == ResultType.conv(
                    ResultType.TEST,
                ):
                    prev_child['finish'] = child.finish
                    continue

                generate_result(
                    prev_child['test_iter_obj'],
                    test_iter_res,
                    (prev_child['start'], prev_child['finish']),
                    path,
                    prev_child['info'],
                    objectives,
                    run_results,
                    available_req_metas,
                )

            prev_child = {
                'test_iter_obj': child,
                'info': test_iter_res_info,
                'start': child.start,
                'finish': child.finish,
            }

        if prev_child:
            generate_result(
                prev_child['test_iter_obj'],
                test_iter_res,
                (prev_child['start'], prev_child['finish']),
                path,
                prev_child['info'],
                objectives,
                run_results,
                available_req_metas,
            )

        # The untriaged with a status of one of the groups are counted among the
        # rest already, and the others (UNSPEC) are counted nowhere else: alone,
        # they do not make a package one that ran something.
        if not any(
            count
            for counter, count in test_iter_res_info['stats'].items()
            if counter != 'untriaged'
        ):
            test_iter_res_info = None

    if info:
        if test_iter_res_info:
            info['children'].append(test_iter_res_info)
            for result in info['stats']:
                info['stats'][result] += test_iter_res_info['stats'][result]
    else:
        info = test_iter_res_info

    return info


def get_run_stats_detailed_with_comments(run_id, requirements):
    run_stats = get_run_stats_detailed(run_id, requirements)
    if run_stats is None:
        return None

    tests_comments = get_tests_comments(run_id)
    add_comments(run_stats, tests_comments)
    return _run_stats_data_to_result(run_stats)


def _run_stats_data_to_result(stats_data):
    return RunStatsResult(
        result_id=stats_data['result_id'],
        exec_seqno=stats_data['exec_seqno'],
        parent_id=stats_data['parent_id'],
        type=stats_data['type'],
        test_id=stats_data['test_id'],
        test_name=stats_data['test_name'],
        period=stats_data['period'],
        duration=get_period_duration(stats_data['period']),
        path=stats_data['path'],
        objective=stats_data['objective'],
        children=[_run_stats_data_to_result(child) for child in stats_data.get('children', [])],
        stats=RunStatsValues(**stats_data['stats']),
        comments=[RunStatsComment(**comment) for comment in stats_data.get('comments', [])],
    )


def add_comments(node, tests_comments):
    """
    Add a list of comments to each node. The comment format is
    {
        'comment_id': <meta_id>,
        'updated': <metatest_updated>,
        'serial': <metatest_serial>,
        'comment': <meta_value>
    }
    The order of comments is determined by the serial value.
    """
    if node:
        node['comments'] = tests_comments.get(node['test_id'], [])
        node['comments'] = [
            json.loads(comment) if isinstance(comment, str) else comment
            for comment in node['comments']
        ]
        node['comments'] = sorted(node['comments'], key=lambda x: x['serial'])
        for child in node['children']:
            add_comments(child, tests_comments)


def _has_every_counter(run_stats):
    """
    Whether cached statistics carry every counter. The statistics of a
    finished run are cached for good, so the ones cached before a counter
    was added lack it.
    """
    return set(run_stats['stats']) == {field.name for field in fields(RunStatsValues)}


def get_run_stats_detailed(run_id, requirements=None):
    requirements = requirements or {}
    if requirements:
        requirements = set(requirements.split(settings.QUERY_DELIMITER))
        stats_cache = RunCache.by_id(run_id, 'stats_reqs')
        run_stats = stats_cache.data.get('stats') if stats_cache.data else None
        requirements_cached = stats_cache.data.get('reqs') if stats_cache.data else None
    else:
        stats_cache = RunCache.by_id(run_id, 'stats')
        run_stats = stats_cache.data
    # Recalculate statistics if they are not cached, are cached without a counter
    # added since, or do not match the given requirements
    if (
        not run_stats
        or not _has_every_counter(run_stats)
        or (requirements and requirements != requirements_cached)
    ):
        run_results = (
            TestIterationResult.objects.filter(test_run=run_id)
            .order_by('start')
            .select_related('iteration__test')
        )
        main_package = run_results.filter(parent_package__isnull=True).first()
        if not main_package:
            return None

        # get objectives for all run iterations at once
        objectives = dict(
            Meta.objects.filter(
                metaresult__result__test_run=run_id,
                type='objective',
            ).values_list('metaresult__result__id', 'value'),
        )

        # get metadata matching passed requirements for further test filtering
        available_req_metas = []
        for requirement in requirements:
            try:
                available_req_metas.append(
                    Meta.objects.get(type='requirement', value=requirement),
                )
            except ObjectDoesNotExist:
                return None

        run_stats = generate_result(
            test_iter_res=main_package,
            parent=None,
            period=(main_package.start, main_package.finish),
            path=[],
            info=None,
            objectives=objectives,
            run_results=run_results,
            available_req_metas=available_req_metas,
        )

        stats_cache.data = (
            run_stats if not requirements else {'reqs': requirements, 'stats': run_stats}
        )

    return run_stats


def get_tests_comments(run_id):
    """
    Return all run test comments in the format
    {
        'test_id': [
            {
                'metatest_id': <metatest_id>,
                'metatest__serial': <metatest__serial>,
                'value': <meta_value>,
            }, ...
        ], ...
    }
    """
    test_ids = list(
        (
            TestIterationResult.objects.filter(test_run=run_id)
            .order_by('start')
            .select_related('iteration__test')
        ).values_list('iteration__test__id', flat=True),
    )
    project_id = (
        TestIterationResult.objects.filter(id=run_id)
        .values_list('project__id', flat=True)
        .get()
    )
    return dict(
        MetaTest.objects.filter(
            meta__type='comment',
            test__id__in=test_ids,
            project_id=project_id,
        )
        .values('test__id')
        .annotate(
            comment_list=ArrayAgg(
                Concat(
                    Value('{"comment_id": "'),
                    F('meta__id'),
                    Value('", "updated": "'),
                    F('updated'),
                    Value('", "serial": "'),
                    F('serial'),
                    Value('", "comment": '),
                    F('meta__value'),
                    Value('}'),
                    output_field=models.JSONField(),
                ),
            ),
        )
        .values_list('test__id', 'comment_list'),
    )


def get_test_runs(
    start_date=None,
    finish_date=None,
    tags=None,
    exclude_label=None,
    order_by='-start',
    escape_compromised=True,
):
    """
    Get test runs filtered by date and tags with possibility to exclude runs
    which contain `exclude_label` in meta labels.
    """

    runs = TestIterationResult.objects.filter(test_run=None)
    if escape_compromised:
        runs = runs.exclude(meta_results__meta__name='compromised')
    if start_date:
        runs = runs.filter(start__date__gte=start_date)
    if finish_date:
        runs = runs.filter(finish__date__lte=finish_date)

    if tags:
        runs = runs.values('id')
        runs = filter_by_expression(runs, tags)
        runs = TestIterationResult.objects.filter(id__in=runs)

    if exclude_label:
        runs = runs.exclude(
            meta_results__meta__type='label',
            meta_results__meta__value__contains=exclude_label,
        )

    if order_by:
        runs = runs.order_by(order_by)

    return runs


def count_by_runs(results):
    """
    Count results by runs as following: {run_id: count, }.
    Runs with no results are left out.
    """

    return dict(
        results.values('test_run_id')
        .annotate(count=Count('id', distinct=True))
        .values_list('test_run_id', 'count'),
    )


def calculate_stats_by_runs(run_ids):
    """
    Calculate run statistics as following: {run_id: stats, }.
    Unlike get_stats_by_runs(), it doesn't use the cache.
    """

    results = TestIterationResult.objects.filter(
        test_run__in=run_ids,
        iteration__hash__isnull=False,
    )
    total_by_runs = count_by_runs(results)
    # Subtract effectively-expected results (stamped by an expected rule on
    # an open issue) from the unexpected count.
    unexpected_by_runs = count_by_runs(
        results.filter(meta_results__meta__type='err').exclude(Exists(suppressed_subquery())),
    )

    plans_by_runs = defaultdict(list)
    for run_id, tests_num in MetaResult.objects.filter(
        result__in=run_ids,
        meta__name='expected_items',
        meta__type='count',
    ).values_list('result_id', 'meta__value'):
        plans_by_runs[run_id].append(tests_num)

    prologues_not_passed_by_runs = Counter()
    for run_id, tests_num in MetaResult.objects.filter(
        result__test_run__in=list(plans_by_runs),
        meta__name='expected_items_prologue',
    ).values_list('result__test_run_id', 'meta__value'):
        prologues_not_passed_by_runs[run_id] += int(tests_num)

    stats_by_runs = {}
    for run_id in run_ids:
        stats = {
            'total': total_by_runs.get(run_id, 0),
            'unexpected': unexpected_by_runs.get(run_id, 0),
        }
        # An ambiguous plan is not taken into account
        if len(plans_by_runs[run_id]) == 1:
            plan_tests_num = int(plans_by_runs[run_id][0])
            stats['total_expected'] = plan_tests_num
            actual_tests_num = stats['total'] + prologues_not_passed_by_runs[run_id]
            stats['progress'] = actual_tests_num / plan_tests_num
        stats_by_runs[run_id] = stats
    return stats_by_runs


def get_stats_by_runs(runs):
    """
    Prepare run statistics as following: {run_id: stats, }.
    Those not cached yet are calculated for all runs at once.
    """

    caches = {run.id: RunCache.by_obj(run, 'stats_sum') for run in runs}
    stats_by_runs = {run_id: cache.data for run_id, cache in caches.items() if cache.data}

    not_cached_ids = [run_id for run_id in caches if run_id not in stats_by_runs]
    if not_cached_ids:
        for run_id, stats in calculate_stats_by_runs(not_cached_ids).items():
            caches[run_id].data = stats
            stats_by_runs[run_id] = stats
    return stats_by_runs


def get_run_stats(run):
    return get_stats_by_runs([run])[run.id]


def get_run_stats_summary(stats):
    if not stats:
        return None

    tests_total = stats['total']
    tests_total_nok = stats['unexpected']
    tests_total_ok = tests_total - tests_total_nok

    try:
        tests_total_plan_percent = round(stats['progress'] * 100)
    except KeyError:
        tests_total_plan_percent = None

    if tests_total != 0:
        tests_total_ok_percent = round(tests_total_ok * 100 / tests_total)
        tests_total_nok_percent = round(tests_total_nok * 100 / tests_total)
    else:
        tests_total_ok_percent = 0
        tests_total_nok_percent = 0

    if not tests_total_nok_percent and tests_total_nok:
        tests_total_nok_percent += 1
        tests_total_ok_percent -= 1
    elif not tests_total_ok_percent and tests_total_ok:
        tests_total_ok_percent += 1
        tests_total_nok_percent -= 1

    return RunSummaryStats(
        tests_total=tests_total,
        tests_total_plan_percent=tests_total_plan_percent,
        tests_total_ok=tests_total_ok,
        tests_total_ok_percent=tests_total_ok_percent,
        tests_total_nok=tests_total_nok,
        tests_total_nok_percent=tests_total_nok_percent,
    )


def get_expected_results(result):
    expected_results = []
    for expectation in result.expectations.all():
        # The metas are picked out of the loaded ones rather than queried by
        # type, so that a prefetched set (see generate_results_details())
        # takes no queries. The first meta of a type is the one with the
        # lowest ID, the verdicts go in the order of their serials.
        meta_expect = sorted(expectation.expectmeta_set.all(), key=lambda em: em.pk)
        expected_result = {
            'result_type': None,
            'verdicts': [],
            'keys': [],
            'notes': [],
        }

        result_metas = [em.meta for em in meta_expect if em.meta.type == 'result']
        if not result_metas:
            continue
        expected_result['result_type'] = result_metas[0].value

        expected_result['verdicts'] = [
            em.meta.value
            for em in sorted(meta_expect, key=lambda em: em.serial)
            if em.meta.type == 'verdict_expected'
        ]

        expected_result['notes'] = [
            em.meta.value
            for em in sorted(meta_expect, key=lambda em: em.serial)
            if em.meta.type == 'note'
        ]

        key_metas = [em.meta for em in meta_expect if em.meta.type == 'key']
        if key_metas:
            key_string = key_metas[0].name

            for match in REF_PATTERN.finditer(key_string):
                ref = match.group(0)
                # Add the information that is before the first ref
                key_info_part = key_string.partition(ref)[0]
                if key_info_part:
                    key_part = {'name': key_info_part, 'url': None}
                    expected_result['keys'].append(key_part)

                resolved = resolve_ref(ref, result.project.id)
                if resolved is not None:
                    ref_type, ref_tail, url = resolved
                    expected_result['keys'].append(
                        {'name': f'{ref_type}:{ref_tail}', 'url': url}
                    )

                # Trim the key string by the current ref
                key_string = key_string.partition(ref)[2]

            # Add what is left in the key string
            if key_string:
                expected_result['keys'].append({'name': key_string, 'url': None})

        expected_results.append(expected_result)
    return expected_results


def get_nok_results_distribution(run):
    unexpected_result = MetaResult.objects.filter(result__id=OuterRef('id'), meta__type='err')
    return (
        TestIterationResult.objects.filter(
            test_run=run,
            iteration__test__result_type=ResultType.conv('test'),
        )
        .annotate(
            _has_err=Exists(unexpected_result),
            # Only the stamps of this run: unscoped, Postgres hashes every
            # suppressing stamp of the database to answer it.
            _suppressed=Exists(suppressed_subquery().filter(result__test_run=run)),
            is_nok=Case(
                When(_has_err=True, _suppressed=False, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .values_list('is_nok', flat=True)
        .order_by('id')
    )


def generate_results_details(test_results):
    test_results = list(test_results)
    # The relations the rows read, prefetched for the whole batch at once, so
    # that callers hand over a bare queryset.
    prefetch_related_objects(
        test_results,
        'project',
        'test_run',
        'iteration__test',
        'iteration__test_arguments',
        'expectations__expectmeta_set__meta',
        'meta_results__meta',
        Prefetch(
            'rule_results',
            queryset=RuleResult.objects.select_related('issue_rule__issue').order_by('id'),
        ),
    )
    with_measurements = set(
        MeasurementResult.objects.filter(
            result_id__in=[tr.id for tr in test_results],
        ).values_list('result_id', flat=True),
    )
    test_ids = {tr.iteration.test_id for tr in test_results if tr.iteration}
    test_paths = build_test_paths(test_ids)
    # Resolved once per issue rather than once per stamp (see
    # build_rule_result_info()).
    bug_urls = {}

    # Gather all results details
    results_details = []
    for test_result in test_results:
        result_id = test_result.id
        iteration = test_result.iteration
        # Run/session/package nodes are also TestIterationResult rows but carry
        # no iteration; guard every iteration-derived field below.
        iteration_id = iteration.id if iteration else None
        project = test_result.project

        # Handle expected result
        expected_results_data = get_expected_results(test_result)

        # Handle obtained result and comments
        result_type = None
        verdicts = []
        artifacts = []
        comments = []
        requirements = []
        has_err = False

        # The verdicts go in the order of their serials, whatever the order they were
        # saved in
        for meta_result in sorted(
            test_result.meta_results.all(),
            key=lambda mr: (mr.serial, mr.id),
        ):
            if meta_result.meta.type == 'result':
                result_type = meta_result.meta.value
            elif meta_result.meta.type == 'verdict':
                verdicts.append(meta_result.meta.value)
            elif meta_result.meta.type == 'artifact':
                artifacts.append(meta_result.meta.value)
            elif meta_result.meta.type == 'note':
                comments.append(meta_result.meta.value)
            elif meta_result.meta.type == 'requirement':
                requirements.append(meta_result.meta.value)
            elif meta_result.meta.type == 'err':
                has_err = True

        obtained_result_data = {
            'result_type': result_type,
            'verdicts': verdicts,
        }

        # Handle parameters
        parameters = {}
        if iteration:
            for test_argument in iteration.test_arguments.all():
                parameters[test_argument.name] = test_argument.value
        parameters = OrderedDict(sorted(parameters.items()))
        # A list: a generator is empty for whoever serializes the details twice.
        parameters_list = list(key_value_dict_transforming(parameters))

        # Classifications stamped on this result: needed both to list them for
        # display and to compute effective_expected (suppressed by an expected
        # rule on an open issue).
        rule_results = list(test_result.rule_results.all())
        issues = [asdict(build_rule_result_info(rr, bug_urls)) for rr in rule_results]
        effective_expected = any(rr.is_suppressing for rr in rule_results)

        data = {
            'name': iteration.test.name if iteration else None,
            'path': test_paths.get(iteration.test_id, '') if iteration else None,
            'result_id': result_id,
            'run_id': test_result.root.id if test_result.root else None,
            'project_id': project.id if project else None,
            'project_name': project.name if project else None,
            'iteration_id': iteration_id,
            'start': test_result.start,
            'obtained_result': obtained_result_data,
            'expected_results': expected_results_data,
            'artifacts': artifacts,
            'parameters': parameters_list,
            'comments': comments,
            'requirements': requirements,
            'has_error': has_err and not effective_expected,
            'has_measurements': result_id in with_measurements,
            'issues': issues,
            'effective_expected': effective_expected,
        }

        results_details.append(data)

    return results_details


def generate_result_details(test_result):
    details = generate_results_details([test_result])[0]
    # Given for a single result only: in a list the iterations of a test
    # would repeat the same text. The metas are prefetched above.
    # A result should have one objective, but a reimport can leave the earlier
    # ones next to it, so the newest one is taken, even if it is empty.
    newest = max(
        (mr for mr in test_result.meta_results.all() if mr.meta.type == 'objective'),
        key=lambda mr: mr.id,
        default=None,
    )
    details['objective'] = (newest.meta.value if newest else None) or ''
    return details


def get_run_status(run):
    return get_status_metas_by_runs([run])[run.id].status


def get_states_by_runs(runs):
    """
    Prepare run states as following: {run_id: RunState, }.
    The data they are made of is got for all runs at once.
    """

    stats_by_runs = get_stats_by_runs(runs)
    status_metas_by_runs = get_status_metas_by_runs(runs)

    states_by_runs = {}
    for run in runs:
        stats = stats_by_runs[run.id]
        status_metas = status_metas_by_runs[run.id]
        status_by_nok, unexpected_percent = RunStatusByUnexpected.identify(
            stats,
            run.project_id,
        )
        conclusion, conclusion_reason = RunConclusion.identify(
            status_metas.status,
            status_by_nok,
            unexpected_percent,
            status_metas.compromised,
            status_metas.driver_unload,
            run.project_id,
        )
        states_by_runs[run.id] = RunState(
            stats=stats,
            status=status_metas.status,
            status_by_nok=status_by_nok,
            compromised=status_metas.compromised,
            conclusion=conclusion,
            conclusion_reason=conclusion_reason,
        )
    return states_by_runs


def get_run_state(run):
    return get_states_by_runs([run])[run.id]


def get_run_conclusion(run):
    run_state = get_run_state(run)
    return run_state.conclusion, run_state.conclusion_reason


def prepare_special_category_value(meta):
    value = meta.get('value')
    url = value if is_http_url(value) else None
    return RunSpecialCategoryValue(
        name=meta.get('name'),
        value=shorten_url(url) if url else value,
        url=url,
    )


def generate_all_run_details(run):
    logger.debug('[run_details]: enter')
    run_id = run.id
    project = run.project

    run_state = get_run_state(run)
    important_tags, relevant_tags = get_tags_by_runs([run_id])
    category_names = ConfigServices.getattr_from_global(
        GlobalConfigs.PER_CONF.name,
        'SPECIAL_CATEGORIES',
        project.id,
    )
    run_meta_results = run.meta_results.select_related('meta')
    q = MetaResultsQuery(run_meta_results)

    branches = q.metas_query('branch')
    revisions = [
        RunRevision(**revision)
        for revision in build_revision_references(q.revision_related_query(), project.id)
    ]
    labels = q.labels_query(category_names, project.id)
    configurations = list(
        key_value_list_transforming(
            get_metas_by_category(run_meta_results, ['Configuration'], project.id)[
                'Configuration'
            ],
        ),
    )
    categories = [
        RunSpecialCategory(
            name=category,
            values=[prepare_special_category_value(meta) for meta in category_values],
        )
        for category, category_values in get_metas_by_category(
            run_meta_results,
            category_names,
            project.id,
        ).items()
    ]
    compromised_details = get_compromised_details(run)

    logger.debug('[run_details]: preparing resulting dict')
    return RunDetailsResult(
        project_id=project.id,
        project_name=project.name,
        id=run_id,
        start=run.start,
        finish=run.finish,
        duration=run.duration,
        main_package=run.main_package.iteration.test.name if run.main_package else None,
        status=run_state.status,
        status_by_nok=run_state.status_by_nok,
        compromised=(
            RunCompromisedDetails(**compromised_details)
            if compromised_details is not None
            else None
        ),
        conclusion=run_state.conclusion,
        conclusion_reason=run_state.conclusion_reason,
        important_tags=important_tags.get(run_id, []),
        relevant_tags=relevant_tags.get(run_id, []),
        branches=list(key_value_list_transforming(branches)),
        revisions=revisions,
        labels=list(key_value_list_transforming(labels)),
        special_categories=categories,
        configuration=configurations[0] if configurations else None,
    )


def generate_runs_details(runs):
    important_tags, relevant_tags = get_tags_by_runs(runs)
    metadata_by_runs = get_metadata_by_runs(runs)
    comments_by_runs = get_comments_by_runs(runs)
    states_by_runs = get_states_by_runs(runs)

    runs_data = []
    for run in runs:
        run_id = run.id
        run_state = states_by_runs[run_id]
        runs_data.append(
            RunSummaryResult(
                id=run_id,
                project_id=run.project.id,
                project_name=run.project.name,
                start=run.start,
                finish=run.finish,
                duration=run.duration,
                status=run_state.status,
                status_by_nok=run_state.status_by_nok,
                compromised=run_state.compromised,
                conclusion=run_state.conclusion,
                conclusion_reason=run_state.conclusion_reason,
                comment=comments_by_runs.get(run_id),
                metadata=metadata_by_runs.get(run_id, []),
                important_tags=important_tags.get(run_id, []),
                relevant_tags=relevant_tags.get(run_id, []),
                stats=get_run_stats_summary(run_state.stats),
            ),
        )

    return runs_data
