#!/usr/bin/env bash
# One measured run: sampler on, the crowd in, the report out.
#
#   ./run.sh <run> <time scale> <load.py arguments…>
#   ./run.sh q8 1 reviews --group qc --over 1800
#
# The limits' counters start from zero every time, so runs do not refuse each
# other's people. The report and the stub's own numbers stay in RESULTS_DIR.
set -euo pipefail
cd "$(dirname "$0")"

run=$1 scale=$2
shift 2
results=${RESULTS_DIR:-./results}
in_box() { docker compose exec -T load "$@"; }
stub() { in_box python /load/stub_control.py "$@"; }

docker compose exec -T redis redis-cli eval \
  "for _, k in ipairs(redis.call('keys', 'rl:*')) do redis.call('del', k) end" 0 >/dev/null
stub reset "$scale"
in_box python /load/collect.py --run "$run" &
collector=$!
in_box python /load/load.py "$1" --run "$run" "${@:2}"
in_box pkill -INT -f collect.py || true
wait "$collector" || true
stub stats >"$results/$run.stub.json"

group=$(sed -n 's/.*--group[ =]\([^ ]*\).*/\1/p' <<<"$*")
in_box python /load/report.py "$run" ${group:+--group "$group"} --scale "$scale" |
  tee "$results/$run.report.txt"
