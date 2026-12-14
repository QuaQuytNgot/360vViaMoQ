#!/usr/bin/env bash
# Root-owned deterministic GAP_VERIFY batch; stops at the first invalid attempt.
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
python="$root/.venv/bin/python"
retry_diagnosed_monitor=0
retry_diagnosed_stream_limit=0
retry_diagnosed_baseline=0
retry_diagnosed_incomplete=0
retry_diagnosed_frequency=0
retry_diagnosed_suppression=0
if [[ ${1:-} == --retry-diagnosed-monitor || ${1:-} == --retry-diagnosed-stream-limit || ${1:-} == --retry-diagnosed-baseline || ${1:-} == --retry-diagnosed-incomplete || ${1:-} == --retry-diagnosed-frequency || ${1:-} == --retry-diagnosed-suppression ]]; then
  case $1 in
    --retry-diagnosed-monitor) retry_diagnosed_monitor=1 ;;
    --retry-diagnosed-stream-limit) retry_diagnosed_stream_limit=1 ;;
    --retry-diagnosed-baseline) retry_diagnosed_baseline=1 ;;
    --retry-diagnosed-incomplete) retry_diagnosed_incomplete=1 ;;
    --retry-diagnosed-frequency) retry_diagnosed_frequency=1 ;;
    --retry-diagnosed-suppression) retry_diagnosed_suppression=1 ;;
  esac
  shift
