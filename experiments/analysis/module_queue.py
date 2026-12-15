# SPDX-License-Identifier: GPL-3.0-or-later
"""Module admission, producer arrival times, and paired recovery under contention."""

from collections import defaultdict
from observations import tagged
from statistics_core import key


def read_queue(log, p, archived=None):
    tags = tagged(log)
    (cfg,) = tags["CONFIG"]
    if (
        int(cfg["run"]) != p["seed"]
        or float(cfg["r"]) != p["consumer_cbr_frequency"]
        or bool(int(cfg["enableTemporaryFib"])) != p["temporary_forwarding"]
    ):
        raise ValueError("Recorded queue workload differs from the manifest")
    if tags["MODULE_HANDOVER"]:
        (end,) = tags["MODULE_HANDOVER"]
        if (
            int(end["service_pps"]) != p["module_service_pps"]
            or int(end["slots"]) != p["module_queue_slots"]
        ):
            raise ValueError("Module admission settings disagree with the manifest")
        move, first = int(end["reattach_ns"]), int(end["first_interest_ns"])
        visits = [
            v
            for v in tags["MODULE_TRACE_QUEUE"]
            if v["nodeId"] == "4" and v["name"] == end["first_trace"]
        ]
        count, drops = len(visits), sum(v["admitted"] == "0" for v in visits)
    else:
        # Frozen traces aggregate the R5 TI class over the first observation window.
        (end,) = tags["R16_APP"]
        move, first = int(end["handover_ns"]), int(end["first_new_interest_ns"])
        (queue,) = [e for e in tags["R16_MODULE"] if e["node"] == "4" and e["phase"] == "switch"]
        window = int(queue["duration_ns"])
        traces = [e for e in tags["R16_TI"] if move <= int(e["t_ns"]) < move + window]
        if len(traces) != 1 or not archived or window != round(p["observation_window_s"] * 1e9):
            raise ValueError("Archived counters do not identify a unique first trace")
        if (int(archived["env"]["LOAD_RATE"]), int(archived["env"]["LOAD_CAP"])) != (
            p["module_service_pps"],
            p["module_queue_slots"],
        ):
            raise ValueError("Archived module service settings disagree with the manifest")
        count, drops = int(queue["arrive2"]), int(queue["drop2"])
    if (first != -1 and first < move) or not 0 <= drops <= count:
        raise ValueError("Invalid module event timing or drop counts")
    if abs(float(cfg["t_ho"]) * 1e9 - move) > 1:
        raise ValueError("Module measurement uses an inconsistent handover anchor")
    return dict(
        reattach_ns=move,
        delay_ns=None if first == -1 else first - move,
        first_trace_visits_r5=count,
        first_trace_drops_r5=drops,
    )


def summarize(records, tables, write_csv):
    groups = defaultdict(dict)
    for r in records:
        p = dict(r["parameters"])
        enabled = p.pop("temporary_forwarding")
        arms = groups[key(p)]
        if enabled in arms:
            raise ValueError("Duplicate module measurement for one seed and forwarding mode")
        arms[enabled] = r
    rows, conditions = [], defaultdict(list)
    for arms in groups.values():
        p = next(iter(arms.values()))["parameters"]
        cell = {k: v for k, v in p.items() if k not in ("temporary_forwarding", "seed")}
        row = dict(
            conditions=cell,
            seed=p["seed"],
            offered_rps=p["consumer_cbr_frequency"],
            actual_load=2 * p["consumer_cbr_frequency"] / p["module_service_pps"],
            service_pps=p["module_service_pps"],
            slots=p["module_queue_slots"],
        )
        times = {}
        moves = set()
        for enabled, prefix in ((False, "off"), (True, "on")):
            rec = arms.get(enabled)
            value = rec["module_queue"] if rec else {}
            elapsed = value.get("delay_ns")
            row[prefix + "_present"] = rec is not None
            row[prefix + "_handover_ms"] = None if elapsed is None else elapsed / 1e6
            if rec:
                moves.add(value["reattach_ns"])
                times[enabled] = elapsed
            for name in ("first_trace_visits_r5", "first_trace_drops_r5"):
                row[prefix + "_" + name] = value.get(name)
            row[prefix + "_within_install_delay"] = (
                (elapsed is not None and elapsed <= round(p["controller_delay_s"] * 1e9))
                if rec
                else None
            )
            row[prefix + "_within_window"] = (
                (elapsed is not None and elapsed <= round(p["observation_window_s"] * 1e9))
                if rec
                else None
            )
        if len(moves) != 1:
            raise ValueError("Queue comparison has unmatched handover anchors")
        row["reattach_ns"] = moves.pop()
        row["paired_gain_ms"] = (
            (times[False] - times[True]) / 1e6
            if row["off_within_window"] and row["on_within_window"]
            else None
        )
        rows.append(row)
        conditions[key({k: v for k, v in cell.items() if k != "consumer_cbr_frequency"})].append(row)
    write_csv(tables / "overload-pairs.csv", rows)
    summary = []
    for members in conditions.values():
        overloaded = [r for r in members if r["actual_load"] > 1]
        group = [r for r in overloaded if r["on_present"] and r["off_present"]]
        gains = [r["paired_gain_ms"] for r in group if r["paired_gain_ms"] is not None]
        item = dict(members[0]["conditions"])
        item.pop("consumer_cbr_frequency")
        item.update(
            overloaded_pairs=len(group),
            both_within_window=len(gains),
            both_first_traces_dropped_without_recovery=sum(
                not r["off_within_window"]
                and not r["on_within_window"]
                and all(
                    r[m + "_first_trace_visits_r5"] == r[m + "_first_trace_drops_r5"] == 1
                    for m in ("off", "on")
                )
                for r in group
            ),
            min_paired_gain_ms=min(gains, default=None),
            max_paired_gain_ms=max(gains, default=None),
        )
        for m in ("on", "off"):
            arm = [r for r in overloaded if r[m + "_present"]]
            item[m + "_runs"] = len(arm)
            for name in ("within_install_delay", "within_window"):
                item[m + "_" + name] = sum(r[m + "_" + name] for r in arm)
        summary.append(item)
    write_csv(tables / "overload-recovery.csv", summary)
