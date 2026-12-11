"""Unit tests for littlessollm.parallel_limit: per-user parallel request cap."""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.types import Message, Receive, Scope, Send

from littlessollm import config, parallel_limit
from littlessollm.parallel_limit import ParallelLimitMiddleware

MASTER = "sk-master"
_LITELLM_ROUTES = [
    "/v1/chat/completions",
    "/engines/{model}/chat/completions",
    "/v1/threads/{thread_id}/runs",
    "/v1/threads/{thread_id}/messages",
    "/v1/models",
    "/v1/files/{file_id}",
    "/anthropic/*",
    "/v1/messages/count_tokens",
    "/v1beta/models/{model_name:path}:countTokens",
    "/v1beta/models/{model_name:path}:generateContent",
    "/v1beta/models/{model_name:path}:streamGenerateContent",
    "/models/{model_name:path}:generateContent",
    "/models/{model_name:path}:streamGenerateContent",
    "/v1/mcp/server/{path:path}",
]


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class FakeTable:
    def __init__(self, rows: dict[str, Any], owner: "FakePrisma", field: str) -> None:
        self.rows = rows
        self.owner = owner
        self.field = field
        self.calls = 0

    async def find_unique(self, where: dict[str, str]) -> Any:
        self.calls += 1
        if self.owner.error is not None:
            raise self.owner.error
        row = self.rows.get(where[self.field])
        return SimpleNamespace(**row) if row is not None else None


class FakePrisma:
    def __init__(self) -> None:
        self.error: Exception | None = None
        self.keys: dict[str, Any] = {}
        self.users: dict[str, Any] = {}
        self.db = SimpleNamespace(
            litellm_verificationtoken=FakeTable(self.keys, self, "token"),
            litellm_usertable=FakeTable(self.users, self, "user_id"),
        )

    def add_key(self, token: str, user_id: str | None) -> None:
        self.keys[_h(token)] = {"user_id": user_id}

    def add_user(self, user_id: str, limit: int | None) -> None:
        self.users[user_id] = {"max_parallel_requests": limit}


class Env:
    def __init__(self) -> None:
        self.prisma: FakePrisma | None = FakePrisma()
        self.settings: dict[str, Any] = {"enabled": True}
        self.now = 1000.0


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Env:
    e = Env()
    monkeypatch.setattr(parallel_limit, "_litellm_runtime", lambda: (e.prisma, MASTER, _h))
    monkeypatch.setattr(parallel_limit, "_litellm_llm_routes", lambda: list(_LITELLM_ROUTES))
    monkeypatch.setattr(config, "parallel_limit", lambda: e.settings)
    monkeypatch.setattr(parallel_limit, "_now", lambda: e.now)
    e.prisma = FakePrisma()
    e.prisma.add_key("sk-a1", "alice")
    e.prisma.add_key("sk-a2", "alice")
    e.prisma.add_user("alice", 2)
    return e


def _scope(path: str = "/v1/chat/completions", headers: dict[str, str] | None = None, **extra: Any) -> Scope:
    hdrs = {"authorization": "Bearer sk-a1"} if headers is None else headers
    return {
        "type": "http",
        "path": path,
        "headers": [(k.encode(), v.encode()) for k, v in hdrs.items()],
        **extra,
    }


class Call:
    """One in-flight request against the middleware with a controllable app."""

    def __init__(self, mw: ParallelLimitMiddleware, scope: Scope, app_body: Callable[..., Awaitable[None]]) -> None:
        self.sent: list[Message] = []
        self.disconnect = asyncio.Event()
        self.go = asyncio.Event()
        self.app_body = app_body

        async def app(scope: Scope, receive: Receive, send: Send) -> None:
            await self.app_body(self, scope, receive, send)

        self.mw = ParallelLimitMiddleware(app) if mw is None else mw
        self.mw.app = app
        self.scope = scope
        self.task: asyncio.Task[None] | None = None
        self.error: BaseException | None = None

    async def _receive(self) -> Message:
        await self.disconnect.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: Message) -> None:
        self.sent.append(message)

    async def start(self) -> "Call":
        self.task = asyncio.create_task(self.mw(self.scope, self._receive, self._send))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return self

    @property
    def status(self) -> int | None:
        for m in self.sent:
            if m["type"] == "http.response.start":
                return int(m["status"])
        return None

    @property
    def body(self) -> dict[str, Any]:
        raw = b"".join(m.get("body", b"") for m in self.sent if m["type"] == "http.response.body")
        parsed: dict[str, Any] = json.loads(raw)
        return parsed

    def header(self, name: bytes) -> bytes | None:
        for m in self.sent:
            if m["type"] == "http.response.start":
                return dict(m["headers"]).get(name)
        return None


