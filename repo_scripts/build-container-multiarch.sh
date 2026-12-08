#!/bin/bash
set -euo pipefail

#=============================================================================
# CONFIGURATION
#=============================================================================
readonly SCRIPT_DIR="$(dirname "$(realpath "$0")")"
readonly INCLUDE_SH="include.sh"
readonly PODMAN_VM_INIT_DISK_SIZE=100
GHCR_REGISTRY="${GHCR_REGISTRY:-ghcr.io}"  # made readonly after sourcing include.sh (which assigns it)
# DOCKER_IMAGE / DOCKER_IMAGE_LATEST are set inside setup_environment() after
# include.sh is sourced, because they depend on GHCR_OWNER and IMAGE_NAME
# which are defined in include.sh / include.local.sh.
DOCKER_IMAGE=""
DOCKER_IMAGE_LATEST=""
DOCKER_IMAGE_VERSION=""
IMAGE_VERSION=""
NOPUSH=0

readonly PLATFORMS=("linux/amd64" "linux/arm64")
readonly DOCKERFILE=../Dockerfile
readonly DOCKER_BUILD_CONTEXT=$(dirname "$(realpath --relative-to="${SCRIPT_DIR}" "${SCRIPT_DIR}/${DOCKERFILE}")")

# LITELLM_VERSION: resolved in setup_environment() -- an explicit env pin
# wins untouched; otherwise we curl ghcr.io live for the newest "-stable" tag.
# We deliberately never read the Dockerfile's own `ARG LITELLM_VERSION=...`
# default back into this script (that would make the Dockerfile dictate the
# script instead of the other way round) -- if live discovery fails (e.g.
# offline), we simply omit --build-arg and let the Dockerfile's own default
# apply on its own.
LITELLM_VERSION="${LITELLM_VERSION:-}"
REMOTE_ARM64_CONNECTION="${REMOTE_ARM64_CONNECTION:-}"  # e.g. "user@rock5b"; made readonly after sourcing include.sh
# Podman's Go SSH client cannot use the SSH agent or encrypted keys.
# Use a dedicated unencrypted key (generate with: ssh-keygen -t ed25519 -f ~/.ssh/id_podman -N "")
REMOTE_ARM64_SSH_IDENTITY="${REMOTE_ARM64_SSH_IDENTITY:-}"
readonly BUILDER_NAME=mbuilder
readonly ENABLE_PARALLEL_BUILDS=1

# Image version: pyproject.toml declares it dynamic (hatch reads __version__ from the package), so read the source of truth
IMAGE_VERSION="$(sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p' "${SCRIPT_DIR}/../littlessollm/__init__.py" | head -n1)"
[[ -n "${IMAGE_VERSION}" ]] || { echo "ERROR: could not read __version__ from littlessollm/__init__.py" >&2; exit 1; }
readonly IMAGE_VERSION

# Finalized (LITELLM_VERSION + BUILDTIME --build-args appended, then locked
# readonly) inside setup_environment(), once LITELLM_VERSION is resolved.
BUILD_BASE_ARGS=(
  "-f" "${DOCKERFILE}"
  )

# Podman-only: make sure the Dockerfile-specific ignore file is also used for remote builds.
# Docker buildx picks up <Dockerfile>.dockerignore automatically and has no --ignorefile flag.
readonly PODMAN_EXTRA_ARGS=("--ignorefile" "${DOCKERFILE}.dockerignore")

# podman machine ssh df -h
# podman --connection podman-machine-default system prune -a
# podman --connection podman-machine-default system df
# podman machine inspect podman-machine-default | grep -i disk


readonly BUILD_SCRIPT_VERSION="GHCR_2026-10-23_10:24:37"

# Runtime state
PODMAN_VM_STARTED=0
DOCKER_IS_PODMAN=0

#=============================================================================
# HELPER FUNCTIONS
#=============================================================================
die() {
  echo "ERROR: $*" >&2
  exit 1
}

