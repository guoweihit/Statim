"""Check the measured traffic window, producer refresh schedule and both attachment gates."""
import json
import re

from testbed.endpoint_records import app_events


MS = 1_000_000
SECOND = 1_000_000_000
WINDOW = 10 * SECOND


def check_gates(queues):
    for dev, loss in (("hosta", 1), ("r3a", 1), ("hostb", 0), ("r6b", 0)):
        matches = [q for q in queues if q.get("dev") == dev and q.get("root") is True]
        if len(matches) != 1 or matches[0].get("kind") != "netem":
            raise ValueError("missing final attachment qdisc for " + dev)
        options = matches[0]["options"]
        if (options.get("loss-random", {}).get("loss", 0) != loss or
                options.get("delay", {}).get("delay") != .01 or
                options.get("rate", {}).get("rate") != 125_000_000 or options.get("limit") != 10000):
            raise ValueError("incorrect final attachment gate or link parameters for " + dev)


def traffic_window(ordinary, move, first, strict):
    stamps = sorted(ordinary.values())
    if not stamps or stamps[0] >= move:
        raise ValueError("ordinary traffic did not start before reattachment")
    end = stamps[-1] - move
    full = end >= WINDOW
    counts = [0] * (WINDOW // SECOND)
    for tick in stamps:
        if move <= tick < move + WINDOW:
            counts[(tick - move) // SECOND] += 1
    final_second = counts[-1]
    if not full or not final_second:
        # Historical trials with an early observed endpoint can still establish
        # that endpoint. A short record never establishes ten-second censoring.
        if strict or end < WINDOW - SECOND or first is None or first[0] > min(stamps[-1], move + WINDOW):
            raise ValueError("incomplete ten-second workload: last ordinary issue %.3f ms after "
                             "reattachment, %d issues in the final second" % (end / MS, final_second))
    def gap_until(stop):
        ticks = [move] + [t for t in stamps if move < t < stop] + [stop]
        return max(b-a for a,b in zip(ticks,ticks[1:]))

    widest = gap_until(move + WINDOW)
    # Report a whole second of silence (1,000 nominal issue opportunities).
    # This label is independent of delivery and does not trigger replacement.
    return dict(ordinary_window_complete=int(full and bool(final_second) and widest < SECOND),
                ordinary_final_second=final_second, ordinary_issued_by_second=json.dumps(counts),
                ordinary_max_gap_ms=widest/MS, ordinary_max_gap_4s_ms=gap_until(move + 4*SECOND)/MS,
                ordinary_max_gap_before_first_ms=gap_until(min(first[0], move + WINDOW))/MS if first else "",
                first_issue_after_move_ns=next((t-move for t in stamps if t>=move), None),
                workload_quality="one_second_gap" if widest >= SECOND else "observed")


def traffic_stop(archive, tr, attachment, ordinary, recorded):
    trial = tr["trial"]
    events = [e for e in map(json.loads, archive.read("consumer.jsonl").splitlines()) if e["trial"] == trial]
    train, = [e for e in events if e["event"] == "train"]
    stops = [e for e in events if e["event"] == "train_stop"]
    if not recorded:
        if train["stop"] is None or stops:
            raise ValueError("missing actual-reattachment workload flag")
        return {}
    if len(stops) != 1 or train["stop"] is not None:
        raise ValueError("missing actual-reattachment workload stop")
    done, = [e for e in events if e["event"] == "train_done"]
    stop, = stops
    target = attachment["when"] + WINDOW + 100 * MS
    if (train["start"] != attachment["scheduled"] - 150 * MS + tr["phase_ns"] or train["period"] != MS or
            train["first"] != trial * 1_000_000 + 1000 or stop["target_ns"] != target or stop["ns"] < target):
        raise ValueError("workload does not follow the specified start, period or actual stop target")
    sent = done["sent"]
    if sent != len(ordinary) or sorted(ordinary) != list(range(train["first"], train["first"] + sent)):
        raise ValueError("application Interest sequence or count mismatch")
    stamps = [ordinary[s] for s in sorted(ordinary)]
    if (not stamps or train["start"] > stamps[0] or stamps != sorted(stamps) or
            not stop["ns"] <= stamps[-1] <= done["ns"]):
        raise ValueError("application issue times do not cover the actual stop signal")
    # Each cold start runs a readiness exchange followed by one ordinary train.
    # Check the latter's upstream totals before its per-pattern breakdown.
    report = archive.read("consumer-traffic.log").decode().rsplit("== Interest Traffic Report ==", 1)
    counts = re.search(r"Total Interests Sent\s*= (\d+)\s+Total Responses Received\s*= (\d+)", report[-1])
    received = sum(kind == "D" and seq in ordinary for _, kind, seq in
                   app_events(archive.read, "consumer", "/rv/alice/photo/data/"))
    if len(report) != 2 or not counts or tuple(map(int, counts.groups())) != (sent, received) or done["received"] != received:
        raise ValueError("upstream traffic report differs from the application's observed train")
    return dict(ordinary_start_lateness_ms=(stamps[0] - train["start"]) / MS,
                ordinary_stop_lateness_ms=(stop["ns"] - target) / MS,
                ordinary_stop_to_final_issue_ms=(stamps[-1] - stop["ns"]) / MS)


def trace_schedule(archive, events, move, refresh, signals_recorded):
    moved, = [e for e in events if e["event"] == "reattach"]
    if not moved["scheduled"] <= moved["detach_started"] <= moved["detached"] <= move == moved["when"]:
        raise ValueError("inconsistent attachment times")
    # The ordinary measurement has five post-move targets. The isolated lease
    # test supplies its own deliberate refresh period and exercises two.
    targets = list(range(move + 10 * MS, move + 9600 * MS, refresh))
    requests = [e for e in events if e["event"] == "trace_sent" and e["ns"] >= move]
    triggers = list(range(moved["trigger"], moved["trigger"] + len(targets)))
    if [e["trigger"] for e in requests] != triggers or any(e["face"] != "b" for e in requests):
        raise ValueError("missing or out-of-order post-attachment KITE Requests at the producer")
    signals = [e for e in events if e["event"] == "trace_signal"]
    if signals_recorded != bool(signals) or signals_recorded and [s["trigger"] for s in signals] != triggers:
        raise ValueError("missing or out-of-order local KITE signals")

    # Match the driver's FIFO attribution to the independent signed Request
    # observations on the producer's physical interface, using the whole name.
    wire = []
    for line in archive.read("producer-kite.tsv").decode().splitlines():
        tick, direction, face, kind, stamp, lease, prefix, name = line.split("\t")
        if int(tick) >= move and direction == "T" and kind == "request":
            if face != "2" or prefix != "/rv/alice/photo" or int(lease) != 5000:
                raise ValueError("incorrect outgoing KITE Request at the producer")
            wire.append((int(tick), int(stamp), name))
    if wire != [(r["ns"], r["timestamp_ms"], r["name"]) for r in requests]:
        raise ValueError("post-attachment KITE Request log differs from the physical interface")

    signal_lag, wire_lag = [], []
    for i, (request, target) in enumerate(zip(requests, targets)):
        # Preserve measured user-space jitter, but never count one round's
        # signal or packet in another round's slot.
        if not target <= request["ns"] < min(target + refresh, move + WINDOW):
            raise ValueError("outgoing KITE Request outside its scheduled refresh round")
        wire_lag.append((request["ns"] - target) / MS)
        if signals_recorded:
            signal = signals[i]
            if signal["target_ns"] != target or not target <= signal["ns"] <= request["ns"]:
                raise ValueError("local KITE signal inconsistent with its scheduled time or wire departure")
            signal_lag.append((signal["ns"] - target) / MS)
    return dict(trace_schedule_evidence="signal_and_wire" if signals_recorded else "wire",
                trace_refresh_ns=refresh, trace_local_requests=len(requests),
                trace_signal_lateness_ms=json.dumps(signal_lag) if signals_recorded else "",
                trace_wire_lateness_ms=json.dumps(wire_lag))


def check_trial(archive, meta, trial, move, ordinary, producer_events, first, trace_refresh_ns):
    check_gates(json.loads(archive.read("final-qdiscs.json")))
    strict = meta.get("trace_trigger_clock", False)
    if "conditions.py" in meta.get("harness", {}) and not strict:
        raise ValueError("missing trial-condition recording flag")
    result = traffic_window(ordinary, move, first, strict)
    if meta.get("official_kite"):
        events = [e for e in producer_events if e["trial"] == trial["trial"]]
        result.update(trace_schedule(archive, events, move, trace_refresh_ns, strict))
        attachment, = [e for e in events if e["event"] == "reattach"]
        result.update(traffic_stop(archive, trial, attachment, ordinary, meta.get("traffic_stop_clock", False)))
    return result
