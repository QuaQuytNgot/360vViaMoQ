#!/usr/bin/env bash
# One controlled, serial GAP_VERIFY run. Root is needed only for the netns path.
set -euo pipefail
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
python="$root/.venv/bin/python"
relay_bin="$root/.relay-src/moqx/build/gap/moqx"
family= name= rep= offered=8
while [[ $# -gt 0 ]]; do
  case "$1" in
    --family) family=$2; shift 2 ;;
    --name) name=$2; shift 2 ;;
    --rep) rep=$2; shift 2 ;;
    --offered-mbps) offered=$2; shift 2 ;;
    *) printf 'Unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 && -x $python && -x $relay_bin && -n $family && -n $name && -n $rep ]] || {
  printf 'Root, project Python, instrumented relay, and condition arguments are required.\n' >&2; exit 2;
}
cd "$root"
exec 9>"$root/results/GAP_VERIFY/.measurement.lock"
flock -n 9 || { printf 'Another GAP_VERIFY run holds the measurement lock.\n' >&2; exit 1; }
for spec in moq-p2-pub:p2pub0 moq-p2-relay:p2relp0 moq-p2-relay:p2rels0 moq-p2-sub:p2sub0; do
  IFS=: read -r ns dev <<<"$spec"
  ip -n "$ns" link show "$dev" >/dev/null
  ip -n "$ns" -4 address show "$dev" | grep -q 'inet 10.253.'
done
if ip netns exec moq-p2-relay ss -lunH | awk '$4 ~ /:4433$/ {found=1} END {exit !found}'; then
  printf 'UDP 4433 is already in use in relay namespace.\n' >&2; exit 1
fi
[[ $(ulimit -n) -ge 1024 ]] || { printf 'FD limit below 1024.\n' >&2; exit 1; }
[[ $(awk '/MemAvailable:/ {print $2}' /proc/meminfo) -ge 1048576 ]] || {
  printf 'Less than 1 GiB available RAM.\n' >&2; exit 1;
}
# A run owns only the qdisc on this isolated relay downstream veth.
before_qdisc=$(tc -n moq-p2-relay qdisc show dev p2rels0)
[[ $before_qdisc == *'qdisc noqueue '* ]] || {
  printf 'Non-default qdisc on p2rels0; refusing to overwrite it: %s\n' "$before_qdisc" >&2; exit 1;
}
run_dir=$(PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify prepare \
  --root "$root/results" --family "$family" --name "$name" --rep "$rep" --offered-mbps "$offered")
printf 'Prepared %s\n' "$run_dir"
relay_pid= pub_pid= sub_pid= monitor_pid= shaped=0 phase=prepared
cleanup() {
  local status=$?
  trap - EXIT
  if [[ $status -ne 0 ]]; then
    printf 'Run exited in phase %s (status %s).\n' "$phase" "$status" | tee -a "$run_dir/harness_error.log" >&2
  fi
  for pid in "$monitor_pid" "$pub_pid" "$sub_pid" "$relay_pid"; do
    [[ -n $pid ]] && kill "$pid" 2>/dev/null || true
  done
  for pid in "$monitor_pid" "$pub_pid" "$sub_pid" "$relay_pid"; do
    [[ -n $pid ]] && wait "$pid" 2>/dev/null || true
  done
  [[ $shaped -eq 1 ]] && "$root/scripts/reset_p2_shaping.sh" >/dev/null 2>&1 || true
  if [[ ! -f $run_dir/summary.json ]]; then
    "$python" - "$run_dir" "$status" "$phase" <<'PY'
import json, pathlib, sys
run = pathlib.Path(sys.argv[1])
    config = json.loads((run / 'config.json').read_text())
(run / 'summary.json').write_text(json.dumps(dict(run_id=config['run_id'], family=config['family'],
    condition=config['condition'], status='INVALID', valid=False, g1={}, transitions=[],
    reason=f'run script exited in {sys.argv[3]} before complete finalization (exit {sys.argv[2]})'), indent=2) + '\n')
PY
    PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify aggregate --root "$root/results" || true
  fi
  if [[ -n ${SUDO_USER:-} ]]; then chown -R "$SUDO_USER":"$(id -gn "$SUDO_USER")" "$run_dir"; fi
  exit "$status"
}
trap cleanup EXIT
mkdir "$run_dir/relay_trace"
sha256sum "$relay_bin" "$root/relay_patches/gap_moxygen_trace.patch" \
  "$root/relay_patches/gap_mvfst_trace.patch" "$root/relay_patches/gap_proxygen_trace.patch" \
  >"$run_dir/relay_hashes.sha256"
