import csv
from pathlib import Path

from moq_360_protocol_lab.gap_relay_trace import FIELDS, merge_relay_trace


def test_scheduler_effect_requires_a_post_update_stream_selection(tmp_path: Path):
    trace = tmp_path / "trace"
    trace.mkdir()
    rows = [
        dict(event_type="CONNECTION_BIND", monotonic_timestamp_ns=8, transport_id=9,
             connection_id=42, stream_id=4),
        dict(event_type="STREAM_PRIORITY_SET", monotonic_timestamp_ns=9, transport_id=9,
             stream_id=4, scheduler_priority=5, scheduler_order=2),
        dict(event_type="STREAM_BIND", monotonic_timestamp_ns=10, track_id="tile_8",
             request_id=1, transport_id=9, stream_id=4, new_priority=255,
             scheduler_priority=5, scheduler_order=2),
        dict(event_type="UPDATE_STATE_APPLIED", monotonic_timestamp_ns=20, track_id="tile_8",
             request_id=100, subscription_request_id=1, transport_id=9,
             old_priority=255, new_priority=0),
        dict(event_type="SCHEDULER_SELECT", monotonic_timestamp_ns=21, connection_id=42, stream_id=4,
             payload_bytes=100),
        dict(event_type="CONNECTION_BIND", monotonic_timestamp_ns=21, transport_id=9,
             connection_id=42, stream_id=8),
        dict(event_type="STREAM_PRIORITY_SET", monotonic_timestamp_ns=21, transport_id=9,
             stream_id=8, scheduler_priority=1, scheduler_order=2),
        dict(event_type="STREAM_BIND", monotonic_timestamp_ns=22, track_id="tile_8",
             request_id=1, subscription_request_id=1, transport_id=9, stream_id=8,
             new_priority=0, scheduler_priority=1, scheduler_order=2),
        dict(event_type="SCHEDULER_SELECT", monotonic_timestamp_ns=25, connection_id=42, stream_id=8,
             payload_bytes=200),
    ]
    with (trace / "relay_1_1.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    output = tmp_path / "merged.csv"
    status = merge_relay_trace(trace, output)
    merged = list(csv.DictReader(output.open()))
    effects = [row for row in merged if row["event_type"] == "FIRST_SCHEDULER_DECISION_NEW_STATE"]
    assert status["derived_scheduler_effects"] == 1
    assert effects[0]["monotonic_timestamp_ns"] == "25"
    assert effects[0]["request_id"] == "100"
    assert effects[0]["scheduler_priority"] == "1"
    assert not effects[0]["object_id"]


def test_unconfirmed_stream_priority_does_not_create_effect(tmp_path: Path):
    trace = tmp_path / "trace"
    trace.mkdir()
    rows = [
        dict(event_type="UPDATE_STATE_APPLIED", monotonic_timestamp_ns=20, track_id="tile_8",
             request_id=100, transport_id=9, new_priority=0),
        dict(event_type="STREAM_BIND", monotonic_timestamp_ns=22, track_id="tile_8",
             transport_id=9, stream_id=8, new_priority=0, scheduler_priority=1, scheduler_order=2),
        dict(event_type="SCHEDULER_SELECT", monotonic_timestamp_ns=25, transport_id=9,
             stream_id=8, payload_bytes=200),
    ]
    with (trace / "relay_1_1.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    output = tmp_path / "merged.csv"
    status = merge_relay_trace(trace, output)
    assert status["derived_scheduler_effects"] == 0
