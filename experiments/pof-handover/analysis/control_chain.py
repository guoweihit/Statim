"""Correlate each route update across the module, PCTRL, control NIC and switch."""
from collections import defaultdict

from . import audit, pof_wire
from .outcomes import finding
from testbed import network as net


def update_messages(pdus, table):
    """Index the controller NIC evidence, retaining timestamps of complete PDUs."""
    messages, modifications = defaultdict(list), {}
    for pdu in pdus:
        frame = pof_wire.application(pdu)
        if frame:
            stage, _, _, port, flag, generation, tag, deadline = frame
            if stage in (net.CONTROL, net.PROBE, net.WITNESS, net.ACK):
                if pdu.incoming != (stage in (net.CONTROL, net.WITNESS)):
                    raise ValueError("unexpected POF message direction for stage %d" % stage)
                messages[stage, generation].append(((flag, port, tag, deadline), pdu))
        generation = pof_wire.authoritative_write(pdu, table)
        if generation is not None:
            if generation in modifications:
                raise ValueError("duplicate authoritative write for generation %d" % generation)
            modifications[generation] = pdu
    return messages, modifications


def verify_updates(node, module, controller, messages, modifications, writes, switch, report=None):
    """Validate observed update prefixes; superseded generations may end at any stage."""
    generations = {g for (kind, g) in module if kind in ("local", "confirmed")}
    generations.update(g for (i, g, kind) in controller if i == node and
                       kind in ("packetin", "write", "witness") and g is not None)
    generations.update(g for stage, g in messages if stage == net.CONTROL or
                       (stage == net.ACK and any(f[0] == net.VERIFY for f, _ in messages[stage, g])))
    generations.update(writes)
    accepted_updates = [e for (i, _, kind), events in controller.items() if i == node and kind == "packetin"
                        for e in events]
    for g in sorted(generations):
        accepted = [e for e in controller[node, g, "witness"] if e["flag"] == net.VERIFY]
        request = messages[net.CONTROL, g]
        pin, write = controller[node, g, "packetin"], controller[node, g, "write"]
        acked = module["confirmed", g]
        acks = [(fields, p) for fields, p in messages[net.ACK, g] if fields[0] == net.VERIFY]
        if not (module["local", g] or accepted or request or pin or write or acked or acks or g in writes):
            continue  # Reset/expiry readbacks share the generation namespace.

        def require(valid, reason):
            if not valid:
                raise ValueError("R%d generation %d: %s" % (node, g, reason))

        require(len(module["local", g]) == 1, "missing or duplicate local route decision")
        local, = module["local", g]
        port, deadline = local["port"], local["deadline"]
        require(len(request) <= 1 and len(pin) <= 1 and len(write) <= 1 and len(accepted) <= 1 and
                len(acked) <= 1 and len(acks) <= 1, "duplicate update stage")
        if request:
            flag, requested_port, hold, requested_deadline = request[0][0]
            require((flag, requested_port, requested_deadline) == (0, port, deadline),
                    "PacketIn fields differ from the local decision")
        if pin:
            require(request and (pin[0]["port"], pin[0]["deadline"], pin[0]["hold"]) == (port, deadline, hold)
                    and local["ns"] <= pin[0]["ns"], "controller acceptance lacks its preceding local request")
        require(bool(write) == (g in writes) == (g in modifications), "incomplete authoritative FlowMod")
        if write:
            entry = write[0]
            require(pin and entry["op"] in ("add", "modify") and
                    (entry["port"], entry["deadline"]) == (port, deadline) and
                    writes[g] == (port, entry["entry"], int(entry["op"] == "modify")) and
                    pin[0]["ns"] <= entry["ns"], "FlowMod differs from its preceding controller decision")
            require(request[0][1].complete_us <= modifications[g].complete_us,
                    "FlowMod precedes incoming request in the control capture")
            outcome = switch.outcomes.get(g) if switch is not None else None
            if outcome and outcome[0] == "install":
                newer = [e for e in accepted_updates if e.get("g", g) > g and e["ns"] < outcome[1]]
                if newer:
                    latest = max(newer, key=lambda e: e["g"])
                    # The post-send log proves an in-flight write only if it precedes the newer acceptance.
                    # Installation order alone does not identify a controller queue ordering violation.
                    switch.late_installs[g] = dict(submitted_ns=entry["ns"], installed_ns=outcome[1],
                                                   installed_port=port, superseding_generation=latest["g"],
                                                   accepted_ns=latest["ns"], superseding_port=latest["port"],
                                                   forwarded_hops=0, first_hop=None)
        if not accepted:
            require(not acks and not acked, "completion without an accepted readback")
            continue

        witness = accepted[0]
        signature = (net.VERIFY, port, g, deadline)
        require(write and witness["port"] == port and witness["tag"] == g and
                write[0]["ns"] <= witness["ns"], "readback precedes or disagrees with the write")
        if switch is not None:
            outcome = switch.outcomes.get(g)
            # PCTRL logs "write" after send; the switch can execute before that log call.
            require(outcome and pin[0]["ns"] <= outcome[1], "missing or inconsistent switch installation record")
        if acks:
            require(acks[0][0] == signature, "completion PacketOut differs from the verified generation")
        # Multiple probes and their returned witnesses can overlap. A matching reply
        # must complete after at least one matching probe, and before the observed ACK.
        probes = [p for fields, p in messages[net.PROBE, g] if fields == signature and
                  modifications[g].complete_us <= p.complete_us]
        replies = [p for fields, p in messages[net.WITNESS, g] if fields == signature]
        require(any(probe.complete_us <= reply.complete_us and
                    (not acks or reply.complete_us <= acks[0][1].complete_us)
                    for probe in probes for reply in replies), "missing ordered probe and matching readback")
        if switch is not None and (outcome[0] != "install" or outcome[1] > witness["ns"]):
            if report is None:
                require(False, "readback lacks a preceding switch installation")
            finding(report, "readback_without_preceding_install", node, g, outcome=outcome[0],
                    execution_ns=outcome[1], witness_ns=witness["ns"])
        if acked:
            completion = acked[0]
            # Earlier archives timestamp only the log immediately after clearing the route.
            received = completion.get("accepted_ns", completion["ns"])
            require(acks and (completion["port"], completion["deadline"]) == (port, deadline) and
                    local["ns"] <= received <= completion["ns"],
                    "local confirmation lacks a matching ACK or coherent timestamps")
            if received < witness["ns"]:
                finding(report, "local confirmation before readback", node, g, received_ns=received,
                        witness_ns=witness["ns"])
            if received >= deadline:
                require("accepted_ns" in completion, "local confirmation lacks an exact pre-expiry acceptance timestamp")
                finding(report, "local confirmation after expiry", node, g, received_ns=received, deadline_ns=deadline)


def first_installation(decision, hop, switch):
    """Bound R5's forwarding instant by local selection and the observed R6 reception."""
    row = dict(r5_first_module_decision_ns="", r5_first_peer_rx_ns="", r5_first_install_ns="",
               r5_first_forward_vs_install="unknown")
    if decision is None or hop is None:
        return row
    row.update(r5_first_module_decision_ns=decision[0], r5_first_peer_rx_ns=hop[0])
    generation = hop[6]
    if switch is None or not generation:
        return row
    outcome = switch.outcomes.get(generation)
    if not outcome or outcome[0] != "install":
        row["r5_first_forward_vs_install"] = "no_install_observed"
        return row
    time = outcome[1]
    row["r5_first_install_ns"] = time
    if hop[0] < time:
        row["r5_first_forward_vs_install"] = "before_install"
    elif time <= decision[0] or hop[5] == audit.AUTH:
        row["r5_first_forward_vs_install"] = "at_or_after_install"
    else:
        row["r5_first_forward_vs_install"] = "overlaps_install"
    return row