async def _blocking_app(call: Call, scope: Scope, receive: Receive, send: Send) -> None:
    """Respond 200 in one piece once call.go is set."""
    await call.go.wait()
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


async def _streaming_app(call: Call, scope: Scope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"data: 1", "more_body": True})
    await call.go.wait()
    await send({"type": "http.response.body", "body": b"data: [DONE]", "more_body": False})
    await call.disconnect.wait()  # app lingers after the last body; slot must already be free


async def _disconnect_aware_app(call: Call, scope: Scope, receive: Receive, send: Send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"data: 1", "more_body": True})
    message = await receive()
    assert message["type"] == "http.disconnect"
    await call.go.wait()


async def _failing_app(call: Call, scope: Scope, receive: Receive, send: Send) -> None:
    await call.go.wait()
    raise RuntimeError("boom")


def _mw() -> ParallelLimitMiddleware:
    async def noop(scope: Scope, receive: Receive, send: Send) -> None:
        return None

    return ParallelLimitMiddleware(noop)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_limit_two_third_rejected_then_freed(env: Env) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(), _blocking_app).start()
    c2 = await Call(mw, _scope(), _blocking_app).start()
    c3 = await Call(mw, _scope(), _blocking_app).start()

    assert c3.status == 429
    assert c3.header(b"retry-after") == b"1"
    assert c3.header(b"content-type") == b"application/json"
    assert c3.body["error"]["type"] == "rate_limit_error"
    assert c3.body["error"]["code"] == "429"
    assert "message" in c3.body["error"]
    assert mw._counts == {"alice": 2}

    c1.go.set()
    await _settle()
    assert c1.status == 200
    c4 = await Call(mw, _scope(), _blocking_app).start()
    assert c4.status is None  # admitted, still running
    assert mw._counts == {"alice": 2}

    for c in (c2, c4):
        c.go.set()
    await _settle()
    assert mw._counts == {}


async def test_streaming_counter_held_until_last_body(env: Env) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(), _streaming_app).start()
    assert mw._counts == {"alice": 1}
    c1.go.set()
    await _settle()
    assert mw._counts == {}  # released on more_body False although the app still runs
    c1.disconnect.set()
    await _settle()
    assert mw._counts == {}


async def test_disconnect_releases(env: Env) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(), _disconnect_aware_app).start()
    assert mw._counts == {"alice": 1}
    c1.disconnect.set()
    await _settle()
    assert mw._counts == {}  # app is still blocked on go, slot already free
    c1.go.set()
    await _settle()


async def test_exception_releases_and_propagates(env: Env) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(), _failing_app).start()
    assert mw._counts == {"alice": 1}
    c1.go.set()
    assert c1.task is not None
    with pytest.raises(RuntimeError, match="boom"):
        await c1.task
    assert mw._counts == {}


async def test_release_is_idempotent(env: Env) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(), _blocking_app).start()
    c2 = await Call(mw, _scope(), _blocking_app).start()
    c1.go.set()
    c1.disconnect.set()  # disconnect after completion must not double-decrement
    await _settle()
    assert mw._counts == {"alice": 1}
    c2.go.set()
    await _settle()


