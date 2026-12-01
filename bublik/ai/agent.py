# SPDX-License-Identifier: Apache-2.0
# Copyright (C) 2025-2026 OKTET Labs Ltd. All rights reserved.
"""
Pydantic AI agent factory for the Bublik chat assistant.

Providers and models are defined in the ``ai`` global config (see
``bublik.ai.config``). A single agent definition is reused across them; only
the model adapter changes. Model dispatch is delegated to
:func:`pydantic_ai.models.infer_model`, so any provider pydantic-ai supports
(openai, anthropic, google, groq, mistral, alibaba, ...) can be configured --
subject to that provider's optional package being installed. Every provider
names its endpoint in ``api_url``; it is the only source of the base URL
(never the type, pydantic-ai defaults or environment variables). Custom
OpenAI-protocol gateways and OpenAI-compatible vendors (OpenRouter, DeepSeek,
...) use ``type: "openai"``; gateways that speak the Anthropic Messages API
use the native ``anthropic`` type. The agent's tools are the shared Bublik
tools (``bublik.mcp.tools.MCP_TOOLS``) called in-process, so the chat assistant has
access to exactly the same tools the Bublik MCP server exposes -- without any
network hop to a separate MCP server.
"""

from __future__ import annotations

from dataclasses import replace
from functools import lru_cache, wraps
import inspect
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastmcp.exceptions import ToolError
from pydantic_ai import Agent
from pydantic_ai.capabilities import PrepareTools
from pydantic_ai.exceptions import ModelRetry, UserError
from pydantic_ai.models import infer_model
from pydantic_ai.providers import infer_provider_class
from pydantic_ai.providers.gateway import gateway_provider
from rest_framework.exceptions import APIException

from bublik.ai.config import (
    get_effective_ai_config,
    resolve_api_key,
    resolve_model_request,
)
from bublik.ai.files import generate_file
from bublik.ai.mcp import build_mcp_toolsets
from bublik.ai.prompts import build_system_instructions
from bublik.ai.types import AiChatDeps
from bublik.mcp.tools import MCP_TOOLS, refusal_text, tools_within


if TYPE_CHECKING:
    from pydantic_ai.settings import ModelSettings

    from bublik.ai.types import Provider


logger = logging.getLogger(__name__)

# Bublik ``type`` aliases mapped to a pydantic-ai model kind. ``openai-chat``
# forces ``OpenAIChatModel`` (bare ``openai`` in pydantic-ai selects the
# Responses API, which we do not want, and it is the protocol every custom
# OpenAI-compatible gateway speaks). Any other ``type`` is passed to
# pydantic-ai's own provider/model inference unchanged.
TYPE_ALIASES = {
    'openai': 'openai-chat',
}

# Constructor parameter names under which pydantic-ai provider classes accept
# an endpoint, in lookup order. A class with none of them has a fixed URL and
# cannot honour ``api_url``, so it is rejected rather than silently using its
# built-in endpoint.
_URL_PARAMS = ('base_url', 'api_base', 'azure_endpoint')

_LOOPBACK_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})


def _extra_hint(provider_kind: str, exc: Exception) -> str:
    """Best-effort ``pip install`` hint for a missing optional provider package."""
    # pydantic-ai's own ImportError already names the extra; surface it verbatim
    # when present, otherwise fall back to the provider kind as the extra name.
    detail = str(exc).strip()
    if detail:
        return detail
    return (
        f'Provider type {provider_kind!r} requires an optional package: '
        f'pip install "pydantic-ai-slim[{provider_kind}]"'
    )


