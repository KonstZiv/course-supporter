#!/usr/bin/env bash
# Renew the certificates of the cs-edge stack and make nginx read them.
#
# Runs every day from the cron of the deploy user (README.md, step 6). certbot
# itself decides what is due, so most runs change nothing. Extra arguments go to
# `certbot renew`, for a rehearsal that touches no certificate:
#
#   deploy/edge/renew-certs.sh --dry-run --no-random-sleep-on-renew
#
# nginx is reloaded even when certbot failed: one domain that cannot be renewed
# must not keep the new certificate of the other from being served. The failure
# still ends the script with a non-zero code.
set -euo pipefail

EDGE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE=(
  docker compose -p cs-edge
  --env-file "$EDGE_DIR/.env.edge"
  -f "$EDGE_DIR/docker-compose.edge.yaml"
)

log() {
  printf '%s renew-certs: %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
}

renew_rc=0
reload_rc=0

log "certbot renew: start"
"${COMPOSE[@]}" run --rm -T certbot \
  renew --webroot -w /var/www/html "$@" </dev/null || renew_rc=$?
log "certbot renew: exit code $renew_rc"

"${COMPOSE[@]}" exec -T nginx nginx -s reload </dev/null || reload_rc=$?
log "nginx reload: exit code $reload_rc"

if [ "$renew_rc" -ne 0 ] || [ "$reload_rc" -ne 0 ]; then
  log "FAILED"
  exit 1
fi
log "done"
