# SPDX-License-Identifier: GPL-3.0-or-later
"""Measure two successive handovers by consumer ingress and attachment window."""

import csv
import hashlib
from statistics import mean

from mobility_tables import matched_cells
from observations import tagged
from statistics_core import key

INGRESS = ("R4", "R3", "R6", "R1")
CONSUMER_NODES = (6, 8, 9, 10)


def two_router_cycle(routes):
    hops = [set(cell.rstrip("|").split("|")) for cell in routes]
    return any(
        str(b + 1) in hops[a] and str(a + 1) in hops[b] for a in range(6) for b in range(a + 1, 6)
    )


def observe(stdout, stderr, p):
    times, issues, arrivals, replies, snapshots = {}, {}, {}, {}, []
    producer_packets = [0] * len(INGRESS)
    stride = 100000  # Original four-consumer event format.
    for row in csv.reader(stdout.splitlines()):
        if not row:
            continue
        kind, tick, value = row[0], int(row[1]), row[2]
        if kind == "S":
            stride = int(value)
            if issues or stride <= 0:
                raise ValueError("Invalid request sequence stride")
        elif kind in ("B", "C"):
            if kind in times or value != {"B": "6", "C": "2"}[kind]:
                raise ValueError("Invalid reattachment marker")
            times[kind] = tick
        elif kind == "F" and len(row) == 8:
            snapshots.append((tick, row[2:]))
        elif kind == "I":
            seq = int(value)
            if not 0 <= seq // stride < len(INGRESS):
                raise ValueError("Sequence outside the four configured ingress ranges")
            issues.setdefault(seq, tick)
        elif kind in ("P", "D"):
            seq = int(value)
            if not 0 <= seq // stride < len(INGRESS):
                raise ValueError("Endpoint sequence outside the configured ingress ranges")
            if kind == "P":
                producer_packets[seq // stride] += 1
            (arrivals if kind == "P" else replies).setdefault(seq, tick)
        else:
            raise ValueError("Unknown ingress event: " + kind)
    t1, t2 = times["B"], times["C"]
    if (
        t2 - t1 != p["second_move_gap_ms"] * 1000000
        or not replies.keys() <= arrivals.keys() <= issues.keys()
    ):
        raise ValueError("Invalid event log or reattachment times")
    if any(t < issues[s] for s, t in arrivals.items()) or any(
        t < arrivals[s] for s, t in replies.items()
    ):
        raise ValueError("Inconsistent application timestamps")
    tags = tagged(stderr)
    consumers = tags["RUN_LOSS"]
    producers = tags["OVERLAP_PRODUCER"]
    if len(consumers) != len(INGRESS):
        raise ValueError("Missing consumer totals for the four ingresses")
    if producers or any("node" in v for v in consumers):
        by_node = {int(v["node"]): v for v in consumers if "node" in v}
        by_ingress = {v["ingress"]: int(v["responses"]) for v in producers}
        if set(by_node) != set(CONSUMER_NODES) or len(producers) != len(INGRESS) or set(by_ingress) != set(INGRESS):
            raise ValueError("Missing or duplicate terminal endpoint counters")
        consumers = [by_node[n] for n in CONSUMER_NODES]
        if producer_packets != [by_ingress[n] for n in INGRESS]:
            raise ValueError("Producer receipt events disagree with generated Data counts by ingress")
    # Historical RUN_LOSS lines follow ApplicationContainer::Stop installation order.
    for i, terminal in enumerate(consumers):
        sent = int(terminal["unique_sent"])
        satisfied = sent - int(terminal["never_satisfied_total"])
        if (sent != sum(seq // stride == i for seq in issues) or
                satisfied != sum(seq // stride == i for seq in replies)):
            raise ValueError("Issue or Data events disagree with consumer totals at " + INGRESS[i])
    end = t2 + round(1e9 * p["observation_window_s"])
    windows = {}
    for window, low, high in (("W1", t1, t2), ("W2", t2, end)):
        for i, node in enumerate(INGRESS):
            cohort = [s for s, t in issues.items() if s // stride == i and low <= t < high]
            hits = [arrivals[s] for s in cohort if s in arrivals and low <= arrivals[s] < high]
            windows[window + "_" + node] = dict(
                issued=len(cohort), arrived=len(hits), latency_ns=min(hits) - low if hits else None
            )
    result = dict(t1_ns=t1, t2_ns=t2, windows=windows,
                  endpoint_evidence="producer_and_consumer_counts" if producers else "consumer_counts")
    if p["system"] == "statim":
        fields = {
            v["node"]: v for v in tags["OVERLAP_CONTROL"] + tags["STATIM_COUNTERS"] if "staleAck" in v
        }
        step = 10_000_000
        # W2 is half open. A final sample exactly at its end is also emitted by some runs.
        if (
            set(fields) != {"R1", "R2", "R3", "R4", "R5", "R6"}
            or not snapshots
            or snapshots[0][0] != t1 - step
            or not end - step <= snapshots[-1][0] <= end
            or any(b[0] - a[0] != step for a, b in zip(snapshots, snapshots[1:]))
        ):
            raise ValueError("Missing control counters or incomplete 10 ms route snapshot grid")
        first = next((tick for tick, ports in snapshots if t2 <= tick < end and ports[1] == "P|"), None)
        result["forwarding"] = dict(
            r1_stale_confirmations=int(fields["R1"]["staleAck"]),
            r2_superseded_writes=int(fields["R2"]["staleFlow"]),
            r2_first_producer_face_ms=(first - t2) / 1e6 if first is not None else None,
            two_router_cycle_snapshots=sum(
                two_router_cycle(v) for tick, v in snapshots if t1 <= tick < end
            ),
        )
        result["endpoint_digest"] = hashlib.sha256(stdout.encode()).hexdigest()
        ordinary = hashlib.sha256()
        suppressions = [0, 0]
        for line in stderr.splitlines(keepends=True):
            if not line.startswith("H,"):
                ordinary.update(line.encode())
                continue
            _, tick, _, _, _, event, inp, out = line.strip().split(",")
            if event == "SAME_PORT":
                if inp != out:
                    raise ValueError("Invalid same-face suppression")
                suppressions[0] += int(t1 <= int(tick) < t2)
                suppressions[1] += int(t2 <= int(tick) < end)
        result["forwarding_digest"] = ordinary.hexdigest()
        result["suppressions"] = suppressions
    return result


def summarize(records, tables, write_csv):
    normal = [r for r in records if not r["parameters"].get("trace_same_face")]
    partners = {key(r["parameters"]): r for r in normal}
    evidence, diagnostics, windows, summary, comparisons = [], [], [], [], []
    for r in records:
        p = dict(r["parameters"])
        m = r["ingress"]
        mode = "native" if p["system"] == "nfd-kite" else ("on" if p["temporary_forwarding"] else "off")
        identity = dict(
            run=r["job_id"], seed=p["seed"], gap_ms=p["second_move_gap_ms"], mode=mode, parameters=p
        )
        if p.get("trace_same_face"):
            other = partners.get(key({k: v for k, v in p.items() if k != "trace_same_face"}))
            if other and any(
                other["ingress"][k] != m[k] for k in ("endpoint_digest", "forwarding_digest")
            ):
                raise ValueError(
                    "Diagnostic changed the application, route snapshots or forwarding counters"
                )
            diagnostics.append(
                dict(
                    identity,
                    matched_normal=bool(other),
                    W1_same_face=m["suppressions"][0],
                    W2_same_face=m["suppressions"][1],
                )
            )
        else:
            if "forwarding" in m:
                evidence.append(dict(identity, **m["forwarding"]))
            for label, obs in m["windows"].items():
                win, node = label.split("_")
                latency = obs["latency_ns"]
                windows.append(
                    dict(
                        identity,
                        window=win,
                        ingress=node,
                        issued=obs["issued"],
                        arrived=obs["arrived"],
                        endpoint_evidence=m.get("endpoint_evidence", "unrecorded"),
                        handover_ms=latency / 1e6 if latency is not None else None,
                    )
                )
    for params, cell in matched_cells(normal):
        gap = params["second_move_gap_ms"]
        anchors = {}
        for (seed, _), record in cell.items():
            times = record["ingress"]["t1_ns"], record["ingress"]["t2_ns"]
            if anchors.setdefault(seed, times) != times:
                raise ValueError("Unmatched handover times across arms for seed " + str(seed))
        for label in next(iter(cell.values()))["ingress"]["windows"]:
            win, node = label.split("_")
            for mode in ("nfd", "on", "off"):
                members = [r for (s, arm), r in cell.items() if arm == mode]
                if not members:
                    continue
                vals = [r["ingress"]["windows"][label]["latency_ns"] for r in members]
                hits = [v for v in vals if v is not None]
                summary.append(
                    dict(
                        conditions=params,
                        gap_ms=gap,
                        window=win,
                        ingress=node,
                        mode="native" if mode == "nfd" else mode,
                        runs=len(vals),
                        successes=len(hits),
                        producer_verified_runs=sum(r["ingress"].get("endpoint_evidence") == "producer_and_consumer_counts"
                                                   for r in members),
                        handover_mean_ms=mean(hits) / 1e6 if hits else None,
                    )
                )
            for (seed, arm), r in cell.items():
                if arm != "on" or (seed, "nfd") not in cell:
                    continue
                native = cell[seed, "nfd"]["ingress"]
                local = r["ingress"]
                a, b = (s["windows"][label] for s in (native, local))
                comparisons.append(
                    dict(
                        conditions=params,
                        seed=seed,
                        gap_ms=gap,
                        window=win,
                        ingress=node,
                        reachability_matches=(a["latency_ns"] is None) == (b["latency_ns"] is None),
                        arrival_count_matches=a["arrived"] == b["arrived"],
                        on_minus_native_us=(b["latency_ns"] - a["latency_ns"]) / 1000
                        if None not in (a["latency_ns"], b["latency_ns"])
                        else None,
                    )
                )
    for file, rows in (
        ("windows", windows),
        ("ingress-summary", summary),
        ("forwarding", evidence),
        ("diagnostics", diagnostics),
        ("ingress-pairs", comparisons),
    ):
        if rows:
            write_csv(tables / (file + ".csv"), rows)
