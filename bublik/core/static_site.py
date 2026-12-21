# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""The UI is built once for every deployment.

A build cannot know the URL prefix it will be served at, so it leaves a mark
where the prefix belongs, and the server fills it in as it serves the files.
The mark is part of the release archive of bublik-ui, so the spelling here
follows it.
"""

from django.conf import settings


# index.html of the UI names the path of a deployment at the site root.
UI_BASE_TAG = b'<base href="/v2/" />'


def url_prefix_path() -> str:
    """The URL prefix as a path: ``/bublik`` or, at the site root, ``''``."""
    prefix = settings.URL_PREFIX.strip('/')
    return f'/{prefix}' if prefix else ''


def place_ui_index(html: bytes) -> bytes:
    """Point ``index.html`` of the UI at the path this server serves it at."""
    return html.replace(UI_BASE_TAG, f'<base href="{url_prefix_path()}/v2/" />'.encode(), 1)
