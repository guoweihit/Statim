# SPDX-License-Identifier: GPL-3.0-or-later
"""Estimate occupancy and select a capacity for a configured arrival process."""

from bisect import bisect_right
from collections import defaultdict
from statistics import mean
import numpy as np
from scipy.stats import poisson


def curves(rate, count, burst, window, peaks, risk):
    """Evaluate the finite-run bound at integer capacities and include the measured peaks."""
    mu = rate * window
    background = count - burst

    def bound(k):
        initial = np.where(k < count, poisson.sf(k - burst, mu), 0.0)
        return initial, np.minimum(1.0, initial + np.maximum(background - k, 0) * poisson.sf(k - 1, mu))

    lo, hi = burst, count
    while lo < hi:
        mid = (lo + hi) // 2
        if bound(mid)[1] <= min(risk, 0.001):
            hi = mid
        else:
            lo = mid + 1
    last = min(count, max(max(peaks) + 1, lo + 1))
    k = np.arange(burst, last + 1)
    initial, upper = bound(k)
    selected_index = np.flatnonzero(upper <= risk)
    if not len(selected_index):
        raise ValueError("Could not locate the requested capacity")
    rows = [
        dict(
            rate=rate,
            arrival_count=count,
            burst=burst,
            residence_s=window,
            capacity=int(x),
            runs=len(peaks),
            empirical_cdf=bisect_right(peaks, x) / len(peaks),
            initial_window_cdf=1 - float(tail),
            whole_run_risk_bound=float(bound),
        )
        for x, tail, bound in zip(k, initial, upper)
    ]
    chosen = rows[selected_index[0]]
    return rows, dict(
        chosen,
        target=risk,
        observed_max=peaks[-1],
        above_capacity=len(peaks) - bisect_right(peaks, chosen["capacity"]),
    )


def draw(directory, windows, risk):
    def coords(points):
        return " ".join("({},{:.8g})".format(k, y * 100) for k, y in points)

    empirical, bounds = [], []
    markers = []
    styles = ("solid", "densely dashed", "dashdotted", "dotted")
    marks = ("triangle*", "o", "square*", "diamond*")
    for i, (window, (rows, selected)) in enumerate(sorted(windows.items())):
        style = "black,thick,mark=" + marks[i % len(marks)] + ",mark options={fill=white,solid}"
        label = r"\addlegendentry{$w=%g$ s}" % window
        observed = [(rows[0]["capacity"] - 1, 0)]
        for r in rows:
            if r["empirical_cdf"] != observed[-1][1]:
                observed.append((r["capacity"], r["empirical_cdf"]))
        observed.append((rows[-1]["capacity"], observed[-1][1]))
        empirical.extend(
            [
                r"\addplot+[const plot,solid," + style + "] coordinates {" + coords(observed) + "};",
                label,
                r"\addplot[black!60,no marks,dashed,forget plot] coordinates {"
                + coords((r["capacity"], r["initial_window_cdf"]) for r in rows)
                + "};",
            ]
        )
        boundary = [
            (r["capacity"], r["whole_run_risk_bound"]) for r in rows if r["whole_run_risk_bound"] > 0
        ]
        if boundary:
            bounds.extend(
                [
                    r"\addplot+[const plot," + styles[i % len(styles)] + "," + style + "] coordinates {" + coords(boundary) + "};",
                    r"\addlegendentry{$w=%g$ s, $K=%d$}" % (window, selected["capacity"]),
                ]
            )
        markers.append((selected["capacity"], selected["whole_run_risk_bound"]))
    empirical.extend(
        [
            r"\addlegendimage{black!60,no marks,dashed}",
            r"\addlegendentry{Initial-window model}",
            r"\addplot[black,only marks,mark=triangle*] coordinates {"
            + coords((k, 1.03) for k, _ in markers)
            + "};",
            r"\addlegendentry{Selected capacity}",
        ]
    )
    positive = [m for m in markers if m[1] > 0]
    if positive:
        bounds.append(
            r"\addplot[black,only marks,mark=*,forget plot] coordinates {" + coords(positive) + "};"
        )
    xmin = min(r[0]["capacity"] for r, _ in windows.values())
    xmax = max(r[-1]["capacity"] for r, _ in windows.values())
    bounds.append(
        r"\addplot[black,dashed,forget plot] coordinates {"
        + coords([(xmin, risk), (max(xmin + 1, xmax), risk)])
        + "};"
    )
    for stem, style, lines in (
        ("peaks", r"ylabel={Cumulative probability (\%)},ymin=0,ymax=110", empirical),
        (
            "risk",
            r"ylabel={Whole-run overflow bound (\%)},ymode=log,ymin=" + str(min(risk * 10, 0.1)),
            bounds,
        ),
    ):
        tex = [
            r"\begin{tikzpicture}",
            r"\begin{axis}[width=.92\linewidth,height=5.4cm,xlabel={Temporary-FIB capacity $K$ (slots)},grid=major,grid style={black!12},"
            + style
            + r",legend columns=2,legend style={font=\footnotesize,at={(0.5,1.03)},anchor=south}]",
            *lines,
            r"\end{axis}",
            r"\end{tikzpicture}",
        ]
        (directory / ("fig-tempfib-" + stem + ".tex")).write_text(
            "\n".join(tex) + "\n", encoding="utf-8"
        )


