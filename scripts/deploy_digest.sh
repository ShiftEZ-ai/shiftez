#!/usr/bin/env bash
# Generic, secret-free host-side digest deployer for ShiftEZ (infra/compose.yml).
#
# Performs:
#   1. Pull exact immutable @sha256:... image digest (or verify pre-loaded image),
#      confirming RepoDigests and (when --expected-commit is set) OCI revision label
#   2. Check API and worker logins, then migration safety (check-migrations)
#   3. Snapshot Alembic schema revision -> run additive migration -> verify runtime grants and detect whether schema changed
#   4. Zero-downtime api-next swap (infra/compose.yml swap profile) + api rollout
#   5. Worker rollout + /health/ready + worker heartbeat + optional smoke check + optional soak
#   6. Automatic rollback to prior verified digest ONLY when no schema migration was applied, or when the
#      prior image itself accepts the exact migrated schema; otherwise refuse and fail loudly for roll-forward.
#
# Wrapped in main() with </dev/null on every docker/compose/curl/python call so piping
# via `ssh ... bash -s -- ... < scripts/deploy_digest.sh` can never lose script stdin.
# Zero tenant data, secrets, hostnames, or institution specifics belong here.
set -euo pipefail
umask 077

DOCKER_BIN="${DOCKER_BIN:-docker}"
CURL_BIN="${CURL_BIN:-curl}"
PYTHON_BIN="${PYTHON_BIN:-python3}"

TARGET_DIGEST="${TARGET_DIGEST:-}"
APP_IMAGE_REPOSITORY="${APP_IMAGE_REPOSITORY:-ghcr.io/shiftez-ai/shiftez-public}"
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
SOAK_SECONDS="${DEPLOY_SOAK_SECONDS:-0}"
SOAK_INTERVAL="${DEPLOY_SOAK_INTERVAL:-10}"
SERVICE_HEALTH_URL="${DEPLOY_SERVICE_HEALTH_URL:-}"
CONFIRM_DESTRUCTIVE="${CONFIRM_DESTRUCTIVE:-}"
NO_PULL=0

# Only the agent check needs the synthetic account, never docker, curl or other smoke scripts.
export -n AGENT_ACCESS_USERNAME AGENT_ACCESS_PASSWORD

TARGET_SHA256=""
PRIOR_SHA256=""
PRIOR_SCHEMA_REV=""
TARGET_IMAGE_REF=""
API_NEXT_ACTIVE=0
API_NEXT_HEALTHY=0
PRIMARY_API_DISRUPTED=0
MIGRATION_APPLIED=0
PRIOR_ACCEPTS_SCHEMA=0
SCHEMA_REV_BEFORE=""
SCHEMA_REV_AFTER=""
compose_base_args=()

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
  --repository <repo>         Image repository (default: ghcr.io/shiftez-ai/shiftez-public)
  --compose-file <path>       Compose file path (default: infra/compose.yml)
  --env-file <path>           Optional host-local env file for docker compose
  --project-name <name>       Optional docker compose project name
  --state-file <path>         Path storing active verified digest + schema rev (default: .deploy-active-digest)
  --previous-digest <digest>  Optional explicit prior digest (sha256:64hex); carries no schema revision, so automatic rollback is refused because a schema pin (PRIOR_SCHEMA_REV == SCHEMA_REV_AFTER) is required
  --health-url <url>          Optional /health/ready URL to verify HTTP 200
  --expected-commit <40hex>   Optional expected build commit SHA (verifies OCI revision label)
  --smoke-base-url <url>      Optional base URL for scripts/deploy_smoke.py
  --smoke-script <path>       Path to deploy_smoke.py (default: scripts/deploy_smoke.py)
  --ready-timeout <seconds>   Container readiness timeout in seconds (default: 120)
  --soak-seconds <0-1800>     Keep re-checking health for this long after cutover; any failure rolls back (default: 0 = off)
  --soak-interval <1-999>     Seconds between soak checks (default: 10)
  --service-health-url <url>  Optional /health/service URL (worker heartbeat) also checked during the soak
  --confirm-destructive <ids> Optional comma-separated reviewed migration IDs
  --no-pull                   Skip docker pull (image must already exist locally)
EOF
  exit 2
}

dc() {
  "${DOCKER_BIN}" compose "${compose_base_args[@]}" "$@" </dev/null
}

