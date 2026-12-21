#!/usr/bin/env bash
# Generic, secret-free host-side digest deployer for ShiftEZ (infra/compose.yml).
#
# Performs:
#   1. Pull exact immutable @sha256:... image digest (or verify pre-loaded image)
#   2. Pre-migration check (python scripts/manage.py check-migrations)
#   3. Additive migration (python scripts/manage.py migrate)
#   4. Zero-downtime api-next swap (infra/compose.yml swap profile) + api rollout
#   5. Worker rollout + /health/ready + worker heartbeat + optional smoke check
#   6. Automatic rollback to the prior verified digest on any post-swap failure
#
# Zero tenant data, secrets, hostnames, or institution specifics belong here.
set -euo pipefail
umask 077

DOCKER_BIN="${DOCKER_BIN:-docker}"
CURL_BIN="${CURL_BIN:-curl}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

TARGET_DIGEST="${TARGET_DIGEST:-}"
APP_IMAGE_REPOSITORY="${APP_IMAGE_REPOSITORY:-ghcr.io/shiftez-ai/shiftez}"
COMPOSE_FILE="${DEPLOY_COMPOSE_FILE:-infra/compose.yml}"
COMPOSE_ENV_FILE="${DEPLOY_COMPOSE_ENV_FILE:-}"
COMPOSE_PROJECT="${DEPLOY_COMPOSE_PROJECT:-}"
STATE_FILE="${DEPLOY_STATE_FILE:-.deploy-active-digest}"
PREVIOUS_DIGEST="${PREVIOUS_DIGEST:-}"
HEALTH_URL="${DEPLOY_HEALTH_URL:-}"
EXPECTED_COMMIT="${EXPECTED_COMMIT:-}"
SMOKE_BASE_URL="${DEPLOY_SMOKE_BASE_URL:-}"
SMOKE_SCRIPT="${DEPLOY_SMOKE_SCRIPT:-scripts/deploy_smoke.py}"
SMOKE_SAMPLES="${DEPLOY_SMOKE_SAMPLES:-3}"
READY_TIMEOUT="${DEPLOY_READY_TIMEOUT:-120}"
HEALTH_ATTEMPTS="${DEPLOY_HEALTH_ATTEMPTS:-5}"
HEALTH_RETRY_SLEEP="${DEPLOY_HEALTH_RETRY_SLEEP:-2}"
CONFIRM_DESTRUCTIVE="${CONFIRM_DESTRUCTIVE:-}"
NO_PULL=0

die() {
  printf '[deploy_digest] ERROR: %s\n' "$*" >&2
  exit 1
}

log() {
  printf '[deploy_digest] %s\n' "$*"
}

