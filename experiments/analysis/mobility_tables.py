# SPDX-License-Identifier: GPL-3.0-or-later
"""Compare network runs on matching traffic schedules, topologies and seed identities."""

from collections import defaultdict
from decimal import Decimal
from statistics import mean
import json

from observations import tagged

from statistics_core import key

CONTROL = {
    "controller_delay_s",
    "stateful_delay_us",
    "completion_notice_loss",
    "controller_retry_timeout_s",
    "controller_retry_limit",
    "generation_guard",
    "interest_reforwarding_limit",
    "router_install_delay_ms",
    "router_confirm_delay_ms",
    "module_service_pps",
    "module_queue_slots",
}
ARMS = ("nfd", "on", "off")


def path_anchor(log, params, legacy=False):
    """Check the measured link attributes and return the actual handover time."""
    tags = tagged(log)
    (config,) = tags["CONFIG"]
    if (
        int(config["run"]) != params["seed"]
        or int(config["tracePathHops"]) != params["trace_path_hops"]
        or config["consumerJoin"] != params["consumer_join"]
    ):
        raise ValueError("Recorded chain geometry or seed differs from the manifest")
    if params["system"] == "statim" and (
        bool(int(config["enableTemporaryFib"])) != params["temporary_forwarding"]
        or float(config["controllerDelay"]) != params["controller_delay_s"]
    ):
        raise ValueError("Recorded Statim path settings differ from the manifest")
    links = tags["BACKBONE"]
    hops = int(params["trace_path_hops"])
    if links and [int(x["edge"]) for x in links] != list(range(hops)):
        raise ValueError("Incomplete backbone link inventory")
    if legacy:
        params.pop("backboneProfile", None)
    exact = any("delay_ns" in link or "rate_bps" in link for link in links)
    if exact and not all({"delay_ns", "rate_bps"} <= link.keys() for link in links):
        raise ValueError("Incomplete integer backbone telemetry")
    for name, unit, old_unit, default in (
        ("backbone_delay_ms", "delay_ns", "delay_ms", 10),
        ("backbone_rate_mbps", "rate_bps", "rate_mbps", 1000),
    ):
        if not links and name in params:
            raise ValueError("Missing backbone link inventory for " + name)
        if exact:
            applied = [int(link[unit]) for link in links]
            recorded = [value / 1e6 for value in applied]
        else:
            recorded = [float(link[old_unit]) for link in links] if links else [default] * hops
        if legacy and links and name not in params:
            params[name] = recorded
        expected = params.get(name, [default])
        if not isinstance(expected, list):
            expected = [expected]
        if len(expected) == 1:
            expected = expected * hops
        if exact:
            # C++ llround rounds nonnegative doubles halfway up. Python round is ties-to-even.
            scaled = [v * 1e6 for v in expected]
            matches = [int(v) + int(v - int(v) >= 0.5) for v in scaled] == applied
        else:
            # Earlier logs printed the requested value at either full or six-digit precision.
            command_values = [float(format(v, ".15g")) for v in expected]
            matches = len(expected) == len(recorded) and all(
                y in (x, float(format(x, ".6g"))) for x, y in zip(command_values, recorded)
            )
        if not matches:
            raise ValueError("Recorded backbone differs from the requested " + name)
    return float(config["t_ho"])


def matched_cells(records):
    """Reuse a native observation across local control settings on the same path."""
    local = defaultdict(dict)
    native = defaultdict(dict)
    for r in records:
        p = dict(r["parameters"])
        seed = p.pop("seed")
        system = p.pop("system")
        if system == "nfd-kite":
            cell, slot = native[key(p)], seed
        else:
            arm = "on" if p.pop("temporary_forwarding") else "off"
            cell, slot = local[key(p)], (seed, arm)
        if slot in cell:
            raise ValueError("Duplicate measurement for the same settings and seed")
        cell[slot] = r
    used = set()
    for settings, entries in local.items():
        params = json.loads(settings)
        common = key({k: v for k, v in params.items() if k not in CONTROL})
        combined = dict(entries)
        combined.update({(s, "nfd"): r for s, r in native.get(common, {}).items()})
        yield params, combined
        used.add(common)
    for settings, entries in native.items():
        if settings not in used:
            yield json.loads(settings), {(s, "nfd"): r for s, r in entries.items()}


