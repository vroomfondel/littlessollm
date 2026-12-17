"""UI-SSO login routes for the LiteLLM admin dashboard (config-driven).

A self-contained OpenID Connect login flow for the LiteLLM Admin UI, built
entirely on LiteLLM's MIT-licensed core: no ``litellm_enterprise`` import, no
license check bypassed.

Endpoints and mapping come from the YAML mapping (:mod:`littlessollm.config`);
secrets come from file or environment (see :func:`littlessollm.config.secret`).
Do not set any of ``MICROSOFT_CLIENT_ID`` / ``GOOGLE_CLIENT_ID`` /
``GENERIC_CLIENT_ID`` -- doing so would activate LiteLLM's own built-in
(enterprise-gated) 5-user SSO instead of this module.
"""

import html
import inspect
import os
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.routing import APIRoute
from fastapi_sso.sso.base import DiscoveryDocument, OpenID, SSOBase
from fastapi_sso.sso.generic import create_provider
from loguru import logger

from . import config as cfg

router = APIRouter()


@dataclass
class _DiscoveryCache:
    """Cached OIDC discovery document, keyed by the discovery URL it came from."""

    url: str | None = None
    document: DiscoveryDocument | None = None
    end_session_endpoint: str | None = None


_discovery_cache = _DiscoveryCache()


async def _discovery() -> DiscoveryDocument:
    """Fetch and cache the IdP's OpenID Connect discovery document.

    Re-fetched whenever the configured ``discovery_url`` changes (e.g. after
    a mapping-config reload); otherwise served from cache.

    Returns:
        The endpoints this module needs: ``authorization_endpoint``,
        ``token_endpoint``, ``userinfo_endpoint``.
    """
    url = cfg.oidc()["discovery_url"]
    if _discovery_cache.url != url:
        async with httpx.AsyncClient(timeout=10) as client:
            data = (await client.get(url)).json()
        _discovery_cache.document = {
            "authorization_endpoint": data["authorization_endpoint"],
            "token_endpoint": data["token_endpoint"],
            "userinfo_endpoint": data["userinfo_endpoint"],
        }
        _discovery_cache.end_session_endpoint = data.get("end_session_endpoint")
        _discovery_cache.url = url
    assert _discovery_cache.document is not None  # set immediately above
    return _discovery_cache.document


def _openid_from_userinfo(userinfo: dict[str, Any], _session: httpx.AsyncClient | None = None) -> OpenID:
    """Map an OIDC userinfo response to fastapi_sso's OpenID.

    Args:
        userinfo: The JSON body of the IdP's userinfo endpoint.
        _session: Unused; part of fastapi_sso's convertor signature.

    Returns:
        The user's identity (``sub``, email, names, picture).
    """
    return OpenID(
        id=userinfo.get("sub"),
        email=userinfo.get("email"),
        first_name=userinfo.get("given_name"),
        last_name=userinfo.get("family_name"),
        display_name=userinfo.get("name") or userinfo.get("preferred_username"),
        picture=userinfo.get("picture"),
        provider="littlessollm-oidc",
    )


async def _provider() -> SSOBase:
    """Build a generic OIDC provider instance for the configured IdP.

    Returns:
        An ``fastapi_sso`` provider ready to drive the login/callback flow.
    """
    o = cfg.oidc()
    d = await _discovery()
    redirect_uri = o["redirect_uri"]
    provider_class = create_provider(
        name="littlessollm-oidc", discovery_document=d, response_convertor=_openid_from_userinfo
    )
    # client_id is not secret: prefer the ConfigMap (oidc.client_id), fall
    # back to a file/env secret. str(...): both branches are guaranteed
    # non-None here (cfg.secret(..., required=True) raises otherwise).
    client_id: str = str(o.get("client_id") or cfg.secret("OIDC_CLIENT_ID", required=True))
    client_secret: str = str(cfg.secret("OIDC_CLIENT_SECRET", required=True))
    return provider_class(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        allow_insecure_http=redirect_uri.startswith("http://"),
        scope=o.get("scope", ["openid", "email", "profile", "groups"]),
    )


def _map_role(groups: list[str]) -> str:
    """Map a user's IdP groups to a LiteLLM admin-UI role.

    Args:
        groups: The IdP groups the user belongs to.

    Returns:
        The resolved role, or ``ui_sso.default_role`` if no group matches.
    """
    u = cfg.ui_sso()
    role = cfg.first_match(u.get("role_map", {}), set(groups))
    return role or u.get("default_role", "internal_user_viewer")