log() {
  echo "==> $*"
}

format_duration() {
  local seconds="$1"
  local mins=$(( seconds / 60 ))
  local secs=$(( seconds % 60 ))
  if (( mins > 0 )); then
    printf '%dm %ds' "${mins}" "${secs}"
  else
    printf '%ds' "${secs}"
  fi
}

is_podman() {
  # Note: Don't use grep -q with pipefail, causes SIGPIPE (exit 141)
  docker --version 2>&1 | grep -i podman >/dev/null
}

# Live-discover the current litellm-database "-stable" tag from ghcr.io.
# Prints the tag name on stdout, or nothing (+ non-zero exit) if the registry
# is unreachable or no "-stable" tag is found -- callers must treat that as
# "fall back to the Dockerfile's own default", not as a hard error.
#
# Delegates to discover_litellm_version.sh (own file, own rationale comment)
# so this exact logic is shared with .github/workflows/buildmultiarchandpush.yml
# -- local builds and CI can never drift onto different litellm versions.
discover_litellm_version() {
  "${SCRIPT_DIR}/discover_litellm_version.sh"
}

#=============================================================================
# SETUP FUNCTIONS
#=============================================================================
setup_environment() {
  cd "${SCRIPT_DIR}" || die "Could not change to script directory"

  if [ -e "${INCLUDE_SH}" ] ; then
    source "${INCLUDE_SH}"
  fi

  DOCKER_CONFIG="$(realpath docker-config)"
  if ! [ -e  "${DOCKER_CONFIG}" ] ; then
    DOCKER_CONFIG="$(realpath ../docker-config)"
  fi
  if ! [ -e  "${DOCKER_CONFIG}" ] ; then
    DOCKER_CONFIG="${HOME}/.docker"
  fi

  export DOCKER_CONFIG
  export REGISTRY_AUTH_FILE="${DOCKER_CONFIG}/config.json"

  # Resolve LITELLM_VERSION: an explicit env pin (reproducible/pinned builds)
  # always wins untouched. Otherwise discover the current "-stable" tag live.
  if [[ -n "${LITELLM_VERSION}" ]]; then
    log "LITELLM_VERSION pinned via env: ${LITELLM_VERSION}"
  else
    log "Discovering current litellm-database -stable tag from ghcr.io..."
    LITELLM_VERSION="$(discover_litellm_version || true)"
    if [[ -n "${LITELLM_VERSION}" ]]; then
      log "Discovered LITELLM_VERSION=${LITELLM_VERSION}"
    else
      log "WARN: live discovery failed (offline?) -- Dockerfile's own ARG default will apply"
    fi
  fi
  readonly LITELLM_VERSION

  if [[ -n "${LITELLM_VERSION}" ]]; then
    BUILD_BASE_ARGS+=("--build-arg" "LITELLM_VERSION=${LITELLM_VERSION}")
  fi

  # One timestamp for the whole run, computed here (not per platform build),
  # so amd64 and arm64 images of the same run carry the identical BUILDTIME.
  BUILDTIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  readonly BUILDTIME
  log "BUILDTIME=${BUILDTIME}"
  BUILD_BASE_ARGS+=("--build-arg" "BUILDTIME=${BUILDTIME}")
  readonly BUILD_BASE_ARGS

  # Set image references now that GHCR_OWNER and IMAGE_NAME are available from include.sh.
  # No python/debian version axis here (unlike a from-scratch python-base image):
  # the Dockerfile is FROM ghcr.io/berriai/litellm-database, which fixes that for us.
  # Tag our own image after the litellm version it bundles, so it's visible
  # without pulling/inspecting; falls back to plain :latest if discovery
  # failed AND no env pin was given (Dockerfile default -> version unknown here).
  if [[ -n "${LITELLM_VERSION}" ]]; then
    DOCKER_IMAGE="${GHCR_REGISTRY}/${GHCR_OWNER}/${IMAGE_NAME}:litellm-${LITELLM_VERSION#main-}"
  else
    DOCKER_IMAGE="${GHCR_REGISTRY}/${GHCR_OWNER}/${IMAGE_NAME}:latest"
  fi
  DOCKER_IMAGE_LATEST="${DOCKER_IMAGE%:*}:latest"
  readonly DOCKER_IMAGE
  DOCKER_IMAGE_VERSION="${DOCKER_IMAGE%:*}:${IMAGE_VERSION}"
  readonly DOCKER_IMAGE_LATEST
  readonly DOCKER_IMAGE_VERSION

  # Lock these after include.sh (and include.local.sh) had a chance to set them
  readonly GHCR_REGISTRY
  readonly REMOTE_ARM64_CONNECTION

  if is_podman; then
    DOCKER_IS_PODMAN=1
  fi
}