def summarize(records, observations, tables, write_csv, risk):
    traces = {o["job_id"]: o for o in observations if o["name"] == "raw_residence_reconstruction"}
    runs, groups, stationary = [], defaultdict(list), defaultdict(list)
    for rec in records:
        p, m = rec["parameters"], rec["metrics"]
        trace = traces.get(rec["job_id"], {})
        rate, n, b, w = (
            p[k] for k in ("arrival_rate_per_s", "arrival_count", "initial_burst", "controller_delay_s")
        )
        runs.append(
            dict(
                rate=rate,
                arrival_count=n,
                burst=b,
                residence_s=w,
                seed=p["seed"],
                peak=m["high_water"],
                time_weighted_mean=m["time_weighted_mean"],
                half_open_peak=trace.get("half_open_peak"),
                arrivals_at_zero=trace.get("arrivals_at_zero"),
                initial_peak=m.get("initial_window_peak"),
            )
        )
        if b == 0:
            stationary[rate, n, w].append(m["time_weighted_mean"])
        if "capacity_curves" in rec["analysis_views"]:
            if "half_open_peak" not in trace or not trace["deterministic_delay_observed"] or trace["arrivals_at_zero"] != b:
                raise ValueError("Capacity curves require verified fixed-duration traces with the configured burst")
            groups[rate, n, b, w].append(trace)
    write_csv(tables / "occupancy-runs.csv", runs)
    if stationary:
        means = [
            dict(
                rate=rate,
                arrival_count=n,
                residence_s=w,
                runs=len(v),
                mean=mean(v),
                model_mean=rate * w,
                relative_error=mean(v) / (rate * w) - 1,
            )
            for (rate, n, w), v in sorted(stationary.items())
        ]
        write_csv(tables / "stationary-occupancy.csv", means)
    figures, points, choices = defaultdict(dict), [], []
    for (rate, n, b, w), samples in sorted(groups.items()):
        peaks = sorted(m["half_open_peak"] for m in samples)
        rows, selected = curves(rate, n, b, w, peaks, risk)
        selected["peaks_before_burst_release"] = sum(m["initial_window_peak"] == m["half_open_peak"] for m in samples)
        selected["different_peak_runs"] = sum(m["simulator_peak"] != m["half_open_peak"] for m in samples)
        selected["simulator_observed_max"] = max(m["simulator_peak"] for m in samples)
        selected["simulator_above_capacity"] = sum(m["simulator_peak"] > selected["capacity"] for m in samples)
        points.extend(rows)
        choices.append(selected)
        figures[rate, n, b][w] = (rows, selected)
    if points:
        write_csv(tables / "capacity-curves.csv", points)
        write_csv(tables / "selected-capacities.csv", choices)
    for (rate, n, b), windows in figures.items():
        directory = (
            tables if len(figures) == 1 else tables / ("capacity-lambda{}-n{}-b{}".format(rate, n, b))
        )
        directory.mkdir(exist_ok=True)
        draw(directory, windows, risk)