def _make_provider_factory(provider: Provider, api_key: str | None):
    """Build a ``provider_factory`` for ``infer_model`` that injects endpoint and credentials.

    ``provider.api_url`` is always passed to the provider class: nothing is
    inferred from the type, pydantic-ai's defaults or environment variables
    (``OPENAI_BASE_URL`` and friends are ignored once an explicit URL is given).
    Constructors name the endpoint differently (``base_url``, ``api_base``,
    ``azure_endpoint``), so each class ``__init__`` is introspected and the first
    matching parameter is used; a class with none of them raises a ``ValueError``
    naming the type. When ``api_key`` is not configured the SDK's own key lookup
    still applies (``OPENAI_API_KEY`` etc.).

    ``gateway/<upstream>`` types go through :func:`gateway_provider` instead:
    building the upstream provider class directly would skip the gateway's route
    path and auth request hook.
    """
    api_url = provider.api_url

    def factory(provider_kind: str):
        if provider_kind.startswith('gateway/'):
            return gateway_provider(
                provider_kind.removeprefix('gateway/'),
                api_key=api_key,
                base_url=api_url,
            )
        cls = infer_provider_class(provider_kind)
        params = inspect.signature(cls.__init__).parameters
        url_param = next((name for name in _URL_PARAMS if name in params), None)
        if url_param is None:
            msg = (
                f'Provider type {provider.type!r} ({cls.__name__}) has a fixed endpoint '
                f'and cannot use api_url; use type "openai" (or "anthropic") with this '
                f'api_url instead'
            )
            raise ValueError(msg)
        kwargs = {url_param: api_url}
        if api_key and 'api_key' in params:
            kwargs['api_key'] = api_key
        return cls(**kwargs)

    return factory


def _is_loopback(api_url: str) -> bool:
    try:
        return (urlsplit(api_url).hostname or '') in _LOOPBACK_HOSTS
    except ValueError:
        return False


def _as_retry_tool(fn):
    """Wrap a shared MCP tool so its refusals become a ``ModelRetry``.

    The shared tools raise ``rest_framework`` API errors for bad input (e.g. a
    package Result ID passed to ``get_run_leaf_results``, or an unknown id). Surfaced
    verbatim, pydantic-ai leaks its ``[ErrorDetail(...)]`` repr and the model
    does not reliably self-correct. Re-raising as ``ModelRetry`` feeds a clean,
    actionable message back to the model as a retry prompt (bounded by the
    agent's ``retries``). ``functools.wraps`` preserves the signature/docstring
    pydantic-ai introspects, so the tool schema is unchanged.

    The write tools refuse a caller with ``ToolError``, whose message is
    written for the model, so it is passed through the same way.
    """

    @wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except APIException as exc:
            raise ModelRetry(refusal_text(exc.detail)) from exc
        except ToolError as exc:
            raise ModelRetry(str(exc)) from exc

    return wrapper


def _without_strict(_ctx, tool_defs):
    """Turn strict mode off for the tools that leave it to the model.

    The OpenAI model turns it on for every tool whose schema allows it, and
    Anthropic refuses a request with more than 20 strict tools, which a
    gateway in front of it passes on.
    """
    return [replace(td, strict=False) if td.strict is None else td for td in tool_defs]


def chat_tools(admin: bool, actions=frozenset(), writes: bool = True) -> list:
    """The tools a chat session gets: those its user may call somewhere.

    ``actions`` are the ones the user may perform in at least one project.
    Without ``writes`` the session gets the reads alone, whoever the user is.
    """
    shared = tools_within(admin, actions) if writes else MCP_TOOLS
    return [*(_as_retry_tool(tool) for tool in shared), generate_file]


