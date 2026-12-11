[![lint, mypy and pytests](https://github.com/vroomfondel/littlessollm/actions/workflows/lintnmypyntests.yml/badge.svg)](https://github.com/vroomfondel/littlessollm/actions/workflows/lintnmypyntests.yml)
[![BuildAndPushMultiarch](https://github.com/vroomfondel/littlessollm/actions/workflows/buildmultiarchandpush.yml/badge.svg)](https://github.com/vroomfondel/littlessollm/actions/workflows/buildmultiarchandpush.yml)
![Cumulative Clones](https://img.shields.io/endpoint?logo=github&url=https://gist.githubusercontent.com/vroomfondel/3e86b516eec8f9a2c76cb977a84a9740/raw/littlessollm_clone_count.json)
[![GHCR Pulls](https://img.shields.io/endpoint?url=https://gist.githubusercontent.com/vroomfondel/3e86b516eec8f9a2c76cb977a84a9740/raw/littlessollm_ghcr_downloads.json)](https://github.com/vroomfondel/littlessollm/pkgs/container/littlessollm)
[![GHCR latest tag](https://ghcr-badge.egpl.dev/vroomfondel/littlessollm/latest_tag?label=ghcr.io&color=blue)](https://github.com/vroomfondel/littlessollm/pkgs/container/littlessollm)
[![GHCR image size](https://ghcr-badge.egpl.dev/vroomfondel/littlessollm/size?tag=latest&label=image%20size&color=blue)](https://github.com/vroomfondel/littlessollm/pkgs/container/littlessollm)


# littlessollm — a little SSO (+ API auth) for LiteLLM

WIP - use at your own risky risk

Minimal, **MIT-only**, config-driven OIDC UI-SSO + API-JWT auth add-on for
[LiteLLM](https://github.com/BerriAI/litellm). Replaces enterprise SSO and
enterprise JWT auth with your own code — no `litellm_enterprise` import, no
license check bypassed.

> Status: **alpha** — the auth modules (UI-SSO, API-JWT→virtual-key
> middleware, secrets loader, entrypoint wrapper) are implemented and
> unit-tested; wiring against a real IdP/litellm deployment is the next
> step.

## Two gates we do NOT trigger

- **UI-SSO** (litellm's `ui_sso.py`): only fires when
  `MICROSOFT_/GOOGLE_/GENERIC_CLIENT_ID` is set → don't set any of them.
- **API-JWT** (litellm's `user_api_key_auth.py`): `enable_jwt_auth: true`
  raises without a license → leave it `false`.

Both safeguards instead run entirely through `littlessollm`, on top of
litellm's MIT core.

## What's in here

| Part | Path | What it is |
|---|---|---|
| **Auth package** | `littlessollm/` | `config.py` (YAML loader + secrets), `sso.py` (UI login router), `auth.py` (API-auth middleware), `parallel_limit.py` (per-user parallel limit middleware), `asgi.py` (no-fork wiring into the real LiteLLM app), `entrypoint.py` (secrets-from-file wrapper). |
| **Deploy examples** | `k8s-deploy/` | `idp-mapping.example.yaml` (ConfigMap content), `k8s-idp-auth.yaml` (ConfigMap + Secret + Deployment, own image), `k8s-upstream-initcontainer.yaml` (official image + pip install in an init container, no own image). |
| **Container** | `Dockerfile` | Base = `ghcr.io/berriai/litellm-database`, `littlessollm` installed on top. |
| **Container & CI toolkit** | `repo_scripts/` | Multi-arch (amd64+arm64) image build to ghcr.io + one-time GitHub bootstrap. |
| **`blurimage.py`** | `repo_scripts/` | Standalone OCR redaction tool (unrelated to the auth add-on, carried along from the repo toolkit). |

## Config vs. secrets (separated, secrets as files)

- **ConfigMap (not secret):** `idp-mapping.yaml` — endpoints, `client_id`,
  group→team/role/model mapping, limits, `public_prefixes`.
- **Secrets (secret) as FILES, not env:** `OIDC_CLIENT_SECRET`, `REDIS_URL`.
  Optionally more. Env remains the fallback.

Why files instead of env: env vars are inherited by child processes and
routinely end up in `os.environ` dumps/crash reporters. A file with
owner/group + chmod restricts who can read it and doesn't show up in such
dumps. (No protection against root or processes running as the same UID —
but it strongly reduces accidental exposure.)

Resolution in `littlessollm.config.secret(NAME)` (first match wins):

1. `<NAME>_FILE` → path to a file holding exactly this one secret
   (Docker/k8s convention, e.g. `/run/secrets/OIDC_CLIENT_SECRET`)
2. `IDP_SECRETS_FILE` → a single YAML `{ NAME: value, ... }` for several
3. Environment variable `<NAME>` → fallback

k8s footgun (solved in the manifest): secret volume files are `root:root`.
With `mode 0400` the non-root app CANNOT read them. Correct:
`defaultMode: 0440` + pod `securityContext` with
`runAsUser/runAsGroup/fsGroup`, so the app reads via the group.

Docker Compose equivalent: `secrets:` mounts to `/run/secrets/<name>`; then
set `OIDC_CLIENT_SECRET_FILE=/run/secrets/OIDC_CLIENT_SECRET`.

Note: `LITELLM_MASTER_KEY` and `DATABASE_URL` are read by litellm **itself**
(not our modules) → they follow litellm's own mechanism (env, or
`os.environ/...` in `general_settings`, or litellm's own secret manager).
The `*_FILE` path via `littlessollm.config.secret()` only covers the
secrets our modules read — that's what `littlessollm-entrypoint` is for
(see below).

`IDP_MAPPING_CONFIG` and `IDP_SECRETS_FILE` are re-read on mtime change →
ConfigMap/Secret updates take effect without a pod restart.

## Start

```bash
export IDP_MAPPING_CONFIG=/etc/litellm/idp-mapping.yaml
export LITELLM_CONFIG=/app/config.yaml   # exported as CONFIG_FILE_PATH, see below
# Secrets via env/secret: OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, REDIS_URL, LITELLM_MASTER_KEY

# via wrapper (recommended; loads *_FILE secrets, then runs uvicorn):
littlessollm-entrypoint uvicorn littlessollm.asgi:app --host 0.0.0.0 --port 4000
```

Started via uvicorn instead of the `litellm` CLI, LiteLLM's own startup
event still builds the router, but only from `CONFIG_FILE_PATH` (or
`WORKER_CONFIG`). `littlessollm.asgi` therefore copies `LITELLM_CONFIG` to
`CONFIG_FILE_PATH` before importing LiteLLM; an explicit `CONFIG_FILE_PATH`
wins. The uvicorn start also skips LiteLLM's DB migrations: run
`litellm --config /app/config.yaml --skip_server_startup` first, e.g. as an
init container with the same image.

## litellm's own secrets from files (entrypoint wrapper)

`LITELLM_MASTER_KEY`, `DATABASE_URL`, `LITELLM_SALT_KEY` are read by
**litellm itself from the env** — `littlessollm.config.secret()` doesn't
cover those. `littlessollm-entrypoint` solves this: it materializes
file-backed secrets into the child process's env just before start (as a
subprocess — no more `exec`, see below) and forwards its exit code.

Precedence (highest first):

1. `<NAME>_FILE` → single file (wins) — **only for known names** from
   `SECRET_BASE_NAMES` (default: `LITELLM_MASTER_KEY`, `DATABASE_URL`,
   `LITELLM_SALT_KEY`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET`, `REDIS_URL`;
   extensible via a comma-separated env var, no code change needed).
   Deliberately not an allowlist-free scan over every env var: base images
   often set their own `*_FILE` vars for other purposes (e.g.
   `SSL_CERT_FILE` for a CA bundle) — a blind scan would have
   misinterpreted that as a secret, written the (often large) file content
   into the env, and crashed the child process with
   `Argument list too long` (ARG_MAX).
2. `IDP_SECRETS_FILE` → aggregated YAML (overrides env when
   `SECRETS_FILE_OVERRIDE_ENV=true`, the default)
3. existing env → **fallback/default** (untouched if no file is present)

Without a file, everything stays at its default. With
`REQUIRE_SECRETS=A,B`, startup fails hard if A/B can't be resolved from
either a file or the env.

PID-1/signal handling in the container is now owned by `tini -g` (see the
Dockerfile), not the wrapper itself — it starts the target command as a
regular subprocess instead of replacing itself via `execvp`.

Honest limitation: secrets read from a file end up in the litellm
process's env regardless — the wrapper keeps them *at rest* as a
restrictively chmod'd file (tmpfs), keeps them out of the k8s object
spec/`describe`, and makes rotation possible. It does NOT remove them from
the running litellm process's `os.environ`. If you need that too, render
the values into a `config.yaml` on tmpfs and point litellm there instead —
or use litellm's own secret-manager integration (Vault/AWS/GCP).

Docker/Compose: mount secrets to `/run/secrets/<name>`, then set
`LITELLM_MASTER_KEY_FILE=/run/secrets/LITELLM_MASTER_KEY` etc.

## YAML schema (short form)

```
oidc: {discovery_url, issuer, jwks_url, audience, algorithms, scope,
       group_claim, sub_claim, redirect_uri, client_id?, allowed_email_domain?}
ui_sso: {role_map: {role: [groups...]}, default_role}
api_auth:
  enabled                                     # default true; false = UI login only
  default_team_id, default_role
  team_map:       {team_id: [groups...]}
  models_by_team: {team_id: [models...]}      # empty = all
  limits_by_team: {team_id: {tpm_limit,rpm_limit,max_budget,budget_duration}}
  cache:          {skew_seconds, key_grace_seconds, min_key_seconds}
  public_prefixes: [...]
parallel_limit: {enabled, cache_seconds, fail_closed}   # default off
```

Full example: [`k8s-deploy/idp-mapping.example.yaml`](k8s-deploy/idp-mapping.example.yaml).

## Request flow (API)

`Authorization: Bearer <IdP-JWT>` to `/v1/*` (only with `api_auth.enabled`,
the default; with `enabled: false` the middleware is not registered and a
JWT reaches LiteLLM unchanged, which rejects it):

1. `sk-...` / no token → passed through unchanged to LiteLLM.
2. JWT → verify signature (JWKS), `iss`/`aud`/`exp`.
3. Claims → team/models/role/limits (from YAML).
4. Get-or-create virtual key (`generate_key_helper_fn`), cached per `sub`.
5. Header → `Bearer sk-...`, LiteLLM handles spend/team/limits.

## Login flow (UI)

1. "Login with SSO" (or `/my-sso/login`) → IdP → `/my-sso/callback`.
2. The callback creates or updates the LiteLLM user (`user_id` = lower-cased
   email, role from `ui_sso.role_map`) via LiteLLM's own `insert_sso_user`.
3. It mints a UI session key and sets the `token` cookie (not HttpOnly: the
   dashboard reads it via `document.cookie`).

littlessollm answers `/.well-known/litellm-ui-config` with
`sso_configured: true`, which LiteLLM itself only reports when its own
(enterprise-gated) SSO env vars are set. With
`general_settings.auto_redirect_ui_login_to_sso: true` (or
`AUTO_REDIRECT_UI_LOGIN_TO_SSO=true`) the login page goes straight to the
IdP. For the username/password form (e.g. `admin` + master key) open
`/my-sso/password-login`: it sets a 10-minute cookie that suppresses the
redirect and forwards to `/ui/login/`.

Logout: point `PROXY_LOGOUT_URL` at `/my-sso/logout`. The dashboard revokes
its session key and lands on a small page: "Done" keeps the IdP session
(the auto-redirect stays off for this browser session, so "Login with SSO"
signs in again without a password), "Also sign out of <IdP>" ends the IdP
session via its `end_session_endpoint` and returns to `/ui/`. The IdP must
allow `<proxy>/ui/` as a post-logout redirect URI; `oidc.display_name` names
the IdP on that page.

## Key lifecycle

Cache TTL = token_remaining - skew ; key duration = token_remaining +
grace. The key expires shortly after the token; a new or expired token
forces a fresh mint.

## Version fragility (MIT APIs, but verify after upgrades)

`ReturnedUITokenObject` + HS256/master_key cookie; `generate_key_helper_fn`
signature; `insert_sso_user`; the `get_ui_config` discovery route;
`fastapi_sso.sso.generic.create_provider`; the `CONFIG_FILE_PATH`
lookup in `proxy_startup_event`; for the parallel limit
`litellm.proxy._types.hash_token` and `LiteLLMRoutes.llm_api_routes`,
`prisma_client` and `master_key` from `litellm.proxy.proxy_server`, and the
tables `litellm_verificationtoken` (column `user_id`) and `litellm_usertable`
(column `max_parallel_requests`). All of them are
currently mirrored exactly, but they're internal MIT APIs without a
stability guarantee — double-check after litellm/fastapi-sso upgrades.

## Per-user parallel limit

Caps how many LLM requests a LiteLLM user (`user_id`) has in flight at the
same time, summed over all of that user's virtual keys. LiteLLM (checked
against 1.110.4) enforces `max_parallel_requests` only per key. The value on
the user is stored in `LiteLLM_UserTable` but not enforced
(`parallel_request_limiter_v3` only knows rpm/tpm for the user), so a user
with three keys gets three times the parallelism. The limit protects the GPU
cluster behind the proxy.

Configuration (in the IdP mapping YAML, independent of `api_auth.enabled`):

```yaml
parallel_limit:
  enabled: true          # default false; false = middleware not registered
  cache_seconds: 60      # default 60
  fail_closed: false     # default false
```

- `enabled`: when false, the middleware is not registered at all. Changing
  it needs a restart.
- `cache_seconds`: key → `user_id` and user → limit lookups are cached
  in-process for this long, so a changed limit takes up to that long to
  apply.
- `fail_closed`: if the DB lookup fails, the request is let through with a
  warning log by default. With `true` it is rejected with 503 instead
  (`type: service_unavailable_error`, `Retry-After: 1`).

**Where the limit comes from:** `LiteLLM_UserTable.max_parallel_requests` of
the user owning the key. Set it from outside via LiteLLM's `/user/update`:

```bash
curl -X POST https://llm.example.com/user/update \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"user_id": "alice@example.com", "max_parallel_requests": 2}'
```

`null`, `0` or a negative value means unlimited. Keys without a `user_id`, or whose `user_id` has no
row in the user table (e.g. service keys), are unlimited. The master key is
always unlimited.

**Mechanics:** pure ASGI middleware. A request counts as finished only when
the response body is completely sent, an exception occurs, or the client
disconnects, so streaming (SSE) responses hold their slot until the stream
ends. With `api_auth` on, the limiter sits inside `IdpJwtToVirtualKey`, so
IdP-JWT callers are counted under the LiteLLM user of their minted virtual
key. The key is read in LiteLLM's own precedence order: `x-litellm-api-key`,
`Authorization: Bearer`, `api-key`, `x-api-key`, `x-goog-api-key`,
`Ocp-Apim-Subscription-Key`, and on Google `generateContent` routes finally
the `?key=` query parameter. A custom `general_settings.litellm_key_header_name`
is not supported: requests authenticated through it are not counted.

Only inference routes count, with and without `/v1`: chat/completions,
completions, embeddings, responses, messages, images/*, audio/*, rerank,
moderations, plus Google's `/v1beta/models/<model>:generateContent` and
`:streamGenerateContent` (also without `/v1beta`). On top of this built-in list, the inference entries of LiteLLM's
`LiteLLMRoutes.llm_api_routes` are added where available (e.g.
`/engines/{model}/chat/completions`, `/v1/threads/{thread_id}/runs`). The
rest of that list (model listing, files, batches, `count_tokens`) puts no load
on the GPUs and is not counted. Provider pass-through routes (`/anthropic/*`,
`/bedrock/*`, ...) are not counted either. Dashboard, admin, health and
`/my-sso` paths are never counted.

At the limit the request is rejected immediately with HTTP 429 (no
queueing), `Retry-After: 1` and the body
`{"error": {"message": ..., "type": "rate_limit_error", "code": "429"}}`.
Each admitted or rejected request logs one line with `user_id`, current
count and limit.

**Limitation: single process / single replica only.** The counter is an
in-process dict. It is only correct with one process (`replicas: 1` and a
single uvicorn worker). With N replicas or workers the effective limit is N
times the configured one. There is no Redis support.

## Security

JWT validation is auth-critical → PyJWT + PyJWKClient, no custom crypto.
Alternatively, offload validation to the edge (Envoy/APISIX/Authelia) and
keep only the identity→key mapping in the middleware.

## Quickstart (dev)

The dev setup uses Python 3.14 (see `Makefile`). The package itself
declares `requires-python = ">=3.13"` — deliberately lower than the dev
standard: the actual target environment is
`ghcr.io/berriai/litellm-database`, which ships (verified) Python 3.13.13,
not 3.14. `pip install` would otherwise fail there on the
`Requires-Python` check.

```bash
make install                       # venv + deps (incl. dev + redis extra)
make tests                         # pytest
make lint                          # ruff format --check + ruff check
make tcheck                        # mypy --strict
make prepare                       # tests + commit-checks (incl. gitleaks)
```

## Container image

Base: `ghcr.io/berriai/litellm-database` (Chainguard/Wolfi, `apk`+`uv`
venv, no Debian/apt). Deliberately not rebuilt on a standard Python image:
**all** official litellm images (including the non-DB variant) run on
Wolfi, and the "-database" variant additionally bundles a ready-made
Prisma client generation + Node-built admin UI — rebuilding that ourselves
would duplicate exactly the litellm-internal build pipeline this project
is designed not to fork. `LITELLM_VERSION` is instead determined **live**:
`repo_scripts/build-container-multiarch.sh` `curl`s the ghcr.io tag index
at build time for the newest `vX.Y.Z` release tag (not the floating
`main-stable`, which can lag releases; `-rc`/nightly tags are ignored; a
pinned version is litellm's own recommendation — not `:latest`, see the
[litellm docs](https://docs.litellm.ai/docs/proxy/deploy)) and passes it
in via `--build-arg`; the `ARG LITELLM_VERSION=...` in the Dockerfile is
only an offline fallback for a bare `docker build .` without this script.
Override for a reproducible pin:
`LITELLM_VERSION=vX.Y.Z make container`.

Multi-arch image (amd64 + arm64, arm64 built natively on a remote Podman
host), pushed to **`ghcr.io/vroomfondel/littlessollm`** (tag =
`litellm-<version>` + a `:latest` alias):

```bash
make container-local     # local arch only, no push
make container           # full multi-arch build + push
```

The image replaces litellm's `orjson` with the fork
[`meteorjson`](https://pypi.org/project/meteorjson/) plus the
`meteorjson-orjson` import shim. orjson has no fixed release for
CVE-2026-111182/-111186/-111189/-120506, and litellm parses request bodies
with it before key auth. orjson is uninstalled; `import orjson` resolves to
meteorjson, and a build-time self-test checks this. Pins:
`ARG METEORJSON_PACKAGES` in the Dockerfile.

See `repo_scripts/build-container-multiarch.sh` and the config layering in
`repo_scripts/include.sh` → `include.local.sh` (secrets, gitignored).

k8s example deployment: [`k8s-deploy/k8s-idp-auth.yaml`](k8s-deploy/k8s-idp-auth.yaml).

## Variant: official image + init container (no own image)

Instead of `ghcr.io/vroomfondel/littlessollm`, run the official
`ghcr.io/berriai/litellm-database` and install `littlessollm` from PyPI at
every pod start. No own image build, no version lag behind LiteLLM: the
LiteLLM version is whatever the official tag points to (e.g. a floating
`main-stable`, updated by Keel or similar).

Example: [`k8s-deploy/k8s-upstream-initcontainer.yaml`](k8s-deploy/k8s-upstream-initcontainer.yaml).

1. **Init container `install-littlessollm`** (official image): the image
   ships no `pip`, so `python3 -m ensurepip` first (offline, only inside the
   init container), then
   `pip install --no-deps --target /opt/lsso 'littlessollm>=X'` into an
   `emptyDir` (`install.sh` in the example). It then installs only the
   requirements the image lacks (currently `loguru`), again `--no-deps`:
   `fastapi-sso`, `PyJWT`, `PyYAML`, `starlette`, `cryptography` and
   `tabulate` come from the official image and are never shadowed;
   requirements whose markers don't apply are skipped.
   A failed install (PyPI unreachable) does not fail the pod.
2. **Init container `install-meteorjson`**: replaces the image's
   vulnerable `orjson` (no fixed release for CVE-2026-111182 and others,
   see "Container image"). Installs `meteorjson` + `meteorjson-orjson`
   with `--target /opt/meteorjson` and links `orjson` there to the shim,
   because `.pth` files on `PYTHONPATH` are not processed. `start.sh` puts
   `/opt/meteorjson` first on `PYTHONPATH` in both branches. If it fails,
   the directory stays empty, the image's orjson stays active, and the pod
   still starts.
3. **Init container `migrate`**: `litellm --config /app/config.yaml
   --skip_server_startup` runs the Prisma migrations, which the uvicorn
   start below skips.
4. **Main container**: a small `start.sh` replaces the image's
   `docker/prod_entrypoint.sh` (which only `exec`s `litellm`). If
   `littlessollm` imports, it runs `uvicorn littlessollm.asgi:app` with
   `PYTHONPATH=/opt/meteorjson:/opt/lsso`; otherwise it logs a warning and falls back to
   plain `litellm --config ...`. The API keeps serving virtual keys, only
   the IdP login is gone until the next restart with a working install.

Set `CONFIG_FILE_PATH` (LiteLLM's own variable) so the router is built from
the config. The official image has no `littlessollm-entrypoint`, so pass
LiteLLM's own secrets as env (`envFrom` a Secret); `OIDC_CLIENT_SECRET`
still works as `_FILE` or env through `littlessollm.config.secret()`.

Trade-offs versus the own image: every pod start needs PyPI (pin with a
version floor or `==`), and a new LiteLLM release reaches `littlessollm`
untested — the fallback limits that to a lost IdP login (see "Version
fragility").

## Disclaimer

- **Not an official LiteLLM/BerriAI project.** `littlessollm` is an
  independent, unaffiliated add-on. "LiteLLM" is a trademark of BerriAI;
  no affiliation, endorsement, or sponsorship is implied.
- **Relies on litellm-internal APIs** (`generate_key_helper_fn`,
  `ReturnedUITokenObject`, `general_settings`, ...) — these are not
  publicly versioned/stable interfaces. This can break after litellm or
  fastapi-sso upgrades; see "Version fragility" above. Test against a
  staging environment before every litellm upgrade.
- **Security-critical code (auth).** JWT validation, secret handling, and
  virtual-key provisioning decide who gets access — review/test this
  yourself before production use. This is not a substitute for a security
  audit.
- **Status: alpha.** Unit-tested, but not yet wired against a real
  IdP/litellm production deployment (see the status note above).
- Provided **"AS IS", without warranty of any kind** — see
  [LICENSE.md](LICENSE.md) (MIT). No liability for any claim, damages, or
  other liability arising from the use of this software.

## License

This project is licensed under the MIT license where applicable/possible — see [LICENSE.md](LICENSE.md). Some files/parts may use other licenses: [MIT](LICENSEMIT.md) | [GPL](LICENSEGPL.md) | [LGPL](LICENSELGPL.md). Always check per‑file headers/comments.


## Authors
- Repo owner (primary author)
- Additional attributions are noted inline in code comments


## Acknowledgments
- Inspirations and snippets are referenced in code comments where appropriate.


## ⚠️ Note

This is a development/experimental project. For production use, review security settings, customize configurations, and test thoroughly in your environment. Provided "as is" without warranty of any kind, express or implied, including but not limited to the warranties of merchantability, fitness for a particular purpose and noninfringement. In no event shall the authors or copyright holders be liable for any claim, damages or other liability, whether in an action of contract, tort or otherwise, arising from, out of or in connection with the software or the use or other dealings in the software. Use at your own risk.