def paths(records, tables, write_csv):
    rows, pairs, summary = [], [], []
    for r in records:
        p, m = r["parameters"], r["metrics"]
        ns = r.get("handover_delay_ns")
        rows.append(
            dict(
                job_id=r["job_id"],
                parameters=p,
                latency_ns=ns,
                latency_ms=ns / 1e6 if ns is not None else m["handover_delay_ms"],
                sent=m["window_sent"],
                unsatisfied=m["window_unsatisfied"],
            )
        )
    for params, members in matched_cells(records):
        cell = dict(
            conditions=params,
            hops=params["trace_path_hops"],
            join=params["consumer_join"],
            backbone_delay_ms=params.get("backbone_delay_ms", 10),
            backbone_rate_mbps=params.get("backbone_rate_mbps", 1000),
        )
        contrasts = []
        for seed in sorted({s for s, arm in members}):
            a = {mode: members[seed, mode] for mode in ARMS if (seed, mode) in members}
            if len({r["reattach_s"] for r in a.values()}) != 1:
                raise ValueError("Path comparison has unmatched handover anchors")
            pair = dict(cell, seed=seed)
            logged_ms = {mode: row["metrics"]["handover_delay_ms"] for mode, row in a.items()}
            for mode in ARMS:
                row = a.get(mode)
                pair[mode + "_present"] = row is not None
                ns = row.get("handover_delay_ns") if row else None
                pair[mode + "_ns"] = ns
                pair[mode + "_ms"] = ns / 1e6 if ns is not None else logged_ms.get(mode)
            for mode in ("on", "off"):
                v, n = pair[mode + "_ns"], pair["nfd_ns"]
                delta = v - n if v is not None and n is not None else None
                pair[mode + "_minus_native_ns"] = delta
                if delta is not None:
                    pair[mode + "_minus_native_ms"] = delta / 1e6
                else:
                    # A legacy or mixed-format pair supports only the shared millisecond log precision.
                    legacy_v, legacy_n = logged_ms.get(mode), logged_ms.get("nfd")
                    pair[mode + "_minus_native_ms"] = (
                        float(Decimal(str(legacy_v)) - Decimal(str(legacy_n)))
                        if legacy_v is not None and legacy_n is not None else None)
            if "on" in a and "nfd" in a:
                pair["on_minus_native_unsatisfied"] = (
                    a["on"]["metrics"]["window_unsatisfied"] - a["nfd"]["metrics"]["window_unsatisfied"]
                )
            contrasts.append(pair)
        pairs.extend(contrasts)
        for arm in ARMS:
            samples = [r["metrics"] for (s, m), r in members.items() if m == arm]
            valid = [r[arm + "_ms"] for r in contrasts if r[arm + "_ms"] is not None]
            cell[arm + "_runs"] = len(samples)
            cell[arm + "_observed"] = len(valid)
            cell[arm + "_mean_ms"] = mean(valid) if valid else None
            cell[arm + "_mean_unsatisfied"] = (
                mean(m["window_unsatisfied"] for m in samples) if samples else None
            )
        cell["distinct_seeds"] = len(contrasts)
        for mode in ("on", "off"):
            cell[mode + "_native_latency_pairs"] = sum(r[mode + "_minus_native_ms"] is not None for r in contrasts)
            cell[mode + "_native_ns_pairs"] = sum(r[mode + "_minus_native_ns"] is not None for r in contrasts)
        loss_deltas = [r["on_minus_native_unsatisfied"] for r in contrasts if "on_minus_native_unsatisfied" in r]
        cell["on_native_unsatisfied_pairs"] = len(loss_deltas)
        cell["on_native_equal_unsatisfied_pairs"] = sum(delta == 0 for delta in loss_deltas)
        cell["max_abs_on_minus_native_ms"] = max(
            (abs(r["on_minus_native_ms"]) for r in contrasts if r["on_minus_native_ms"] is not None),
            default=None,
        )
        exact = [abs(r["on_minus_native_ns"]) for r in contrasts if r["on_minus_native_ns"] is not None]
        cell["max_abs_on_minus_native_ns"] = max(exact) if exact and len(exact) == cell["on_native_latency_pairs"] else None
        cell["max_abs_on_minus_native_unsatisfied"] = max(map(abs, loss_deltas), default=None)
        summary.append(cell)
    write_csv(tables / "path-runs.csv", rows)
    write_csv(tables / "path-pairs.csv", pairs)
    write_csv(tables / "path-conditions.csv", summary)

    # Include all configured arms even when their observations differ or an arm is absent.
    def display(value, places):
        return "---" if value is None else format(value, "." + str(places) + "f")

    geometry = {"trace_path_hops", "consumer_join", "backbone_delay_ms", "backbone_rate_mbps"}
    keys = sorted(set().union(*(c["conditions"] for c in summary)) - geometry)
    varied = [k for k in keys if len({key(c["conditions"].get(k)) for c in summary}) > 1]
    headings = [r"$H$", "Join", "Links"] + [k.replace("_", r"\_") for k in varied]
    profiles = {}
    coverage = defaultdict(list)
    lines = [
        r"\begingroup\setlength{\tabcolsep}{3pt}",
        r"\noindent\begin{tabular}{rll" + "l" * len(varied) + "rrrrrr}",
        " & ".join(
            [""] * len(headings)
            + [
                r"\multicolumn{3}{c}{Handover latency (ms)}",
                r"\multicolumn{3}{c}{Unsatisfied requests}",
            ]
        )
        + r" \\",
        " & ".join(headings + list(("NFD", "On", "Off") * 2)) + r" \\",
        r"\hline",
    ]
    for row_number, c in enumerate(summary, 1):
        delay, rate = c["backbone_delay_ms"], c["backbone_rate_mbps"]
        if isinstance(delay, list) and len(set(delay)) == 1:
            delay = delay[0]
        if isinstance(rate, list) and len(set(rate)) == 1:
            rate = rate[0]
        if isinstance(delay, list) or isinstance(rate, list):
            signature = str(delay), str(rate)
            link_label = profiles.setdefault(signature, "$L_{%d}$" % (len(profiles) + 1))
        else:
            link_label = "%s/%s" % (delay, rate)
        fields = [str(c["hops"]), c["join"], link_label]
        fields.extend(str(c["conditions"].get(k, "---")).replace("_", r"\_") for k in varied)
        counts = []
        for arm in ARMS:
            observed, runs = c[arm + "_observed"], c[arm + "_runs"]
            counts.append("%d/%d" % (observed, runs))
            value = display(c[arm + "_mean_ms"], 3)
            if observed != c["distinct_seeds"]:
                value += r"\textsuperscript{%d/%d}" % (observed, runs)
            fields.append(value)
        n = c["distinct_seeds"]
        paired = ["%d/%d" % (c[mode + "_native_latency_pairs"], n) for mode in ("on", "off")]
        coverage[tuple(counts + paired)].append(row_number)
        fields.extend(display(c[m + "_mean_unsatisfied"], 2) for m in ARMS)
        lines.append(" & ".join(fields) + r" \\")
    lines.extend([r"\end{tabular}\par", r"\noindent\footnotesize Requested link delays in ms and rates in Mbit/s."])
    for (delay, rate), label in profiles.items():
        lines.append(r"\par\noindent %s uses delays %s ms and rates %s Mbit/s in RV-to-producer order." % (label, delay, rate))
    for counts, row_numbers in coverage.items():
        label = "all rows" if len(coverage) == 1 else "rows " + ", ".join(map(str, row_numbers))
        lines.append(r"\par\noindent For %s, first arrivals/runs (NFD, On, Off) are %s. "
                     "Valid latency pairs/distinct seeds (On--NFD, Off--NFD) %s."
                     % (label, ", ".join(counts[:3]), ", ".join(counts[3:])))
    lines.append(r"\par\endgroup")
    (tables / "tab-path-conditions.tex").write_text("\n".join(lines) + "\n", encoding="utf-8")


