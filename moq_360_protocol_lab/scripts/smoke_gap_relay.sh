#!/usr/bin/env bash
# Unshaped localhost instrumentation smoke; never contributes to the 54 runs.
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
python="$root/.venv/bin/python"
binary="$root/.relay-src/moqx/build/gap/moqx"
[[ -x $binary ]] || { printf 'Instrumented moqx missing: %s\n' "$binary" >&2; exit 1; }
if ss -lunH | awk '$4 ~ /:4433$/ {found=1} END {exit !found}'; then
  printf 'UDP 4433 already in use on localhost.\n' >&2; exit 1
fi
cd "$root"
export PYTHONPATH="$root/src"
staging=$(mktemp -d)
path=$("$python" -m moq_360_protocol_lab.gap_verify prepare --root "$staging" \
  --family G2 --name overlap_0 --rep 1)
smoke_root="$root/results/GAP_VERIFY/instrumentation_smoke"
mkdir -p "$smoke_root"
run_dir="$smoke_root/smoke_$(basename "$path" | cut -c5-)"
mv "$path" "$run_dir"
rm -rf "$staging"
"$python" - "$run_dir/config.json" <<'PY'
import json, pathlib, sys
path=pathlib.Path(sys.argv[1])
config=json.loads(path.read_text())
config['relay']['publisher_address']='127.0.0.1'
config['relay']['subscriber_address']='127.0.0.1'
path.write_text(json.dumps(config, indent=2)+'\n')
PY
mkdir "$run_dir/relay_trace"
"$python" -m moq_360_protocol_lab.gap_verify clock-sample >"$run_dir/clock_runner_before.json"
relay_pid= pub_pid= sub_pid=
cleanup() {
  for pid in "$pub_pid" "$sub_pid" "$relay_pid"; do
    [[ -n $pid ]] && kill "$pid" 2>/dev/null || true
  done
  for pid in "$pub_pid" "$sub_pid" "$relay_pid"; do
    [[ -n $pid ]] && wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT
MOQ_GAP_TRACE_DIR="$run_dir/relay_trace" "$binary" \
  --config "$root/configs/relay.moqx.draft18.example.yaml" >"$run_dir/relay.log" 2>&1 & relay_pid=$!
ready=0
for _ in {1..50}; do
  if ss -lunH | awk '$4 ~ /:4433$/ {found=1} END {exit !found}'; then ready=1; break; fi
  kill -0 "$relay_pid" 2>/dev/null || break
  sleep 0.1
done
[[ $ready -eq 1 ]] || { printf 'Relay did not listen; see %s\n' "$run_dir/relay.log" >&2; exit 1; }
"$python" -m moq_360_protocol_lab.gap_verify endpoint --run-dir "$run_dir" --role publisher >"$run_dir/publisher.stdout.log" 2>&1 & pub_pid=$!
sleep 0.5
"$python" -m moq_360_protocol_lab.gap_verify endpoint --run-dir "$run_dir" --role subscriber >"$run_dir/subscriber.stdout.log" 2>&1 & sub_pid=$!
set +e
wait "$pub_pid"; pub_status=$?
wait "$sub_pid"; sub_status=$?
set -e
pub_pid= sub_pid=
kill "$relay_pid" 2>/dev/null || true
wait "$relay_pid" 2>/dev/null || true
relay_pid=
"$python" -m moq_360_protocol_lab.gap_verify clock-sample >"$run_dir/clock_runner_after.json"
"$python" -m moq_360_protocol_lab.gap_relay_trace "$run_dir/relay_trace" \
  "$run_dir/relay_scheduler_events.csv" >"$run_dir/merge_status.json"
"$python" - "$run_dir" "$pub_status" "$sub_status" <<'PY'
import csv, json, pathlib, sys
from moq_360_protocol_lab.gap_verify import clock_alignment
path=pathlib.Path(sys.argv[1])
rows=list(csv.DictReader((path/'relay_scheduler_events.csv').open()))
alignment=clock_alignment(path, rows)
updates=json.loads((path/'config.json').read_text())
expected=len(set(updates['viewport_sets'][0]) ^ set(updates['viewport_sets'][1]))
sent=[]
for line in (path/'request_updates.events.jsonl').read_text().splitlines():
    row=json.loads(line)
    if row['event_type']=='request_update_sent': sent.append(row)
errors=[]
for row in sent:
    track, request=row['track_id'],str(row['details']['request_id'])
    times=[]
    for kind in ('UPDATE_RECEIVED','UPDATE_STATE_APPLIED','REQUEST_OK_SENT',
                 'FIRST_SCHEDULER_DECISION_NEW_STATE'):
        matches=[int(e['monotonic_timestamp_ns']) for e in rows
                 if e['event_type']==kind and e['track_id']==track and e['request_id']==request]
        if not matches: errors.append(f'{track}/{request}: missing {kind}')
        else: times.append(min(matches))
    if len(times)==4 and not (times[0]<=times[1]<=times[2] and times[1]<=times[3]):
        errors.append(f'{track}/{request}: causal order {times}')
if len(sent)!=expected: errors.append(f'expected {expected} sends, got {len(sent)}')
if int(sys.argv[2]) or int(sys.argv[3]): errors.append('endpoint exited unsuccessfully')
if not alignment['comparable']: errors.append('cross-process CLOCK_MONOTONIC alignment failed')
report={'expected_changed_tracks':expected,'sent_updates':len(sent),
        'clock_comparable':alignment['comparable'],
        'event_counts':{kind:sum(row['event_type']==kind for row in rows)
                        for kind in ('UPDATE_RECEIVED','UPDATE_STATE_APPLIED','REQUEST_OK_SENT',
                                     'SCHEDULER_SELECT','FIRST_SCHEDULER_DECISION_NEW_STATE',
                                     'OBJECT_SUBMITTED_TO_TRANSPORT')},
        'errors':errors,'status':'PASS' if not errors else 'FAIL'}
(path/'smoke_report.json').write_text(json.dumps(report,indent=2)+'\n')
print(json.dumps(report,indent=2))
raise SystemExit(bool(errors))
PY
printf 'Smoke evidence: %s\n' "$run_dir"
