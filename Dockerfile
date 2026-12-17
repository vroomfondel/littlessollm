# Dockerfile — LiteLLM + littlessollm (MIT-only OIDC SSO + API-JWT auth)
#
# Base image already ships litellm itself; we only add our own auth modules
# on top, installed as the `littlessollm` package. Build context = repo root
# (see repo_scripts/build-container-multiarch.sh).
#
# LITELLM_VERSION pins the upstream image. litellm publishes the floating
# `main-stable` (stable channel) and `main-latest` tags plus version-pinned
# `vX.Y.Z` tags (`main-vX.Y.Z-stable` only up to v1.83.14); litellm's
# own docs recommend pinning a version (or digest) over `:latest` for
# reproducible builds/rollbacks: https://docs.litellm.ai/docs/proxy/deploy
#
# The default below is ONLY a fallback for a bare `docker build .` run
# without our tooling (kept roughly current, but not authoritative).
# repo_scripts/build-container-multiarch.sh is the actual source of truth:
# it resolves the newest `vX.Y.Z` release tag on ghcr.io at build time and passes
# it in via --build-arg (or honors an explicit LITELLM_VERSION env override
# for a fully reproducible/pinned build) — it never reads this line back, so
# there's a one-way flow (script decides -> Dockerfile receives), not the
# other way round. It also tags our own image to match (plus a floating
# :latest alias) — see that script for details.
ARG LITELLM_VERSION=v1.114.0
FROM ghcr.io/berriai/litellm:${LITELLM_VERSION}

# Re-declare after FROM (ARG scope resets per build stage) so the value
# survives into ENV below — exposed at runtime for introspection
# (`docker exec <container> env | grep LITELLM_VERSION`).
ARG LITELLM_VERSION
ENV LITELLM_VERSION=${LITELLM_VERSION}

WORKDIR /app

# The base image runs as 65532, apk and pip into /app/.venv need root
USER root

# tini: PID 1 init — correct SIGTERM/SIGINT forwarding + zombie reaping in
# containers (Linux gives PID 1 special signal-disposition treatment that
# plain uvicorn doesn't handle correctly on its own). The base image is
# Chainguard Wolfi (apk, not apt/deb) and ships a `tini` package directly, so
# no need to fetch a static binary from GitHub.
RUN apk add --no-cache tini

# orjson has no fixed release for CVE-2026-111182/-111186/-111189/-120506
# (key-cache hash collision in loads(), heap overflows in dumps()), and
# litellm calls loads() on the request body BEFORE key auth. Replace it
# with the maintained fork `meteorjson` plus its shim `meteorjson-orjson`.
# The shim's .pth registers an import hook so `import orjson` returns
# meteorjson. orjson itself is uninstalled, so it fails closed: if the
# hook isn't active (e.g. `python -S`), `import orjson` raises an error
# instead of silently loading the vulnerable copy. Pinned, --no-deps
# (meteorjson has no runtime deps). The self-test fails the build if the
# swap didn't work. This sits before our own COPY so code changes don't
# re-run it. Drop the block once orjson ships a fixed release (> 3.13.0)
# and the litellm base image carries it.
ARG METEORJSON_PACKAGES="meteorjson==3.13.0 meteorjson-orjson==0.1.0"
RUN python3 -m ensurepip --upgrade \
 && python3 -m pip uninstall --yes orjson \
 && python3 -m pip install --no-cache-dir --no-deps ${METEORJSON_PACKAGES} \
 && python3 -c 'import orjson, meteorjson; assert orjson is meteorjson, orjson; assert orjson.loads(orjson.dumps({"a": [1, "b"]})) == {"a": [1, "b"]}; print("orjson -> meteorjson", meteorjson.__version__)'

COPY pyproject.toml README_pypi.md LICENSE.md ./
COPY littlessollm ./littlessollm

# The base image's /app/.venv is uv-managed and ships NO pip at all, and it's
# built with `include-system-site-packages = false` -- so `apk add py3-pip`
# does NOT help here: that installs pip for the system interpreter
# (/usr/bin/python3), invisible to this isolated venv. `python3` on PATH
# already resolves to /app/.venv/bin/python3, so `python3 -m ensurepip`
# (stdlib, no extra package needed) bootstraps pip directly into the venv
# itself, matching the *exact* Python it will run under.
#
# redis extra: only needed if REDIS_URL points at a real cache backend;
# harmless to always install — the in-memory cache is used when unset.
#
# Constraints = litellm's own venv as shipped: pip may ADD packages, but never
# up- or downgrade one litellm already has (without this, a littlessollm
# floor above litellm's pin silently swapped e.g. fastapi 0.136 -> 0.165 and
# redis 5 -> 8, breaking redisvl's redis<6). A conflict now fails the build
# instead. (No `pip check`: the base image already fails it on its own,
# e.g. litellm-admin-mcp pins mcp==2.2.0 while litellm ships mcp 2.3.0.)
RUN python3 -m ensurepip --upgrade \
 && python3 -m pip freeze --exclude-editable > /tmp/litellm-constraints.txt \
 && python3 -m pip install --no-cache-dir -c /tmp/litellm-constraints.txt ".[redis]" \
 && rm -f /tmp/litellm-constraints.txt

# Purely informational build provenance, exposed via ENV for runtime
# introspection, same as LITELLM_VERSION above. Nothing at runtime may
# *depend* on these. GH_REF/GH_SHA are only set by the CI workflow; BUILDTIME
# also by build-container-multiarch.sh (computed once per run, so all
# platform images of one build carry the identical value). The sentinel
# defaults cover local/bare builds where a value isn't passed.
# Deliberately declared+consumed LAST: the values change on every build
# (BUILDTIME) resp. every commit (GH_SHA), so consuming them any earlier
# would invalidate the layer cache from that point on — including the
# expensive pip-install layer.
ARG GH_REF=gh_ref_is_undefined
ENV GITHUB_REF=${GH_REF}
ARG GH_SHA=gh_sha_is_undefined
ENV GITHUB_SHA=${GH_SHA}
ARG BUILDTIME=buildtime_is_undefined
ENV BUILDTIME=${BUILDTIME}

USER 65532:65532

# tini -g (process-group signaling): littlessollm-entrypoint runs uvicorn as
# a *subprocess* (not via exec — tini itself now owns the PID-1/zombie-reaping
# job), so plain tini — which by default only signals its direct child —
# would miss uvicorn without -g.
ENTRYPOINT ["/usr/bin/tini", "-g", "--", "littlessollm-entrypoint"]
CMD ["uvicorn", "littlessollm.asgi:app", "--host", "0.0.0.0", "--port", "4000"]