def control_loss(records, observations, tables, write_csv):
    """Pair notice-loss runs with zero-loss runs at the same seed and forwarding settings."""
    groups = defaultdict(dict)
    for record in records:
        p = dict(record["parameters"])
        if (
            record["target"] != "statim-grid"
            or not {"completion_notice_loss", "controller_retry_timeout_s"} <= p.keys()
        ):
            continue
        loss = p.pop("completion_notice_loss")
        timeout = p.pop("controller_retry_timeout_s")
        cell = groups[key(p)]
        if (loss, timeout) in cell:
            raise ValueError("Duplicate notice-loss configuration for the same seed")
        cell[loss, timeout] = record
    pairs = []
    for settings, arms in groups.items():
        for (loss, timeout), run in arms.items():
            if not loss:
                continue
            reference = arms.get((0, timeout), arms.get((0, 0)))
            a, b = reference["metrics"] if reference else {}, run["metrics"]
            pairs.append(
                dict(
                    parameters=json.loads(settings),
                    probability=loss,
                    retry_timeout_s=timeout,
                    reference_timeout_s=reference["parameters"]["controller_retry_timeout_s"]
                    if reference
                    else None,
                    reference_job=reference["job_id"] if reference else None,
                    loss_job=run["job_id"],
                    reference_ms=a.get("handover_delay_ms"),
                    loss_ms=b.get("handover_delay_ms"),
                    withdrawals=b.get("temporary_route_withdrawals"),
                )
            )
    if pairs:
        write_csv(tables / "control-loss-pairs.csv", pairs)
        cells = defaultdict(list)
        for pair in pairs:
            params = dict(pair["parameters"])
            params.pop("seed")
            params.update(
                loss_probability=pair["probability"],
                retry_timeout_s=pair["retry_timeout_s"],
                reference_timeout_s=pair["reference_timeout_s"],
            )
            cells[key(params)].append(pair)
        summary = []
        for signature, members in sorted(cells.items()):
            observed = [r for r in members if None not in (r["loss_ms"], r["reference_ms"])]
            withdrawals = [r["withdrawals"] for r in members if r["withdrawals"] is not None]
            summary.append(
                dict(
                    conditions=json.loads(signature),
                    runs=len(members),
                    pairs=sum(r["reference_job"] is not None for r in members),
                    observed_pairs=len(observed),
                    matching_observed_delays=sum(r["loss_ms"] == r["reference_ms"] for r in observed),
                    mean_withdrawals=mean(withdrawals) if withdrawals else None,
                )
            )
        write_csv(tables / "control-loss-summary.csv", summary)
    cases = [
        r["details"]
        for r in observations
        if r.get("job_id", "").startswith("faults/") and "details" in r
    ]
    if cases:
        write_csv(tables / "control-fault-cases.csv", cases)
