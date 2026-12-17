"""Unit tests for littlessollm.sso: userinfo to OpenID mapping."""

import pytest
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.routing import APIRoute

from littlessollm import config, sso


def test_openid_from_userinfo_maps_keycloak_claims() -> None:
    openid = sso._openid_from_userinfo(
        {
            "sub": "a84aa5a3",
            "email": "user@example.com",
            "given_name": "Ada",
            "family_name": "Lovelace",
            "preferred_username": "ada",
        }
    )
    assert openid.id == "a84aa5a3"
    assert openid.email == "user@example.com"
    assert openid.first_name == "Ada"
    assert openid.last_name == "Lovelace"
    assert openid.display_name == "ada"


def test_openid_from_userinfo_without_email_stays_empty() -> None:
    assert sso._openid_from_userinfo({"sub": "x"}).email is None


def test_ui_discovery_override_precedes_existing_routes() -> None:
    app = FastAPI()

    @app.get("/.well-known/litellm-ui-config")
    async def original() -> dict[str, bool]:
        return {"sso_configured": False}

    sso.install_ui_discovery_override(app)
    first = [r for r in app.router.routes if isinstance(r, APIRoute)][:2]
    assert [r.path for r in first] == list(reversed(sso.UI_DISCOVERY_PATHS))
    assert all(r.endpoint is sso.ui_config_with_sso for r in first)


def test_session_cookie_is_readable_by_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "oidc", lambda: {"redirect_uri": "https://litellm.example/my-sso/callback"})
    response = RedirectResponse(url="/ui/")
    sso._set_session_cookie(response, "jwt")
    cookie = response.headers["set-cookie"]
    assert cookie.startswith("token=jwt;")
    assert "httponly" not in cookie.lower()
    assert "secure" in cookie.lower()


@pytest.mark.parametrize("takes_request", [False, True])
async def test_ui_config_with_sso_supports_both_get_ui_config_signatures(
    monkeypatch: pytest.MonkeyPatch, takes_request: bool
) -> None:
    import sys
    import types

    from pydantic import BaseModel
    from starlette.requests import Request

    class Cfg(BaseModel):
        sso_configured: bool = False
        auto_redirect_to_sso: bool = False

    async def old() -> Cfg:
        return Cfg()

    async def new(request: Request) -> Cfg:
        return Cfg()

    mod = types.ModuleType("litellm.proxy.discovery_endpoints.ui_discovery_endpoints")
    mod.get_ui_config = new if takes_request else old  # type: ignore[attr-defined]
    for name in ("litellm", "litellm.proxy", "litellm.proxy.discovery_endpoints"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    monkeypatch.setattr(sso, "_auto_redirect_wanted", lambda: False)

    result = await sso.ui_config_with_sso(Request({"type": "http", "headers": []}))
    assert result.sso_configured is True
