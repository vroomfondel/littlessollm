"""Per-LiteLLM-user parallel request limit (pure ASGI middleware).

LiteLLM enforces ``max_parallel_requests`` per virtual key only. The value
stored on ``LiteLLM_UserTable`` is not enforced. This middleware caps how many
LLM requests one ``user_id`` has in flight at the same time, summed across all
of that user's virtual keys, to protect the GPU cluster behind LiteLLM.

Flow per request:

1. Only HTTP requests to LLM routes are considered (see :func:`_route_patterns`).
2. The virtual key is read from the headers the way LiteLLM does.
3. The master key, non-``sk-`` tokens and unknown keys are never limited. The
   key's ``user_id`` and then the user's ``max_parallel_requests`` come from
   the database through two TTL caches. No user, no user row, or a limit that
   is ``null``, 0 or negative means unlimited (service keys).
4. An in-process counter per ``user_id`` admits the request or rejects it
   immediately with HTTP 429 (no queueing).

A request counts as finished when its response body is completely sent, when
the app raises, when the client disconnects, or when the call into the app
returns, whichever comes first. The slot is released exactly once. That keeps
the counter right for streaming (SSE) responses.

The counter is per process: multi-replica deployments are out of scope.
"""

import asyncio
import json
import re
import secrets
import time
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from loguru import logger
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import config as cfg

_DEFAULT_CACHE_SECONDS = 60
_CACHE_PRUNE_THRESHOLD = 10_000

# Inference endpoints, counted with and without a ``/v1`` prefix. ``images/*``
# and ``audio/*`` cover generations/edits/variations and
# transcriptions/translations/speech.
_BASE_ROUTES = (
    "chat/completions",
    "completions",
    "embeddings",
    "responses",
    "messages",
    "images/[^/]+",
    "audio/[^/]+",
    "rerank",
    "moderations",
)
_PREFIXES = ("", "/v1")

# Google (Gemini) inference endpoints. The model name may contain slashes.
_GOOGLE_TAILS = (":generateContent", ":streamGenerateContent")
_GOOGLE_ROUTES = tuple(f"{prefix}/models/.+(?:{'|'.join(_GOOGLE_TAILS)})" for prefix in ("", "/v1beta"))

# Last path segments (after template normalisation) that mark a route taken
# from LiteLLM's list as an inference endpoint. Everything else in that list
# (model listing, files, batches, key/team admin, token counter, ...) does
# not generate load on the GPUs and is not counted.
_INFERENCE_TAILS = (
    "/chat/completions",
    "/completions",
    "/embeddings",
    "/responses",
    "/messages",
    "/rerank",
    "/moderations",
    "/runs",
    *_GOOGLE_TAILS,
)
_INFERENCE_TAIL_RE = re.compile(r"/(images|audio)/[^/{}*]+$")


def _template_to_regex(route: str) -> str:
    """Translate a LiteLLM route (``{param}`` templates) into a regex.

    Args:
        route: A route such as ``/engines/{model}/chat/completions``.

    Returns:
        A regex source matching the route with each ``{param}`` as one path
        segment and each ``{param:path}`` as one or more segments.
    """

    def convert(part: str) -> str:
        if not (part.startswith("{") and part.endswith("}")):
            return re.escape(part)
        return ".+" if part.endswith(":path}") else "[^/]+"

    return "".join(convert(part) for part in re.split(r"(\{[^{}]+\})", route) if part)


def _is_inference_route(route: str) -> bool:
    """Decide whether a route from LiteLLM's list is an inference endpoint.

    Args:
        route: A route taken from ``LiteLLMRoutes.llm_api_routes``.

    Returns:
        ``True`` for chat/completion/embedding/response/messages/rerank/
        moderation/image/audio/run routes and Google's ``:generateContent``/
        ``:streamGenerateContent``. ``False`` for wildcards
        (pass-through prefixes), count_tokens, thread message management
        and everything else.
    """
    if "*" in route:
        return False
    if "/threads/" in route and route.endswith("/messages"):
        return False
    return route.endswith(_INFERENCE_TAILS) or _INFERENCE_TAIL_RE.search(route) is not None


