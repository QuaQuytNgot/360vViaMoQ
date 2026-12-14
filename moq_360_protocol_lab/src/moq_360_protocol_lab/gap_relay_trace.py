"""Join direct moxygen relay events by transport and stream identity."""

from __future__ import annotations

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path


FIELDS = [
    "event_type", "monotonic_timestamp_ns", "realtime_timestamp_ns", "track_id",
    "track_namespace", "request_id", "subscription_request_id", "transport_id", "connection_id",
    "stream_id", "group_id", "subgroup_id", "object_id", "old_priority",
    "new_priority", "scheduler_priority", "scheduler_order", "payload_bytes",
    "observation_point",
]


def _number(value: object) -> int | None:
    try:
        return int(value) if value not in (None, "", "null") else None
    except (TypeError, ValueError):
        return None


def _session_key(row: dict) -> str:
    return row.get("connection_id") or row.get("transport_id") or ""


def _stream_key(row: dict) -> tuple[str, str]:
    return (_session_key(row), row.get("stream_id") or "")


def merge_relay_trace(trace_dir: Path, destination: Path) -> dict:
    raw = []
    sources = sorted(trace_dir.glob("relay_*.csv"))
    for source in sources:
        with source.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        for row in rows:
            if row.get("event_type") and _number(row.get("monotonic_timestamp_ns")) is not None:
                raw.append({field: "" if row.get(field) in (None, "null") else row[field] for field in FIELDS})
    raw.sort(key=lambda row: _number(row["monotonic_timestamp_ns"]) or 0)
    connection_for_transport = {row["transport_id"]: row["connection_id"] for row in raw
                                if row["event_type"] == "CONNECTION_BIND" and
                                row["transport_id"] and row["connection_id"]}
    for row in raw:
        if not row["connection_id"] and row["transport_id"] in connection_for_transport:
            row["connection_id"] = connection_for_transport[row["transport_id"]]
    binds: dict[tuple[str, str], dict] = {}
    priority_sets: dict[tuple[str, str], dict] = {}
    selections: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in raw:
        key = _stream_key(row)
        if row["event_type"] == "STREAM_BIND":
            binds[key] = row
        elif row["event_type"] == "STREAM_PRIORITY_SET":
            priority_sets[key] = row
        elif row["event_type"] == "SCHEDULER_SELECT":
            selections[key].append(row)
    enriched = []
    for row in raw:
        if row["event_type"] != "SCHEDULER_SELECT":
            enriched.append(row)
            continue
        key = _stream_key(row)
        bind = binds.get(key)
        priority_set = priority_sets.get(key)
        if (not bind or not priority_set or
            bind["scheduler_priority"] != priority_set["scheduler_priority"] or
            bind["scheduler_order"] != priority_set["scheduler_order"] or
            (_number(priority_set["monotonic_timestamp_ns"]) or 0) > (_number(bind["monotonic_timestamp_ns"]) or 0) or
            (_number(bind["monotonic_timestamp_ns"]) or 0) > (_number(row["monotonic_timestamp_ns"]) or 0)):
            enriched.append(row)
            continue
        record = dict(row)
        for field in ("track_id", "track_namespace", "subscription_request_id", "group_id", "subgroup_id",
                      "new_priority", "scheduler_priority", "scheduler_order"):
            record[field] = bind[field]
        record["request_id"] = bind["request_id"]
        # The selected JIT byte range can straddle queued Objects. Keep the
        # Object ID null rather than attributing it to the latest submission.
        record["observation_point"] = "PicoWebTransportBase::onJitProvideData+STREAM_BIND"
        enriched.append(record)
    selections_by_stream = defaultdict(list)
    for row in enriched:
        if row["event_type"] == "SCHEDULER_SELECT" and row["track_id"]:
            selections_by_stream[_stream_key(row)].append(row)
    first_events = []
    applied_rows = [row for row in raw if row["event_type"] == "UPDATE_STATE_APPLIED"]
    for applied in applied_rows:
        applied_ns = _number(applied["monotonic_timestamp_ns"])
        later_updates = [_number(other["monotonic_timestamp_ns"]) for other in applied_rows
                         if other["track_id"] == applied["track_id"] and
                         _session_key(other) == _session_key(applied) and
                         (_number(other["monotonic_timestamp_ns"]) or 0) > (applied_ns or 0)]
        next_update_ns = min(later_updates) if later_updates else None
        candidates = []
        for key, bind in binds.items():
            if (bind["track_id"] != applied["track_id"] or
                _session_key(bind) != _session_key(applied) or
                bind["new_priority"] != applied["new_priority"] or
                (_number(bind["monotonic_timestamp_ns"]) or 0) < (applied_ns or 0) or
                (next_update_ns is not None and (_number(bind["monotonic_timestamp_ns"]) or 0) >= next_update_ns)):
                continue
            for selected in selections_by_stream[key]:
                if ((_number(selected["monotonic_timestamp_ns"]) or 0) >= (_number(bind["monotonic_timestamp_ns"]) or 0)
                    and (next_update_ns is None or (_number(selected["monotonic_timestamp_ns"]) or 0) < next_update_ns)):
                    candidates.append(selected)
        if not candidates:
            continue
        selected = min(candidates, key=lambda row: _number(row["monotonic_timestamp_ns"]) or 0)
        derived = dict(selected)
        derived["event_type"] = "FIRST_SCHEDULER_DECISION_NEW_STATE"
        derived["request_id"] = applied["request_id"]
        derived["subscription_request_id"] = applied["subscription_request_id"]
        derived["old_priority"] = applied["old_priority"]
        derived["new_priority"] = applied["new_priority"]
        derived["observation_point"] = "joined UPDATE_STATE_APPLIED+STREAM_BIND+SCHEDULER_SELECT"
        first_events.append(derived)
    result = sorted(enriched + first_events, key=lambda row: _number(row["monotonic_timestamp_ns"]) or 0)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(result)
    return dict(trace_files=len(sources), raw_events=len(raw), derived_scheduler_effects=len(first_events),
                merged_events=len(result))


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: python -m moq_360_protocol_lab.gap_relay_trace TRACE_DIR OUTPUT_CSV")
    print(json.dumps(merge_relay_trace(Path(sys.argv[1]), Path(sys.argv[2]))))
