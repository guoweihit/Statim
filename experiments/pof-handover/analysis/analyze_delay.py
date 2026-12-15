"""Verify and extract per-handover timings for the physical POF control-delay sweep."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
from statistics import median
from zipfile import ZipFile

from . import audit, conditions, control_chain
from testbed import network as net
from .lease import observed_leases, read_switches
from .outcomes import Findings, disposition
from .timed_pof import decode_capture
from run import CONTROL_IMAGE, DEVICE_IMAGE, check_images, parse_cpus, sha


def one(records, label):
    if len(records) != 1:
        raise ValueError("expected a single %s, observed %d" % (label, len(records)))
    return records[0]


def parse_jsonl(archive, name):
    return [json.loads(line) for line in archive.read(name+".jsonl").splitlines()]


def physical_path(seq, face, arrivals, returns, peers, returned, data_face=None):
    prev, path = "c", []
    for _, node, port in sorted(arrivals[seq]):
        if peers[node][port] != prev:
            raise ValueError("inconsistent physical ingress for Interest %d" % seq)
        prev = str(node)
        path.append(node)
    assert path and path[-1] == (3 if face == 1 else 6)
    if returned:
        hops = sorted(returns[seq])
        data_face = face if data_face is None else data_face
        if data_face == face:
            assert [node for _,node,_,_ in hops] == path[::-1]
        else:
            assert hops and hops[0][1] == (3 if data_face==1 else 6) and hops[-1][1] == path[0]
        prev = "a" if data_face == 1 else "b"
        for j, (_,node,port,out) in enumerate(hops):
            assert peers[node][port] == prev
            assert peers[node][out] == (str(hops[j+1][1]) if j+1<len(hops) else "c")
            prev = str(node)
    return ">".join(map(str,path))


def forwarding_source(decision, wire_source, tag, arrived):
    if not arrived:
        return "no_arrival"
    if not decision or tag=="":
        return "unknown"
    _, lookup, requested = decision
    if lookup==audit.BASE:
        if tag: raise ValueError("tagged frame after parent fallback")
        return "fallback"
    if lookup==audit.TEMP:
        if wire_source!=audit.TEMP or not tag or tag!=requested:
            raise ValueError("temporary lookup and forwarded generation disagree")
        return "temporary"
    if lookup==audit.AUTH:
        if wire_source==audit.TEMP: raise ValueError("temporary frame after authoritative lookup")
        return "authority" if tag else "fallback"
    return "unknown"


def delivery_round(tags, generations):
    if all(tag in generations for tag in tags):
        return max(generations.index(tag)+1 for tag in tags)
    return ""


def qdisc_checks(archive, topo, delay, meta):
    shaping = json.loads(archive.read("control-shaping.json"))
    assert shaping["added_rtt_ms"] == delay and shaping["egress_delay_us"] == delay*500
    assert shaping["aggregate_mbps"] == 0
    final = json.loads(archive.read("final-control-queues.json"))
    cal, drops = [], 0
    for role in net.ROUTERS + ("controller",):
        for record in (shaping["devices"][role], final[role]):
            q = one(record, "control egress qdisc")
            if delay:
                assert q["kind"] == "netem" and abs(q["options"]["delay"]["delay"]-delay/2000)<1e-8
                assert q["options"]["limit"] == 10000 and "rate" not in q["options"]
            else:
                assert q["kind"] == "noqueue"
        if delay:
            assert final[role][0]["packets"] > 0
        drops += final[role][0]["drops"]
    for role in net.DEVICES:
        inv = json.loads(archive.read("device-"+role+".json"))
        assert not meta["args"]["cpus"] or parse_cpus(inv["cpus_allowed"]) == parse_cpus(meta["args"]["cpus"])
    for role in net.ROUTERS:
        samples=json.loads(archive.read("calibration-"+role+".json"))
        assert len(samples)==3 and min(samples)>=delay-.5
        cal.extend(samples)
    qdiscs={q["dev"]:q for q in topo["qdiscs"] if q["kind"]=="netem" and q["dev"]!="eth0"}
    data, _ = net.link_pairs()
    assert set(qdiscs) == {dev for pair in data for dev in pair}
    for dev,q in qdiscs.items():
        opt=q["options"]
        assert opt["limit"]==10000 and opt["delay"]["delay"]==.01 and opt["rate"]["rate"]==125000000
        assert opt.get("loss-random",{}).get("loss",0)==int(dev in ("hostb","r6b"))
    return dict(cal_rtt_ms=median(cal),cal_min_ms=min(cal),cal_max_ms=max(cal),control_qdisc_drops=drops)


def extract(block, receipt=None, *, trace_refresh_ns=2_000_000_000):
    meta=json.loads((block/"run-meta.json").read_text())
    if receipt is None:
        receipt=json.loads((block/"complete.json").read_text())
    assert sha(block/"raw.zip")==receipt["archive_sha256"]
    with ZipFile(block/"raw.zip") as z:
        plan=json.loads(z.read("plan.json"))
        delay=plan["control_rtt_ms"]
        assert plan["rate"]==1000 and plan["window_ms"]==4000 and plan["traffic_after_move_s"]==10
        assert meta["args"]["control_rtt_ms"]==delay and receipt["trials"]==len(plan["trials"])==1
        topo=json.loads(z.read("network.json"))
        addresses=audit.check_devices(z,topo,meta)
        calibration=qdisc_checks(z,topo,delay,meta)
        ports={i:json.loads(z.read("ports-%d.json"%i)) for i in range(1,7)}
        peers={i:{v:net.ports(i)[k] for k,v in p.items()} for i,p in ports.items()}
        with z.open("southbound.pcap") as pcap:
            wire,tails=decode_capture(pcap,addresses["controller"],{i:addresses["R%d"%i] for i in ports})
        controller=parse_jsonl(z,"controller")
        cc=defaultdict(list)
        for event in controller:
            cc[event["node"],event.get("g"),event["event"]].append(event)
        decoded={}
        for i,p in ports.items():
            config=one(cc[i,None,"configured"],"device connection")
            assert config["ports"]==p
            decoded[i]=audit.wire_events(wire[i],i,p[net.interface(i,"m")],config["first"],p,verify_name_hashes="endpoint_architecture" in meta)
        logs={}
        for i in ports:
            events=parse_jsonl(z,"R%d"%i)
            logs[i]=defaultdict(list)
            for e in events:
                logs[i][e["event"],e.get("g", e.get("seq",0)//audit.UNIT)].append(e)
        producer_logs=parse_jsonl(z,"producer")
        report = Findings()
        switches=read_switches(z,wire,decoded,cc,logs,plan["trials"][0]["trial"],meta,report)
        updates = {}
        for node, pdus in wire.items():
            config, = cc[node, None, "configured"]
            updates[node] = control_chain.update_messages(pdus, config["first"])
            control_chain.verify_updates(node, logs[node], cc, *updates[node], decoded[node][1],
                                         switches[node] if switches is not None else None, report)
        rv_trace_data={e["g"] for e in parse_jsonl(z,"rv") if e["event"]=="td"}
        producer=defaultdict(list)
        for e in producer_logs:
            producer[e["event"], e.get("g")].append(e)
        streams={r:audit.PacketGroups(z,r) for r in net.ROUTERS+net.HOSTS}
        replay, endpoint_checks = audit.replay_endpoints(z,meta)
        rows,controls=[],[]
        for tr in plan["trials"]:
            t=tr["trial"]; base=t*audit.UNIT; warm=tr.get("initial_sequence",0)+t*100+20; moved=warm+1
            assert meta["args"]["sweep_pair"]==tr["pair"] and (meta["args"]["sweep_mode"]=="on")==tr["enabled"]
            attrs=dict(added_rtt_ms=delay,pair=tr["pair"],trial=t,enabled=int(tr["enabled"]),
                       start_id=meta["containers"]["controller"],worker_cpus=meta["args"]["cpus"],
                       trial_epoch_ms=tr.get("kite_epoch_ms",""))
            assert tr["burst"]==tr["hold_ms"]==0
            if meta.get("official_kite"):
                cut=one([e for e in producer_logs if e["trial"]==t and e["event"]=="reattach"],"reattachment")
                move=cut["when"]
                requests=[e for e in producer_logs if e["event"]=="trace_sent" and e["trial"]==t
                          and e["face"]=="b" and e["ns"]>=move]
                assert requests and requests[0]["trigger"]==cut["trigger"]
                generations=[e["g"] for e in requests]
                assert generations==sorted(set(generations))
                assert all(e["g"]+tr["kite_epoch_ms"]==e["timestamp_ms"] for e in requests)
                moved=generations[0]
            else:
                move=one(producer["reattach",moved],"reattachment")["when"]
                generations=list(range(moved,moved+5))
            trace=one(producer["trace_sent",moved],"first trace")
            assert trace["face"]=="b"
            parts={role:reader.read(t) for role,reader in streams.items()}
            audit.restore_endpoint_faces(parts,replay,t,meta.get("endpoint_wire_routes"))
            cons,prod=parts["consumer"],parts["producer"]
            issued={r[1]:r[0] for r in cons if r[2]==audit.I_SENT}
            returned={r[1]:r for r in cons if r[2]==audit.D_RX}
            received={r[1]:r for r in prod if r[2]==audit.I_RX}
            assert len(issued)==sum(r[2]==audit.I_SENT for r in cons)
            assert len(returned)==sum(r[2]==audit.D_RX for r in cons) and returned.keys()<=received.keys()
            assert all(r[0]>=received[s][0] for s,r in returned.items())
            assert received[base+1][3]==returned[base+1][3]==1
            for node,expected in net.OLD_NEXT.items():
                ok=[e for e in logs[node]["branch_data",t] if e["ns"]<move and e["peer"]==str(expected)
                    and e["seq"] in received and received[e["seq"]][3]==1]
                assert ok, "old authority not exercised on R%d"%node
            ordinary={s:stamp for s,stamp in issued.items() if 1000<=s-base<900000}
            cohort={s for s,stamp in ordinary.items() if move<=stamp<move+4_000_000_000}
            good={s for s in cohort if s in returned and returned[s][0]-issued[s]<=2_000_000_000}
            assert cohort
            first=min((r for s,r in received.items() if s in ordinary and r[3]==2 and r[0]>=move),default=None)
            if replay:
                first_data=returned.get(endpoint_checks[str(t)]["first_data_seq"])
            else:
                first_data=min((r for s,r in returned.items() if s in ordinary and r[3]==2 and r[0]>=move),default=None)
            arrivals,backs,lookups=defaultdict(list),defaultdict(list),{}
            authority=[]
            for node in ports:
                for tick,seq,event,ing,out,origin,tag in parts["R%d"%node]:
                    if seq not in ordinary and seq!=base+1:
                        continue
                    if event==audit.ARRIVAL:
                        arrivals[seq].append((tick,node,ing))
                        if node==6 and peers[node][ing]=="5" and origin==audit.AUTH and tag in generations:
                            authority.append((tick,seq,tag))
                    elif event==audit.D_RX:
                        backs[seq].append((tick,node,ing,out))
                    elif event==audit.I_RX and node in (5,6):
                        lookups[node,seq]=(tick,origin,tag)
            assert physical_path(base+1,1,arrivals,backs,peers,True)=="4>5>2>3"
            for seq in good:
                physical_path(seq,received[seq][3],arrivals,backs,peers,True,returned[seq][3])
            path=physical_path(first[1],2,arrivals,backs,peers,first[1] in returned,
                               returned[first[1]][3] if first[1] in returned else None) if first else ""
            stages={}
            for node,peer in net.NEW_NEXT.items():
                first_local=next((e for gen in generations for e in logs[node]["local",gen]),None)
                if first_local:
                    stages[node]=first_local
                local=logs[node]["local",moved]
                port=ports[node][net.interface(node,peer)]
                messages, modifications = updates[node]
                request = messages[net.CONTROL, moved]
                packet = request[0][1] if request else None
                flowmod = modifications.get(moved)
                span=lambda pdu:(pdu.complete_us-pdu.first_us)/1000 if pdu else ""
                fragments=dict(packetin_payload_span_ms=span(packet),flowmod_payload_span_ms=span(flowmod),
                    wire_packetin_to_flowmod_ms=(flowmod.first_us-packet.complete_us)/1000 if packet and flowmod else "")
                pin=cc[node,moved,"packetin"];write=cc[node,moved,"write"]
                if not local:
                    controls.append(dict(attrs,**fragments,node=node,generation=moved,local_from_move_ms="",local_to_controller_ms="",
                        local_to_write_submission_ms="",local_to_readback_ms="",local_to_clear_ms="",
                        controller_processing_ms="",authoritative_flowmod_seen=0))
                    continue
                local=one(local,"first-generation local decision")
                assert local["port"]==port and local["ttl"]==5000
                assert not request or request[0][0][2] == tr["hold_ms"]
                witness=[e for e in cc[node,moved,"witness"] if e["flag"]==net.VERIFY]
                ack=logs[node]["confirmed",moved]
                since=lambda events:(events[0]["ns"]-local["ns"])/1e6 if events else ""
                controls.append(dict(attrs,**fragments,node=node,generation=moved,local_from_move_ms=(local["ns"]-move)/1e6,
                    local_to_controller_ms=since(pin),local_to_write_submission_ms=since(write),
                    local_to_readback_ms=since(witness),local_to_clear_ms=since(ack),
                    controller_processing_ms=(write[0]["ns"]-pin[0]["ns"])/1e6 if write else "",
                    authoritative_flowmod_seen=int(flowmod is not None)))
            first_auth=min(authority) if authority else None
            stamp5=lookups.get((5,first[1])) if first else None
            stamp6=lookups.get((6,first[1])) if first else None
            r5=stages.get(5)
            r6=stages.get(6)
            # R6 receives the new direction from R5 but may still be waiting for
            # its own producer-facing authority. Count actual packets at R6.
            early_auth=[q for tick,q,tag in authority if stamp6 and tick<stamp6[0] and q not in received]
            in6=[r for r in parts["R6"] if first and r[1]==first[1] and r[2]==audit.ARRIVAL and peers[6][r[3]]=="5"]
            tag5=in6[0][6] if len(in6)==1 else ""
            # The earlier NFD bridge recorded no last-hop generation, even though its
            # producer.bin writer filled that field with zero.
            wire6 = not replay or "producer-interest-routes.tsv" in z.namelist()
            tag6 = first[6] if first and wire6 else ""
            origin6 = first[5] if first and wire6 else None
            round_used=delivery_round([tag5,tag6],generations)
            row=dict(attrs,**calibration,moved_generation=moved,phase_ns=tr["phase_ns"],pcap_incomplete_trailing_pdus=len(tails),
                     trace_dispatch_ms=(trace["ns"]-move)/1e6,
                     first_interest_ms=(first[0]-move)/1e6 if first else "",
                     first_data_ms=(first_data[0]-move)/1e6 if first_data else "",
                     first_interest_seq=first[1] if first else "", first_data_seq=first_data[1] if first_data else "",
                     first_path=path,r5_lookup=stamp5[1] if stamp5 else "", r6_lookup=stamp6[1] if stamp6 else "",
                     r5_first_delivered_tag=tag5, r6_first_delivered_tag=tag6,
                     r5_first_source=forwarding_source(stamp5,in6[0][5] if len(in6)==1 else None,tag5,bool(first)),
                     r6_first_source=forwarding_source(stamp6,origin6,tag6,bool(first)),
                     first_route_round=round_used, r6_wire_tag_recorded=int(wire6),
                     first_data_interest_ingress=received[first_data[1]][3] if first_data else "",
                     first_data_egress=first_data[3] if first_data else "",
                     first_trace_interest_routers=">".join(str(n) for n in net.NEW_PATH if logs[n]["ti",moved]),
                     first_trace_reached_rv=int(moved in rv_trace_data),
                     first_trace_return_at_producer=int(bool(producer["trace_return",moved])),
                     trace_returns=sum(bool(producer["trace_return",g]) for g in generations),
                     r5_first_local_generation=r5["g"] if r5 else "",
                     r5_local_ms=(r5["ns"]-move)/1e6 if r5 else "",
                     r6_local_ms=(r6["ns"]-move)/1e6 if r6 else "",
                     r5_learn_to_first_ms=(stamp5[0]-r5["ns"])/1e6 if stamp5 and r5 else "",
                     r6_learn_to_first_ms=(stamp6[0]-r6["ns"])/1e6 if stamp6 and r6 else "",
                     r5_learn_to_first_authority_ms=(lookups[5,first_auth[1]][0]-r5["ns"])/1e6 if first_auth and r5 else "",
                     r5_installed_path_packets_at_r6_before_first=len(early_auth) if stamp6 else "",
                     first_authority_generation=first_auth[2] if first_auth else "",
                     first_authority_seq=first_auth[1] if first_auth else "",
                     issued_4s=len(cohort), satisfied_4s=len(good), last_ordinary_issue_ms=(max(ordinary.values())-move)/1e6)
            if meta.get("official_kite") and "official-kite.json" in z.namelist():
                row.update({"kite_"+k:v for k,v in json.loads(z.read("official-kite.json")).items()})
            row.update(observed_leases(parts,peers,ordinary,logs,wire6,switches,(move,first[0]) if first else None,
                                       report))
            row.update(report.fields(switches is not None))
            row.update(conditions.check_trial(z, meta, tr, move, ordinary, producer_logs, first, trace_refresh_ns))
            row.update(control_chain.first_installation(stamp5, in6[0] if len(in6)==1 else None,
                                                        switches[5] if switches is not None else None))
            if "endpoint_architecture" in meta:
                edge = endpoint_checks[str(t)]
                if meta.get("endpoint_wire_routes") and json.loads(z.read("endpoint-checks.json"))[str(t)]!=edge:
                    raise ValueError("endpoint summary differs from raw interface observations")
                row.update({k:v for k,v in edge.items() if k not in
                            ("first_data_seq","first_data_interest_ingress","first_data_egress")})
                if first and edge["producer_app_first_ms"] is not None:
                    assert edge["producer_app_first_ms"] >= row["first_interest_ms"]
                if first_data:
                    assert edge["verified_application_returns"] and edge["consumer_edge_first_ms"] <= row["first_data_ms"]
            row["recorded_protocol_status"] = receipt.get("protocol_status", "")
            row["recorded_protocol_audit_version"] = receipt.get("protocol_audit_version", 1) if "protocol_status" in receipt else ""
            rows.append(row)
        for stream in streams.values():
            assert stream.current is None
    if "protocol_status" in receipt:
        result, = rows
        status = result["protocol_status"]
        findings = json.loads(result["protocol_findings"])
        version = receipt.get("protocol_audit_version", 1)
        if version == 1:
            # The first outcome schema classified execution after newer acceptance
            # as a violation. Verify that original classification against the raw times.
            for name in ("inflight_installs", "unknown_submission_order_installs"):
                for item in json.loads(result[name] or "[]"):
                    example = {k:item[k] for k in ("installed_ns","installed_port","accepted_ns",
                                                     "superseding_generation","superseding_port")}
                    old = dict(node=item["node"], generation=item["generation"])
                    findings.append(dict(old, kind="old_install_after_controller_acceptance", count=1,
                                         first_example=example))
                    if item["forwarded_hops"]:
                        findings.append(dict(old, kind="forwarded_after_superseded_install", count=item["forwarded_hops"],
                                             first_example=dict(example, **item["first_hop"])))
            findings.sort(key=lambda f:(f["kind"],f["node"],f["generation"]))
            if findings:
                status = "observed_violation"
        elif version == 2:
            if any(receipt[k] != result[k] for k in ("inflight_install_count", "inflight_forwarded_hops")):
                raise ValueError("receipt's in-flight counts differ from the archived observations")
        else:
            raise ValueError("unknown protocol audit version")
        if (receipt["protocol_status"] != status or receipt["protocol_findings"] != findings or
                any(receipt[k] != result[k] for k in ("first_interest_ms", "first_data_ms"))):
            raise ValueError("receipt's protocol outcome differs from the archived observations")
    return rows,controls


def pair_chronology(design, rows):
    selected = {(r["added_rtt_ms"], r["pair"], int(r["enabled"])): r for r in rows}
    report = []
    strict = design.get("enforce_pair_order", False)
    for planned in design["pairs"]:
        delay, pair = planned["added_rtt_ms"], planned["pair"]
        order = planned["modes"]
        if sorted(order) != ["off", "on"]:
            raise ValueError("expected one enabled and one disabled arm in a pair")
        first, second = [selected.get((delay, pair, int(mode == "on"))) for mode in order]
        result = dict(added_rtt_ms=delay, pair=pair, planned_first=order[0], observed_first="",
                      on_minus_off_first_issue_after_move_ms="",
                      schedule_start_difference_ms="", between_attempts_ms="",
                      first_planned_attempt=first["attempt"] if first else "",
                      second_planned_attempt=second["attempt"] if second else "", status="incomplete")
        if first is None or second is None:
            if strict and second is not None:
                raise ValueError("second arm was acquired before its missing first arm")
        else:
            on, off = (first, second) if order[0] == "on" else (second, first)
            if all(arm.get("first_issue_after_move_ns") is not None for arm in (on, off)):
                result["on_minus_off_first_issue_after_move_ms"] = (
                    on["first_issue_after_move_ns"] - off["first_issue_after_move_ns"]) / 1e6
            first_epoch, second_epoch = first.get("trial_epoch_ms"), second.get("trial_epoch_ms")
            result["status"] = "unknown"
            if first_epoch and second_epoch and first_epoch != second_epoch:
                gap = int(second_epoch) - int(first_epoch)
                result.update(observed_first=order[0 if gap > 0 else 1], schedule_start_difference_ms=gap,
                              status="as_planned" if gap > 0 else "reversed")
            if strict and result["status"] != "as_planned":
                raise ValueError("accepted workload epochs contradict the planned pair order")
            finish, start = first.get("attempt_finished_unix_ns"), second.get("attempt_started_unix_ns")
            if finish and start:
                result["between_attempts_ms"] = (start - finish) / 1e6
                if strict and start < finish:
                    raise ValueError("accepted cold-start attempts overlap or host clock moved backwards")
        report.append(result)
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("campaign",type=Path)
    p.add_argument("output",type=Path)
    p.add_argument("--partial",action="store_true",help="summarize completed cold blocks during acquisition")
    args=p.parse_args()
    if not __debug__:
        p.error("assertions are needed to verify the recorded packets")
    design=json.loads((args.campaign/"design.json").read_text())
    planned={(p["added_rtt_ms"],p["pair"],int(mode=="on")):p["phase_ns"]
             for p in design["pairs"] for mode in p["modes"]}
    rows,controls=[],[]
    pinned_images=design["fingerprints"].get("images")
    images=pinned_images
    attempts = []
    protected = []
    for directory in sorted((args.campaign/"raw").glob("rtt-*/pair-*/*/attempt-*")):
        rc = directory/"complete.json"
        item = dict(attempt=directory.relative_to(args.campaign).as_posix())
        if not rc.is_file():
            item.update(disposition(directory))
            attempts.append(item)
            if item["disposition"] == "unresolved":
                protected.append(item["attempt"])
            continue
        metadata=json.loads((rc.parent/"run-meta.json").read_text())
        # Historical designs lack image IDs; their run records must agree with each other.
        images=check_images(metadata.get("images"),images)
        if pinned_images is None:
            required_tags={CONTROL_IMAGE, DEVICE_IMAGE}
            endpoint_tag=metadata.get("endpoint_software")
            if endpoint_tag or metadata.get("endpoint_architecture") or metadata.get("official_kite"):
                if not isinstance(endpoint_tag,str) or not endpoint_tag or endpoint_tag in required_tags:
                    raise ValueError("missing distinct legacy endpoint image tag: "+str(rc.parent))
                required_tags.add(endpoint_tag)
            if set(images)!=required_tags:
                raise ValueError("incomplete legacy runtime image roles: "+str(rc.parent))
        if not all(metadata.get(k)==v for k,v in design["fingerprints"].items()):
            raise ValueError("cold start differs from the campaign fingerprints: "+str(rc.parent))
        trials,events=extract(rc.parent)
        timing = rc.parent/"attempt-timing.json"
        attempt = json.loads(timing.read_text()) if timing.is_file() else None
        if attempt is not None and (attempt["exit_code"] != 0 or
                                    attempt["started_unix_ns"] > attempt["finished_unix_ns"]):
            raise ValueError("successful receipt has inconsistent attempt timing: " + str(rc.parent))
        for trial in trials:
            trial.update(attempt=rc.parent.name,
                         attempt_started_unix_ns=attempt["started_unix_ns"] if attempt else "",
                         attempt_finished_unix_ns=attempt["finished_unix_ns"] if attempt else "")
        trial, = trials
        item.update(disposition="included", reason="", reattachment_recorded=True,
                    protocol_status=trial.get("protocol_status", "unreported"),
                    recorded_protocol_status=trial.get("recorded_protocol_status", ""),
                    inflight_install_count=trial.get("inflight_install_count", ""),
                    inflight_forwarded_hops=trial.get("inflight_forwarded_hops", ""),
                    protocol_findings=trial.get("protocol_findings", ""), first_interest_ms=trial.get("first_interest_ms", ""),
                    first_data_ms=trial.get("first_data_ms", ""))
        attempts.append(item)
        rows.extend(trials);controls.extend(events)
    args.output.mkdir(parents=True,exist_ok=True)
    audit.csvout(args.output/"attempts.csv", attempts,
                 list(dict.fromkeys(k for item in attempts for k in item)) or ["attempt", "disposition"])
    if protected and not args.partial:
        raise ValueError("unresolved post-reattachment attempts; see attempts.csv: " + ", ".join(protected))
    keys=[(r["added_rtt_ms"],r["pair"],r["enabled"]) for r in rows]
    if (len(set(keys))!=len(keys) or len({r["start_id"] for r in rows})!=len(rows)
            or (not args.partial and set(keys)!=set(planned))):
        raise ValueError("incomplete or duplicated sweep")
    assert len(planned)==2*len(design["controller_rtt_ms"])*design["pairs_per_delay"] and all(r["phase_ns"]==planned[k] for r,k in zip(rows,keys))
    if not rows:
        raise ValueError("no completed acquisitions")
    order = pair_chronology(design, rows)
    audit.csvout(args.output/"pair-order.csv",order)
    audit.csvout(args.output/"trials.csv",rows)
    audit.csvout(args.output/"control-updates.csv",controls)
    print("Verified %d handovers, %d moving-route decisions and %d satisfied four-second-window paths." %
          (len(rows),len(controls),sum(r["satisfied_4s"] for r in rows)))


if __name__=="__main__":
    main()