ensure_docker_login() {
  if [[ ! -e "${REGISTRY_AUTH_FILE}" ]]; then
    log "Logging in to ghcr.io..."
    echo "${GHCR_TOKEN}" | docker login "${GHCR_REGISTRY}" --username "${GHCR_USER}" --password-stdin \
      || die "Docker login failed"
  fi
}

setup_docker_buildx() {
  if ! docker buildx inspect "${BUILDER_NAME}" --bootstrap >/dev/null 2>&1; then
    log "Setting up Docker buildx builder..."
    docker run --privileged --rm tonistiigi/binfmt --install all
    docker buildx create --name "${BUILDER_NAME}"
    docker buildx use "${BUILDER_NAME}"
  fi
}

#=============================================================================
# PODMAN VM FUNCTIONS
#=============================================================================
ensure_podman_vm_running() {
  if ! podman machine list | grep -q "podman-machine-default"; then
    log "Initializing podman machine..."
    podman machine init --disk-size ${PODMAN_VM_INIT_DISK_SIZE}
  fi

  if ! podman machine list --format "{{.Running}}" | grep -q "true"; then
    log "Starting podman machine..."
    podman machine start || die "Could not start podman machine (VM)"
    PODMAN_VM_STARTED=1
  fi
}

stop_podman_vm_if_started() {
  if (( PODMAN_VM_STARTED == 1 )); then
    log "Stopping podman machine..."
    podman machine stop
  fi
}

platform_needs_vm() {
  local platform="$1"
  ! podman run --rm --platform "${platform}" alpine uname -m >/dev/null 2>&1
}

ensure_remote_arm64_connection() {
  local user_host="${REMOTE_ARM64_CONNECTION}"
  # Podman's Go SSH client cannot use the SSH agent or encrypted keys.
  # Use a dedicated unencrypted key (generate with: ssh-keygen -t ed25519 -f ~/.ssh/id_podman -N "")
  local ssh_identity="${REMOTE_ARM64_SSH_IDENTITY}"

  if [[ ! -f "${ssh_identity}" ]]; then
    die "SSH identity '${ssh_identity}' not found. Create it with: ssh-keygen -t ed25519 -f ${ssh_identity} -N \"\" && ssh-copy-id -i ${ssh_identity} ${user_host}"
  fi

  # Check if connection already registered
  if podman system connection list --format "{{.Name}}" | grep -qxF "${user_host}"; then
    log "Podman connection '${user_host}' already registered"
  else
    log "Registering podman connection '${user_host}'..."
    local remote_uid
    remote_uid="$(ssh "${user_host}" id -u)" \
      || die "SSH to '${user_host}' failed — check SSH key auth"
    local sock_path
    if [[ "${remote_uid}" == "0" ]]; then
      sock_path="/run/podman/podman.sock"
    else
      sock_path="/run/user/${remote_uid}/podman/podman.sock"
    fi

    podman system connection add "${user_host}" "ssh://${user_host}${sock_path}" \
      --identity "${ssh_identity}" \
      || die "Failed to register podman connection '${user_host}'"
  fi

  # Validate connection is viable
  log "Validating remote connection '${user_host}'..."
  podman --connection "${user_host}" info >/dev/null 2>&1 \
    || die "Podman connection '${user_host}' is not responding — ensure podman.socket is enabled on the remote host"
}

