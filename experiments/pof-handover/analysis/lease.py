"""Validate route lifetimes against a router's local clock and physical hop observations."""
import csv
import io
import json
import struct
from collections import defaultdict
from dataclasses import dataclass, field

from . import audit, pof_wire
from .outcomes import finding
from testbed import network


@dataclass
class SwitchEvents:
    selected: dict  # (ordinary sequence, generation) -> actual lookup times
    outcomes: dict  # generation -> (install or expired rejection, execution time)
    expired: int
    late_installs: dict = field(default_factory=dict)


def tagged_hops(parts, peers, ordinary, producer_tags):
    """Yield tagged frames received from another router, including the producer's access hop."""
    for node in peers:
        for tick, seq, kind, ingress, _, source, generation in parts["R%d" % node]:
            if kind == audit.ARRIVAL and seq in ordinary and generation:
                previous = peers[node][ingress]
                if previous.isdigit():
                    yield int(previous), seq, tick, str(node), source, generation
    if producer_tags:
        for tick, seq, kind, face, _, source, generation in parts["producer"]:
            if kind == audit.I_RX and seq in ordinary and generation:
                router, peer = {1: (3, "a"), 2: (6, "b")}[face]
                yield router, seq, tick, peer, source, generation


def flowmod_deadlines(wire, writes, table):
    """Check the lease cookie and generation action in actual controller-to-switch traffic."""
    deadlines = {}
    for message in wire:
        b = message.raw
        generation = pof_wire.authoritative_write(message, table)
        if generation is None:
            continue
        deadline, marker = struct.unpack_from("!QQ", b, 16)
        if (not deadline or not generation or marker != (network.LEASE_COOKIE_MAGIC << 32 | generation)
                or generation in deadlines):
            raise ValueError("invalid deadline/generation in authoritative FlowMod")
        deadlines[generation] = deadline
    if deadlines.keys() != writes.keys():
        raise ValueError("lease metadata incomplete for captured authoritative writes")
    return deadlines


def switch_events(rows, deadlines, local, *, report=None, node=None):
    """Verify each tagged FlowMod result and candidate lookup at the switch's monotonic time."""
    outcome, hits = {}, []
    expired = 0
    for row in rows:
        tick, seq, g, deadline, flag = (int(row[k]) for k in
                                       ("time_ns", "seq", "generation", "deadline_ns", "flag"))
        event = row["event"]
        learning = local.get(("local", g), ())
        if len(learning) != 1 or learning[0]["deadline"] != deadline or tick < learning[0]["ns"]:
            raise ValueError("switch lease differs from local decision or FlowMod for generation %d" % g)
        if deadlines.get(g) != deadline:
            raise ValueError("switch lease differs from the authoritative FlowMod for generation %d" % g)
        if event in ("install", "reject"):
            if seq or flag or g in outcome:
                raise ValueError("invalid switch application of generation %d" % g)
            if event == "reject" and tick < deadline or event == "install" and tick >= deadline:
                finding(report, "wrong_write_lease", node, g, event=event, time_ns=tick, deadline_ns=deadline)
            outcome[g] = (event, tick)
        elif event in ("lookup", "expired"):
            if (event == "lookup") != (tick < deadline):
                finding(report, "wrong_lookup_lease", node, g, event=event, seq=seq, time_ns=tick, deadline_ns=deadline)
            hits.append((tick, seq, g, flag, event))
            expired += int(event == "expired")
        else:
            raise ValueError("unrecognized switch lease event: " + event)
    if outcome.keys() != deadlines.keys():
        raise ValueError("submitted FlowMod lacks an execution result")
    selected = defaultdict(list)
    for tick, seq, g, flag, event in hits:
        if outcome[g][0] != "install" or outcome[g][1] > tick:
            raise ValueError("lookup refers to a generation before its actual installation")
        if event == "lookup" and not flag:
            selected[seq, g].append(tick)
    return SwitchEvents(selected, outcome, expired)


