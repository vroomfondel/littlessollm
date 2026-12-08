"""Unit tests for littlessollm.auth: the api_auth.enabled switch on the middleware."""

from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from littlessollm import auth, config

_JWT_LIKE = "aaa.bbb.ccc"


async def _echo_auth(request: Request) -> PlainTextResponse:
    return PlainTextResponse(request.headers.get("authorization", ""))


def _client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mapping: str) -> TestClient:
    cfg_file = tmp_path / "idp-mapping.yaml"
    cfg_file.write_text(mapping)
    monkeypatch.setattr(config, "CONFIG_PATH", str(cfg_file))
    config._mapping_cache.data = None
    config._mapping_cache.mtime = None
    app = Starlette(routes=[Route("/v1/models", _echo_auth)])
    app.add_middleware(auth.IdpJwtToVirtualKey)
    return TestClient(app)


def test_disabled_passes_jwt_through_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail() -> None:
        raise AssertionError("JWKS must not be consulted while api_auth is disabled")

    monkeypatch.setattr(auth, "_jwks_client", _fail)
    client = _client(tmp_path, monkeypatch, "oidc: {}\napi_auth:\n  enabled: false\n")

    response = client.get("/v1/models", headers={"Authorization": f"Bearer {_JWT_LIKE}"})

    assert response.status_code == 200
    assert response.text == f"Bearer {_JWT_LIKE}"


def test_enabled_rejects_invalid_jwt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoKey:
        def get_signing_key_from_jwt(self, token: str) -> None:
            raise ValueError("no signing key")

    monkeypatch.setattr(auth, "_jwks_client", lambda: _NoKey())
    client = _client(
        tmp_path,
        monkeypatch,
        "oidc:\n  issuer: https://idp.example.com\n  audience: x\napi_auth:\n  enabled: true\n",
    )

    response = client.get("/v1/models", headers={"Authorization": f"Bearer {_JWT_LIKE}"})

    assert response.status_code == 401