async def _fetch_groups(access_token: str | None) -> list[str]:
    """Fetch the caller's IdP group memberships from the userinfo endpoint.

    Args:
        access_token: The OAuth access token obtained during login, or
            ``None`` if unavailable.

    Returns:
        The group names from the configured ``group_claim``, or ``[]`` if
        there is no access token or the userinfo request fails.
    """
    if not access_token:
        return []
    d = await _discovery()
    claim = cfg.oidc().get("group_claim", "groups")
    async with httpx.AsyncClient(timeout=10) as client:
        resp = await client.get(d["userinfo_endpoint"], headers={"Authorization": f"Bearer {access_token}"})
    if resp.status_code != 200:
        return []
    userinfo: dict[str, object] = resp.json()
    raw = userinfo.get(claim)
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(item) for item in raw]
    return []


def _encode_session_jwt(claims: dict[str, Any], master_key: str) -> str:
    """Sign the UI session token the way LiteLLM's own logins do.

    Args:
        claims: The ``ReturnedUITokenObject`` fields.
        master_key: LiteLLM's master key (HS256 secret).

    Returns:
        The signed JWT, with a bounded ``exp``.
    """
    import jwt

    try:
        from litellm.proxy.auth.login_utils import encode_ui_session_jwt
    except ImportError:
        from litellm.constants import LITELLM_UI_SESSION_DURATION
        from litellm.litellm_core_utils.duration_parser import duration_in_seconds

        exp = int(time.time()) + duration_in_seconds(LITELLM_UI_SESSION_DURATION)
        return jwt.encode({"password_reset_required": False, **claims, "exp": exp}, master_key, algorithm="HS256")
    return str(encode_ui_session_jwt({"password_reset_required": False, **claims}, master_key))


def _set_session_cookie(response: RedirectResponse, jwt_token: str) -> None:
    """Set the ``token`` cookie the dashboard reads.

    Args:
        response: The redirect to the dashboard.
        jwt_token: The signed UI session token.
    """
    # Not HttpOnly: the dashboard reads the cookie via document.cookie.
    response.set_cookie(
        key="token",
        value=jwt_token,
        secure=not cfg.oidc()["redirect_uri"].startswith("http://"),
        httponly=False,
        samesite="lax",
    )


async def _upsert_user(openid: OpenID, user_id: str, user_role: str, prisma_client: Any) -> None:
    """Create or refresh the LiteLLM user row for an SSO login.

    New users go through LiteLLM's own ``insert_sso_user`` (budgets,
    ``default_internal_user_params``); existing ones get email and role from
    the IdP. Failures are logged and never block the login.

    Args:
        openid: The identity the IdP returned.
        user_id: The LiteLLM user id (the lower-cased email).
        user_role: The role mapped from the IdP groups.
        prisma_client: LiteLLM's database client, or ``None`` without a DB.
    """
    if prisma_client is None:
        return
    try:
        table = prisma_client.db.litellm_usertable
        if await table.find_unique(where={"user_id": user_id}) is None:
            from litellm.proxy._types import SSOUserDefinedValues
            from litellm.proxy.management_endpoints.ui_sso import insert_sso_user

            await insert_sso_user(
                result_openid=openid,
                user_defined_values=SSOUserDefinedValues(
                    models=[],
                    user_id=user_id,
                    user_email=user_id,
                    user_role=user_role,
                    max_budget=None,
                    budget_duration=None,
                ),
            )
        else:
            await table.update(where={"user_id": user_id}, data={"user_email": user_id, "user_role": user_role})
    except Exception:
        logger.exception("littlessollm: could not upsert LiteLLM user {}", user_id)


@router.get("/my-sso/login")
async def my_sso_login() -> RedirectResponse:
    """Start the OIDC login flow by redirecting to the IdP.

    Returns:
        A redirect to the IdP's authorization endpoint.
    """
    sso = await _provider()
    async with sso:
        return await sso.get_login_redirect()


