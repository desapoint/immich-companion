#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  3.2.0|4.0.1) export IMMICH_CI_VERSION="$1" ;;
  *) echo "Usage: $0 {3.2.0|4.0.1}" >&2; exit 2 ;;
esac
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-python}"
docker compose version
random_hex() { "$PYTHON" -c 'import secrets; print(secrets.token_hex(16))'; }
export IMMICH_DB_PASSWORD="$(random_hex)"
export COMPANION_DB_PASSWORD="$(random_hex)"
export IMMICH_CI_ADMIN_PASSWORD="$(random_hex)"
PROJECT="companion-api-ci-${IMMICH_CI_VERSION//./-}-$(random_hex)"
compose=(docker compose --env-file /dev/null --project-name "$PROJECT" --file "$ROOT/docker/compose.immich-api-ci.yml")
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    "${compose[@]}" logs --tail 100 || true
  fi
  "${compose[@]}" down --volumes --remove-orphans || status=1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
"${compose[@]}" up --detach --wait --wait-timeout 420
export IMMICH_CI_PORT="$("${compose[@]}" port immich-server 2283 | cut -d: -f2)"
export COMPANION_CI_DB_PORT="$("${compose[@]}" port companion-database 5432 | cut -d: -f2)"
cd "$ROOT/backend"
"$PYTHON" "$ROOT/tools/test_immich_api_regression.py"
