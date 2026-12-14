# G2 overlap_0 repetition 3, 2026-09-20

Run `run_20260920T091505Z_526b33dc` is preserved as `INVALID`. The publisher and subscriber result files report 2,560 Objects sent/received and passing integrity. Its run directory lacks the relay trace merge, post-run qdisc and network snapshots, and final analysis. The harness cleanup wrote a generic `exit 1` reason, so the available artifacts cannot identify the exact shell command that failed. This is an incomplete harness finalization, not a valid protocol measurement.

The runner now records its phase in `harness_error.log` and `summary.json`, and captures monitor output and exit status in `monitor.stdout.log`. The existing invalid attempt is unchanged. A retry with `--retry-diagnosed-incomplete` is restricted to this one condition, repetition, and run ID. If it fails again, the new phase and monitor logs must be inspected before another retry.