def _litellm_llm_routes() -> list[str]:
    """Read LiteLLM's own LLM route list.

    Returns:
        ``LiteLLMRoutes.llm_api_routes`` or an empty list if the import or
        the attribute is unavailable (the hard-coded routes still apply).
    """
    try:
        from litellm.proxy._types import LiteLLMRoutes

        return [r for r in LiteLLMRoutes.llm_api_routes.value if isinstance(r, str)]
    except Exception:
        logger.warning("parallel_limit: cannot read LiteLLMRoutes.llm_api_routes, using built-in route list only")
        return []


def _route_patterns() -> re.Pattern[str]:
    """Build the matcher for counted routes.

    Returns:
        A compiled regex (full match against the path without a trailing
        slash): the built-in routes plus the inference routes from LiteLLM,
        with templated segments matching exactly one path segment.
    """
    alternatives = [f"{p}/{b}" for p in _PREFIXES for b in _BASE_ROUTES]
    alternatives += _GOOGLE_ROUTES
    alternatives += [_template_to_regex(r) for r in _litellm_llm_routes() if _is_inference_route(r)]
    return re.compile("(?:" + "|".join(alternatives) + ")")


def _error_body(message: str, error_type: str, code: int) -> bytes:
    """Render an OpenAI-style error document.

    Args:
        message: Human-readable message.
        error_type: OpenAI error ``type``.
        code: HTTP status, rendered as a string in ``code``.

    Returns:
        The UTF-8 JSON body.
    """
    return json.dumps({"error": {"message": message, "type": error_type, "code": str(code)}}).encode()


async def _send_error(
    send: Send, status: int, message: str, error_type: str, extra_headers: list[tuple[bytes, bytes]] | None = None
) -> None:
    """Send a complete JSON error response.

    Args:
        send: The ASGI send callable.
        status: HTTP status code.
        message: Error message.
        error_type: OpenAI error ``type``.
        extra_headers: Additional response headers.
    """
    body = _error_body(message, error_type, status)
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + (extra_headers or [])})
    await send({"type": "http.response.body", "body": body})


def _bearer(value: str) -> str:
    """Strip the auth scheme the way LiteLLM's ``get_bearer_token`` does.

    Args:
        value: Raw header value.

    Returns:
        The token without ``Bearer ``/``bearer ``/``Basic `` prefix.
    """
    for prefix in ("Bearer ", "bearer ", "Basic "):
        if value.startswith(prefix):
            return value[len(prefix) :]
    return value


def extract_api_key(headers: list[tuple[bytes, bytes]]) -> str | None:
    """Pick the virtual key from request headers in LiteLLM's precedence order.

    Mirrors ``get_api_key`` in LiteLLM's ``user_api_key_auth``: the first
    present of ``x-litellm-api-key``, ``Authorization`` (when non-empty),
    ``API-Key`` (Azure), ``x-api-key`` (Anthropic), ``x-goog-api-key``
    (Google AI Studio) and ``Ocp-Apim-Subscription-Key`` (Azure APIM) wins;
    later ones are ignored. The ``?key=`` query parameter of Google routes
    is handled by :func:`extract_query_api_key`. A custom ``litellm_key_header_name`` from
    ``general_settings`` is not considered.

    Args:
        headers: The ASGI scope's raw header list.

    Returns:
        The token, or ``None`` if no key header is present.
    """
    found: dict[str, str] = {}
    for raw_name, raw_value in headers:
        found.setdefault(raw_name.decode("latin-1").lower(), raw_value.decode("latin-1"))
    for name in (
        "x-litellm-api-key",
        "authorization",
        "api-key",
        "x-api-key",
        "x-goog-api-key",
        "ocp-apim-subscription-key",
    ):
        value = found.get(name)
        if value is None or (name == "authorization" and not value):
            continue
        return _bearer(value) if name in ("x-litellm-api-key", "authorization") else value
    return None


def extract_query_api_key(scope: Scope) -> str | None:
    """Read the key from the ``key`` query parameter of a Google route.

    Mirrors the last header-less stage of LiteLLM's ``get_api_key``: only
    ``generateContent``/``streamGenerateContent`` routes accept ``?key=``.

    Args:
        scope: The HTTP scope.

    Returns:
        The token, or ``None`` if the route is not a Google inference route
        or carries no ``key`` parameter.
    """
    path: str = scope.get("path", "")
    if "generateContent" not in path and "streamGenerateContent" not in path:
        return None
    values = parse_qs(bytes(scope.get("query_string", b"")).decode("latin-1")).get("key")
    return values[0] if values else None


