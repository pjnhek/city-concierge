#!/usr/bin/env bash
#
# Deploy City Concierge v2 on the A1 box. Idempotent: rerunning it is the
# normal way to redeploy, and rerunning it with nothing changed is a no-op that
# still ends by proving the site answers.
#
#   ssh ubuntu@<box> '~/app/deploy/deploy.sh'
#
# Ends with a real HTTP check through Caddy rather than `docker compose ps`.
# A container can be "Up" while the app inside it cannot reach Postgres, and a
# deploy script that reports success on container state is how that ships.

set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "${DEPLOY_DIR}/.." && pwd)"
ENV_FILE="${DEPLOY_DIR}/.env"

log() { printf '\n==> %s\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

[ -f "${ENV_FILE}" ] || die "missing ${ENV_FILE} -- copy deploy/stack.env.example and fill it in"

# Exported so both `docker compose` (interpolation) and `npm run build`
# (VITE_ vars, which Vite reads from the process environment) see them.
set -a
# shellcheck disable=SC1090
. "${ENV_FILE}"
set +a

: "${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is unset in deploy/.env}"
: "${OPENAI_API_KEY:?OPENAI_API_KEY is unset in deploy/.env}"

cd "${REPO_DIR}"

log "Pulling the repo"
# --ff-only so a dirty or diverged checkout stops here instead of producing a
# merge commit on the box that nobody will ever see.
git pull --ff-only

log "Building the frontend"
# VITE_ vars are baked in at BUILD time. A runtime env change does nothing, so
# whatever is in deploy/.env right now is what ships to the browser. Verified
# in phase 07: shell-exported VITE_ vars do reach import.meta.env.
#
# VITE_API_URL is deliberately left empty -> same-origin. Caddy serves this
# build and proxies /chat from the same host, so the SSE stream never becomes
# cross-origin and CORS stays out of the one path whose failure mode is silence.
(
	cd frontend
	if [ -d node_modules ] && [ package-lock.json -ot node_modules ]; then
		echo "    node_modules is current; skipping npm ci"
	else
		npm ci
	fi
	npm run build
)
[ -f frontend/dist/index.html ] || die "frontend build produced no dist/index.html"

log "Starting the database"
docker compose -f "${DEPLOY_DIR}/docker-compose.yml" up -d db

log "Waiting for the database to report healthy"
for _ in $(seq 1 60); do
	status="$(docker compose -f "${DEPLOY_DIR}/docker-compose.yml" ps db --format '{{.Health}}' 2>/dev/null || true)"
	[ "${status}" = "healthy" ] && break
	sleep 2
done
[ "${status:-}" = "healthy" ] || die "database did not become healthy; check 'docker compose logs db'"

log "Building the API image"
docker compose -f "${DEPLOY_DIR}/docker-compose.yml" build api

log "Applying migrations"
# A one-off container, not `exec` into the serving one: this must work on the
# very first deploy, when no api container is running yet. `alembic upgrade
# head` is itself idempotent, so a rerun with nothing pending is a no-op.
docker compose -f "${DEPLOY_DIR}/docker-compose.yml" run --rm api alembic upgrade head

log "Starting the stack"
docker compose -f "${DEPLOY_DIR}/docker-compose.yml" up -d

log "Verifying the site answers through Caddy"
# Through Caddy on localhost:80, not the API's port directly -- the point is to
# exercise the path a visitor takes, including the reverse proxy rules.
health=""
for _ in $(seq 1 45); do
	health="$(curl -fsS --max-time 5 http://127.0.0.1/health 2>/dev/null || true)"
	case "${health}" in *'"status":"ok"'*) break ;; esac
	sleep 2
done
case "${health}" in
	*'"status":"ok"'*) ;;
	*) die "site did not answer a healthy /health through Caddy (last: ${health:-<no response>}). Check 'docker compose logs'" ;;
esac

log "Verifying the SPA is served"
curl -fsS --max-time 5 http://127.0.0.1/ | grep -q '<div id="root"' \
	|| die "Caddy did not serve the SPA at /"

log "Deployed. /health: ${health}"
