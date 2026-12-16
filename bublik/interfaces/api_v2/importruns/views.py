# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from dataclasses import asdict
from datetime import datetime
import json
import traceback

from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.viewsets import ViewSet

from bublik.core.auth import auth_required
from bublik.core.cache import RunCache
from bublik.core.importruns.live.context import LiveLogContext, LiveLogError
from bublik.core.importruns.source.run_traversal import schedule_runs
from bublik.core.job_task import JobTaskExecutionService
from bublik.core.live_logs.services import LiveLogsService
from bublik.core.live_logs.spool import LiveLogsError, OffsetMismatchError
from bublik.core.logging import get_task_or_server_logger
from bublik.core.shortcuts import get_current_scheme_host_prefix
from bublik.core.utils import create_import_job, get_local_log
from bublik.data.models import TaskExecution
from bublik.interfaces.api_v2.importruns.schemas import importruns_viewset_schema
from bublik.interfaces.api_v2.importruns.serializers import (
    ImportrunsSerializer,
    ImportTaskRevokeSerializer,
)


logger = get_task_or_server_logger()

# A live run's key, as LiveLogsService.start hands it out.
LIVE_KEY = r'(?P<key>[A-Za-z0-9_-]{1,512})'
# Seconds a busy live upload is asked to wait, and one with no room in the spool.
LIVE_RETRY_AFTER = 3
LIVE_NO_ROOM_RETRY_AFTER = 60