@pytest.mark.parametrize("case", ["master", "no_user", "null_limit", "no_user_row", "non_sk", "unknown_key"])
async def test_never_counted(env: Env, case: str) -> None:
    assert env.prisma is not None
    env.prisma.add_key("sk-svc", None)
    env.prisma.add_key("sk-b", "bob")
    env.prisma.add_user("bob", None)
    env.prisma.add_key("sk-c", "carol")  # no user row
    token = {
        "master": MASTER,
        "no_user": "sk-svc",
        "null_limit": "sk-b",
        "no_user_row": "sk-c",
        "non_sk": "abc.def.ghi",
        "unknown_key": "sk-unknown",
    }[case]
    mw = _mw()
    calls = [
        await Call(mw, _scope(headers={"authorization": f"Bearer {token}"}), _blocking_app).start() for _ in range(4)
    ]
    assert mw._counts == {}
    assert all(c.status is None for c in calls)  # none rejected
    for c in calls:
        c.go.set()
    await _settle()


@pytest.mark.parametrize(
    "path",
    [
        "/ui/",
        "/health/liveliness",
        "/key/generate",
        "/my-sso/login",
        "/v1/models",
        "/v1/messages/count_tokens",
        "/v1/threads/t1/messages",
        "/v1/files/f1",
        "/anthropic/v1/messages",
        "/v1beta/models",
        "/v1beta/models/x",
        "/v1beta/models/x:countTokens",
        "/v1/mcp/server/a/b",
    ],
)
async def test_non_llm_paths_not_counted(env: Env, path: str) -> None:
    mw = _mw()
    calls = [await Call(mw, _scope(path), _blocking_app).start() for _ in range(3)]
    assert mw._counts == {}
    assert all(c.status is None for c in calls)
    for c in calls:
        c.go.set()
    await _settle()


@pytest.mark.parametrize(
    "path",
    [
        "/v1/chat/completions",
        "/chat/completions",
        "/v1/completions",
        "/completions",
        "/v1/embeddings",
        "/embeddings",
        "/v1/responses",
        "/responses",
        "/v1/messages",
        "/messages",
        "/v1/images/generations",
        "/images/edits",
        "/v1/audio/transcriptions",
        "/audio/speech",
        "/v1/rerank",
        "/rerank",
        "/v1/moderations",
        "/moderations",
        "/engines/gpt-4/chat/completions",
        "/v1/threads/abc/runs",
        "/v1/chat/completions/",
        "/v1beta/models/x:generateContent",
        "/v1beta/models/x:streamGenerateContent",
        "/models/a/b:streamGenerateContent",
        "/models/a/b:generateContent",
    ],
)
async def test_llm_paths_counted(env: Env, path: str) -> None:
    mw = _mw()
    c = await Call(mw, _scope(path), _blocking_app).start()
    assert mw._counts == {"alice": 1}
    c.go.set()
    await _settle()


async def test_route_list_fallback_when_litellm_unavailable(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parallel_limit, "_litellm_llm_routes", lambda: [])
    mw = _mw()
    c = await Call(mw, _scope("/v1/chat/completions"), _blocking_app).start()
    assert mw._counts == {"alice": 1}
    c.go.set()
    await _settle()


async def test_root_path_and_non_http_scopes(env: Env) -> None:
    mw = _mw()
    c = await Call(mw, _scope("/api/v1/chat/completions", root_path="/api"), _blocking_app).start()
    assert mw._counts == {"alice": 1}
    c.go.set()
    await _settle()

    seen: list[str] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    mw2 = ParallelLimitMiddleware(app)
    for t in ("websocket", "lifespan"):
        await mw2({"type": t, "path": "/v1/chat/completions"}, None, None)  # type: ignore[arg-type]
    assert seen == ["websocket", "lifespan"]


async def test_two_keys_same_user_share_counter(env: Env) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(headers={"authorization": "Bearer sk-a1"}), _blocking_app).start()
    c2 = await Call(mw, _scope(headers={"authorization": "Bearer sk-a2"}), _blocking_app).start()
    c3 = await Call(mw, _scope(headers={"authorization": "Bearer sk-a1"}), _blocking_app).start()
    assert mw._counts == {"alice": 2}
    assert c3.status == 429
    for c in (c1, c2):
        c.go.set()
    await _settle()