git -C "$root/.relay-src/moqx" rev-parse HEAD >"$run_dir/relay_base_commit.txt"
git -C "$root/.relay-src/moqx/.scratch/moxygen-build/moxygen-build/_deps/mvfst-src" \
  rev-parse HEAD >"$run_dir/mvfst_base_commit.txt"
git -C "$root/.relay-src/moqx/.scratch/moxygen-build/moxygen-build/_deps/proxygen-src" \
  rev-parse HEAD >"$run_dir/proxygen_base_commit.txt"
"$python" - "$run_dir" "$relay_bin" "$root/relay_patches/gap_moxygen_trace.patch" \
  "$root/relay_patches/gap_mvfst_trace.patch" "$root/relay_patches/gap_proxygen_trace.patch" <<'PY'
import hashlib, json, pathlib, sys
run, binary, patch, mvfst_patch, proxygen_patch = map(pathlib.Path, sys.argv[1:6])
digest = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
record = dict(relay_base_commit=(run / 'relay_base_commit.txt').read_text().strip(),
              mvfst_base_commit=(run / 'mvfst_base_commit.txt').read_text().strip(),
              proxygen_base_commit=(run / 'proxygen_base_commit.txt').read_text().strip(),
              relay_instrumentation_patch_hash=hashlib.sha256(
                  patch.read_bytes() + mvfst_patch.read_bytes() + proxygen_patch.read_bytes()).hexdigest(),
              moxygen_patch_hash=digest(patch), mvfst_patch_hash=digest(mvfst_patch),
              proxygen_patch_hash=digest(proxygen_patch),
              relay_instrumented_binary_hash=digest(binary),
              relay_binary=str(binary), relay_patch=str(patch), mvfst_patch=str(mvfst_patch),
              proxygen_patch=str(proxygen_patch))
