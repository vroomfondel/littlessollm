"""No-fork ASGI entry point: attaches littlessollm to the real LiteLLM app.

Registers the UI-SSO router and the API-JWT middleware directly on
LiteLLM's own FastAPI ``app`` object, without changing a single line of
LiteLLM's source.

Start::

    export LITELLM_CONFIG=/app/config.yaml   # or CONFIG_FILE_PATH, LiteLLM's own name
    uvicorn littlessollm.asgi:app --host 0.0.0.0 --port 4000

Recommended: run it through the wrapper, which materializes file-backed
secrets first::

    littlessollm-entrypoint uvicorn littlessollm.asgi:app --host 0.0.0.0 --port 4000

Important:
    Do not set any of ``MICROSOFT_CLIENT_ID`` / ``GOOGLE_CLIENT_ID`` /
    ``GENERIC_CLIENT_ID``, and do not set ``enable_jwt_auth: true`` -- either
    would activate LiteLLM's own enterprise-gated paths instead of the
    MIT-only code in this package.
"""

from . import config as cfg
from . import print_banner

print_banner("littlessollm")

# Must run before LiteLLM's startup event reads CONFIG_FILE_PATH.
cfg.export_litellm_config_path()

from litellm.proxy.proxy_server import app  # noqa: E402  # the real LiteLLM FastAPI app

from .auth import IdpJwtToVirtualKey  # noqa: E402  # API auth   (/v1/*)
from .sso import install_ui_discovery_override  # noqa: E402
from .sso import router as oidc_router  # noqa: E402  # UI login (/my-sso/*)

# 1) Register the UI-SSO routes on top of LiteLLM's existing routes.
app.include_router(oidc_router)
install_ui_discovery_override(app)

# 2) Register the API-auth middleware BEFORE LiteLLM's own auth.
#    add_middleware() wraps the app one layer further out each time it's
#    called, and Starlette dispatches outermost-first -- so as long as this
#    runs after LiteLLM's own proxy_server import (which registers its own
#    middleware/dependencies), IdpJwtToVirtualKey ends up outermost and sees
#    every request before LiteLLM's user_api_key_auth dependency does.
#    Skipped with api_auth.enabled: false; re-enabling needs a restart.
if cfg.api_auth_enabled():
    app.add_middleware(IdpJwtToVirtualKey)
