# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2026 OKTET Labs Ltd. All rights reserved.
"""The UI and the documentation are built once for every deployment.

A build cannot know the URL prefix it will be served at, so each one leaves a
mark where the prefix belongs, and the server fills it in as it serves the
files. The marks are part of the release archives of bublik-ui and
bublik-release, so the spelling here follows theirs.
"""

from django.conf import settings


# index.html of the UI names the path of a deployment at the site root.
UI_BASE_TAG = b'<base href="/v2/" />'

# The documentation is built for the path /__bublik_url_prefix__/docs/.
DOCS_URL_PREFIX_PLACEHOLDER = '/__bublik_url_prefix__'

# The kinds of documentation files that carry the placeholder.
DOCS_TEXT_SUFFIXES = frozenset({'.html', '.js', '.json', '.xml', '.md', '.css', '.txt'})


def url_prefix_path() -> str:
    """The URL prefix as a path: ``/bublik`` or, at the site root, ``''``."""
    prefix = settings.URL_PREFIX.strip('/')
    return f'/{prefix}' if prefix else ''


def place_ui_index(html: bytes) -> bytes:
    """Point ``index.html`` of the UI at the path this server serves it at."""
    return html.replace(UI_BASE_TAG, f'<base href="{url_prefix_path()}/v2/" />'.encode(), 1)


def place_docs_content(content: bytes) -> bytes:
    """Put the URL prefix into the content of a documentation file."""
    return content.replace(DOCS_URL_PREFIX_PLACEHOLDER.encode(), url_prefix_path().encode())