usage() {
  cat >&2 <<'EOF'
Usage: deploy_digest.sh --digest <sha256:64hex|repo@sha256:64hex> [options]

Options:
  --digest <ref>              Required immutable digest or repo@sha256:... ref
  --repository <repo>         Image repository (default: ghcr.io/shiftez-ai/shiftez)
  --compose-file <path>       Compose file path (default: infra/compose.yml)
  --env-file <path>           Optional host-local env file for docker compose
  --project-name <name>       Optional docker compose project name
  --state-file <path>         Path storing active verified digest (default: .deploy-active-digest)
  --previous-digest <digest>  Optional explicit prior digest (sha256:64hex)
  --health-url <url>          Optional /health/ready URL to verify HTTP 200
  --expected-commit <40hex>   Optional expected build commit SHA
  --smoke-base-url <url>      Optional base URL for scripts/deploy_smoke.py
  --smoke-script <path>       Path to deploy_smoke.py (default: scripts/deploy_smoke.py)
  --ready-timeout <seconds>   Container readiness timeout in seconds (default: 120)
  --confirm-destructive <ids> Optional comma-separated reviewed migration IDs
  --no-pull                   Skip docker pull (image must already exist locally)
EOF
  exit 2
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --digest)
      [[ $# -ge 2 ]] || usage
      TARGET_DIGEST="$2"
      shift 2
      ;;
    --repository)
      [[ $# -ge 2 ]] || usage
      APP_IMAGE_REPOSITORY="$2"
      shift 2
      ;;
    --compose-file)
      [[ $# -ge 2 ]] || usage
      COMPOSE_FILE="$2"
      shift 2
      ;;
    --env-file)
      [[ $# -ge 2 ]] || usage
      COMPOSE_ENV_FILE="$2"
      shift 2
      ;;
    --project-name)
      [[ $# -ge 2 ]] || usage
      COMPOSE_PROJECT="$2"
      shift 2
      ;;
    --state-file)
      [[ $# -ge 2 ]] || usage
      STATE_FILE="$2"
      shift 2
      ;;
    --previous-digest)
      [[ $# -ge 2 ]] || usage
      PREVIOUS_DIGEST="$2"
      shift 2
      ;;
    --health-url)
      [[ $# -ge 2 ]] || usage
      HEALTH_URL="$2"
      shift 2
      ;;
    --expected-commit)
      [[ $# -ge 2 ]] || usage
      EXPECTED_COMMIT="$2"
      shift 2
      ;;
    --smoke-base-url)
      [[ $# -ge 2 ]] || usage
      SMOKE_BASE_URL="$2"
      shift 2
      ;;
    --smoke-script)
      [[ $# -ge 2 ]] || usage
      SMOKE_SCRIPT="$2"
      shift 2
      ;;
    --ready-timeout)
      [[ $# -ge 2 ]] || usage
      READY_TIMEOUT="$2"
      shift 2
      ;;
    --confirm-destructive)
      [[ $# -ge 2 ]] || usage
      CONFIRM_DESTRUCTIVE="$2"
      shift 2
      ;;
    --no-pull)
      NO_PULL=1
      shift
      ;;
    -h|--help)
      usage
      ;;
    *)
      die "Unknown argument: $1"
      ;;
  esac
done

[[ -n "${TARGET_DIGEST}" ]] || die "Target digest is required (--digest or TARGET_DIGEST)."

if [[ "${TARGET_DIGEST}" == *@sha256:* ]]; then
  APP_IMAGE_REPOSITORY="${TARGET_DIGEST%@sha256:*}"
  TARGET_SHA256="${TARGET_DIGEST#*@sha256:}"
elif [[ "${TARGET_DIGEST}" == sha256:* ]]; then
  TARGET_SHA256="${TARGET_DIGEST#sha256:}"
else
  die "Target digest must be sha256:<64 hex> or <repo>@sha256:<64 hex>."
fi

[[ "${TARGET_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "Invalid target sha256 digest."
[[ "${APP_IMAGE_REPOSITORY}" =~ ^[a-z0-9._/-]+$ ]] || die "Invalid APP_IMAGE_REPOSITORY."
[[ "${READY_TIMEOUT}" =~ ^[1-9][0-9]*$ ]] || die "ready-timeout must be a positive integer."
[[ "${HEALTH_ATTEMPTS}" =~ ^[1-9][0-9]*$ ]] || die "DEPLOY_HEALTH_ATTEMPTS must be a positive integer."
[[ "${HEALTH_RETRY_SLEEP}" =~ ^[0-9]+$ ]] || die "DEPLOY_HEALTH_RETRY_SLEEP must be a non-negative integer."
[[ "${SMOKE_SAMPLES}" =~ ^[1-9][0-9]*$ ]] || die "DEPLOY_SMOKE_SAMPLES must be a positive integer."

if [[ -n "${EXPECTED_COMMIT}" && ! "${EXPECTED_COMMIT}" =~ ^[0-9a-f]{40}$ ]]; then
  die "expected-commit must be 40 lowercase hex characters."
fi

if [[ -n "${HEALTH_URL}" && ! "${HEALTH_URL}" =~ ^https?://[^[:space:]]+$ ]]; then
  die "health-url must be a valid http(s) URL without whitespace."
fi

if [[ -n "${SMOKE_BASE_URL}" ]]; then
  [[ "${SMOKE_BASE_URL}" =~ ^https?://[^[:space:]]+$ ]] || die "smoke-base-url must be a valid http(s) URL without whitespace."
  [[ -n "${EXPECTED_COMMIT}" ]] || die "expected-commit is required when smoke-base-url is set."
  [[ -f "${SMOKE_SCRIPT}" ]] || die "Smoke script not found: ${SMOKE_SCRIPT}"
fi

confirm_args=()
if [[ -n "${CONFIRM_DESTRUCTIVE}" ]]; then
  [[ "${CONFIRM_DESTRUCTIVE}" =~ ^[0-9]{4}_[a-z0-9_]+(,[0-9]{4}_[a-z0-9_]+)*$ ]] || \
    die "confirm-destructive must contain comma-separated migration IDs."
  confirm_args=(--confirm-destructive "${CONFIRM_DESTRUCTIVE}")
fi

[[ -f "${COMPOSE_FILE}" ]] || die "Compose file not found: ${COMPOSE_FILE}"
if [[ -n "${COMPOSE_ENV_FILE}" && ! -f "${COMPOSE_ENV_FILE}" ]]; then
  die "Compose env file not found: ${COMPOSE_ENV_FILE}"
fi

PRIOR_SHA256=""
if [[ -n "${PREVIOUS_DIGEST}" ]]; then
  raw_prior="${PREVIOUS_DIGEST}"
elif [[ -f "${STATE_FILE}" ]]; then
  raw_prior="$(tr -d '[:space:]' < "${STATE_FILE}")"
else
  raw_prior=""
fi

if [[ -n "${raw_prior}" ]]; then
  if [[ "${raw_prior}" == *@sha256:* ]]; then
    PRIOR_SHA256="${raw_prior#*@sha256:}"
  elif [[ "${raw_prior}" == sha256:* ]]; then
    PRIOR_SHA256="${raw_prior#sha256:}"
  else
    die "Recorded prior digest is malformed: expected sha256:<64 hex>."
  fi
  [[ "${PRIOR_SHA256}" =~ ^[0-9a-f]{64}$ ]] || die "Recorded prior sha256 digest is invalid."
fi

compose_base_args=(-f "${COMPOSE_FILE}")
if [[ -n "${COMPOSE_ENV_FILE}" ]]; then
  compose_base_args+=(--env-file "${COMPOSE_ENV_FILE}")
fi
if [[ -n "${COMPOSE_PROJECT}" ]]; then
  compose_base_args+=(-p "${COMPOSE_PROJECT}")
fi

dc() {
  "${DOCKER_BIN}" compose "${compose_base_args[@]}" "$@"
}

inspect_service_healthy() {
  local service=$1
  local profile=${2:-}
  local cid=""
  local status=""

  if [[ -n "${profile}" ]]; then
    cid="$(dc --profile "${profile}" ps -q "${service}" | head -n 1)"
  else
    cid="$(dc ps -q "${service}" | head -n 1)"
  fi

  if [[ -z "${cid}" ]]; then
    log "Service '${service}' has no active container."
    return 1
  fi

  status="$("${DOCKER_BIN}" inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${cid}")" || return 1
  if [[ "${status}" != "healthy" ]]; then
    log "Service '${service}' container ${cid} status is '${status}' (expected 'healthy')."
    return 1
  fi
  log "Service '${service}' container ${cid} is healthy."
}

check_health_url() {
  [[ -n "${HEALTH_URL}" ]] || return 0
  local attempt=1
  local code=""
  while (( attempt <= HEALTH_ATTEMPTS )); do
    if code="$("${CURL_BIN}" -fsS --max-time 10 --output /dev/null --write-out '%{http_code}' "${HEALTH_URL}")" && [[ "${code}" == "200" ]]; then
      log "Readiness URL verified HTTP 200."
      return 0
    fi
    log "Readiness URL probe attempt ${attempt}/${HEALTH_ATTEMPTS} failed (HTTP '${code:-err}')."
    if (( attempt < HEALTH_ATTEMPTS && HEALTH_RETRY_SLEEP > 0 )); then
      sleep "${HEALTH_RETRY_SLEEP}"
    fi
    attempt=$((attempt + 1))
  done
  return 1
}

check_smoke() {
  [[ -n "${SMOKE_BASE_URL}" ]] || return 0
  log "Running post-deploy smoke gate against target commit ${EXPECTED_COMMIT}."
  "${PYTHON_BIN}" "${SMOKE_SCRIPT}" \
    --base-url "${SMOKE_BASE_URL}" \
    --expected-commit "${EXPECTED_COMMIT}" \
    --samples "${SMOKE_SAMPLES}"
}

cleanup_api_next() {
  dc --profile swap stop api-next >/dev/null 2>&1 || true
  dc --profile swap rm -f api-next >/dev/null 2>&1 || true
}

rollback_to_prior() {
  local reason=$1
  log "Deployment failed (${reason}); initiating automatic rollback."
  cleanup_api_next

  if [[ -z "${PRIOR_SHA256}" || "${PRIOR_SHA256}" == "${TARGET_SHA256}" ]]; then
    die "Deployment failed (${reason}); no distinct prior verified digest available for automatic rollback."
  fi

  log "Rolling back api and worker to prior verified digest sha256:${PRIOR_SHA256}."
  export APP_IMAGE_REPOSITORY
  export APP_IMAGE_SHA256="${PRIOR_SHA256}"
  export SWAP_IMAGE_SHA256="${PRIOR_SHA256}"

  if ! dc up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" api worker; then
    die "CRITICAL: Automatic rollback to sha256:${PRIOR_SHA256} failed during compose up (trigger: ${reason})."
  fi
  if ! inspect_service_healthy api || ! inspect_service_healthy worker; then
    die "CRITICAL: Automatic rollback to sha256:${PRIOR_SHA256} failed container health verification (trigger: ${reason})."
  fi
  if ! check_health_url; then
    die "CRITICAL: Automatic rollback to sha256:${PRIOR_SHA256} failed readiness URL probe (trigger: ${reason})."
  fi

  die "Deployment of sha256:${TARGET_SHA256} failed (${reason}); automatic rollback to sha256:${PRIOR_SHA256} succeeded."
}

record_active_digest() {
  local state_dir tmp_file
  state_dir="$(dirname -- "${STATE_FILE}")"
  mkdir -p "${state_dir}"
  tmp_file="$(mktemp "${state_dir}/.deploy-active-digest.XXXXXX")"
  printf 'sha256:%s\n' "${TARGET_SHA256}" > "${tmp_file}"
  mv -f "${tmp_file}" "${STATE_FILE}"
}

TARGET_IMAGE_REF="${APP_IMAGE_REPOSITORY}@sha256:${TARGET_SHA256}"
export APP_IMAGE_REPOSITORY

if (( NO_PULL == 0 )); then
  log "Pulling exact immutable digest ${TARGET_IMAGE_REF}."
  "${DOCKER_BIN}" pull "${TARGET_IMAGE_REF}"
fi

log "Verifying target image is present locally."
"${DOCKER_BIN}" image inspect --format '{{.Id}}' "${TARGET_IMAGE_REF}" >/dev/null || \
  die "Target image ${TARGET_IMAGE_REF} is not present in the local Docker store."

export APP_IMAGE_SHA256="${TARGET_SHA256}"
export SWAP_IMAGE_SHA256="${TARGET_SHA256}"

log "Running pre-migration safety check (check-migrations)."
dc --profile ops run --rm -T --no-deps migration python scripts/manage.py check-migrations "${confirm_args[@]}"

log "Applying additive database migrations (migrate)."
dc --profile ops run --rm -T --no-deps migration python scripts/manage.py migrate "${confirm_args[@]}"

# Zero-downtime swap: start api-next on the new digest while existing api keeps serving.
if [[ -n "${PRIOR_SHA256}" ]]; then
  export APP_IMAGE_SHA256="${PRIOR_SHA256}"
else
  export APP_IMAGE_SHA256="${TARGET_SHA256}"
fi
export SWAP_IMAGE_SHA256="${TARGET_SHA256}"

log "Starting api-next on target digest sha256:${TARGET_SHA256} (zero-downtime swap)."
dc --profile swap up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" api-next || \
  rollback_to_prior "api-next startup failed"
inspect_service_healthy api-next swap || \
  rollback_to_prior "api-next health check failed"

log "Rolling primary api service to target digest sha256:${TARGET_SHA256}."
export APP_IMAGE_SHA256="${TARGET_SHA256}"
export SWAP_IMAGE_SHA256="${TARGET_SHA256}"
dc up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" api || \
  rollback_to_prior "primary api rollout failed"
inspect_service_healthy api || \
  rollback_to_prior "primary api health check failed"

log "Draining and removing temporary api-next slot."
dc --profile swap stop api-next || rollback_to_prior "api-next stop failed"
dc --profile swap rm -f api-next || rollback_to_prior "api-next removal failed"

log "Rolling worker service to target digest sha256:${TARGET_SHA256} and verifying heartbeat."
dc up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" worker || \
  rollback_to_prior "worker rollout failed"
inspect_service_healthy worker || \
  rollback_to_prior "worker heartbeat health check failed"

check_health_url || rollback_to_prior "post-swap /health/ready probe failed"
check_smoke || rollback_to_prior "post-swap synthetic smoke gate failed"

record_active_digest
log "Verified deployment of ${TARGET_IMAGE_REF} complete (active digest recorded at ${STATE_FILE})."