copy_image_from_remote() {
  local connection="$1"
  local image="$2"
  log "Copying image from ${connection} to host: ${image}"

  # Transfer via `podman image save | podman image load` instead of
  # `podman image scp`. scp shells out to the podman binary over SSH on the
  # remote and is brittle (needs a matching remote podman in $PATH, no
  # progress, silent failures); a streamed save->load only needs the podman
  # socket connection we already validated.
  #
  # `--format oci-archive`: save defaults to docker-archive, which rewrites the
  # remote's OCI image as a Docker v2s2 manifest; the pushed index would then mix
  # OCI (amd64) and v2s2 (arm64) entries.
  #
  # Drop any stale local copy first so the pipeline doesn't keep dangling
  # layers around. `podman load` normalizes a short-name RepoTag to
  # localhost/..., so clean all three possible forms.
  podman image rm "${image}" 2>/dev/null || true
  podman image rm "docker.io/${image}" 2>/dev/null || true
  podman image rm "localhost/${image}" 2>/dev/null || true

  # Image size (from the remote store) feeds pv's -s so it can show percent + ETA.
  local size
  size=$(podman --connection "${connection}" image inspect \
          --format '{{.Size}}' "${image}" 2>/dev/null || echo "")
  if [[ -n "${size}" ]] && command -v numfmt >/dev/null 2>&1; then
    echo "Transfer target: $(numfmt --to=iec --suffix=B "${size}") (${size} bytes)"
  elif [[ -n "${size}" ]]; then
    echo "Transfer target: ${size} bytes"
  fi

  if command -v pv >/dev/null 2>&1; then
    local -a pv_args=(-ptebar)
    [[ -n "${size}" ]] && pv_args+=(-s "${size}")
    set -o pipefail
    podman --connection "${connection}" image save --format oci-archive "${image}" \
      | pv "${pv_args[@]}" \
      | podman image load \
      || die "streamed image transfer of ${image} failed"
  else
    set -o pipefail
    podman --connection "${connection}" image save --format oci-archive "${image}" \
      | podman image load \
      || die "streamed image transfer of ${image} failed"
  fi

  # `podman load` strips the registry component and re-normalizes a short name
  # to localhost/...; retag so the reference the manifest step uses resolves.
  if podman image exists "localhost/${image}"; then
    podman tag "localhost/${image}" "${image}"
  fi

  podman image inspect "${image}" >/dev/null \
    || die "Image ${image} not present locally after transfer"
}

#=============================================================================
# BUILD FUNCTIONS
#=============================================================================
build_with_docker() {
  log "Building with Docker buildx (multi-arch)..."

  setup_docker_buildx

  printf -v platforms_csv '%s,' "${PLATFORMS[@]}"
  platforms_csv="${platforms_csv%,}"

  local -a build_args=("${BUILD_BASE_ARGS[@]}")
  if [[ -n "${DOCKER_IMAGE_LATEST}" && "${DOCKER_IMAGE}" != *:latest ]]; then
    build_args+=("-t" "${DOCKER_IMAGE_LATEST}")
  fi

  build_args+=("-t" "${DOCKER_IMAGE_VERSION}")
  build_args+=("-t" "${DOCKER_IMAGE}")

  if (( NOPUSH == 1 )); then
    # buildx cannot keep a multi-arch result in the local image store; build everything (cache only) without --push
    log "nopush: building both platforms without pushing"
    docker buildx build \
      "${build_args[@]}" \
      --platform "${platforms_csv}" \
      "${DOCKER_BUILD_CONTEXT}"
    log "nopush: would have pushed (re-run without nopush; the cached build is reused):"
    echo "  docker buildx build ${build_args[*]} --platform ${platforms_csv} --push ${DOCKER_BUILD_CONTEXT}"
    return
  fi

  docker buildx build \
    "${build_args[@]}" \
    --platform "${platforms_csv}" \
    --push \
    "${DOCKER_BUILD_CONTEXT}"
}