def _infer_provider_model(provider: Provider, provider_id: str, model_id: str):
    """Build the pydantic-ai model for a resolved provider entry.

    The shared credential/inference path of :func:`build_agent` and
    :func:`build_model`: injects the configured api key/url via a custom
    ``provider_factory`` and maps SDK construction failures to config-level
    ``ValueError``s.
    """
    api_key = resolve_api_key(provider)
    if provider.api_key and api_key is None:
        # Without this, pydantic-ai silently sends an 'api-key-not-set'
        # placeholder to a custom base_url and the gateway's 401 is all the
        # user ever sees. Fail here with the actual cause instead.
        msg = (
            f'API key reference {provider.api_key!r} is unresolved for provider {provider_id!r}'
        )
        raise ValueError(msg)
    if provider.api_key is None and not _is_loopback(provider.api_url):
        # With an explicit base_url the OpenAI SDK no longer fails fast on a
        # missing key; pydantic-ai substitutes a placeholder and the first
        # request 401s. Keyless local gateways are common, remote ones are
        # almost always a mistake.
        logger.warning(
            'provider %r has no api_key configured: requests to %s go out '
            'unauthenticated unless the SDK finds its own environment variable',
            provider_id,
            provider.api_url,
        )
    provider_kind = TYPE_ALIASES.get(provider.type, provider.type)

    factory = _make_provider_factory(provider, api_key)
    try:
        return infer_model(f'{provider_kind}:{model_id}', provider_factory=factory)
    except ImportError as exc:
        raise ValueError(_extra_hint(provider_kind, exc)) from exc
    except UserError as exc:
        msg = f'Unsupported provider type {provider.type!r}: {exc}'
        raise ValueError(msg) from exc
    except Exception as exc:
        # Provider construction is entirely config-driven; SDK init errors are
        # config problems the caller should see as such, not opaque 500s.
        msg = f'Failed to initialize provider {provider_id!r}: {exc}'
        raise ValueError(msg) from exc


def build_model(provider_id: str, model_id: str):
    """Build a bare pydantic-ai model for the given provider/model selection.

    Same config/credential path as :func:`build_agent`, without the agent
    wrapping -- used by :mod:`bublik.ai.compaction` for its tool-less
    summarizer. Synchronous (reads the config through the Django cache), so
    async callers wrap it in ``sync_to_async``.
    """
    config = get_effective_ai_config()
    provider, _model_entry, _ = resolve_model_request(config, provider_id, model_id)
    return _infer_provider_model(provider, provider_id, model_id)


@lru_cache(maxsize=64)
def build_agent(
    provider_id: str,
    model_id: str,
    reasoning_effort: str | None = None,
    config_fingerprint: str | None = None,
    admin: bool = False,
    actions: frozenset[str] = frozenset(),
    writes: bool = True,
) -> Agent:
    """
    Build (and cache) the Bublik chat agent for the given provider and model.

    The provider entry (api url, key reference, type) is resolved from the active
    ``ai`` config. Dispatch is delegated to :func:`pydantic_ai.models.infer_model`, so
    any provider pydantic-ai supports can be configured; the provider's credentials
    are injected via a custom ``provider_factory``. Cached per ``(provider_id,
    model_id, reasoning_effort, config_fingerprint, admin, actions, writes)``: the
    fingerprint (see :func:`bublik.ai.config.config_fingerprint`) ties each cached agent
    to the config content it was built from, so config edits take effect without a
    restart, and ``admin``, ``actions`` and ``writes`` select the tool set and prompt
    (see :func:`chat_tools`).
    """
    config = get_effective_ai_config()
    # Same resolver the route validates with, so an unknown provider/model or an
    # unsupported effort fails here with the identical message rather than an
    # opaque error deeper in provider construction.
    provider, model_entry, _ = resolve_model_request(
        config, provider_id, model_id, reasoning_effort
    )

    model = _infer_provider_model(provider, provider_id, model_id)

    # pydantic-ai's unified ``thinking`` field works across providers; each
    # model class translates it to its provider's reasoning parameter and
    # gates it by the model's own profile.
    model_settings: ModelSettings = {}
    if model_entry.limit and model_entry.limit.output:
        model_settings['max_tokens'] = model_entry.limit.output
    if reasoning_effort and reasoning_effort in model_entry.reasoning_efforts:
        model_settings['thinking'] = reasoning_effort

    return Agent(
        model,
        instructions=build_system_instructions(admin=admin, actions=actions, writes=writes),
        deps_type=AiChatDeps,
        tools=chat_tools(admin, actions, writes),
        # Remote MCP servers from the config contribute their own tools. Their
        # connections are opened per run via ``async with agent:`` in the
        # app's background run task (see bublik.ai.app._produce_run).
        toolsets=build_mcp_toolsets(config),
        capabilities=[PrepareTools(_without_strict)],
        retries=5,
        model_settings=model_settings or None,
    )