@importruns_viewset_schema
class ImportrunsViewSet(ViewSet):
    """
    ViewSet to import run logs.
    """

    @method_decorator(never_cache)
    @action(detail=False, methods=['get', 'post'])
    def source(self, request):
        """
        Creates a Celery task to import a session from the provided URI.
        """
        serializer = ImportrunsSerializer(data=request.query_params)
        serializer.is_valid(raise_exception=True)

        url = serializer.validated_data['url']
        import_job = create_import_job(url)

        try:
            # Schedule Celery tasks
            tasks_data = schedule_runs(
                request=request,
                requesting_host=get_current_scheme_host_prefix(request),
                job_id=import_job.id,
                **serializer.to_importruns_params(),
            )

            return Response(
                data={
                    'job_id': import_job.id,
                    'job_tasks_data': tasks_data,
                },
            )

        finally:
            import_job.finished_at = datetime.now()
            import_job.save()

    @action(detail=False, methods=['post'])
    def revoke(self, request):
        """
        Revokes an unfinished import task.
        """
        serializer = ImportTaskRevokeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        task_id = serializer.validated_data['task_id']
        JobTaskExecutionService.revoke_task(task_id)

        return Response(
            data={
                'task_id': task_id,
                'status': TaskExecution.StatusChoices.REVOKED,
            },
        )

    @action(detail=False, methods=['get'])
    def log(self, request):
        r"""
        Return import logs in JSON.
        Route: /api/v2/importruns/log/?task_id=<task_id\>.
        """

        task_id = request.query_params.get('task_id')

        logpath = get_local_log(task_id)

        with open(logpath) as f:
            lines = f.readlines()

        json_log = []
        for line in lines:
            try:
                json_line = json.loads(line)
            except json.decoder.JSONDecodeError:
                logger.warning(
                    f'Incorrect log format: {line[:-1]}. Expecting '
                    f'{{"asctime": "...", "levelname": "...", '
                    f'"module": "...", "message": "..."}}',
                )
                line = (
                    f'{{"asctime": "0000-00-00 00:00:00,000", "levelname": "INFO",'
                    f'"module": "console", "message": {json.dumps(line[:-1])}}}'
                )
                json_line = json.loads(line)
            json_log.append(json_line)

        return Response(data=json_log)

    @method_decorator(never_cache)
    @action(detail=False, methods=['get', 'post'], url_path='live')
    @auth_required(as_admin=True)
    def live(self, request):
        """
        GET: whether live uploads are on, and their limits.
        POST: start a live run. JSON body: ``meta_data`` (the contents of
        meta_data.json) and optional ``project`` (name; defaults to the
        PROJECT meta). Answers the run's ``key``, the ``offset`` to upload
        from, its ``run_path`` and ``run_id`` (null until the uploaded log has
        started the run). Repeating it for the same run is safe.
        """
        if request.method == 'GET':
            return Response(_live_capabilities(LiveLogsService.capabilities()))
        data = request.data if isinstance(request.data, dict) else {}
        return _live_response(
            lambda: asdict(LiveLogsService.start(data.get('meta_data'), data.get('project'))),
        )

    @method_decorator(never_cache)
    @action(detail=False, methods=['put'], url_path=f'live/{LIVE_KEY}', parser_classes=[])
    @auth_required(as_admin=True)
    def live_append(self, request, key=None):
        """
        Append bytes to a live run's raw log at ``?offset=N``, which must be
        the log's size. The body is the raw log's bytes from there, optionally
        with ``Content-Encoding: gzip``. Answers the new ``offset`` and the
        ``run_id`` as far as the run is imported (null until its import has
        started the run; uploads are imported in the background by default);
        409 with the right ``offset`` if N is not it; 413 if the chunk, or the
        run, is over its cap, for good; 507 if the spool has no room for now.
        """
        try:
            offset = int(request.query_params.get('offset', ''))
        except ValueError:
            return Response({'message': 'offset must be a number'}, status=400)
        limit = LiveLogsService.capabilities().chunk_max or 0
        length = int(request.META.get('CONTENT_LENGTH') or 0)
        if limit and length > limit:
            msg = f'the chunk is over the {limit} byte limit'
            return Response({'message': msg}, status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        body = request.stream.read(limit + 1) if request.stream is not None else b''
        encoding = request.META.get('HTTP_CONTENT_ENCODING')
        return _live_response(
            lambda: asdict(LiveLogsService.append(key, offset, body, encoding)),
        )

    @method_decorator(never_cache)
    @action(detail=False, methods=['post'], url_path=f'live/{LIVE_KEY}/upload-url')
    @auth_required(as_admin=True)
    def live_upload_url(self, request, key=None):
        """
        Where to put the next chunk of a live run's raw log in S3 oneself:
        ``?offset=N&size=M`` (M bytes of log from N, the log's size). Answers
        a ``url`` to PUT the chunk to, gzip-compressed, within ``expires_in``
        seconds, then commit it; 422 if the run takes its log only through
        Bublik (it is kept on Bublik's disk, or Bublik signs no upload URLs:
        its capabilities' ``uploads`` say so for new runs), and the answers
        of an append for an offset or a size it would refuse.
        """
        numbers = _numbers(request, 'offset', 'size')
        if isinstance(numbers, Response):
            return numbers
        offset, size = numbers
        return _live_response(lambda: asdict(LiveLogsService.upload_url(key, offset, size)))

    @method_decorator(never_cache)
    @action(detail=False, methods=['post'], url_path=f'live/{LIVE_KEY}/commit')
    @auth_required(as_admin=True)
    def live_commit(self, request, key=None):
        """
        Append the chunk put at an upload URL to a live run's raw log:
        ``?offset=N&size=M&stored=S`` (M bytes of log from N, S bytes as
        put). Answers as an append does; 400 if the chunk put is not there
        or is not S bytes.
        """
        numbers = _numbers(request, 'offset', 'size', 'stored')
        if isinstance(numbers, Response):
            return numbers
        offset, size, stored = numbers
        return _live_response(
            lambda: asdict(LiveLogsService.commit(key, offset, size, stored)),
        )

    @method_decorator(never_cache)
    @action(detail=False, methods=['post'], url_path=f'live/{LIVE_KEY}/abort')
    @auth_required(as_admin=True)
    def live_abort(self, request, key=None):
        """The run will not go on: mark it interrupted; its logs stay readable."""
        return _live_response(lambda: LiveLogsService.abort(key) or {})

    @method_decorator(never_cache)
    @action(detail=False, methods=['post'], renderer_classes=[JSONRenderer])
    def init(self, request, format=None):
        """Starts live import initializing run. Returns run identifier."""
        try:
            cache = None
            data = json.loads(request.body)
            ctx = LiveLogContext(data)

            ctx.serialize()
            cache = RunCache.by_id(ctx.run, 'livelog')
            cache.data = ctx

            return Response(
                data={'runid': ctx.run},
            )
        except json.decoder.JSONDecodeError:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={'message': 'malformed JSON'},
            )
        except LiveLogError as e:
            traceback.print_exc()
            return e.to_response()
        except Exception:
            if cache is not None:
                del cache.data
            traceback.print_exc()
            return Response(status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @method_decorator(never_cache)
    @action(detail=False, methods=['post'], renderer_classes=[JSONRenderer])
    def feed(self, request, format=None):
        """Accepts chunks of the run tree."""
        try:
            ctx = None
            cache = None
            run_id = request.query_params.get('run')
            cache = RunCache.by_id(run_id, 'livelog')
            events = json.loads(request.body)

            ctx = cache.data
            if ctx is None:
                return Response(
                    status=status.HTTP_400_BAD_REQUEST,
                    data={'message': 'unknown session'},
                )
            assert ctx.run == int(run_id)

            if not events:
                return Response(status=status.HTTP_204_NO_CONTENT)

            ctx.deserialize()
            ctx.feed(events)

            ctx.serialize()
            cache.data = ctx

            return Response(status=status.HTTP_204_NO_CONTENT)
        except json.decoder.JSONDecodeError:
            if ctx is not None:
                ctx.deserialize()
                ctx.fatal_error()
                del cache.data
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={'message': 'malformed JSON'},
            )
        except LiveLogError as e:
            traceback.print_exc()
            if ctx is not None:
                ctx.deserialize()
                ctx.fatal_error()
                del cache.data
            return e.to_response()
        except Exception:
            traceback.print_exc()
            if ctx is not None:
                ctx.deserialize()
                ctx.fatal_error()
                del cache.data
            return Response(status=status.HTTP_500_INTERNAL_SERVER_ERROR)

    @method_decorator(never_cache)
    @action(detail=False, methods=['post'], renderer_classes=[JSONRenderer])
    def finish(self, request, format=None):
        """Finish a live import session."""
        try:
            ctx = None
            cache = None
            run_id = request.query_params.get('run')
            cache = RunCache.by_id(run_id, 'livelog')
            data = json.loads(request.body)

            ctx = cache.data
            if ctx is None:
                return Response(
                    status=status.HTTP_400_BAD_REQUEST,
                    data={'message': 'unknown session'},
                )
            del cache.data
            assert ctx.run == int(run_id)

            ctx.deserialize()
            ctx.finish(data)
            return Response(status=status.HTTP_204_NO_CONTENT)
        except json.decoder.JSONDecodeError:
            return Response(
                status=status.HTTP_400_BAD_REQUEST,
                data={'message': 'malformed JSON'},
            )
        except LiveLogError as e:
            traceback.print_exc()
            if ctx is not None:
                ctx.fatal_error()
            return e.to_response()
        except Exception:
            traceback.print_exc()
            if ctx is not None:
                ctx.fatal_error()
            return Response(status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _numbers(request, *names):
    """The query parameters ``names``, numbers; a 400 answer if one is not."""
    values = []
    for name in names:
        try:
            values.append(int(request.query_params.get(name, '')))
        except ValueError:
            return Response({'message': f'{name} must be a number'}, status=400)
    return values


def _live_capabilities(capabilities):
    if not capabilities.enabled:
        return {'enabled': False}
    return asdict(capabilities)


def _live_response(call):
    """Answer with what ``call`` returns, or with the status its live logs error names."""
    try:
        return Response(call())
    except OffsetMismatchError as error:
        return Response({'offset': error.offset}, status=error.status_code)
    except LiveLogsError as error:
        response = Response({'message': error.message}, status=error.status_code)
        if error.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            response['Retry-After'] = str(LIVE_RETRY_AFTER)
        elif error.status_code == status.HTTP_507_INSUFFICIENT_STORAGE:
            response['Retry-After'] = str(LIVE_NO_ROOM_RETRY_AFTER)
        return response