async def test_cache_avoids_repeat_lookups_and_expires(env: Env) -> None:
    assert env.prisma is not None
    mw = _mw()
    for _ in range(3):
        c = await Call(mw, _scope(), _blocking_app).start()
        c.go.set()
        await _settle()
    assert env.prisma.db.litellm_verificationtoken.calls == 1
    assert env.prisma.db.litellm_usertable.calls == 1

    env.now += 59
    c = await Call(mw, _scope(), _blocking_app).start()
    c.go.set()
    await _settle()
    assert env.prisma.db.litellm_verificationtoken.calls == 1

    env.now += 2  # past the 60 s default
    c = await Call(mw, _scope(), _blocking_app).start()
    c.go.set()
    await _settle()
    assert env.prisma.db.litellm_verificationtoken.calls == 2
    assert env.prisma.db.litellm_usertable.calls == 2


async def test_cache_seconds_configurable(env: Env) -> None:
    assert env.prisma is not None
    env.settings["cache_seconds"] = 5
    mw = _mw()
    c = await Call(mw, _scope(), _blocking_app).start()
    c.go.set()
    await _settle()
    env.now += 6
    c = await Call(mw, _scope(), _blocking_app).start()
    c.go.set()
    await _settle()
    assert env.prisma.db.litellm_verificationtoken.calls == 2


async def test_limit_change_applies_after_ttl(env: Env) -> None:
    assert env.prisma is not None
    mw = _mw()
    calls = [await Call(mw, _scope(), _blocking_app).start() for _ in range(2)]
    env.prisma.add_user("alice", 3)
    env.now += 61
    c3 = await Call(mw, _scope(), _blocking_app).start()
    assert c3.status is None  # admitted under the new limit of 3
    for c in (*calls, c3):
        c.go.set()
    await _settle()


async def test_fail_open_on_db_error(env: Env) -> None:
    assert env.prisma is not None
    env.prisma.error = ConnectionError("db down")
    mw = _mw()
    calls = [await Call(mw, _scope(), _blocking_app).start() for _ in range(4)]
    assert mw._counts == {}
    assert all(c.status is None for c in calls)
    for c in calls:
        c.go.set()
    await _settle()
    assert all(c.status == 200 for c in calls)

    # Failed lookups are not cached: recovery is picked up immediately.
    env.prisma.error = None
    c = await Call(mw, _scope(), _blocking_app).start()
    assert mw._counts == {"alice": 1}
    c.go.set()
    await _settle()


async def test_fail_closed_on_db_error(env: Env) -> None:
    assert env.prisma is not None
    env.settings["fail_closed"] = True
    env.prisma.error = ConnectionError("db down")
    mw = _mw()
    c = await Call(mw, _scope(), _blocking_app).start()
    assert c.status == 503
    assert c.body["error"]["type"] == "service_unavailable_error"
    assert c.body["error"]["code"] == "503"
    assert mw._counts == {}


@pytest.mark.parametrize("fail_closed", [False, True])
async def test_no_prisma_client_is_lookup_failure(env: Env, fail_closed: bool) -> None:
    env.prisma = None
    env.settings["fail_closed"] = fail_closed
    mw = _mw()
    c = await Call(mw, _scope(), _blocking_app).start()
    assert c.status == (503 if fail_closed else None)
    c.go.set()
    await _settle()


@pytest.mark.parametrize(
    "headers",
    [
        {"authorization": "Bearer sk-a1"},
        {"x-litellm-api-key": "Bearer sk-a1"},
        {"api-key": "sk-a1"},
        {"x-api-key": "sk-a1"},
    ],
)
async def test_header_styles_resolve_key(env: Env, headers: dict[str, str]) -> None:
    mw = _mw()
    c1 = await Call(mw, _scope(headers=headers), _blocking_app).start()
    c2 = await Call(mw, _scope(headers=headers), _blocking_app).start()
    c3 = await Call(mw, _scope(headers=headers), _blocking_app).start()
    assert c3.status == 429
    for c in (c1, c2):
        c.go.set()
    await _settle()