(run / 'relay_instrumentation_provenance.json').write_text(json.dumps(record, indent=2) + '\n')
ledger = json.loads((run / 'capability_ledger.json').read_text())
ledger['relay_scheduler_instrumentation'] = True
ledger['note'] = 'Instrumented relay binary present; effectiveness checked during finalization.'
(run / 'capability_ledger.json').write_text(json.dumps(ledger, indent=2) + '\n')
PY
ip netns list >"$run_dir/netns_before.txt"
tc -n moq-p2-relay -j -s qdisc show dev p2rels0 >"$run_dir/qdisc_before.json"
ip netns exec moq-p2-pub ip -j -s link show p2pub0 >"$run_dir/network_publisher_before.json"
ip netns exec moq-p2-relay ip -j -s link show p2rels0 >"$run_dir/network_relay_sub_before.json"
ip netns exec moq-p2-pub ip route get 10.253.1.1 >"$run_dir/route_publisher_to_relay.txt"
ip netns exec moq-p2-relay ip route get 10.253.2.2 >"$run_dir/route_relay_to_subscriber.txt"
ip netns exec moq-p2-sub ip route get 10.253.2.1 >"$run_dir/route_subscriber_to_relay.txt"
grep -q 'dev p2pub0' "$run_dir/route_publisher_to_relay.txt"
grep -q 'dev p2rels0' "$run_dir/route_relay_to_subscriber.txt"
grep -q 'dev p2sub0' "$run_dir/route_subscriber_to_relay.txt"
capacity=$("$python" -c 'import json,sys; print(json.load(open(sys.argv[1]))["capacity_mbps"])' "$run_dir/config.json")
shaped=1
"$root/scripts/apply_p2_shaping.sh" --capacity-mbps "$capacity" --delay-ms 30 >"$run_dir/shaping.log"
tc -n moq-p2-relay -j -s qdisc show dev p2rels0 >"$run_dir/qdisc_effective.json"
tc -n moq-p2-relay qdisc show dev p2rels0 >"$run_dir/qdisc_effective.txt"
"$python" - "$run_dir/qdisc_effective.txt" "$capacity" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
expected = float(sys.argv[2])
match = re.search(r'qdisc tbf[^\n]*rate ([0-9.]+)([KMG]?bit)', text)
assert match, text
scale = {'bit': 1e-6, 'Kbit': 1e-3, 'Mbit': 1, 'Gbit': 1e3}[match.group(2)]
assert abs(float(match.group(1))*scale-expected) <= 0.01, text
assert re.search(r'qdisc netem[^\n]*delay 30(?:\.0+)?ms', text), text
assert not re.search(r'qdisc netem[^\n]*(?:loss|jitter) [^0]', text), text
PY
PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify clock-sample >"$run_dir/clock_runner_before.json"
ip netns exec moq-p2-relay env MOQ_GAP_TRACE_DIR="$run_dir/relay_trace" \
  "$relay_bin" --config "$root/configs/relay.moqx.p2.netns.draft18.yaml" >"$run_dir/relay.log" 2>&1 & relay_pid=$!
ready=0
for _ in {1..50}; do
  if ip netns exec moq-p2-relay ss -lunH | awk '$4 ~ /:4433$/ {found=1} END {exit !found}'; then ready=1; break; fi
  kill -0 "$relay_pid" 2>/dev/null || break
  sleep 0.1
done
[[ $ready -eq 1 ]] || { printf 'Instrumented relay failed to listen.\n' >&2; exit 1; }
printf 'monotonic_timestamp_ns,relay_alive,relay_cpu_percent,relay_rss_bytes,publisher_alive,publisher_cpu_percent,publisher_rss_bytes,subscriber_alive,subscriber_cpu_percent,subscriber_rss_bytes,publisher_rx_bytes,publisher_tx_bytes,relay_sub_rx_bytes,relay_sub_tx_bytes\n' >"$run_dir/monitor.csv"
stat_pid() {
  if [[ -n $1 ]] && ps -p "$1" -o stat= >/dev/null 2>&1; then
    ps -p "$1" -o pcpu=,rss= | awk '{printf "1,%s,%s",$1,$2*1024}'
  else printf '0,0,0'; fi
}
iface() {
  ip netns exec "$1" ip -j -s link show dev "$2" | "$python" -c \
    'import json,sys; x=json.load(sys.stdin)[0]["stats64"]; print(x["rx"]["bytes"],x["tx"]["bytes"],sep=",")'
}
monitor() {
  while :; do
    now=$("$python" -c 'import time; print(time.monotonic_ns())')
    relay_stat=$(stat_pid "$relay_pid")
    pub_stat=$(stat_pid "$pub_pid")
    sub_stat=$(stat_pid "$sub_pid")
    pub_net=$(iface moq-p2-pub p2pub0)
    relay_net=$(iface moq-p2-relay p2rels0)
    printf '%s,%s,%s,%s,%s,%s\n' "$now" "$relay_stat" "$pub_stat" "$sub_stat" "$pub_net" "$relay_net" >>"$run_dir/monitor.csv"
    IFS=, read -r relay_alive relay_cpu relay_rss <<<"$relay_stat"
    IFS=, read -r publisher_alive publisher_cpu publisher_rss <<<"$pub_stat"
    IFS=, read -r subscriber_alive subscriber_cpu subscriber_rss <<<"$sub_stat"
    IFS=, read -r publisher_rx publisher_tx <<<"$pub_net"
    IFS=, read -r relay_rx relay_tx <<<"$relay_net"
    printf '{"monotonic_timestamp_ns":%s,"relay":{"alive":%s,"cpu_percent":%s,"rss_bytes":%s},"publisher":{"alive":%s,"cpu_percent":%s,"rss_bytes":%s},"subscriber":{"alive":%s,"cpu_percent":%s,"rss_bytes":%s},"network":{"publisher_rx_bytes":%s,"publisher_tx_bytes":%s,"relay_sub_rx_bytes":%s,"relay_sub_tx_bytes":%s}}\n' \
      "$now" "$relay_alive" "$relay_cpu" "$relay_rss" "$publisher_alive" "$publisher_cpu" "$publisher_rss" "$subscriber_alive" "$subscriber_cpu" "$subscriber_rss" "$publisher_rx" "$publisher_tx" "$relay_rx" "$relay_tx" >>"$run_dir/monitor.jsonl"
    sleep 0.5
  done
}
ip netns exec moq-p2-pub env PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify \
  endpoint --run-dir "$run_dir" --role publisher >"$run_dir/publisher.stdout.log" 2>&1 & pub_pid=$!
