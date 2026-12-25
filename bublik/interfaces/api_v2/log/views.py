# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

from dataclasses import asdict

from django.http import FileResponse, Http404, HttpResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from rest_framework.decorators import action, api_view
from rest_framework.mixins import RetrieveModelMixin
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet

from bublik.core.live_logs import pages as live_pages
from bublik.core.live_logs.spool import LiveLogsError, SpoolBusyError
from bublik.core.live_logs.tail import tail
from bublik.core.log.services import LogService
from bublik.core.log.tools import RETRY_AFTER, LogBusyError, LogGenerationError
from bublik.core.shortcuts import get_origin
from bublik.data.models import TestIterationResult
from bublik.data.serializers import TestIterationResultSerializer
from bublik.interfaces.api_v2.log.schemas import log_viewset_schema
from bublik.interfaces.api_v2.log.serializers import (
    LogHtmlResponseSerializer,
    LogJsonQuerySerializer,
    LogJsonResponseSerializer,
)


__all__ = [
    'LogViewSet',
    'live_log',
    'live_tail',
]


@log_viewset_schema
class LogViewSet(RetrieveModelMixin, GenericViewSet):
    queryset = TestIterationResult.objects.all()
    serializer_class = TestIterationResultSerializer

    @action(detail=True, methods=['get'])
    def json(self, request, pk=None):
        # Preserve explicit empty values so the optional field rejects ?page=.
        serializer = LogJsonQuerySerializer(data=request.query_params.dict())
        serializer.is_valid(raise_exception=True)
        page = serializer.validated_data.get('page')
        request_origin = request.get_host() if request else None

        # Let LogService handle validation and raise appropriate exceptions
        # The custom exception handler will format the response
        urls = LogService.get_json_log_urls(int(pk), page, request_origin)
        return Response(LogJsonResponseSerializer(urls).data)

    @action(detail=True, methods=['get'])
    def html(self, request, pk=None):
        # Let LogService handle validation and raise appropriate exceptions
        # The custom exception handler will format the response
        url = LogService.get_html_log_url(int(pk), get_origin(request))
        serializer = LogHtmlResponseSerializer(instance={'url': url})
        return Response(serializer.data)

    @action(detail=False, methods=['get'])
    def proxy(self, request):
        forward_url = request.query_params.get('url')

        # Let LogService handle validation and raise appropriate exceptions
        # The custom exception handler will format the response
        content = LogService.fetch_log_content(forward_url)
        return Response(data=content)


@never_cache
@api_view(['GET'])
def live_tail(request):
    """
    The newest log rows of a test of a live run.
    Route: /api/v2/logs/live/tail/?run=<run id>&result=<result id>&after=<cursor>&limit=<n>.
    Without ``result``, the rows of the test running now. The first answer
    for a test (no cursor of it in ``after``) has the header of its log page
    in ``header``, as of the start of the test. 404 once the run has no live
    logs.
    """
    params = request.query_params
    if not params.get('run'):
        return Response({'message': 'run is required'}, status=400)
    try:
        rows = tail(
            params['run'], params.get('result'), params.get('after'), params.get('limit')
        )
    except LiveLogsError as error:
        return _retry_later(
            Response({'message': error.message}, status=error.status_code), error
        )
    except FileNotFoundError:
        # Handed over to the final logs, or swept, meanwhile.
        return Response({'message': 'this run has no live logs'}, status=404)
    except LogGenerationError as error:
        return _retry_later(Response({'message': error.message}, status=503), error)
    return Response(asdict(rows))


def _retry_later(response, error):
    """Ask to come again soon, if the error is one that passes."""
    if isinstance(error, (LogBusyError, SpoolBusyError)):
        response['Retry-After'] = str(RETRY_AFTER)
    return response


@never_cache
@require_http_methods(['GET', 'HEAD'])
def live_log(request, path):
    """
    Serve a log page of a run whose raw log is still being uploaded, made
    from Bublik's live logs spool with TE's tools; 404 once the run's final
    logs are imported. 503 with Retry-After while another request makes a
    page of the run, or as many pages are being made as may be at once.
    Route: /api/v2/logs/live/<run path>/json/<page> (or html/<page>).
    """
    parts = path.split('/')
    try:
        spool = live_pages.spool_for_path('/'.join(parts[:5]))
        if spool is None:
            raise Http404
        item = live_pages.open_page(spool, '/'.join(parts[5:]))
    except FileNotFoundError:
        # Handed over to the final logs, or swept, meanwhile.
        raise Http404 from None
    except LogGenerationError as error:
        response = HttpResponse(error.message, status=503, content_type='text/plain')
        return _retry_later(response, error)
    except LiveLogsError as error:
        response = HttpResponse(
            error.message, status=error.status_code, content_type='text/plain'
        )
        return _retry_later(response, error)
    if item is None:
        raise Http404
    return _file_response(item)


def _file_response(item):
    response = FileResponse(item.stream, content_type=item.content_type)
    if item.length is not None:
        response['Content-Length'] = str(item.length)
    return response
