"""Measure first ordinary traffic without putting a controller acknowledgement on the mobility clock."""
import time

import network as n
from actors import UNIT


def establish_old_path(farm, trial):
    # Each branch query enters that switch's authoritative lookup table directly.
    # A Data reply on the expected physical face proves the old path is usable.
    needed = set(n.OLD_NEXT)
    begin = time.monotonic()
    next_trace = next_probe = begin
    generation = trial * 100
    probe = 100
    while needed:
        tick = time.monotonic()
        if tick-begin > 30:
            raise RuntimeError("old authoritative path unavailable at " + str(sorted(needed)))
        if tick >= next_trace:
            generation += 1
            farm.send("producer", "old", generation)
            next_trace += 2
        if tick >= next_probe:
            for node in sorted(needed):
                farm.send("R%d" % node, "branch_query", trial*UNIT + probe + node)
            probe += 4
            next_probe = tick+.25
        farm.collect(.025)
        for node in tuple(needed):
            match = lambda e: e["seq"]//UNIT == trial and e["peer"] == str(n.OLD_NEXT[node])
            if farm.take("R%d"%node, "branch_data", match):
                needed.remove(node)


def measure(farm, args, row):
    period = 1_000_000_000 // args.rate
    t = row["trial"]
    base = t * UNIT
    old = t*100 + 20
    origin = row["kite_epoch_ms"]
    floor = max(0,time.time_ns()//1_000_000-origin)
    moved = old+1
    for role in farm.pipes:
        farm.send(role, "config", t, row["enabled"], 0, 0, origin, floor)
    for role in farm.pipes:
        farm.expect(role, "configured", lambda e: e["trial"] == t)
    # Establish the old authoritative path, then renew its five-second lease.
    # Both arms start with an exercised old route and the same fresh trace.
    establish_old_path(farm, t)
    farm.send("producer", "old", old)
    farm.expect("producer", "trace_return", lambda e: e["trigger"] == old)
    farm.send("consumer", "single", base + 1)
    farm.expect("consumer", "check_data", lambda e: e["seq"] == base+1)
    at = time.monotonic_ns() + 230_000_000
    farm.send("consumer", "stream", at-150_000_000+row["phase_ns"], None, period, base+1000)
    farm.send("producer", "move", moved, at, 9_600_000_000)
    move = farm.expect("producer", "reattach", lambda e: e["trigger"] == moved)["when"]
    farm.send("consumer", "finish_stream", move + 10_100_000_000)
    # The primary endpoint is observational. A missing trace or response stays in the data.
    farm.expect("consumer", "train_done", lambda e: e["trial"] == t, timeout=20)
    end = max(move+10_100_000_000, time.monotonic_ns()) + 2_000_000_000
    while time.monotonic_ns() < end:
        farm.collect(max(0, min(.15, (end-time.monotonic_ns())/1e9)))
    for role in farm.pipes:
        farm.send(role, "flush")
    for role in farm.pipes:
        farm.expect(role, "flushed", lambda e: e["trial"] == t)
    print("trial %d pair %d on %d added control RTT %d ms" %
          (t, row["pair"], row["enabled"], args.control_rtt_ms), flush=True)
    # Keep the final native TCP stream observable while its in-flight messages drain.
    deadline = time.monotonic() + 2*args.control_rtt_ms/1000 + .25
    while time.monotonic() < deadline:
        farm.collect(max(0, min(.15, deadline-time.monotonic())))