def observed_leases(parts, peers, ordinary, logs, producer_tags, switches=None, prearrival=None, report=None):
    """Bound remote observations; in instrumented runs, also match the actual switch decisions."""
    lookups = defaultdict(list)
    for node in peers:
        for tick, seq, event, _, _, source, generation in parts["R%d" % node]:
            if event == audit.I_RX and seq in ordinary:
                lookups[node, seq].append((tick, source, generation))
    counts = dict(lease_evidence="switch_clock" if switches is not None else "receiver_bounds",
                  lease_tagged_hops=0, lease_authority_hops=0, lease_temporary_hops=0,
                  lease_proven_expired_hops=0, lease_straddling_hops=0, lease_unmatched_hops=0)
    expired_names = set()
    prearrival_expired_names = set()
    matched_hits = set()
    if switches is not None:
        counts.update(lease_installed_writes=0, lease_rejected_writes=0, lease_expired_candidates=0,
                      lease_switch_business_hits=0, lease_checked_temporary_lookups=0)
        for (node, seq), decisions in lookups.items():
            for tick, source, g in decisions:
                if source == audit.TEMP:
                    learned = logs[node].get(("local", g), ())
                    if len(learned) != 1 or tick < learned[0]["ns"]:
                        raise ValueError("invalid temporary lease at R%d for %d" % (node, seq))
                    if tick >= learned[0]["deadline"]:
                        finding(report, "expired_temporary_lookup", node, g, seq=seq, time_ns=tick,
                                deadline_ns=learned[0]["deadline"])
                    counts["lease_checked_temporary_lookups"] += 1
        for node, events in switches.items():
            installed = sum(kind == "install" for kind, _ in events.outcomes.values())
            counts["lease_installed_writes"] += installed
            counts["lease_rejected_writes"] += sum(kind == "reject" for kind, _ in events.outcomes.values())
            counts["lease_expired_candidates"] += events.expired
            for (seq, _), ticks in events.selected.items():
                if seq not in ordinary:
                    continue
                sent = lookups[node, seq]
                if (len(sent) != 1 or sent[0][1] != audit.AUTH or
                        any(t < sent[0][0] for t in ticks)):
                    raise ValueError("switch hit lacks matching authoritative query at R%d for %d" % (node, seq))
                counts["lease_switch_business_hits"] += len(ticks)

    for router, seq, received, peer, source, generation in tagged_hops(parts, peers, ordinary, producer_tags):
        counts["lease_tagged_hops"] += 1
        if source not in (audit.AUTH, audit.TEMP):
            raise ValueError("unexpected source for tagged physical Interest")
        counts["lease_authority_hops" if source == audit.AUTH else "lease_temporary_hops"] += 1
        local = logs[router].get(("local", generation), ())
        sent = lookups[router, seq]
        if len(local) != 1 or len(sent) != 1:
            if switches is not None:
                raise ValueError("tagged hop lacks an unambiguous local decision and lease")
            counts["lease_unmatched_hops"] += 1
            continue
        tick, selected, requested = sent[0]
        if not ordinary[seq] <= tick <= received or peers[router][local[0]["port"]] != peer:
            raise ValueError("physical hop contradicts routing record at R%d for %d" % (router, seq))
        if selected != source or (source == audit.TEMP and generation != requested):
            raise ValueError("physical tag contradicts module path at R%d for %d" % (router, seq))
        deadline = local[0]["deadline"]
        selected_tick = tick
        if switches is not None and source == audit.AUTH:
            matches = switches[router].selected.get((seq, generation), ())
            key = router, seq, generation
            if key in matched_hits or len(matches) != 1 or not tick <= matches[0] <= received:
                raise ValueError("actual switch hit and physical generation disagree at R%d for %d" % (router, seq))
            matched_hits.add(key)
            selected_tick = matches[0]
            interval = switches[router].late_installs.get(generation)
            if interval is not None:
                interval["forwarded_hops"] += 1
                if interval["first_hop"] is None:
                    interval["first_hop"] = dict(seq=seq, time_ns=selected_tick, received_ns=received, peer=peer)
        if selected_tick >= deadline:
            if report is not None or switches is not None:
                finding(report, "expired_physical_hop", router, generation, seq=seq, time_ns=selected_tick,
                        deadline_ns=deadline, received_ns=received, peer=peer)
            counts["lease_proven_expired_hops"] += 1
            expired_names.add(seq)
            if prearrival is not None and prearrival[0] <= tick < prearrival[1]:
                prearrival_expired_names.add(seq)
        elif received >= deadline:
            counts["lease_straddling_hops"] += 1
    counts["lease_proven_expired_names"] = len(expired_names)
    counts["lease_proven_expired_names_before_first"] = len(prearrival_expired_names) if prearrival is not None else ""
    if switches is not None:
        intervals = [dict(node=node, generation=g, **interval) for node, state in sorted(switches.items())
                     for g, interval in sorted(state.late_installs.items())]
        inflight = [e for e in intervals if e["submitted_ns"] < e["accepted_ns"]]
        unknown = [e for e in intervals if e["submitted_ns"] >= e["accepted_ns"]]
        counts.update(inflight_installs=json.dumps(inflight, sort_keys=True), inflight_install_count=len(inflight),
                      inflight_forwarded_hops=sum(e["forwarded_hops"] for e in inflight),
                      unknown_submission_order_installs=json.dumps(unknown, sort_keys=True))
    else:
        counts.update(inflight_installs="", inflight_install_count="", inflight_forwarded_hops="",
                      unknown_submission_order_installs="")
    return counts


def read_switches(archive, wire, decoded, cc, logs, trial, meta, report=None):
    named = set(archive.namelist())
    if not meta.get("switch_authority_leases"):
        if "switch_lease_recipe" in meta or any("-switch-leases.tsv" in name for name in named):
            raise ValueError("lease-instrumented run lacks its recording flag")
        return None
    result = {}
    for node in wire:
        config, = cc[node, None, "configured"]
        deadlines = flowmod_deadlines(wire[node], decoded[node][1], config["first"])
        name = "R%d-switch-leases.tsv" % node
        if name not in named or name+".flush" not in named or archive.read(name+".flush").strip() != str(trial).encode():
            raise ValueError("missing switch lease log or flush receipt for this trial: " + name)
        reader = csv.DictReader(io.StringIO(archive.read(name).decode()), delimiter="\t")
        if reader.fieldnames != ["time_ns", "event", "seq", "generation", "deadline_ns", "flag"]:
            raise ValueError("invalid switch lease log: " + name)
        result[node] = switch_events(reader, deadlines, logs[node], report=report, node=node)
    return result
