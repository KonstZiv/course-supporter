#!/usr/bin/env bash
# Let the queue of reviews run empty between two runs: the models answer at
# once, eight reviews at a time.
set -euo pipefail
cd "$(dirname "$0")"

docker compose exec -T load python /load/stub_control.py reset 500
REVIEWS_AT_ONCE=8 docker compose up -d homework-worker
until [ "$(docker compose exec -T redis redis-cli zcard homework)" = 0 ]; do sleep 2; done
