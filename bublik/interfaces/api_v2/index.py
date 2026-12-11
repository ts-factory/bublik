# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2016-2023 OKTET Labs Ltd. All rights reserved.

import mimetypes
import os.path
from pathlib import Path

from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseNotModified
from django.shortcuts import render
from django.utils.cache import patch_cache_control
from django.utils.http import http_date
from django.views.static import serve, was_modified_since

from bublik.core.static_site import (
    DOCS_TEXT_SUFFIXES,
    place_docs_content,
    place_ui_index,
)


def render_react(request):
    react_index = os.path.join(settings.BUBLIK_UI_STATIC, 'index.html')
    response = render(request, react_index)
    # One build of the UI serves every URL prefix
    response.content = place_ui_index(response.content)
    # index.html names the files of the current UI build, so a browser must not
    # reuse a stored copy without asking: after a UI update the files the old
    # copy refers to are gone. no-cache also keeps the cache middleware from
    # adding its max-age.
    patch_cache_control(response, no_cache=True)
    return response


def serve_docs_file(request, relative_path):
    """Serve a file of the documentation, built once for every URL prefix.

    Text files carry a placeholder for the prefix, which is filled in here.
    The result changes only when the file does, so a browser may keep its
    copy for as long as the file is the same.
    """
    full_path = Path(settings.BUBLIK_DOCS_STATIC) / relative_path
    if full_path.suffix not in DOCS_TEXT_SUFFIXES or not full_path.is_file():
        return serve(request, relative_path, document_root=settings.BUBLIK_DOCS_STATIC)

    modified_at = full_path.stat().st_mtime
    if not was_modified_since(request.headers.get('If-Modified-Since'), modified_at):
        return HttpResponseNotModified()

    content_type, _ = mimetypes.guess_type(full_path.name)
    response = HttpResponse(
        place_docs_content(full_path.read_bytes()),
        content_type=content_type or 'application/octet-stream',
    )
    response.headers['Last-Modified'] = http_date(modified_at)
    return response


def render_docs(request):
    docs_subpath = '/docs/'
    docs_index = request.path.find(docs_subpath)
    if docs_index == -1:
        raise Http404

    path = request.path[docs_index + len(docs_subpath) :].rstrip('/')

    if not path:
        return serve_docs_file(request, 'index.html')

    base_dir = Path(settings.BUBLIK_DOCS_STATIC).resolve()
    base_file_path = (base_dir / path).resolve()

    try:
        base_file_path.relative_to(base_dir)
    except ValueError:
        msg = f'Invalid path: {base_file_path}'
        raise Http404(msg) from None

    if base_file_path.is_dir():
        index_path = base_file_path / 'index.html'
        if index_path.exists():
            relative_path = str(index_path.relative_to(base_dir))
            return serve_docs_file(request, relative_path)

    html_file_path = base_file_path.with_name(f'{base_file_path.name}.html')
    if html_file_path.exists():
        relative_path = str(html_file_path.relative_to(base_dir))
        return serve_docs_file(request, relative_path)

    if base_file_path.exists():
        relative_path = str(base_file_path.relative_to(base_dir))
        return serve_docs_file(request, relative_path)

    raise Http404