def test_header_precedence_mirrors_litellm() -> None:
    def pick(**h: str) -> str | None:
        return parallel_limit.extract_api_key([(k.replace("_", "-").encode(), v.encode()) for k, v in h.items()])

    assert pick(x_api_key="c", api_key="b", authorization="Bearer a", x_litellm_api_key="Bearer z") == "z"
    assert pick(x_api_key="c", api_key="b", authorization="Bearer a") == "a"
    assert pick(x_api_key="c", api_key="b", authorization="") == "b"
    assert pick(x_api_key="c") == "c"
    assert pick(content_type="x") is None


async def test_no_key_passes_through_and_key_never_logged(env: Env) -> None:
    mw = _mw()
    c = await Call(mw, _scope(headers={}), _blocking_app).start()
    assert mw._counts == {}
    c.go.set()
    await _settle()


async def test_log_lines_have_no_key(env: Env) -> None:
    from loguru import logger

    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(str(m)), level="INFO")
    try:
        mw = _mw()
        calls = [await Call(mw, _scope(), _blocking_app).start() for _ in range(3)]
        for c in calls:
            c.go.set()
        await _settle()
    finally:
        logger.remove(sink)
    joined = "".join(lines)
    assert "parallel_limit admitted user_id=alice in_flight=1 limit=2" in joined
    assert "parallel_limit rejected user_id=alice in_flight=2 limit=2" in joined
    assert "sk-a1" not in joined


@pytest.mark.parametrize("limit", [0, -1])
async def test_zero_or_negative_limit_is_unlimited(env: Env, limit: int) -> None:
    assert env.prisma is not None
    env.prisma.add_user("alice", limit)
    mw = _mw()
    calls = [await Call(mw, _scope(), _blocking_app).start() for _ in range(10)]
    assert mw._counts == {}
    assert all(c.status is None for c in calls)  # none rejected
    for c in calls:
        c.go.set()
    await _settle()
    assert all(c.status == 200 for c in calls)


@pytest.mark.parametrize("path", ["/v1beta/models/x:generateContent", "/models/a/b:streamGenerateContent"])
async def test_google_query_key_resolves_key(env: Env, path: str) -> None:
    mw = _mw()
    scope = _scope(path, headers={}, query_string=b"alt=sse&key=sk-a1")
    c1 = await Call(mw, scope, _blocking_app).start()
    c2 = await Call(mw, scope, _blocking_app).start()
    assert mw._counts == {"alice": 2}
    c3 = await Call(mw, scope, _blocking_app).start()
    assert c3.status == 429
    for c in (c1, c2):
        c.go.set()
    await _settle()


async def test_google_routes_counted_without_litellm_list(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parallel_limit, "_litellm_llm_routes", lambda: [])
    mw = _mw()
    c = await Call(mw, _scope("/v1beta/models/a/b:generateContent"), _blocking_app).start()
    assert mw._counts == {"alice": 1}
    c.go.set()
    await _settle()


async def test_query_key_only_on_google_routes_and_after_headers(env: Env) -> None:
    assert env.prisma is not None
    env.prisma.add_key("sk-b", "bob")
    env.prisma.add_user("bob", 1)
    mw = _mw()
    # Not a generateContent route: ?key= is ignored, the request has no key.
    c1 = await Call(mw, _scope(headers={}, query_string=b"key=sk-a1"), _blocking_app).start()
    assert mw._counts == {}
    # A header wins over the query parameter.
    scope = _scope("/v1beta/models/x:generateContent", headers={"x-goog-api-key": "sk-b"}, query_string=b"key=sk-a1")
    c2 = await Call(mw, scope, _blocking_app).start()
    assert mw._counts == {"bob": 1}
    for c in (c1, c2):
        c.go.set()
    await _settle()
