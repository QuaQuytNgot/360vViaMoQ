"""Native MOQT gap-verification workload and evidence analysis.

No correlated-set information is sent to the relay. All sets are local demand
labels used for planning and analysis only.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import statistics
import time
import uuid
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .aiomoqt_d18_update import send_subscriber_priority_update, wait_for_update_response
from .events import EventRecorder, read_events
from .manifest import read_manifest, write_manifest
from .models import Observation
from .p1_adapter import P1ReceiveValidation, _probe_from_session
from .p2_adapter import P2AdapterSettings, _P2PublishedTrack
from .publisher import LivePublisher
from .provenance import capture_provenance
from .subscriber import SubscriberRecorder
from .workload import SyntheticWorkload, plan_synthetic_objects

TRACKS = [f"tile_{i}" for i in range(48)]
A = [8, 9, 10, 11, 16, 17, 18, 19]
B0 = [28, 29, 30, 31, 36, 37, 38, 39]
B50 = [8, 9, 10, 11, 28, 29, 30, 31]
C = [32, 33, 34, 35, 40, 41, 42, 43]
ADJ_B = [9, 10, 11, 12, 17, 18, 19, 20]
ADJ_C = [10, 11, 12, 13, 18, 19, 20, 21]
WEIGHTS = [0.60, 0.72, 0.84, 0.96, 1.04, 1.16, 1.28, 1.40]
RESOURCE_MARKERS = ("Failed to create uni stream", "CrossExecFilter beginSubgroup failed",
                    "Too many open files", "EMFILE", "stream exhaustion", "allocation failed",
                    "std::bad_alloc")


def _json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
        writer.writeheader()
        writer.writerows([{key: row.get(key) for key in fields} for row in rows])


def conditions() -> list[dict]:
    rows = []
    for ratio in (1.0, 0.8, 0.6):
        rows += [dict(family="G1", name=f"capacity_{ratio:g}", rep=rep, capacity_ratio=ratio,
                      group_ms=500, viewport=[f"tile_{i}" for i in A]) for rep in range(1, 6)]
    for size, selected in ((4, A[:4]), (8, A), (12, A + [20, 21, 22, 23])):
        rows += [dict(family="G1", name=f"set_size_{size}", rep=rep, capacity_ratio=0.8,
                      group_ms=500, viewport=[f"tile_{i}" for i in selected], confirmation=True)
                 for rep in range(1, 4)]
    # The confirmation is scheduled by the matrix only if G1 has an effect.
    for overlap, target in ((0, B0), (50, B50)):
        rows += [dict(family="G2", name=f"overlap_{overlap}", rep=rep, capacity_ratio=0.8,
                      group_ms=500, sequence=[A, target], switch_ms=[2000]) for rep in range(1, 4)]
    for hz in (2, 5, 10):
        interval = round(1000 / hz)
        rows += [dict(family="G2", name=f"frequency_{hz}hz", rep=rep, capacity_ratio=0.8,
                      group_ms=500, sequence=[A, B0, C, A, B0, C, A],
                      switch_ms=[2000 + interval * i for i in range(6)], frequency_hz=hz)
                 for rep in range(1, 4)]
    for name, group_ms, guard in (("native_1000", 1000, False), ("short_500", 500, False),
                                  ("short_250", 250, False), ("guard_1000", 1000, True),
                                  ("short_guard_500", 500, True)):
        rows += [dict(family="BASELINES", name=name, rep=rep, capacity_ratio=0.8,
                      group_ms=group_ms, sequence=[A, ADJ_B, ADJ_C, A], switch_ms=[2375, 4375, 6375],
                      guard=guard) for rep in range(1, 4)]
    return rows


def guard_set(viewport: set[int]) -> set[int]:
    # A 6x8 logical panorama with horizontal wrap; one horizontal neighbor
    # on either side of every visible tile. Fixed and deterministic.
    return {row * 8 + (col + delta) % 8 for tile in viewport
            for row, col in [divmod(tile, 8)] for delta in (-1, 1)} - viewport


def prepare(root: Path, condition: dict, *, offered_mbps: float = 8.0) -> Path:
    if condition["family"] not in {"G1", "G2", "BASELINES"}:
        raise ValueError("unknown GAP_VERIFY family")
    if offered_mbps <= 0:
        raise ValueError("offered_mbps must be positive")
    viewport_sets = [set(condition.get("viewport", []))] if condition["family"] == "G1" else [
        {f"tile_{i}" for i in group} for group in condition["sequence"]]
    if any(not group or (len(group) != 8 and not condition.get("confirmation")) or group - set(TRACKS)
           for group in viewport_sets):
        raise ValueError("invalid required viewport tiles")
    active = set().union(*viewport_sets)
    if condition.get("guard"):
        active |= {f"tile_{i}" for group in condition["sequence"] for i in guard_set(set(group))}
    run_id = "run_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]
    path = root / "GAP_VERIFY" / condition["family"] / run_id
    path.mkdir(parents=True)
    group_ms = condition["group_ms"]
    object_ms = 50
    groups = max(16, (max(condition.get("switch_ms", [0])) + 2500 + group_ms - 1) // group_ms)
    # Normalize deterministic heterogeneity over the active media Tracks.
    ordered = sorted(active, key=lambda name: int(name.split("_")[1]))
    weights = [WEIGHTS[int(name.split("_")[1]) % len(WEIGHTS)] for name in ordered]
    rates = [round(offered_mbps * 1_000_000 * weight / sum(weights)) for weight in weights]
    workload = SyntheticWorkload(tuple(ordered), tuple(ordered), tuple(rates),
                                 group_ms * 1_000_000, groups, group_ms // object_ms, "gap-verify-v1")
    anchor = time.monotonic_ns() + 15_000_000_000
    planned = [replace(item, logical_media_time_ns=item.logical_media_time_ns + item.object_id * object_ms * 1_000_000,
                       scheduled_publish_ts_ns=item.scheduled_publish_ts_ns + item.object_id * object_ms * 1_000_000)
               for item in plan_synthetic_objects(workload, run_id, anchor)]
    write_manifest(path / "manifest.jsonl", planned)
    config = dict(schema_version=1, family=condition["family"], condition=condition, run_id=run_id,
                  anchor_ns=anchor, group_ms=group_ms, groups=groups, object_ms=object_ms,
                  published_tracks=TRACKS, active_tracks=ordered, viewport_sets=[sorted(s) for s in viewport_sets],
                  offered_mbps=offered_mbps, capacity_mbps=round(offered_mbps * condition["capacity_ratio"], 6),
                  requested_draft=18, transport="raw_quic", alpn="moqt-18",
                  relay_commit="502b6b8f9ddbf4e61f5efe41e92a3d1df40df3a6",
                  relay=dict(publisher_address="10.253.1.1", subscriber_address="10.253.2.1",
                             port=4433, path="/moq-relay", verify_tls=False))
    _json(path / "config.json", config)
    _json(path / "capability_ledger.json", dict(
        requested_draft=18, expected_alpn="moqt-18", relay_commit=config["relay_commit"],
        relay_scheduler_instrumentation=False, controlled_network_verified=False,
        note="Planned capabilities only; negotiate and measure per run."))
    _json(path / "provenance.json", capture_provenance(
        root.parent, path / "config.json", path / "capability_ledger.json",
        {"backend": "moqt18", "draft": 18, "transport": "raw_quic"},
        {"implementation": "moqx", "commit": config["relay_commit"], "port": 4433},
        "GAP_VERIFY controlled native draft-18 stack"))
    return path


async def publisher(path: Path, config: dict, planned: list) -> dict:
    from aiomoqt.client import MOQTClient

    settings = P2AdapterSettings(config["relay"], f"gap-verify/{config['run_id']}", "gap-verify-v1",
                                 "subscriber_0", 20, 60, {}, {}, None, 5)
    events = EventRecorder(path / "publisher.events.jsonl")
    pub = LivePublisher.__new__(LivePublisher)
    pub.recorder, pub.clock_domain_id, pub.seed = events, "local-monotonic", "gap-verify-v1"
    by_track = defaultdict(list)
    for item in planned:
        by_track[item.track_id].append(item)
    async with MOQTClient(**settings.client_kwargs("publisher")).connect() as client:
        await client.client_session_init(timeout=20)
        probe = _probe_from_session(client, settings.relay_evidence("publisher"))
        if not probe.success:
            raise RuntimeError(probe.reason)
        tracks = [_P2PublishedTrack(client, settings.namespace, track, by_track[track], pub, publish_forward=1)
                  for track in TRACKS]
        for track in tracks:
            await track.publish()
        for track in tracks:
            if track.objects:
                track.start()
        await asyncio.wait_for(asyncio.gather(*(track.done.wait() for track in tracks if track.objects)), timeout=90)
        failures = [str(track.failure) for track in tracks if track.failure]
        if failures:
            raise RuntimeError(failures[0])
        marker = path / "subscriber_complete.marker"
        for _ in range(600):
            if marker.exists():
                break
            await asyncio.sleep(0.1)
        client.close()
    return dict(protocol_negotiation_publisher=probe.as_dict(), published_track_count=48,
                media_track_count=len(by_track), published_object_count=len(planned))


async def subscriber(path: Path, config: dict, planned: list) -> dict:
    from aiomoqt.client import MOQTClient
    from aiomoqt.types import FilterType
    from aiopquic.quic.configuration import QuicConfiguration

    settings = P2AdapterSettings(config["relay"], f"gap-verify/{config['run_id']}", "gap-verify-v1",
                                 "subscriber_0", 20, 60, {}, {}, None, 5)
    recorder = SubscriberRecorder("subscriber_0", EventRecorder(path / "subscriber.events.jsonl"), "local-monotonic")
    expected = {(item.track_id, item.group_id, item.object_id): item for item in planned}
    validation = P1ReceiveValidation(expected, "gap-verify-v1", recorder)
    updates = EventRecorder(path / "request_updates.events.jsonl")
    demanded = [set(group) for group in config["viewport_sets"]]
    active = config["active_tracks"]
    def priority_set(required: set[str]) -> set[str]:
        if not config["condition"].get("guard"):
            return required
        return required | {f"tile_{i}" for i in guard_set({int(track.split("_")[1]) for track in required})}
    first = priority_set(demanded[0])
    high = 0
    low = 255
    # Each Object uses a fresh subgroup stream. The aiopquic default advertises
    # only 512 uni streams, which exhausted during the 48-Track qualification.
    # Match the relay's 8192-stream default for this GAP_VERIFY subscriber.
    subscriber_kwargs = settings.client_kwargs("subscriber")
    subscriber_kwargs["configuration"] = QuicConfiguration(
        alpn_protocols=["moqt-18"], is_client=True,
        max_data=2**24, max_stream_data=2**24,
        max_datagram_frame_size=64 * 1024,
        max_streams_uni=8192,
        server_name=subscriber_kwargs["host"],
    )
    async with MOQTClient(**subscriber_kwargs).connect() as client:
        await client.client_session_init(timeout=20)
        probe = _probe_from_session(client, settings.relay_evidence("subscriber"))
        if not probe.success:
            raise RuntimeError(probe.reason)
        client.on_object_received = validation.on_object
        ids = {}
        for track in active:
            reply = await client.subscribe(namespace=settings.namespace, track_name=track,
                                           priority=high if track in first else low, forward=1,
                                           filter_type=FilterType.LATEST_OBJECT, wait_response=True)
            ids[track] = reply.request_id
        pending = {}
        async def receive_response(track, sent, transition):
            try:
                _, ts = await wait_for_update_response(client, sent, timeout_s=5)
                kind, detail = "request_ok", {}
            except Exception as exc:
                ts, kind, detail = time.monotonic_ns(), "request_error", {"reason": str(exc)}
            updates.append(Observation(kind, ts, "local-monotonic", config["run_id"],
                "native_REQUEST_UPDATE", track_id=track, correlation_id=f"update-{sent.request_id}",
                details={"transition": transition, "request_id": sent.request_id, **detail}))
            return kind
        for transition, switch_ms in enumerate(config["condition"].get("switch_ms", [])):
            target = config["anchor_ns"] + switch_ms * 1_000_000
            if target > time.monotonic_ns():
                await asyncio.sleep((target - time.monotonic_ns()) / 1e9)
            switch_ts = time.monotonic_ns()
            updates.append(Observation("demand_event", switch_ts, "local-monotonic", config["run_id"],
                "scripted_ground_truth", details={"transition": transition, "required_tracks": sorted(demanded[transition + 1])}))
            old_priority = priority_set(demanded[transition])
            new_priority = priority_set(demanded[transition + 1])
            changed = sorted(old_priority ^ new_priority)
            for track in changed:
                previous = pending.get(track)
                if previous and not previous.done():
                    updates.append(Observation("harness_update_suppressed", time.monotonic_ns(), "local-monotonic",
                        config["run_id"], "application_one_outstanding_per_track", track_id=track,
                        details={"transition": transition, "reason": "previous update awaiting ACK"}))
                    continue
                priority = high if track in new_priority else low
                sent = send_subscriber_priority_update(client, ids[track], priority)
                updates.append(Observation("request_update_sent", sent.sent_ts_ns, "local-monotonic",
                    config["run_id"], "native_REQUEST_UPDATE", track_id=track,
                    correlation_id=f"update-{sent.request_id}", details={"transition": transition,
                        "request_id": sent.request_id, "subscription_request_id": sent.subscription_request_id,
                        "old_priority": low if priority == high else high, "new_priority": priority}))
                pending[track] = asyncio.create_task(receive_response(track, sent, transition))
        if pending:
            await asyncio.gather(*pending.values())
        deadline = time.monotonic() + 45
        while len(validation.seen) < len(expected) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        client.close()
    return dict(protocol_negotiation_subscriber=probe.as_dict(), expected_objects=len(expected),
                received_objects=len(validation.seen), missing_objects=len(expected) - len(validation.seen),
                duplicate_objects=validation.duplicate, malformed_objects=validation.malformed,
                unexpected_objects=validation.unexpected,
                integrity_passed=len(validation.seen) == len(expected) and not any((validation.duplicate,
                    validation.malformed, validation.unexpected)))


def endpoint(path: Path, role: str) -> None:
    _json(path / f"clock_{role}.json", clock_sample())
    config = json.loads((path / "config.json").read_text())
    planned = list(read_manifest(path / "manifest.jsonl"))
    try:
        result = asyncio.run(publisher(path, config, planned) if role == "publisher" else subscriber(path, config, planned))
        _json(path / f"{role}_result.json", result)
        if role == "subscriber":
            (path / "subscriber_complete.marker").touch()
    except BaseException as exc:
        _json(path / f"{role}_failure.json", {"type": type(exc).__name__, "reason": str(exc)})
        raise


def _stats(values: list[float]) -> dict:
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, max(0, int((len(ordered) * .95 + .999999) - 1)))] if ordered else None
    return dict(n=len(values), median=statistics.median(values) if values else None,
                mean=statistics.mean(values) if values else None,
                stddev=statistics.stdev(values) if len(values) > 1 else None,
                min=min(values) if values else None, max=max(values) if values else None, p95=p95)


def clock_sample() -> dict:
    before = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    realtime = time.time_ns()
    after = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    return dict(source="python_CLOCK_MONOTONIC", monotonic_timestamp_ns=(before + after) // 2,
                realtime_timestamp_ns=realtime, uncertainty_ns=(after - before) // 2)


def clock_alignment(path: Path, relay_events: list[dict]) -> dict:
    samples = []
    for name in ("clock_runner_before", "clock_runner_after", "clock_publisher", "clock_subscriber"):
        source = path / f"{name}.json"
        if source.exists():
            sample = json.loads(source.read_text())
            sample["label"] = name
            samples.append(sample)
    for row in relay_events:
        if row.get("event_type") == "CLOCK_SAMPLE":
            mono = row.get("monotonic_timestamp_ns")
            real = row.get("realtime_timestamp_ns")
            if mono and real and str(mono).isdigit() and str(real).isdigit():
                samples.append(dict(label="relay", source="C++_CLOCK_MONOTONIC",
                                    monotonic_timestamp_ns=int(mono), realtime_timestamp_ns=int(real),
                                    uncertainty_ns=1_000_000))
    offsets = [item["realtime_timestamp_ns"] - item["monotonic_timestamp_ns"] for item in samples]
    labels = {item["label"] for item in samples}
    required = {"clock_runner_before", "clock_runner_after", "clock_publisher", "clock_subscriber", "relay"}
    spread = max(offsets) - min(offsets) if offsets else None
    aligned = required <= labels and spread is not None and spread <= 5_000_000
    result = dict(comparable=aligned, sources=samples, realtime_minus_monotonic_spread_ns=spread,
                  tolerance_ns=5_000_000, reason="same-host CLOCK_MONOTONIC offset check" if aligned
                  else "missing sample or realtime/monotonic offset spread exceeds 5 ms")
    _json(path / "clock_alignment.json", result)
    return result


def analyze(path: Path) -> dict:
    config = json.loads((path / "config.json").read_text())
    plan = list(read_manifest(path / "manifest.jsonl"))
    events = list(read_events(path / "subscriber.events.jsonl")) if (path / "subscriber.events.jsonl").exists() else []
    updates = list(read_events(path / "request_updates.events.jsonl")) if (path / "request_updates.events.jsonl").exists() else []
    relay_events_path = path / "relay_scheduler_events.csv"
    relay_events = list(csv.DictReader(relay_events_path.open())) if relay_events_path.exists() else []
    aligned = clock_alignment(path, relay_events)
    receives = [e for e in events if e["event_type"] == "completed"]
    received = defaultdict(list)
    for event in receives:
        received[(event["track_id"], event["group_id"])].append(event)
    planned = defaultdict(list)
    for item in plan:
        planned[(item.track_id, item.group_id)].append(item)
    track_rows = []
    for (track, group), items in sorted(planned.items()):
        rows = received[(track, group)]
        ids = {row["object_id"] for row in rows}
        complete = ids == {item.object_id for item in items}
        track_rows.append(dict(track_id=track, group_id=group, expected_objects=len(items), received_objects=len(ids),
            first_object_ns=min((row["observed_ts_ns"] for row in rows), default=None),
            last_object_ns=max((row["observed_ts_ns"] for row in rows), default=None),
            completion_ns=max((row["observed_ts_ns"] for row in rows), default=None) if complete else None,
            source_ns=min(item.scheduled_publish_ts_ns for item in items), complete=complete))
    _csv(path / "track_group_completion.csv", track_rows, list(track_rows[0]) if track_rows else ["track_id", "group_id"])
    demands = sorted((e for e in updates if e["event_type"] == "demand_event"), key=lambda e: e["observed_ts_ns"])
    viewport_rows = []
    for group in range(config["groups"]):
        group_start = config["anchor_ns"] + group * config["group_ms"] * 1_000_000
        index = sum(event["observed_ts_ns"] <= group_start for event in demands)
        required = set(config["viewport_sets"][index])
        rows = [row for row in track_rows if row["group_id"] == group and row["track_id"] in required]
        completions = [row["completion_ns"] for row in rows]
        full = len(rows) == len(required) and all(value is not None for value in completions)
        complete_ns = max(completions) if full else None
        deadline = group_start + config["group_ms"] * 1_000_000
        viewport_rows.append(dict(group_id=group, required_tracks=json.dumps(sorted(required)),
            required_count=len(required), complete=full, completion_ns=complete_ns,
            completion_latency_ms=(complete_ns - group_start) / 1e6 if full else None,
            deadline_ns=deadline, deadline_miss=not full or complete_ns > deadline,
            coverage_at_deadline=sum(row["completion_ns"] is not None and row["completion_ns"] <= deadline
                                     for row in rows) / len(required),
            skew_ms=(max(completions) - min(completions)) / 1e6 if full else None))
    _csv(path / "viewport_groups.csv", viewport_rows, list(viewport_rows[0]))
    g1 = dict(viewport_completion_latency_ms=_stats([r["completion_latency_ms"] for r in viewport_rows if r["complete"]]),
              viewport_deadline_miss_ratio=sum(r["deadline_miss"] for r in viewport_rows) / len(viewport_rows),
              cross_track_skew_ms=_stats([r["skew_ms"] for r in viewport_rows if r["complete"]]),
              viewport_coverage_at_deadline=_stats([r["coverage_at_deadline"] for r in viewport_rows]),
              complete_groups=sum(r["complete"] for r in viewport_rows), total_groups=len(viewport_rows))
    duration_s = config["groups"] * config["group_ms"] / 1000
    by_track_bytes = {track: sum((row.get("payload_bytes") or 0) for row in receives if row["track_id"] == track)
                      for track in config["active_tracks"]}
    g1["aggregate_goodput_mbps"] = sum(by_track_bytes.values()) * 8 / duration_s / 1e6
    g1["weakest_track_goodput_mbps"] = min(by_track_bytes.values()) * 8 / duration_s / 1e6 if by_track_bytes else None
    sent = {(e["details"]["transition"], e["track_id"]): e for e in updates if e["event_type"] == "request_update_sent"}
    ack = {(e["details"]["transition"], e["track_id"]): e for e in updates if e["event_type"] == "request_ok"}
    outstanding_events = [(event["observed_ts_ns"], 1) for event in sent.values()] + [
        (event["observed_ts_ns"], -1) for event in updates if event["event_type"] in {"request_ok", "request_error"}]
    outstanding = peak_outstanding = 0
    for _, delta in sorted(outstanding_events):
        outstanding += delta
        peak_outstanding = max(peak_outstanding, outstanding)
    per_update = []
    for (transition, track), event in sorted(sent.items()):
        reply = ack.get((transition, track))
        switch = demands[transition]["observed_ts_ns"]
        new = event["details"]["new_priority"]
        # A receiver event is only a proxy. No scheduler effect is inferred.
        first_rx = min((e["observed_ts_ns"] for e in receives if e["track_id"] == track
                        and e["observed_ts_ns"] >= switch), default=None)
        next_switch = demands[transition + 1]["observed_ts_ns"] if transition + 1 < len(demands) else None
        old_delivery = [e for e in receives if e["track_id"] == track and
                        (next_switch is None or e["observed_ts_ns"] < next_switch)] if new == 255 else []
        sent_ns = event["observed_ts_ns"]
        ack_ns = reply["observed_ts_ns"] if reply else None
        request_id = str(event["details"]["request_id"])
        relevant = [row for row in relay_events if row.get("track_id") == track and row.get("request_id") == request_id]
        def relay_ts(kind: str) -> int | None:
            values = [int(row["monotonic_timestamp_ns"]) for row in relevant
                      if row.get("event_type") == kind and (row.get("monotonic_timestamp_ns") or "").isdigit()]
            return min(values) if values else None
        received_ns = relay_ts("UPDATE_RECEIVED")
        applied_ns = relay_ts("UPDATE_STATE_APPLIED")
        relay_ok_ns = relay_ts("REQUEST_OK_SENT")
        selected_ns = relay_ts("FIRST_SCHEDULER_DECISION_NEW_STATE")
        priority_confirmed = all(any(row.get("event_type") == kind and row.get("new_priority") == str(new)
                                      for row in relevant)
                                 for kind in ("UPDATE_STATE_APPLIED", "FIRST_SCHEDULER_DECISION_NEW_STATE"))
        per_update.append(dict(transition=transition, track_id=track, new_priority=new,
            send_ns=sent_ns, ack_ns=ack_ns,
            control_ms=(reply["observed_ts_ns"] - event["observed_ts_ns"]) / 1e6 if reply else None,
            relay_received_ns=received_ns, relay_apply_ns=applied_ns, relay_ok_ns=relay_ok_ns,
            scheduler_effect_ns=selected_ns,
            relay_priority_confirmed=priority_confirmed,
            relay_receive_ms=(received_ns - sent_ns) / 1e6 if received_ns and aligned["comparable"] else None,
            relay_apply_ms=(applied_ns - sent_ns) / 1e6 if applied_ns and aligned["comparable"] else None,
            scheduler_effect_ms=(selected_ns - sent_ns) / 1e6 if selected_ns and aligned["comparable"] else None,
            receiver_effect_ms=None,
            first_receiver_object_ms=(first_rx - event["observed_ts_ns"]) / 1e6 if first_rx else None,
            old_viewport_received_bytes_after_update=sum((e.get("payload_bytes") or 0)
                for e in old_delivery if e["observed_ts_ns"] > sent_ns)))
    _csv(path / "per_track_updates.csv", per_update, ["transition", "track_id", "new_priority", "send_ns",
        "ack_ns", "control_ms", "relay_received_ns", "relay_apply_ns", "relay_ok_ns",
        "scheduler_effect_ns", "relay_priority_confirmed", "relay_receive_ms",
        "relay_apply_ms", "scheduler_effect_ms", "receiver_effect_ms", "first_receiver_object_ms",
        "old_viewport_received_bytes_after_update"])
    def priority_set(required: set[str]) -> set[str]:
        if not config["condition"].get("guard"):
            return required
        return required | {f"tile_{i}" for i in guard_set({int(track.split("_")[1]) for track in required})}
    transitions = []
    for index, demand in enumerate(demands):
        ts = demand["observed_ts_ns"]
        old = set(config["viewport_sets"][index])
        new = set(config["viewport_sets"][index + 1])
        expected_changed = len(priority_set(old) ^ priority_set(new))
        leaving = old - new
        next_switch = demands[index + 1]["observed_ts_ns"] if index + 1 < len(demands) else None
        old_rows = [row for row in receives if row["track_id"] in leaving and
                    (next_switch is None or row["observed_ts_ns"] < next_switch)]
        all_acks = [row["ack_ns"] for row in per_update if row["transition"] == index and row["ack_ns"]]
        update_rows = [row for row in per_update if row["transition"] == index]
        old_priority = {track: event["details"].get("old_priority")
                        for (transition, track), event in sent.items() if transition == index}
        old_selections = [row for row in relay_events if row.get("event_type") == "SCHEDULER_SELECT"
            and row.get("track_id") in old_priority and row.get("new_priority") == str(old_priority[row["track_id"]])
            and (row.get("monotonic_timestamp_ns") or "").isdigit()
            and (next_switch is None or int(row["monotonic_timestamp_ns"]) < next_switch)]
        def old_state_bytes_after(threshold: int | None) -> int | None:
            if threshold is None or not aligned["comparable"]:
                return None
            return sum(int(row.get("payload_bytes") or 0) for row in old_selections
                       if int(row["monotonic_timestamp_ns"]) > threshold)
        relay_receipts = [row["relay_received_ns"] for row in update_rows if row["relay_received_ns"]]
        scheduler_effects = [row["scheduler_effect_ns"] for row in update_rows if row["scheduler_effect_ns"]]
        first_new = min((row["observed_ts_ns"] for row in receives if row["track_id"] in new and
                         row["observed_ts_ns"] >= ts), default=None)
        complete = min((row for row in viewport_rows if row["complete"] and
                        row["completion_ns"] >= ts and set(json.loads(row["required_tracks"])) == new),
                       key=lambda row: row["completion_ns"], default=None)
        transitions.append(dict(transition=index, switch_ns=ts, changed_tracks=expected_changed,
            sent_tracks=len(update_rows),
            first_send_ns=min((row["send_ns"] for row in per_update if row["transition"] == index), default=None),
            last_send_ns=max((row["send_ns"] for row in per_update if row["transition"] == index), default=None),
            update_send_spread_ms=(max(row["send_ns"] for row in update_rows) - min(row["send_ns"] for row in update_rows)) / 1e6 if update_rows else None,
            relay_apply_spread_ms=(max(row["relay_apply_ns"] for row in update_rows) - min(row["relay_apply_ns"] for row in update_rows)) / 1e6 if update_rows and all(row["relay_apply_ns"] for row in update_rows) else None,
            scheduler_effect_spread_ms=(max(scheduler_effects) - min(scheduler_effects)) / 1e6 if len(scheduler_effects) == expected_changed and scheduler_effects else None,
            first_relay_update_received_ns=min(relay_receipts) if relay_receipts else None,
            last_relay_update_received_ns=max(relay_receipts) if relay_receipts else None,
            first_ack_ns=min(all_acks) if all_acks else None, last_ack_ns=max(all_acks) if all_acks else None,
            first_scheduler_effect_ns=min(scheduler_effects) if scheduler_effects else None,
            last_scheduler_effect_ns=max(scheduler_effects) if scheduler_effects else None,
            first_receiver_new_object_ns=first_new,
            first_complete_new_group_ns=complete["completion_ns"] if complete else None,
            transition_latency_ms=(complete["completion_ns"] - ts) / 1e6 if complete else None,
            old_state_objects_after_switch=None,
            old_state_bytes_after_switch=old_state_bytes_after(ts),
            old_viewport_bytes_after_switch=sum(row.get("payload_bytes") or 0 for row in old_rows if row["observed_ts_ns"] > ts),
            old_state_objects_after_all_acks=None,
            old_state_bytes_after_all_acks=old_state_bytes_after(max(all_acks))
                if len(all_acks) == expected_changed and all_acks else None,
            old_viewport_bytes_after_all_acks=sum(row.get("payload_bytes") or 0 for row in old_rows
                                                  if row["observed_ts_ns"] > max(all_acks))
                                                  if len(all_acks) == expected_changed and all_acks else None,
            mixed_epoch_window_ms=(max(scheduler_effects) - min(scheduler_effects)) / 1e6
                if len(scheduler_effects) == expected_changed and scheduler_effects else None,
            old_state_objects_after_last_scheduler_effect=None,
            old_state_bytes_after_last_scheduler_effect=old_state_bytes_after(max(scheduler_effects))
                if len(scheduler_effects) == expected_changed and scheduler_effects else None,
            stale_bytes=sum((row.get("payload_bytes") or 0) for row in old_rows
                if row["observed_ts_ns"] > ts and row["observed_ts_ns"] >
                config["anchor_ns"] + (row["group_id"] + 1) * config["group_ms"] * 1_000_000),
            old_viewport_bytes_after_scheduler_effect=sum(row.get("payload_bytes") or 0 for row in old_rows
                if scheduler_effects and len(scheduler_effects) == expected_changed
                and row["observed_ts_ns"] > max(scheduler_effects))
                if len(scheduler_effects) == expected_changed and scheduler_effects else None))
    _csv(path / "transitions.csv", transitions, ["transition", "switch_ns", "changed_tracks", "sent_tracks", "first_send_ns",
        "update_send_spread_ms", "relay_apply_spread_ms", "scheduler_effect_spread_ms",
        "last_send_ns", "first_relay_update_received_ns", "last_relay_update_received_ns",
        "first_ack_ns", "last_ack_ns", "first_scheduler_effect_ns", "last_scheduler_effect_ns", "first_receiver_new_object_ns",
        "first_complete_new_group_ns", "transition_latency_ms", "old_state_objects_after_switch",
        "old_state_bytes_after_switch", "old_viewport_bytes_after_switch", "old_state_objects_after_all_acks",
        "old_state_bytes_after_all_acks", "old_viewport_bytes_after_all_acks",
        "mixed_epoch_window_ms", "old_state_objects_after_last_scheduler_effect",
        "old_state_bytes_after_last_scheduler_effect", "stale_bytes",
        "old_viewport_bytes_after_scheduler_effect"])
    timeline = []
    def timeline_event(index: int, track: str, kind: str, ts: int | None, source: str) -> None:
        if ts is not None:
            timeline.append(dict(transition=index, track_id=track, event_type=kind,
                                 monotonic_timestamp_ns=ts, source=source,
                                 cross_process_comparable=aligned["comparable"]))
    for index, demand in enumerate(demands):
        timeline_event(index, "", "DEMAND_SWITCH", demand["observed_ts_ns"], "subscriber")
    for row in per_update:
        index, track = row["transition"], row["track_id"]
        for kind, field, source in (
            ("REQUEST_UPDATE_SENT", "send_ns", "subscriber"),
            ("UPDATE_RECEIVED", "relay_received_ns", "relay"),
            ("UPDATE_STATE_APPLIED", "relay_apply_ns", "relay"),
            ("REQUEST_OK_SENT", "relay_ok_ns", "relay"),
            ("REQUEST_OK_CLIENT", "ack_ns", "subscriber"),
            ("FIRST_SCHEDULER_DECISION_NEW_STATE", "scheduler_effect_ns", "relay")):
            timeline_event(index, track, kind, row[field], source)
    for row in transitions:
        timeline_event(row["transition"], "", "FIRST_NEW_VIEWPORT_RECEIVE",
                       row["first_receiver_new_object_ns"], "subscriber")
        timeline_event(row["transition"], "", "FIRST_COMPLETE_NEW_VIEWPORT_GROUP",
                       row["first_complete_new_group_ns"], "subscriber")
    timeline.sort(key=lambda row: row["monotonic_timestamp_ns"])
    _csv(path / "transition_timeline.csv", timeline,
         ["transition", "track_id", "event_type", "monotonic_timestamp_ns", "source", "cross_process_comparable"])
    relay_log = (path / "relay.log").read_text(errors="replace") if (path / "relay.log").exists() else ""
    process_logs = relay_log + "\n" + "\n".join(
        (path / f"{role}.stdout.log").read_text(errors="replace")
        for role in ("publisher", "subscriber") if (path / f"{role}.stdout.log").exists())
    resource_errors = [marker for marker in RESOURCE_MARKERS if marker in process_logs]
    endpoint_results = {}
    for role in ("publisher", "subscriber"):
        source = path / f"{role}_result.json"
        endpoint_results[role] = json.loads(source.read_text()) if source.exists() else None
        if endpoint_results[role]:
            _json(path / f"protocol_negotiation_{role}.json",
                  endpoint_results[role].get(f"protocol_negotiation_{role}"))
    monitor = list(csv.DictReader((path / "monitor.csv").open())) if (path / "monitor.csv").exists() else []
    monitor_ok = (bool(monitor) and all(row.get("relay_alive") == "1" for row in monitor)
                  and any(row.get("publisher_alive") == "1" for row in monitor)
                  and any(row.get("subscriber_alive") == "1" for row in monitor))
    relay_cpu_saturated = sum(float(row.get("relay_cpu_percent") or 0) >= 95 for row in monitor) >= 3
    if relay_cpu_saturated:
        resource_errors.append("relay CPU >=95% in at least three monitor samples")
    negotiated = all(endpoint_results.get(role) and endpoint_results[role].get(f"protocol_negotiation_{role}", {}).get("success")
                     for role in ("publisher", "subscriber"))
    # G2 requires actual relay scheduler instrumentation. Receiver arrivals do
    # not establish when the relay applied or selected a new priority.
    required_relay_types = {"OBJECT_SUBMITTED_TO_TRANSPORT"} if config["family"] == "G1" else {
        "UPDATE_RECEIVED", "UPDATE_STATE_APPLIED", "REQUEST_OK_SENT",
        "OBJECT_SUBMITTED_TO_TRANSPORT"}
    if config["family"] == "G2":
        required_relay_types.update({"SCHEDULER_SELECT", "STREAM_BIND", "STREAM_PRIORITY_SET"})
        if not config["condition"].get("frequency_hz"):
            required_relay_types.add("FIRST_SCHEDULER_DECISION_NEW_STATE")
    instrumentation_ok = required_relay_types <= {row.get("event_type") for row in relay_events}
    instrumentation_ok = instrumentation_ok and sum(row.get("event_type") == "OBJECT_SUBMITTED_TO_TRANSPORT"
                                                  for row in relay_events) >= len(plan)
    if config["family"] != "G1":
        instrumentation_ok = instrumentation_ok and bool(per_update) and all(
            row["relay_received_ns"] and row["relay_apply_ns"] and row["relay_ok_ns"] and
            row["relay_received_ns"] <= row["relay_apply_ns"] <= row["relay_ok_ns"] and
            (config["family"] != "G2" or config["condition"].get("frequency_hz") or
             (row["scheduler_effect_ns"] and row["relay_priority_confirmed"]))
            for row in per_update)
    intended_updates = sum(len(priority_set(set(config["viewport_sets"][i])) ^
                               priority_set(set(config["viewport_sets"][i + 1])))
                           for i in range(len(demands)))
    suppressed_updates = sum(e["event_type"] in {"harness_update_suppressed", "update_overlap_rejected"}
                             for e in updates)
    updates_complete = (len(ack) == len(sent) and
        (len(sent) + suppressed_updates == intended_updates if config["condition"].get("frequency_hz")
         else len(sent) == intended_updates and suppressed_updates == 0) and
        not any(e["event_type"] == "request_error" for e in updates))
    artifacts_complete = all((path / name).exists() for name in (
        "provenance.json", "relay.log", "monitor.csv", "monitor.jsonl",
        "relay_instrumentation_provenance.json", "qdisc_effective.json", "qdisc_after.json",
        "network_publisher_before.json", "network_publisher_after.json",
        "network_relay_sub_before.json", "network_relay_sub_after.json"))
    valid = bool(negotiated and endpoint_results["subscriber"]["integrity_passed"] and monitor_ok and aligned["comparable"] and
                 not resource_errors and (not config["condition"].get("switch_ms") or
                 len(demands) == len(config["condition"]["switch_ms"])) and instrumentation_ok and
                 updates_complete and artifacts_complete)
    def required_at(ts: int) -> set[str]:
        index = sum(event["observed_ts_ns"] <= ts for event in demands)
        return set(config["viewport_sets"][index])
    useful_bytes = sum((row.get("payload_bytes") or 0) for row in receives
                       if row["track_id"] in required_at(row["observed_ts_ns"]))
    non_required_bytes = sum((row.get("payload_bytes") or 0) for row in receives
                             if row["track_id"] not in required_at(row["observed_ts_ns"]))
    def is_guard(row: dict) -> bool:
        required = required_at(row["observed_ts_ns"])
        guard = guard_set({int(track.split("_")[1]) for track in required})
        return row["track_id"] in {f"tile_{tile}" for tile in guard}
    guard_rows = [row for row in receives if config["condition"].get("guard") and is_guard(row)]
    guard_bytes = sum(row.get("payload_bytes") or 0 for row in guard_rows)
    def used_after_switch(row: dict) -> bool:
        ts = row["observed_ts_ns"]
        group = row["group_id"]
        start = config["anchor_ns"] + group * config["group_ms"] * 1_000_000
        end = start + config["group_ms"] * 1_000_000
        return any(ts < event["observed_ts_ns"] < end and start <= event["observed_ts_ns"]
                   and row["track_id"] in config["viewport_sets"][index + 1]
                   for index, event in enumerate(demands))
    used_guard_bytes = sum(row.get("payload_bytes") or 0 for row in guard_rows if used_after_switch(row))
    delivered_bytes = useful_bytes + non_required_bytes
    def monitor_stats(role: str) -> dict:
        cpu = [float(row.get(f"{role}_cpu_percent") or 0) for row in monitor
               if row.get(f"{role}_alive") == "1"]
        rss = [int(row.get(f"{role}_rss_bytes") or 0) for row in monitor
               if row.get(f"{role}_alive") == "1"]
        return dict(cpu_percent=_stats(cpu), rss_bytes=_stats(rss))
    wire_samples = [int(row.get("relay_sub_tx_bytes") or 0) for row in monitor]
    wire_elapsed_s = ((int(monitor[-1]["monotonic_timestamp_ns"]) -
                       int(monitor[0]["monotonic_timestamp_ns"])) / 1e9) if len(monitor) > 1 else 0
    wire_mbps = ((wire_samples[-1] - wire_samples[0]) * 8 / wire_elapsed_s / 1e6
                 if wire_elapsed_s > 0 else None)
    unresolved = []
    overlapping_update_count = 0
    max_concurrent_unresolved_epochs = 0
    for row in transitions:
        now = row["switch_ns"]
        unresolved = [end for end in unresolved if end is None or end > now]
        if unresolved:
            overlapping_update_count += 1
        end = row["last_scheduler_effect_ns"] if row["changed_tracks"] == row["sent_tracks"] and all(
            item["scheduler_effect_ns"] for item in per_update if item["transition"] == row["transition"]) else None
        unresolved.append(end)
        max_concurrent_unresolved_epochs = max(max_concurrent_unresolved_epochs, len(unresolved))
    summary = dict(run_id=config["run_id"], family=config["family"], condition=config["condition"],
                   status="VALID" if valid else "INVALID", valid=valid, g1=g1, transitions=transitions,
                   control_ms=_stats([row["control_ms"] for row in per_update if row["control_ms"] is not None]),
                   relay_receive_ms=_stats([row["relay_receive_ms"] for row in per_update if row["relay_receive_ms"] is not None]),
                   relay_apply_ms=_stats([row["relay_apply_ms"] for row in per_update if row["relay_apply_ms"] is not None]),
                   scheduler_effect_ms=_stats([row["scheduler_effect_ms"] for row in per_update if row["scheduler_effect_ms"] is not None]),
                   scheduler_effect_censored_updates=sum(
                       row["scheduler_effect_ns"] is None for row in per_update),
                   receiver_effect_ms=None,
                   old_state_object_count_status="unsupported: JIT scheduler byte ranges lack Object boundaries",
                   useful_required_bytes=useful_bytes, non_required_bytes=non_required_bytes,
                   received_object_count=len(receives), control_update_count=len(sent),
                   relay_subgroup_stream_count=len({(row.get("transport_id"), row.get("stream_id"))
                       for row in relay_events if row.get("event_type") == "STREAM_BIND"}),
                   guard_bytes=guard_bytes, guard_bytes_potentially_used_after_switch=used_guard_bytes,
                   guard_bytes_never_used=guard_bytes - used_guard_bytes,
                   overfetch_ratio=non_required_bytes / delivered_bytes if delivered_bytes else None,
                   instrumentation_available=instrumentation_ok,
                   clock_alignment=aligned,
                   intended_updates=intended_updates, sent_updates=len(sent), acked_updates=len(ack),
                   harness_suppressed_updates=suppressed_updates,
                   frequency_delivery_mode=("harness_gated" if suppressed_updates else "all_updates_sent")
                       if config["condition"].get("frequency_hz") else None,
                   peak_outstanding_updates=peak_outstanding,
                   update_overlap_rejected=0,
                   failed_updates=sum(e["event_type"] == "request_error" for e in updates),
                   overlapping_update_count=overlapping_update_count,
                   max_concurrent_unresolved_epochs=max_concurrent_unresolved_epochs,
                   artifacts_complete=artifacts_complete,
                   resource_errors=resource_errors, monitor_samples=len(monitor),
                   monitor_peak_relay_cpu_percent=max((float(row.get("relay_cpu_percent") or 0) for row in monitor), default=None),
                   monitor_peak_relay_rss_bytes=max((int(row.get("relay_rss_bytes") or 0) for row in monitor), default=None),
                   resource_health={role: monitor_stats(role) for role in ("relay", "publisher", "subscriber")},
                   wire_throughput_mbps=wire_mbps,
                   protocol_negotiation={role: endpoint_results[role].get(f"protocol_negotiation_{role}")
                                         if endpoint_results[role] else None for role in endpoint_results})
    _json(path / "summary.json", summary)
    return summary


def aggregate(root: Path) -> None:
    base = root / "GAP_VERIFY"
    base.mkdir(parents=True, exist_ok=True)
    summaries = {}
    attempts = []
    for source in base.glob("*/run_*/summary.json"):
        try:
            record = json.loads(source.read_text())
            key = (record["family"], record["condition"]["name"], record["condition"]["rep"])
            attempts.append(dict(family=key[0], condition=key[1], repetition=key[2],
                                 run_id=record["run_id"], status=record["status"], source=str(source)))
            if key not in summaries or record["run_id"] > summaries[key]["run_id"]:
                summaries[key] = record
        except (ValueError, KeyError):
            continue
    rows = []
    for condition in conditions():
        key = (condition["family"], condition["name"], condition["rep"])
        record = summaries.get(key)
        g1 = record.get("g1", {}) if record else {}
        rows.append(dict(family=key[0], condition=key[1], repetition=key[2],
            status=record["status"] if record else "NOT_RUN", run_id=record["run_id"] if record else None,
            capacity_ratio=condition["capacity_ratio"], group_duration_ms=condition["group_ms"],
            required_tracks=len(condition.get("viewport", condition.get("sequence", [[]])[0])),
            viewport_completion_latency_median_ms=g1.get("viewport_completion_latency_ms", {}).get("median"),
            viewport_deadline_miss_ratio=g1.get("viewport_deadline_miss_ratio"),
            cross_track_skew_median_ms=g1.get("cross_track_skew_ms", {}).get("median"),
            control_ack_median_ms=record.get("control_ms", {}).get("median") if record else None,
            relay_receive_median_ms=record.get("relay_receive_ms", {}).get("median") if record else None,
            relay_apply_median_ms=record.get("relay_apply_ms", {}).get("median") if record else None,
            scheduler_effect_median_ms=record.get("scheduler_effect_ms", {}).get("median") if record else None,
            mixed_epoch_window_ms=statistics.median([t["mixed_epoch_window_ms"] for t in record["transitions"]
                if t["mixed_epoch_window_ms"] is not None]) if record and any(
                t["mixed_epoch_window_ms"] is not None for t in record["transitions"]) else None,
            old_viewport_bytes_after_switch=sum(t["old_viewport_bytes_after_switch"] for t in record["transitions"])
                if record else None,
            relay_peak_cpu_percent=record.get("resource_health", {}).get("relay", {}).get("cpu_percent", {}).get("max") if record else None,
            relay_median_cpu_percent=record.get("resource_health", {}).get("relay", {}).get("cpu_percent", {}).get("median") if record else None,
            relay_peak_rss_bytes=record.get("resource_health", {}).get("relay", {}).get("rss_bytes", {}).get("max") if record else None,
            publisher_peak_cpu_percent=record.get("resource_health", {}).get("publisher", {}).get("cpu_percent", {}).get("max") if record else None,
            publisher_peak_rss_bytes=record.get("resource_health", {}).get("publisher", {}).get("rss_bytes", {}).get("max") if record else None,
            subscriber_peak_cpu_percent=record.get("resource_health", {}).get("subscriber", {}).get("cpu_percent", {}).get("max") if record else None,
            subscriber_peak_rss_bytes=record.get("resource_health", {}).get("subscriber", {}).get("rss_bytes", {}).get("max") if record else None,
            wire_throughput_mbps=record.get("wire_throughput_mbps") if record else None,
            overfetch_ratio=record.get("overfetch_ratio") if record else None))
    fields = list(rows[0])
    _csv(base / "gap_verify_summary.csv", rows, fields)
    condition_stats = []
    for family, name in sorted({(row["family"], row["condition"]) for row in rows}):
        valid_rows = [row for row in rows if row["family"] == family and row["condition"] == name
                      and row["status"] == "VALID"]
        condition_stats.append(dict(family=family, condition=name, valid_repetitions=len(valid_rows),
            viewport_completion_latency_median_ms=_stats([row["viewport_completion_latency_median_ms"]
                for row in valid_rows if row["viewport_completion_latency_median_ms"] is not None]),
            viewport_deadline_miss_ratio=_stats([row["viewport_deadline_miss_ratio"]
                for row in valid_rows if row["viewport_deadline_miss_ratio"] is not None]),
            cross_track_skew_median_ms=_stats([row["cross_track_skew_median_ms"]
                for row in valid_rows if row["cross_track_skew_median_ms"] is not None]),
            relay_peak_cpu_percent=_stats([row["relay_peak_cpu_percent"] for row in valid_rows
                if row["relay_peak_cpu_percent"] is not None]),
            relay_peak_rss_bytes=_stats([row["relay_peak_rss_bytes"] for row in valid_rows
                if row["relay_peak_rss_bytes"] is not None]),
            wire_throughput_mbps=_stats([row["wire_throughput_mbps"] for row in valid_rows
                if row["wire_throughput_mbps"] is not None])))
    _json(base / "gap_verify_summary.json", dict(schema_version=1, runs=rows,
        attempts=sorted(attempts, key=lambda row: row["run_id"]),
        condition_statistics=condition_stats,
        valid_runs=sum(row["status"] == "VALID" for row in rows),
        classifications=dict(G1=None, G2_CONTROL_DATA_SEPARATION_OBSERVED=None,
                             G2_MULTI_TRACK_NONATOMICITY_OBSERVED=None,
                             G2_APPLICATION_IMPACT_OBSERVED=None),
        evidence_note="Null means unmeasured; NOT_RUN is never evidence of absence."))


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    prep.add_argument("--root", type=Path, required=True)
    prep.add_argument("--family", required=True)
    prep.add_argument("--name", required=True)
    prep.add_argument("--rep", type=int, required=True)
    prep.add_argument("--offered-mbps", type=float, default=8)
    ep = sub.add_parser("endpoint")
    ep.add_argument("--run-dir", type=Path, required=True)
    ep.add_argument("--role", choices=("publisher", "subscriber"), required=True)
    final = sub.add_parser("finalize")
    final.add_argument("--run-dir", type=Path, required=True)
    agg = sub.add_parser("aggregate")
    agg.add_argument("--root", type=Path, required=True)
    sub.add_parser("clock-sample")
    args = parser.parse_args()
    if args.command == "prepare":
        condition = next((row for row in conditions() if (row["family"], row["name"], row["rep"]) ==
                          (args.family, args.name, args.rep)), None)
        if condition is None:
            parser.error("condition not found")
        print(prepare(args.root, condition, offered_mbps=args.offered_mbps))
    elif args.command == "endpoint":
        endpoint(args.run_dir, args.role)
    elif args.command == "aggregate":
        aggregate(args.root)
    elif args.command == "clock-sample":
        print(json.dumps(clock_sample()))
    else:
        print(json.dumps(analyze(args.run_dir)))


if __name__ == "__main__":
    main()