sleep 0.5
ip netns exec moq-p2-sub env PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify \
  endpoint --run-dir "$run_dir" --role subscriber >"$run_dir/subscriber.stdout.log" 2>&1 & sub_pid=$!
# A background function receives a snapshot of shell variables. Start it only
# after both endpoint PIDs exist, so its liveness samples refer to real jobs.
phase=monitoring
monitor >"$run_dir/monitor.stdout.log" 2>&1 & monitor_pid=$!
set +e
wait "$pub_pid"; pub_status=$?
wait "$sub_pid"; sub_status=$?
set -e
pub_pid= sub_pid=
phase=stopping_monitor
kill -0 "$monitor_pid" 2>/dev/null || {
  set +e
  wait "$monitor_pid"
  monitor_status=$?
  set -e
  printf 'Resource/network monitor exited early (status %s); see monitor.stdout.log.\n' "$monitor_status" >&2
  exit 1
}
kill "$monitor_pid" 2>/dev/null || true
wait "$monitor_pid" 2>/dev/null || true
monitor_pid=
phase=stopping_relay
kill -0 "$relay_pid" 2>/dev/null || {
  printf 'Relay exited before run finalization.\n' >&2; exit 1;
}
kill "$relay_pid" 2>/dev/null || true
wait "$relay_pid" 2>/dev/null || true
relay_pid=
phase=finalizing_trace
PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_relay_trace \
  "$run_dir/relay_trace" "$run_dir/relay_scheduler_events.csv" >"$run_dir/instrumentation_status.json"
PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify clock-sample >"$run_dir/clock_runner_after.json"
ip netns exec moq-p2-pub ip -j -s link show p2pub0 >"$run_dir/network_publisher_after.json"
ip netns exec moq-p2-relay ip -j -s link show p2rels0 >"$run_dir/network_relay_sub_after.json"
tc -n moq-p2-relay -j -s qdisc show dev p2rels0 >"$run_dir/qdisc_after.json"
tc -n moq-p2-relay qdisc show dev p2rels0 >"$run_dir/qdisc_after.txt"
cmp -s "$run_dir/qdisc_effective.txt" "$run_dir/qdisc_after.txt" || {
  printf 'Shaping changed during run; preserving invalid attempt.\n' >&2; exit 1;
}
PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify finalize --run-dir "$run_dir" >"$run_dir/finalize.stdout.log"
phase=aggregating
PYTHONPATH="$root/src" "$python" -m moq_360_protocol_lab.gap_verify aggregate --root "$root/results"
[[ $pub_status -eq 0 && $sub_status -eq 0 && $("$python" -c 'import json,sys; print(int(json.load(open(sys.argv[1]))["valid"]))' "$run_dir/summary.json") -eq 1 ]]