check_runtime_services() {
  local service
  local -a selector
  for service in api worker; do
    selector=()
    if [[ "${service}" == worker ]]; then selector=(--worker); fi
    log "Checking ${service} runtime ${2}."
    dc run --rm -T --no-deps "${service}" python scripts/preflight.py --connect "$1" "${selector[@]}" || \
      die "Runtime ${2} check failed for ${service} ${3}."
  done
}

cleanup_api_next() {
  if (( ${#compose_base_args[@]} == 0 )); then
    return 0
  fi
  dc --profile swap stop api-next >/dev/null 2>&1 || true
  dc --profile swap rm -f api-next >/dev/null 2>&1 || true
  API_NEXT_ACTIVE=0
  API_NEXT_HEALTHY=0
}

can_auto_rollback() {
  [[ -n "${PRIOR_SHA256}" && "${PRIOR_SHA256}" != "${TARGET_SHA256}" ]] || return 1
  (( PRIOR_ACCEPTS_SCHEMA == 0 )) || return 0
  (( MIGRATION_APPLIED == 0 )) || return 1
  [[ -n "${PRIOR_SCHEMA_REV}" && -n "${SCHEMA_REV_AFTER}" && "${PRIOR_SCHEMA_REV}" == "${SCHEMA_REV_AFTER}" ]] || return 1
  return 0
}

on_exit() {
  local status=$?
  trap - EXIT
  if (( API_NEXT_ACTIVE == 1 )); then
    if (( API_NEXT_HEALTHY == 1 && PRIMARY_API_DISRUPTED == 1 )) && ! can_auto_rollback; then
      log "Preserving healthy api-next slot on exit (status ${status}) because primary api was disrupted and automatic rollback is unsafe."
    else
      log "Cleaning up temporary api-next slot on exit (status ${status})."
      cleanup_api_next
    fi
  fi
  exit "${status}"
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

  status="$("${DOCKER_BIN}" inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "${cid}" </dev/null)" || return 1
  if [[ "${status}" != "healthy" ]]; then
    log "Service '${service}' container ${cid} status is '${status}' (expected 'healthy')."
    return 1
  fi
  log "Service '${service}' container ${cid} is healthy."
}

get_schema_revision() {
  dc --profile ops run --rm -T --no-deps migration python -c \
    "from alembic.runtime.migration import MigrationContext; from apps.api.db import make_engine; from apps.api.settings import secret_from_env; e = make_engine(secret_from_env('DATABASE_URL')); conn = e.connect(); print(','.join(sorted(MigrationContext.configure(conn).get_current_heads()))); conn.close(); e.dispose()"
}

# Runs in the PRIOR image, which knows only its own revision and what the migration recorded for it.
# An image from before this check has the same function and accepts its own revision only.
PRIOR_SCHEMA_CHECK='
from sqlalchemy import text
from apps.api.db import make_engine, transaction
from apps.api.schema import require_current_schema
from apps.api.settings import secret_from_env
engine = make_engine(secret_from_env("DATABASE_URL"))
with transaction(engine) as db:
    require_current_schema(db)
    head = db.scalar(text("SELECT version_num FROM alembic_version"))
engine.dispose()
print("accepted", head)
'

# Anything but the exact answer for the current revision counts as a refusal.
prior_image_accepts_schema() {
  local answer=""
  [[ -n "${PRIOR_SCHEMA_REV}" && -n "${SCHEMA_REV_AFTER}" ]] || return 1
  answer="$(APP_IMAGE_SHA256="${PRIOR_SHA256}" dc --profile ops run --rm -T --no-deps migration \
    python -c "${PRIOR_SCHEMA_CHECK}" | tail -n 1)" || return 1
  [[ "${answer}" == "accepted ${SCHEMA_REV_AFTER}" ]]
}

check_health_url() {
  [[ -n "${HEALTH_URL}" ]] || return 0
  local attempt=1
  local code=""
  while (( attempt <= HEALTH_ATTEMPTS )); do
    if code="$("${CURL_BIN}" -fsS --max-time 10 --output /dev/null --write-out '%{http_code}' "${HEALTH_URL}" </dev/null)" && [[ "${code}" == "200" ]]; then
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
    --samples "${SMOKE_SAMPLES}" </dev/null
}

check_agent_access() {
  [[ -n "${AGENT_ACCESS_BASE_URL:-}" ]] || return 0
  AGENT_ACCESS_USERNAME="${AGENT_ACCESS_USERNAME:-}" AGENT_ACCESS_PASSWORD="${AGENT_ACCESS_PASSWORD:-}" \
    "${PYTHON_BIN}" -m scripts.check_agent_access --base-url "${SMOKE_BASE_URL}" \
      --expected-commit "${EXPECTED_COMMIT}" "$@" </dev/null
}

check_service_health_url() {
  [[ -n "${SERVICE_HEALTH_URL}" ]] || return 0
  local response="" code=""
  response="$("${CURL_BIN}" -fsS --max-time 10 --write-out '\n%{http_code}' "${SERVICE_HEALTH_URL}" </dev/null)" || true
  code="${response##*$'\n'}"
  if [[ "${code}" != "200" ]]; then
    log "Service health URL probe failed (HTTP '${code:-err}')."
    return 1
  fi
  if ! "${PYTHON_BIN}" -c 'import json, sys; payload=json.loads(sys.argv[1]); sys.exit(payload.get("status") != "ready" or bool(payload.get("faults")))' \
    "${response%$'\n'*}" </dev/null 2>/dev/null; then
    log "Service health URL did not report status 'ready' or reported non-empty faults."
    return 1
  fi
}

# Prints "<container id> <restart count>" for a running, healthy service; fails otherwise.
soak_container_identity() {
  local service=$1
  local cid="" state=""
  cid="$(dc ps -q "${service}" | head -n 1)" || cid=""
  if [[ -n "${cid}" ]]; then
    state="$("${DOCKER_BIN}" inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} {{.RestartCount}}' "${cid}" </dev/null)" || state=""
  fi
  if [[ ! "${state}" =~ ^running\ healthy\ [0-9]+$ ]]; then
    log "Service '${service}' is not running and healthy (state: '${state:-no container}')." >&2
    return 1
  fi
  printf '%s %s\n' "${cid}" "${state##* }"
}

# Any single failed check fails the soak. The last check always runs at the end of the window.
# Called as `soak_check || ...`, which disables errexit here, so every failure returns explicitly.
soak_check() {
  (( SOAK_SECONDS > 0 )) || return 0
  local api_before="" worker_before="" api_now="" worker_now="" remaining=0
  local deadline=$((SECONDS + SOAK_SECONDS))

  log "Starting ${SOAK_SECONDS}s soak check (every ${SOAK_INTERVAL}s)."
  [[ -n "${HEALTH_URL}" ]] || log "No health-url is set; the soak covers container health and restarts only."
  api_before="$(soak_container_identity api)" || return 1
  worker_before="$(soak_container_identity worker)" || return 1

  while true; do
    HEALTH_ATTEMPTS=1 check_health_url || return 1
    check_service_health_url || return 1
    api_now="$(soak_container_identity api)" || return 1
    worker_now="$(soak_container_identity worker)" || return 1
    if [[ "${api_now}" != "${api_before}" || "${worker_now}" != "${worker_before}" ]]; then
      log "A container restarted or was replaced during the soak (api: ${api_before} -> ${api_now}; worker: ${worker_before} -> ${worker_now})."
      return 1
    fi

    remaining=$((deadline - SECONDS))
    if (( remaining <= 0 )); then
      log "Soak check passed after ${SOAK_SECONDS}s."
      return 0
    fi
    log "Soak check healthy; ${remaining}s remaining."
    sleep "$(( remaining < SOAK_INTERVAL ? remaining : SOAK_INTERVAL ))"
  done
}

rollback_to_prior() {
  local reason=$1
  log "Deployment failed (${reason})."

  if ! can_auto_rollback; then
    if (( API_NEXT_ACTIVE == 1 && API_NEXT_HEALTHY == 1 && PRIMARY_API_DISRUPTED == 1 )); then
      log "Preserving healthy api-next container so traffic continues serving while operators roll forward."
      API_NEXT_ACTIVE=0
    elif (( API_NEXT_ACTIVE == 1 )); then
      cleanup_api_next
    fi

    if (( MIGRATION_APPLIED == 1 )); then
      die "ROLL-FORWARD REQUIRED: Deployment of sha256:${TARGET_SHA256} failed (${reason}) after database schema migration (${SCHEMA_REV_BEFORE:-<empty>} -> ${SCHEMA_REV_AFTER:-<unknown>}). Skipping automatic rollback to sha256:${PRIOR_SHA256:-<none>} because the prior image does not accept the upgraded schema."
    fi
    if [[ -z "${PRIOR_SHA256}" || "${PRIOR_SHA256}" == "${TARGET_SHA256}" ]]; then
      die "Deployment failed (${reason}); no distinct prior verified digest available for automatic rollback."
    fi
    die "ROLL-FORWARD REQUIRED: Deployment of sha256:${TARGET_SHA256} failed (${reason}); prior digest sha256:${PRIOR_SHA256} recorded schema revision '${PRIOR_SCHEMA_REV:-<unknown>}' does not match current database revision '${SCHEMA_REV_AFTER:-<unknown>}'. Skipping automatic rollback because the prior image does not accept the current schema."
  fi

  cleanup_api_next

  log "The prior digest runs on the current schema (${SCHEMA_REV_AFTER}); rolling back api and worker to prior verified digest sha256:${PRIOR_SHA256}."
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
  if [[ -n "${SCHEMA_REV_AFTER}" ]]; then
    printf 'sha256:%s %s\n' "${TARGET_SHA256}" "${SCHEMA_REV_AFTER}" > "${tmp_file}"
  else
    printf 'sha256:%s\n' "${TARGET_SHA256}" > "${tmp_file}"
  fi
  mv -f "${tmp_file}" "${STATE_FILE}"
}

main() {
  trap on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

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
      --soak-seconds)
        [[ $# -ge 2 ]] || usage
        SOAK_SECONDS="$2"
        shift 2
        ;;
      --soak-interval)
        [[ $# -ge 2 ]] || usage
        SOAK_INTERVAL="$2"
        shift 2
        ;;
      --service-health-url)
        [[ $# -ge 2 ]] || usage
        SERVICE_HEALTH_URL="$2"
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
  # 10# keeps a leading zero (such as 030) from being read as octal.
  [[ "${SOAK_SECONDS}" =~ ^[0-9]{1,4}$ ]] && (( 10#${SOAK_SECONDS} <= 1800 )) || \
    die "soak-seconds must be an integer from 0 to 1800."
  SOAK_SECONDS=$((10#${SOAK_SECONDS}))
  [[ "${SOAK_INTERVAL}" =~ ^[1-9][0-9]{0,2}$ ]] || die "soak-interval must be an integer from 1 to 999."

  if [[ -n "${EXPECTED_COMMIT}" && ! "${EXPECTED_COMMIT}" =~ ^[0-9a-f]{40}$ ]]; then
    die "expected-commit must be 40 lowercase hex characters."
  fi

  if [[ -n "${HEALTH_URL}" && ! "${HEALTH_URL}" =~ ^https?://[^[:space:]]+$ ]]; then
    die "health-url must be a valid http(s) URL without whitespace."
  fi

  if [[ -n "${SERVICE_HEALTH_URL}" && ! "${SERVICE_HEALTH_URL}" =~ ^https?://[^[:space:]]+$ ]]; then
    die "service-health-url must be a valid http(s) URL without whitespace."
  fi

  case "${DEPLOY_AGENT_ACCESS_REQUIRED-false}" in
    true|false) ;;
    *) die "DEPLOY_AGENT_ACCESS_REQUIRED must be true or false." ;;
  esac
  if [[ "${DEPLOY_AGENT_ACCESS_REQUIRED-false}" == true || -n "${!AGENT_ACCESS_@}" ]]; then
    [[ -n "${SMOKE_BASE_URL}" && -n "${AGENT_ACCESS_BASE_URL:-}" ]] || \
      die "Agent access requires both the smoke and agent origins."
  fi

  if [[ -n "${SMOKE_BASE_URL}" ]]; then
    [[ "${SMOKE_BASE_URL}" =~ ^https?://[^[:space:]]+$ ]] || die "smoke-base-url must be a valid http(s) URL without whitespace."
    [[ -n "${EXPECTED_COMMIT}" ]] || die "expected-commit is required when smoke-base-url is set."
    [[ -f "${SMOKE_SCRIPT}" ]] || die "Smoke script not found: ${SMOKE_SCRIPT}"
    check_agent_access --check-config || die "Agent access configuration check failed."
  fi

  local confirm_args=()
  if [[ -n "${CONFIRM_DESTRUCTIVE}" ]]; then
    [[ "${CONFIRM_DESTRUCTIVE}" =~ ^[0-9]{4}_[a-z0-9_]+(,[0-9]{4}_[a-z0-9_]+)*$ ]] || \
      die "confirm-destructive must contain comma-separated migration IDs."
    confirm_args=(--confirm-destructive "${CONFIRM_DESTRUCTIVE}")
  fi

  [[ -f "${COMPOSE_FILE}" ]] || die "Compose file not found: ${COMPOSE_FILE}"
  if [[ -n "${COMPOSE_ENV_FILE}" && ! -f "${COMPOSE_ENV_FILE}" ]]; then
    die "Compose env file not found: ${COMPOSE_ENV_FILE}"
  fi

  local raw_line="" raw_prior="" raw_prior_rev=""
  if [[ -n "${PREVIOUS_DIGEST}" ]]; then
    raw_prior="${PREVIOUS_DIGEST}"
  elif [[ -f "${STATE_FILE}" ]]; then
    IFS= read -r raw_line < "${STATE_FILE}" || true
    read -r raw_prior raw_prior_rev _ <<< "${raw_line}"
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
  if [[ -n "${raw_prior_rev}" ]]; then
    [[ "${raw_prior_rev}" =~ ^[A-Za-z0-9._,-]+$ ]] || die "Recorded prior schema revision in state file is invalid."
    PRIOR_SCHEMA_REV="${raw_prior_rev}"
  fi

  # Shell variables override Compose interpolation files. Do not mix login sources.
  if [[ -v ROTA_API_DB_LOGIN || -v ROTA_WORKER_DB_LOGIN ]]; then
    [[ -z "${COMPOSE_ENV_FILE}" && -v ROTA_API_DB_LOGIN && -v ROTA_WORKER_DB_LOGIN ]] || \
      die "Supply both runtime login settings from one protected Compose source."
  fi
  compose_base_args=(-f "${COMPOSE_FILE}")
  if [[ -n "${COMPOSE_ENV_FILE}" ]]; then
    compose_base_args+=(--env-file "${COMPOSE_ENV_FILE}")
  fi
  if [[ -n "${COMPOSE_PROJECT}" ]]; then
    compose_base_args+=(-p "${COMPOSE_PROJECT}")
  fi

  TARGET_IMAGE_REF="${APP_IMAGE_REPOSITORY}@sha256:${TARGET_SHA256}"
  export APP_IMAGE_REPOSITORY

  if (( NO_PULL == 0 )); then
    log "Pulling exact immutable digest ${TARGET_IMAGE_REF}."
    "${DOCKER_BIN}" pull "${TARGET_IMAGE_REF}" </dev/null
  fi

  log "Verifying target image identity (RepoDigests and OCI revision)."
  "${DOCKER_BIN}" image inspect --format '{{.Id}}' "${TARGET_IMAGE_REF}" </dev/null >/dev/null || \
    die "Target image ${TARGET_IMAGE_REF} is not present in the local Docker store."

  local repo_digests=""
  repo_digests="$("${DOCKER_BIN}" image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${TARGET_IMAGE_REF}" </dev/null)" || \
    die "Failed to inspect RepoDigests for ${TARGET_IMAGE_REF}."
  grep -Fxq -- "${TARGET_IMAGE_REF}" <<< "${repo_digests}" || \
    die "Local image RepoDigests do not contain exact requested digest ${TARGET_IMAGE_REF}."

  if [[ -n "${EXPECTED_COMMIT}" ]]; then
    local actual_revision=""
    actual_revision="$("${DOCKER_BIN}" image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${TARGET_IMAGE_REF}" </dev/null)" || \
      die "Failed to inspect OCI revision label for ${TARGET_IMAGE_REF}."
    [[ "${actual_revision}" == "${EXPECTED_COMMIT}" ]] || \
      die "Image OCI revision label ('${actual_revision}') does not match expected commit ('${EXPECTED_COMMIT}')."
  fi

  export APP_IMAGE_SHA256="${TARGET_SHA256}"
  export SWAP_IMAGE_SHA256="${TARGET_SHA256}"

  local grants_label grants_hash
  grants_label="$("${DOCKER_BIN}" image inspect --format '{{index .Config.Labels "ai.shiftez.database-roles-sha256"}}' "${TARGET_IMAGE_REF}" </dev/null)" || \
    die "Cannot read grant template label."
  grants_hash="$(sha256sum < infra/database-roles.sql)" || die "Cannot read grant template."
  [[ "${grants_label}" =~ ^[0-9a-f]{64}$ && "${grants_label}" == "${grants_hash%% *}" ]] || \
    die "Candidate image and grant template do not match."

  check_runtime_services --runtime-login-only login "before migration"

  log "Running pre-migration safety check (check-migrations)."
  dc --profile ops run --rm -T --no-deps migration python scripts/manage.py check-migrations "${confirm_args[@]}"

  log "Recording pre-migration Alembic schema revision."
  if ! SCHEMA_REV_BEFORE="$(get_schema_revision | tail -n 1 | tr -d '[:space:]')"; then
    SCHEMA_REV_BEFORE=""
  fi

  log "Applying additive database migrations (migrate)."
  dc --profile ops run --rm -T --no-deps migration python scripts/manage.py migrate "${confirm_args[@]}"

  check_runtime_services --require-production grant "after migration; verify administrator-applied grants before retrying"

  if ! SCHEMA_REV_AFTER="$(get_schema_revision | tail -n 1 | tr -d '[:space:]')"; then
    SCHEMA_REV_AFTER=""
  fi
  if [[ -n "${SCHEMA_REV_BEFORE}" && "${SCHEMA_REV_BEFORE}" == "${SCHEMA_REV_AFTER}" ]]; then
    MIGRATION_APPLIED=0
    log "Schema revision unchanged (${SCHEMA_REV_AFTER}); automatic rollback remains safe if post-swap checks fail."
  else
    MIGRATION_APPLIED=1
    log "Schema migration applied (${SCHEMA_REV_BEFORE:-<empty>} -> ${SCHEMA_REV_AFTER:-<unknown>})."
  fi
  if [[ -n "${PRIOR_SHA256}" && "${PRIOR_SHA256}" != "${TARGET_SHA256}" ]] && ! can_auto_rollback; then
    log "Asking the prior image whether it runs on the current schema."
    if prior_image_accepts_schema; then
      PRIOR_ACCEPTS_SCHEMA=1
      log "The prior image accepts schema ${SCHEMA_REV_AFTER}; automatic rollback remains safe if post-swap checks fail."
    else
      log "The prior image does not accept schema ${SCHEMA_REV_AFTER:-<unknown>}; automatic rollback disabled."
    fi
  fi

  # Zero-downtime swap: start api-next on the new digest while existing api keeps serving.
  if [[ -n "${PRIOR_SHA256}" ]]; then
    export APP_IMAGE_SHA256="${PRIOR_SHA256}"
  else
    export APP_IMAGE_SHA256="${TARGET_SHA256}"
  fi
  export SWAP_IMAGE_SHA256="${TARGET_SHA256}"

  API_NEXT_ACTIVE=1
  API_NEXT_HEALTHY=0
  log "Starting api-next on target digest sha256:${TARGET_SHA256} (zero-downtime swap)."
  dc --profile swap up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" api-next || \
    rollback_to_prior "api-next startup failed"
  inspect_service_healthy api-next swap || \
    rollback_to_prior "api-next health check failed"
  API_NEXT_HEALTHY=1

  log "Rolling primary api service to target digest sha256:${TARGET_SHA256}."
  export APP_IMAGE_SHA256="${TARGET_SHA256}"
  export SWAP_IMAGE_SHA256="${TARGET_SHA256}"
  PRIMARY_API_DISRUPTED=1
  dc up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" api || \
    rollback_to_prior "primary api rollout failed"
  inspect_service_healthy api || \
    rollback_to_prior "primary api health check failed"
  PRIMARY_API_DISRUPTED=0

  log "Draining and removing temporary api-next slot."
  dc --profile swap stop api-next || rollback_to_prior "api-next stop failed"
  dc --profile swap rm -f api-next || rollback_to_prior "api-next removal failed"
  API_NEXT_ACTIVE=0
  API_NEXT_HEALTHY=0

  log "Rolling worker service to target digest sha256:${TARGET_SHA256} and verifying heartbeat."
  dc up -d --no-deps --wait --wait-timeout "${READY_TIMEOUT}" worker || \
    rollback_to_prior "worker rollout failed"
  inspect_service_healthy worker || \
    rollback_to_prior "worker heartbeat health check failed"

  check_health_url || rollback_to_prior "post-swap /health/ready probe failed"
  check_smoke || rollback_to_prior "post-swap synthetic smoke gate failed"
  check_agent_access || rollback_to_prior "post-swap agent access check failed"
  soak_check || rollback_to_prior "post-cutover soak check failed"

  record_active_digest
  log "Verified deployment of ${TARGET_IMAGE_REF} complete (active digest recorded at ${STATE_FILE})."
}

main "$@"