@router.get("/my-sso/callback")
async def my_sso_callback(request: Request) -> RedirectResponse:
    """Handle the OIDC callback: verify the IdP, then log into the LiteLLM UI.

    Exchanges the authorization code, verifies the user's identity and
    (optional) allowed email domain, resolves their admin-UI role from their
    IdP groups, mints a LiteLLM UI session key via ``generate_key_helper_fn``,
    and redirects to the dashboard with a signed session cookie -- mirroring
    exactly what LiteLLM's own (enterprise-gated) SSO would produce, so the
    dashboard needs no changes of its own.

    Args:
        request: The incoming callback request (carries the IdP's
            authorization code).

    Returns:
        A redirect to the LiteLLM dashboard, with the session cookie set.

    Raises:
        HTTPException: 401 if the IdP returned no usable email, or 403 if
            ``allowed_email_domain`` is configured and the email doesn't match.
    """
    sso = await _provider()
    async with sso:
        openid = await sso.verify_and_process(request)
        access_token = sso.access_token

    if openid is None or not openid.email:
        raise HTTPException(status_code=401, detail="SSO returned no user email")

    user_email = openid.email.lower()
    user_id = user_email

    allowed_domain = cfg.oidc().get("allowed_email_domain")
    if allowed_domain and not user_email.endswith("@" + allowed_domain):
        raise HTTPException(status_code=403, detail="Email domain not allowed")

    user_role = _map_role(await _fetch_groups(access_token))

    # ---- Core LiteLLM imports (its globals only exist once litellm has
    # started, so these must stay deferred rather than module-level) ----
    import litellm
    from litellm.constants import LITELLM_UI_SESSION_DURATION
    from litellm.proxy._types import LitellmUserRoles
    from litellm.proxy.management_endpoints.ui_sso import (
        check_and_update_if_proxy_admin_id,
        get_disabled_non_admin_personal_key_creation,
    )
    from litellm.proxy.proxy_server import (
        general_settings,
        generate_key_helper_fn,
        master_key,
        premium_user,
        prisma_client,
    )
    from litellm.proxy.utils import get_custom_url, get_server_root_path
    from litellm.types.proxy.ui_sso import ReturnedUITokenObject

    await _upsert_user(openid, user_id, user_role, prisma_client)

    response = await generate_key_helper_fn(
        request_type="key",
        duration=LITELLM_UI_SESSION_DURATION,
        key_max_budget=litellm.max_ui_session_budget,
        aliases={},
        config={},
        spend=0,
        team_id="litellm-dashboard",
        models=[],
        user_id=user_id,
        user_email=user_email,
        user_role=user_role,
        max_budget=litellm.max_internal_user_budget,
        budget_duration=litellm.internal_user_budget_duration,
        table_name="key",
    )
    key = response["token"]
    user_id = response["user_id"]

    user_role = user_role or LitellmUserRoles.INTERNAL_USER_VIEW_ONLY.value
    user_role = await check_and_update_if_proxy_admin_id(
        user_role=user_role, user_id=user_id, prisma_client=prisma_client
    )

    token_obj = ReturnedUITokenObject(
        user_id=user_id,
        key=key,
        user_email=user_email,
        user_role=user_role,
        login_method="sso",
        premium_user=premium_user,
        auth_header_name=general_settings.get("litellm_key_header_name", "Authorization"),
        disabled_non_admin_personal_key_creation=get_disabled_non_admin_personal_key_creation(),
        server_root_path=get_server_root_path(),
    )
    jwt_token = _encode_session_jwt(dict(token_obj), master_key or "")

    dashboard = get_custom_url(request_base_url=str(request.base_url), route="ui/") + "?login=success"
    redirect = RedirectResponse(url=dashboard, status_code=303)
    _set_session_cookie(redirect, jwt_token)
    redirect.delete_cookie(PASSWORD_LOGIN_COOKIE)
    return redirect


UI_DISCOVERY_PATHS = ("/.well-known/litellm-ui-config", "/litellm/.well-known/litellm-ui-config")


PASSWORD_LOGIN_COOKIE = "littlessollm_password_login"


def _auto_redirect_wanted() -> bool:
    """Whether LiteLLM is configured to send the login page straight to SSO.

    Returns:
        ``True`` if ``AUTO_REDIRECT_UI_LOGIN_TO_SSO`` or
        ``general_settings.auto_redirect_ui_login_to_sso`` is set.
    """
    from litellm.proxy.proxy_server import general_settings

    return (
        os.getenv("AUTO_REDIRECT_UI_LOGIN_TO_SSO", "false").lower() == "true"
        or general_settings.get("auto_redirect_ui_login_to_sso", False) is True
    )


async def ui_config_with_sso(request: Request) -> Any:
    """LiteLLM's UI discovery document, with SSO reported as configured.

    Args:
        request: The discovery request; a password-login cookie suppresses the
            auto-redirect.

    Returns:
        LiteLLM's own response with ``sso_configured=True`` (enabling the
        "Login with SSO" button) and ``auto_redirect_to_sso`` resolved the way
        LiteLLM would if its own SSO were configured.
    """
    from litellm.proxy.discovery_endpoints.ui_discovery_endpoints import get_ui_config

    auto = _auto_redirect_wanted() and PASSWORD_LOGIN_COOKIE not in request.cookies
    # LiteLLM >= 1.111 takes the request, older versions take no argument
    base = await (get_ui_config(request) if inspect.signature(get_ui_config).parameters else get_ui_config())
    return base.model_copy(update={"sso_configured": True, "auto_redirect_to_sso": auto})