build_with_podman() {
  log "Building with Podman manifest workflow..."

  # Remove existing manifest/image if it exists
  echo podman manifest rm "${DOCKER_IMAGE}"
  podman manifest rm "${DOCKER_IMAGE}" 2>/dev/null || true
  echo podman image rm "${DOCKER_IMAGE}"
  podman image rm "${DOCKER_IMAGE}" 2>/dev/null || true

  echo podman manifest rm "${DOCKER_IMAGE_VERSION}"
  podman manifest rm "${DOCKER_IMAGE_VERSION}" 2>/dev/null || true
  podman image rm "${DOCKER_IMAGE_VERSION}" 2>/dev/null || true

  if [[ -n "${DOCKER_IMAGE_LATEST}" && "${DOCKER_IMAGE}" != *:latest ]]; then
    echo podman manifest rm "${DOCKER_IMAGE_LATEST}"
    podman manifest rm "${DOCKER_IMAGE_LATEST}" 2>/dev/null || true
    echo podman image rm "${DOCKER_IMAGE_LATEST}"
    podman image rm "${DOCKER_IMAGE_LATEST}" 2>/dev/null || true
  fi

  # Track platform-specific data
  local -a platform_tags=()
  local -A platform_connect_args=()
  local -a build_pids=()
  local -A build_durations=()
  local builds_start=$SECONDS
  local timing_dir
  timing_dir="$(mktemp -d)"

  # Ensure remote arm64 connection is set up and viable
  if [[ -n "${REMOTE_ARM64_CONNECTION}" ]]; then
    ensure_remote_arm64_connection
  fi

  local -a build_args=("${BUILD_BASE_ARGS[@]}" "${PODMAN_EXTRA_ARGS[@]}")

  # Build for each platform (in parallel)
  for platform in "${PLATFORMS[@]}"; do
    local arch="${platform#*/}"
    local platform_tag="${DOCKER_IMAGE}-${arch}"
    local connect_arg=""

    # Check if platform needs remote builder or VM
    if [[ "${arch}" == "arm64" && -n "${REMOTE_ARM64_CONNECTION}" ]]; then
      log "Platform ${platform} delegated to remote: ${REMOTE_ARM64_CONNECTION}"
      connect_arg="--connection ${REMOTE_ARM64_CONNECTION}"
    elif platform_needs_vm "${platform}"; then
      log "Platform ${platform} needs VM for emulation"
      ensure_podman_vm_running
      connect_arg="--connection podman-machine-default"
    fi

    platform_tags+=("${platform_tag}")
    platform_connect_args["${platform}"]="${connect_arg}"

    local label="[${arch}]"
    if [[ -n "${connect_arg}" ]]; then
      label="[${arch}/remote]"
    fi

    log "Building for ${platform} -> ${platform_tag}..."
    log "ENABLE_PARALLEL_BUILDS: ${ENABLE_PARALLEL_BUILDS}"
    # shellcheck disable=SC2086
    if (( ${ENABLE_PARALLEL_BUILDS:-0} == 1 )) ; then
      log "PARALLEL_BUILDS ENABLED"

      echo "(podman ${connect_arg} build \"${build_args[@]}\" --platform \"${platform}\" -t \"${platform_tag}\" .) &"
      (
        set -o pipefail
        build_start=$SECONDS
        podman ${connect_arg} build \
          "${build_args[@]}" \
          --platform "${platform}" \
          -t "${platform_tag}" \
          "${DOCKER_BUILD_CONTEXT}" 2>&1 | sed "s|^|${label} |" || exit 1
        echo $(( SECONDS - build_start )) > "${timing_dir}/${arch}"
      ) &
      build_pids+=($!)
    else
      log "PARALLEL_BUILDS DISABLED"

      local build_start=$SECONDS
      echo podman ${connect_arg} build "${build_args[@]}" --platform "${platform}" -t "${platform_tag}" "${DOCKER_BUILD_CONTEXT}"
      podman ${connect_arg} build "${build_args[@]}" --platform "${platform}" -t "${platform_tag}" "${DOCKER_BUILD_CONTEXT}" | sed "s|^|${label} |" || exit 1
      build_durations["${platform}"]=$(( SECONDS - build_start ))
      log "Build ${platform} finished in $(format_duration ${build_durations["${platform}"]})"
    fi
  done


  # Wait for all builds to complete
  if (( ${#build_pids[@]} > 0 )); then
    log "Waiting for ${#build_pids[@]} parallel builds..."
    local failed=0
    for pid in "${build_pids[@]}"; do
      if ! wait "$pid"; then
        log "Build failed (PID $pid)"
        failed=1
      fi
    done
    (( failed == 1 )) && die "One or more builds failed"
    log "All parallel builds finished in $(format_duration $(( SECONDS - builds_start )))"
    # Collect per-platform durations from subshells
    for f in "${timing_dir}"/*; do
      [[ -f "${f}" ]] || continue
      local plat_arch
      plat_arch="$(basename "${f}")"
      build_durations["linux/${plat_arch}"]="$(< "${f}")"
    done
  fi
  rm -rf "${timing_dir}"

  # Copy images built on remote to host
  local copy_start=$SECONDS
  local copy_happened=0
  for platform in "${!platform_connect_args[@]}"; do
    if [[ -n "${platform_connect_args[$platform]}" ]]; then
      local arch="${platform#*/}"
      local platform_tag="${DOCKER_IMAGE}-${arch}"
      local conn="${platform_connect_args[$platform]}"
      # Extract connection name from "--connection <name>"
      conn="${conn##*--connection }"
      copy_image_from_remote "${conn}" "${platform_tag}"
      copy_happened=1
    fi
  done
  local copy_duration=$(( SECONDS - copy_start ))

  # Create manifest from all platform images.
  #
  # `--replace` does not exist in podman (5.7 offers `--amend`, which is
  # different -- it MERGES into an existing list, so a stale entry from an
  # earlier run would survive into the pushed index). Removing the list right
  # before creating it achieves what --replace was meant to: a create that
  # does not fail on an already-existing manifest. There is already an rm at
  # the top of this function; this second one covers a run that failed after
  # the builds, which leaves a list behind that the earlier rm never sees.
  #
  # Only reachable when `docker` IS podman (see is_podman) -- on a host with
  # real Docker the buildx path runs instead.
  log "Creating manifest: ${DOCKER_IMAGE}"
  podman manifest rm "${DOCKER_IMAGE}" 2>/dev/null || true
  echo podman manifest create "${DOCKER_IMAGE}" "${platform_tags[@]}"
  podman manifest create "${DOCKER_IMAGE}" "${platform_tags[@]}"

  if [[ -n "${DOCKER_IMAGE_LATEST}" && "${DOCKER_IMAGE}" != *:latest ]]; then
    log "Tagging as latest: ${DOCKER_IMAGE_LATEST}"
    podman tag "${DOCKER_IMAGE}" "${DOCKER_IMAGE_LATEST}"
  fi

  log "Tagging as version: ${DOCKER_IMAGE_VERSION}"
  podman tag "${DOCKER_IMAGE}" "${DOCKER_IMAGE_VERSION}"

  # Push
  local push_start=$SECONDS
  if (( NOPUSH == 1 )); then
    log "nopush: skipping push; would have run:"
    echo "  podman manifest push ${DOCKER_IMAGE} docker://${DOCKER_IMAGE}"
    echo "  podman manifest push ${DOCKER_IMAGE} docker://${DOCKER_IMAGE_VERSION}"
    if [[ -n "${DOCKER_IMAGE_LATEST}" && "${DOCKER_IMAGE}" != *:latest ]]; then
      echo "  podman manifest push ${DOCKER_IMAGE} docker://${DOCKER_IMAGE_LATEST}"
    fi
  else
    # log "To push, run:"
    # echo "  podman manifest push ${DOCKER_IMAGE} docker://${DOCKER_IMAGE}"
    echo podman manifest push "${DOCKER_IMAGE}" "docker://${DOCKER_IMAGE}"
    podman manifest push "${DOCKER_IMAGE}" "docker://${DOCKER_IMAGE}"

    if [[ -n "${DOCKER_IMAGE_LATEST}" && "${DOCKER_IMAGE}" != *:latest ]]; then
      log "Pushing as latest: ${DOCKER_IMAGE_LATEST}"
      podman manifest push "${DOCKER_IMAGE}" "docker://${DOCKER_IMAGE_LATEST}"
    fi
    log "Pushing as version: ${DOCKER_IMAGE_VERSION}"
    podman manifest push "${DOCKER_IMAGE}" "docker://${DOCKER_IMAGE_VERSION}"
  fi
  local push_duration=$(( SECONDS - push_start ))

  # Timing summary
  log "--- Timing summary ---"
  for platform in "${!build_durations[@]}"; do
    log "  Build ${platform}: $(format_duration ${build_durations["${platform}"]})"
  done
  if (( copy_happened )); then
    log "  Copy images: $(format_duration ${copy_duration})"
  fi
  log "  Push: $(format_duration ${push_duration})"
  log "  Total: $(format_duration $(( SECONDS - builds_start )))"
}

build_local_only() {
  log "Building local image only..."

  export BUILDKIT_PROGRESS=plain

  # Detect native platform
  local native_arch
  native_arch="$(uname -m)"
  case "${native_arch}" in
    x86_64)  native_arch="amd64" ;;
    aarch64) native_arch="arm64" ;;
  esac
  local native_platform="linux/${native_arch}"

  local -a build_args=("${BUILD_BASE_ARGS[@]}")
  if (( DOCKER_IS_PODMAN == 1 )); then
    build_args+=("${PODMAN_EXTRA_ARGS[@]}")
  fi
  build_args+=("--platform" "${native_platform}")
  if [[ -n "${DOCKER_IMAGE_LATEST}" && "${DOCKER_IMAGE}" != *:latest ]]; then
    build_args+=("-t" "${DOCKER_IMAGE_LATEST}")
  fi

  build_args+=("-t" "${DOCKER_IMAGE_VERSION}")
  build_args+=("-t" "${DOCKER_IMAGE}")

  echo docker build \
    "${build_args[@]}" \
    "${DOCKER_BUILD_CONTEXT}"

  docker build \
    "${build_args[@]}" \
    "${DOCKER_BUILD_CONTEXT}"
}

#=============================================================================
# MAIN
#=============================================================================
main() {
  local main_start=$SECONDS
  setup_environment

  case "${1:-}" in
    login)
      ensure_docker_login
      ;;
    check)
      if [[ -z "${REMOTE_ARM64_CONNECTION}" ]]; then
        die "REMOTE_ARM64_CONNECTION is not set"
      fi
      ensure_remote_arm64_connection
      log "Remote arm64 connection OK"
      exit 0
      ;;
    onlylocal)
      ensure_docker_login
      build_local_only
      ;;
    nopush)
      NOPUSH=1
      ensure_docker_login
      if (( DOCKER_IS_PODMAN == 1 )); then
        build_with_podman
      else
        build_with_docker
      fi
      ;;
    *)
      ensure_docker_login
      if (( DOCKER_IS_PODMAN == 1 )); then
        build_with_podman
      else
        build_with_docker
      fi
      ;;
  esac

  log "Total time: $(format_duration $(( SECONDS - main_start )))"
}

# Run main and ensure cleanup
trap 'stop_podman_vm_if_started || true' EXIT
main "$@"