class _LookupError(Exception):
    """The key/user lookup failed (database error or no prisma client)."""


def _now() -> float:
    """Monotonic clock for cache expiry (a seam for tests).

    Returns:
        Seconds from :func:`time.monotonic`.
    """
    return time.monotonic()


def _litellm_runtime() -> tuple[Any, Any, Any]:
    """Fetch the live LiteLLM objects (lazily, at call time).

    Returns:
        ``(prisma_client, master_key, hash_token)``. ``prisma_client`` and
        ``master_key`` are read from ``litellm.proxy.proxy_server`` on every
        call because LiteLLM sets them during its startup event.
    """
    from litellm.proxy import proxy_server
    from litellm.proxy._types import hash_token

    return proxy_server.prisma_client, proxy_server.master_key, hash_token


@dataclass
class _Slot:
    """One admitted request; releases its counter at most once."""

    limiter: "ParallelLimitMiddleware"
    user_id: str
    released: bool = False

    async def release(self) -> None:
        """Give the slot back. Further calls are no-ops."""
        if self.released:
            return
        self.released = True
        await self.limiter._decrement(self.user_id)


class ParallelLimitMiddleware:
    """ASGI middleware capping in-flight LLM requests per LiteLLM user."""

    def __init__(self, app: ASGIApp) -> None:
        """Wrap an ASGI app.

        Args:
            app: The downstream ASGI application.
        """
        self.app = app
        self._routes = _route_patterns()
        self._counts: dict[str, int] = {}
        # Never held across an await point, so it never actually contends; it
        # documents (and enforces) the check-and-update atomicity.
        self._lock = asyncio.Lock()
        # sha256(token) -> (expires_at, user_id or None)
        self._key_cache: dict[str, tuple[float, str | None]] = {}
        # user_id -> (expires_at, max_parallel_requests or None)
        self._limit_cache: dict[str, tuple[float, int | None]] = {}

    # -- configuration ------------------------------------------------------
    @staticmethod
    def _settings() -> tuple[int, bool]:
        """Read the per-request settings (they follow ConfigMap reloads).

        Returns:
            ``(cache_seconds, fail_closed)``; defaults if the config is unreadable.
        """
        try:
            section = cfg.parallel_limit()
        except RuntimeError:
            section = {}
        return int(section.get("cache_seconds", _DEFAULT_CACHE_SECONDS)), bool(section.get("fail_closed", False))

    # -- route / path -------------------------------------------------------
    def _is_llm_route(self, scope: Scope) -> bool:
        """Whether the request path is a counted LLM route.

        Args:
            scope: The HTTP scope. ``root_path`` is stripped if the path
                contains it.

        Returns:
            ``True`` for counted routes.
        """
        path: str = scope.get("path", "")
        root = str(scope.get("root_path", "")).rstrip("/")
        if root and path.startswith(root + "/"):
            path = path[len(root) :]
        return self._routes.fullmatch(path.rstrip("/") or "/") is not None

    # -- lookups ------------------------------------------------------------
    async def _limit_for_key(self, token: str, ttl: int) -> tuple[str, int] | None:
        """Resolve the limited ``(user_id, limit)`` of a key.

        Args:
            token: The key as sent by the client.
            ttl: Cache TTL in seconds.

        Returns:
            ``None`` if the request is unlimited (master key, non-``sk-``
            token, key without user, user without row, or a limit that is
            ``null``, 0 or negative).

        Raises:
            _LookupError: If the database lookup failed. Failures are not cached.
        """
        prisma_client, master_key, hash_token = _litellm_runtime()
        if isinstance(master_key, str) and secrets.compare_digest(token.encode(), master_key.encode()):
            return None
        if not token.startswith("sk-"):
            # LiteLLM rejects anything else with 401; never treat it as a hashed token.
            return None
        hashed = hash_token(token)
        now = _now()

        cached_key = self._key_cache.get(hashed)
        if cached_key is not None and cached_key[0] > now:
            user_id = cached_key[1]
        else:
            if prisma_client is None:
                raise _LookupError("prisma_client is not available")
            try:
                row = await prisma_client.db.litellm_verificationtoken.find_unique(where={"token": hashed})
            except Exception as e:
                raise _LookupError(f"key lookup failed: {type(e).__name__}") from e
            user_id = getattr(row, "user_id", None) if row is not None else None
            self._prune(self._key_cache, now)
            self._key_cache[hashed] = (now + ttl, user_id)
        if not user_id:
            return None

        cached_limit = self._limit_cache.get(user_id)
        if cached_limit is not None and cached_limit[0] > now:
            limit = cached_limit[1]
        else:
            if prisma_client is None:
                raise _LookupError("prisma_client is not available")
            try:
                user_row = await prisma_client.db.litellm_usertable.find_unique(where={"user_id": user_id})
            except Exception as e:
                raise _LookupError(f"user lookup failed: {type(e).__name__}") from e
            limit = getattr(user_row, "max_parallel_requests", None) if user_row is not None else None
            self._prune(self._limit_cache, now)
            self._limit_cache[user_id] = (now + ttl, limit)
        if limit is None or int(limit) <= 0:
            return None
        return user_id, int(limit)

    @staticmethod
    def _prune(cache: MutableMapping[str, tuple[float, Any]], now: float) -> None:
        """Drop expired entries once a cache grows large.

        Args:
            cache: One of the TTL caches.
            now: Current monotonic time.
        """
        if len(cache) >= _CACHE_PRUNE_THRESHOLD:
            for k in [k for k, (exp, _) in cache.items() if exp <= now]:
                del cache[k]

    # -- counter ------------------------------------------------------------
    async def _try_acquire(self, user_id: str, limit: int) -> tuple[bool, int]:
        """Atomically take a slot if the limit allows.

        Args:
            user_id: The LiteLLM user.
            limit: The user's maximum parallel requests.

        Returns:
            ``(admitted, in_flight_count)``; the count includes this request
            when admitted.
        """
        async with self._lock:
            current = self._counts.get(user_id, 0)
            if current >= limit:
                return False, current
            self._counts[user_id] = current + 1
            return True, current + 1

    async def _decrement(self, user_id: str) -> None:
        """Release one slot, removing the entry when it reaches zero.

        Args:
            user_id: The LiteLLM user.
        """
        async with self._lock:
            remaining = self._counts.get(user_id, 0) - 1
            if remaining > 0:
                self._counts[user_id] = remaining
            else:
                self._counts.pop(user_id, None)

    # -- ASGI ---------------------------------------------------------------
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the ASGI app, enforcing the per-user limit for LLM routes.

        Args:
            scope: The ASGI scope. Non-HTTP scopes pass straight through.
            receive: The ASGI receive callable.
            send: The ASGI send callable.
        """
        if scope["type"] != "http" or not self._is_llm_route(scope):
            await self.app(scope, receive, send)
            return
        token = extract_api_key(scope.get("headers", [])) or extract_query_api_key(scope)
        if not token:
            await self.app(scope, receive, send)
            return

        ttl, fail_closed = self._settings()
        try:
            resolved = await self._limit_for_key(token, ttl)
        except _LookupError as e:
            if fail_closed:
                logger.warning("parallel_limit: lookup failed ({}), rejecting request with 503 (fail_closed)", e)
                await _send_error(
                    send,
                    503,
                    "Parallel request limit could not be verified, please retry.",
                    "service_unavailable_error",
                    [(b"retry-after", b"1")],
                )
                return
            logger.warning("parallel_limit: lookup failed ({}), letting request through (fail_open)", e)
            await self.app(scope, receive, send)
            return
        if resolved is None:
            await self.app(scope, receive, send)
            return

        user_id, limit = resolved
        admitted, in_flight = await self._try_acquire(user_id, limit)
        if not admitted:
            logger.info("parallel_limit rejected user_id={} in_flight={} limit={}", user_id, in_flight, limit)
            await _send_error(
                send,
                429,
                f"Max parallel request limit reached for user. Limit={limit}, current={in_flight}.",
                "rate_limit_error",
                [(b"retry-after", b"1")],
            )
            return
        logger.info("parallel_limit admitted user_id={} in_flight={} limit={}", user_id, in_flight, limit)

        slot = _Slot(self, user_id)

        async def wrapped_receive() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                await slot.release()
            return message

        async def wrapped_send(message: Message) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                await slot.release()

        try:
            await self.app(scope, wrapped_receive, wrapped_send)
        finally:
            await slot.release()