def _secure_cookies() -> bool:
    """Whether cookies get the ``Secure`` flag (any non-``http://`` redirect URI)."""
    return not cfg.oidc()["redirect_uri"].startswith("http://")


@router.get("/my-sso/password-login")
async def my_sso_password_login(request: Request) -> RedirectResponse:
    """Open the username/password form despite the SSO auto-redirect.

    Args:
        request: The incoming request.

    Returns:
        A redirect to the dashboard login page, with a 10-minute cookie that
        switches the auto-redirect off.
    """
    from litellm.proxy.utils import get_custom_url

    redirect = RedirectResponse(
        url=get_custom_url(request_base_url=str(request.base_url), route="ui/login/"), status_code=303
    )
    redirect.set_cookie(
        key=PASSWORD_LOGIN_COOKIE, value="1", max_age=600, secure=_secure_cookies(), httponly=True, samesite="lax"
    )
    return redirect


_LOGOUT_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Signed out</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #f3f4f6; margin: 0;
         display: flex; align-items: center; justify-content: center; min-height: 100vh; }}
  main {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; padding: 32px;
         width: min(420px, 90vw); text-align: center; }}
  h1 {{ font-size: 1.4rem; margin: 0 0 8px; }}
  p {{ color: #4b5563; margin: 0 0 24px; }}
  a {{ display: block; padding: 10px; border-radius: 6px; text-decoration: none; margin-top: 12px; }}
  .primary {{ background: #111827; color: #fff; }}
  .secondary {{ border: 1px solid #d1d5db; color: #111827; }}
</style>
</head>
<body>
<main>
  <h1>You are signed out of LiteLLM</h1>
  <p>Your {idp} session is still active: signing in again will not ask for a password.</p>
  <a class="primary" href="{local}">Done</a>
  <a class="secondary" href="{idp_logout}">Also sign out of {idp}</a>
</main>
</body>
</html>
"""


@router.get("/my-sso/logout")
async def my_sso_logout(request: Request) -> HTMLResponse:
    """Offer to end the IdP session as well (target of ``PROXY_LOGOUT_URL``).

    The dashboard has already revoked its session key before it lands here.

    Args:
        request: The incoming request.

    Returns:
        A page offering "Done" (LiteLLM only) or an IdP logout. The
        auto-redirect is switched off for this browser session, so the
        dashboard does not sign straight back in via SSO.
    """
    from litellm.proxy.utils import get_custom_url

    base = str(request.base_url)
    idp = html.escape(str(cfg.oidc().get("display_name", "single sign-on")))
    page = _LOGOUT_PAGE.format(
        idp=idp,
        local=html.escape(get_custom_url(request_base_url=base, route="ui/login/")),
        idp_logout=html.escape(get_custom_url(request_base_url=base, route="my-sso/logout/idp")),
    )
    response = HTMLResponse(page)
    response.delete_cookie("token")
    response.set_cookie(key=PASSWORD_LOGIN_COOKIE, value="1", secure=_secure_cookies(), httponly=True, samesite="lax")
    return response


@router.get("/my-sso/logout/idp")
async def my_sso_logout_idp(request: Request) -> RedirectResponse:
    """End the IdP session too (RP-initiated logout), then return to the dashboard.

    Args:
        request: The incoming request.

    Returns:
        A redirect to the IdP's ``end_session_endpoint`` (straight back to the
        dashboard if the IdP has none). The auto-redirect cookie is cleared,
        so the dashboard then sends the user to the IdP login.
    """
    from litellm.proxy.utils import get_custom_url

    dashboard = get_custom_url(request_base_url=str(request.base_url), route="ui/")
    await _discovery()
    target = dashboard
    if _discovery_cache.end_session_endpoint:
        client_id = str(cfg.oidc().get("client_id") or cfg.secret("OIDC_CLIENT_ID", required=True))
        query = urlencode({"client_id": client_id, "post_logout_redirect_uri": dashboard})
        target = f"{_discovery_cache.end_session_endpoint}?{query}"
    response = RedirectResponse(url=target, status_code=303)
    response.delete_cookie(PASSWORD_LOGIN_COOKIE)
    return response


def install_ui_discovery_override(app: FastAPI) -> None:
    """Serve :func:`ui_config_with_sso` in front of LiteLLM's discovery route.

    Args:
        app: LiteLLM's FastAPI app.
    """
    # Starlette dispatches to the first matching route, so these must precede LiteLLM's.
    for path in UI_DISCOVERY_PATHS:
        app.router.routes.insert(0, APIRoute(path, ui_config_with_sso, methods=["GET"]))