fi
[[ $# -eq 0 ]] || { printf 'Usage: %s [--retry-diagnosed-monitor|--retry-diagnosed-stream-limit|--retry-diagnosed-baseline|--retry-diagnosed-incomplete|--retry-diagnosed-frequency|--retry-diagnosed-suppression]\n' "$0" >&2; exit 2; }
[[ $EUID -eq 0 ]] || { printf 'Run this batch with sudo.\n' >&2; exit 1; }
cd "$root"
for ns in moq-p2-pub moq-p2-relay moq-p2-sub; do
  ip netns list | awk '{print $1}' | grep -Fxq "$ns"
done
before_qdisc=$(tc -n moq-p2-relay qdisc show dev p2rels0)
if [[ $before_qdisc != *'qdisc noqueue '* ]]; then
  # A previous batch may have stopped after its sanity probe. Clear only its
  # exact known 8 Mbit/30 ms shape; never replace an unrelated qdisc.
  if [[ $before_qdisc == *'qdisc tbf 1: root '*'rate 8Mbit burst 64Kb lat 1s'* &&
        $before_qdisc == *'qdisc netem 10: parent 1:1 '*'delay 30ms'* &&
        $(printf '%s\n' "$before_qdisc" | wc -l) -eq 2 ]]; then
    "$root/scripts/reset_p2_shaping.sh"
  else
    printf 'Non-default qdisc before network sanity: %s\n' "$before_qdisc" >&2
    exit 1
  fi
fi
[[ $(tc -n moq-p2-relay qdisc show dev p2rels0) == *'qdisc noqueue '* ]] || {
  printf 'Relay downstream qdisc was not reset.\n' >&2; exit 1
}
# Sanity probe uses only the isolated relay/subscriber veth path.
trap '"$root/scripts/reset_p2_shaping.sh" >/dev/null 2>&1 || true' EXIT
"$root/scripts/apply_p2_shaping.sh" --capacity-mbps 8 --delay-ms 30 >/dev/null
sanity_log="$root/results/GAP_VERIFY/network_sanity_$(date -u +%Y%m%dT%H%M%SZ)_$$.log"
"$root/scripts/run_p2_network_sanity.sh" >"$sanity_log" 2>&1
"$python" - "$sanity_log" <<'PY'
import json, pathlib, re, sys
text = pathlib.Path(sys.argv[1]).read_text()
rows = []
for line in text.splitlines():
    if line.startswith('{'):
        try: rows.append(json.loads(line))
        except ValueError: pass
client = next((row for row in rows if row.get('role') == 'client'), None)
server = next((row for row in rows if row.get('role') == 'server'), None)
assert client and server and server['received_bytes'] == client['sent_bytes'], rows
goodput = server['received_bytes'] * 8 / server['duration_s']
assert 6.8e6 <= goodput <= 8.4e6, (goodput, server)
rtt = re.search(r'\brtt min/avg/max/mdev = [0-9.]+/([0-9.]+)/', text)
assert rtt and 25 <= float(rtt.group(1)) <= 100, text
PY
"$root/scripts/reset_p2_shaping.sh" >/dev/null
trap - EXIT
export PYTHONPATH="$root/src"
run_if_needed() {
  local family=$1 name=$2 rep=$3 status
  set +e
  "$python" - "$root/results/GAP_VERIFY" "$family" "$name" "$rep" "$retry_diagnosed_monitor" "$retry_diagnosed_stream_limit" "$retry_diagnosed_baseline" "$retry_diagnosed_incomplete" "$retry_diagnosed_frequency" "$retry_diagnosed_suppression" <<'PY_CHECK'
import json, pathlib, sys
base, family, name, rep = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], int(sys.argv[4])
retry_monitor, retry_stream = sys.argv[5] == '1', sys.argv[6] == '1'
retry_baseline = sys.argv[7] == '1'
retry_incomplete = sys.argv[8] == '1'
retry_frequency = sys.argv[9] == '1'
retry_suppression = sys.argv[10] == '1'
matches = []
for path in base.glob(f'{family}/run_*/summary.json'):
    row = json.loads(path.read_text())
    if row['condition']['name'] == name and row['condition']['rep'] == rep:
        matches.append(row)
if not matches:
    raise SystemExit(1)
latest = max(matches, key=lambda row: row['run_id'])
if latest['status'] == 'VALID':
    raise SystemExit(0)
if (retry_monitor and family == 'G1' and name == 'capacity_1' and rep == 1
        and latest['run_id'] == 'run_20260920T083444Z_2d5b25f1'):
    raise SystemExit(1)
if (retry_stream and family == 'G2' and name == 'overlap_0' and rep == 1
        and latest['run_id'] == 'run_20260920T084308Z_e897fb31'):
    raise SystemExit(1)
if (retry_baseline and family == 'BASELINES' and name == 'short_guard_500' and rep == 1
        and latest['run_id'] == 'run_20260920T085639Z_482d7e5e'):
    raise SystemExit(1)
if (retry_incomplete and family == 'G2' and name == 'overlap_0' and rep == 3
        and latest['run_id'] == 'run_20260920T091505Z_526b33dc'
        and latest.get('reason', '').startswith('run script exited before complete finalization')):
    raise SystemExit(1)
if (retry_frequency and family == 'G2' and name == 'frequency_2hz' and rep == 1
        and latest['run_id'] == 'run_20260920T092501Z_921491b0'
        and latest['status'] == 'INVALID'):
    raise SystemExit(1)
if (retry_suppression and family == 'G2' and name == 'frequency_5hz' and rep == 2
        and latest['run_id'] == 'run_20260920T093236Z_e6707f65'
        and latest['status'] == 'INVALID'):
    raise SystemExit(1)
raise SystemExit(2)
PY_CHECK
  status=$?
  set -e
  case $status in
    0) return ;;
    1) "$root/scripts/run_gap_verify.sh" --family "$family" --name "$name" --rep "$rep" ;;
    2) printf 'Prior invalid attempt for %s/%s/%s; diagnose before retry.\n' "$family" "$name" "$rep" >&2; exit 1 ;;
    *) exit "$status" ;;
  esac
}
# These three planned repetitions qualify the unchanged matrix.
for spec in 'G1 capacity_1 1' 'G2 overlap_0 1' 'BASELINES short_guard_500 1'; do
  read -r family name rep <<<"$spec"
  run_if_needed "$family" "$name" "$rep"
done
# Every existing condition/repetition appears exactly once, including qualification.
while IFS=$'\t' read -r family name rep; do
  run_if_needed "$family" "$name" "$rep"
done < <("$python" - <<'PY_PLAN'
from moq_360_protocol_lab.gap_verify import conditions
for row in conditions():
    print(row['family'], row['name'], row['rep'], sep='\t')
PY_PLAN
)
"$python" -m moq_360_protocol_lab.gap_verify aggregate --root "$root/results"
