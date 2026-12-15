"""Verify independent network, application and native POF observations from a finished cold block."""
import argparse
from collections import Counter,defaultdict
import csv
import io
import itertools
import json
import math
from pathlib import Path
from statistics import median
import struct
from zipfile import ZipFile
from testbed import network as net
from testbed import endpoint_records
from . import pof_wire

REC=struct.Struct("<QQBBBBI")
I_RX,D_RX,I_SENT,D_SENT,STALE_FACE,AGGREGATED,UNSOLICITED,ARRIVAL=range(1,9)
AUTH,TEMP,BASE,REVERSE=range(1,5)
UNIT=1000000

def q95(xs):
    return sorted(xs)[math.ceil(.95*len(xs))-1] if xs else ""

def csvout(path, items, fields=None):
    if fields is None:
        if not items:
            return
        fields = list(items[0])
    with path.open("w", newline="", encoding="utf8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(items)


def replay_endpoints(z, meta):
    """NFD archives retain the real Data egress even when older binary rows lost it."""
    if "endpoint_architecture" not in meta:
        return {}, {}
    has_routes = "producer-interest-routes.tsv" in z.namelist()
    if meta.get("endpoint_wire_routes") and not has_routes:
        raise ValueError("missing last-hop route evidence")
    prefix = endpoint_records.PREFIX if meta.get("official_kite") else "/rv/alice/photo/"
    records, checks = endpoint_records.business_records(z.read, prefix, has_routes)
    by_trial = defaultdict(dict)
    for role, rows in records.items():
        for trial, group in itertools.groupby(rows, lambda r:r[1]//UNIT):
            if trial:
                by_trial[trial][role] = list(group)
    return by_trial, checks


def restore_endpoint_faces(parts, replay, trial, require_match):
    if not replay:
        return
    for role in net.HOSTS:
        rows = replay[trial].get(role, [])
        if require_match and rows != parts[role]:
            raise ValueError("endpoint binary/raw mismatch for " + role)
        parts[role] = rows


def unique(seq,context):
    vals=list(seq)
    if len(vals)!=1:raise ValueError("{}: expected one, found {}".format(context,len(vals)))
    return vals[0]

class PacketGroups:
    """Consume binary events per trial; keep only one trial of packet observations in RAM."""
    def __init__(self,z,name):
        self.f=z.open(name+".bin")
        self.groups=itertools.groupby(self.events(),key=lambda r:r[1]//UNIT)
        self.current=next(self.groups,None)
    def events(self):
        while True:
            b=self.f.read(REC.size*8192)
            if not b:self.f.close();return
            for rec in REC.iter_unpack(b):
                if rec[1]>=UNIT:yield rec
    def read(self,i):
        if self.current is None or self.current[0]>i:return []
        assert self.current[0]==i
        values=list(self.current[1])
        self.current=next(self.groups,None)
        return values


def wire_events(msgs,node,module,table,ports,verify_name_hashes=False):
    """Independent PCAP counts, per-key modifications and successful tagged readbacks."""
    app=defaultdict(list);writes={};deletes=[];background=defaultdict(list);ingress_rules=0
    shape=Counter();pdu_bytes=Counter()
    for m in msgs:
        b=m.raw
        frame=pof_wire.application(m)
        if frame:
            stage,key,ing,port,flag,g,tag,deadline=frame
            if stage not in (net.CONTROL,net.WITNESS,net.ACK,net.PROBE,net.RESET,net.BACKGROUND):continue
            assert key==net.KEY
            if m.incoming:
                expect_port=ports.get("r6b") if stage==net.BACKGROUND else module
                assert (m.kind,pof_wire.u32(b,24),pof_wire.u16(b,30))==(10,node,expect_port)
            else:assert m.kind==14 and pof_wire.u32(b,36)==module
            app[stage,g].append((flag,port,tag,deadline))
            shape[stage]+=1;pdu_bytes[stage]+=len(b)
        if m.incoming or m.kind!=15:continue
        assert len(b)==2192
        if b[8]==0 and b[32]==table and b[56:60]==bytes.fromhex("88b55107"):
            # First pass: copy the native ingress port (metadata bit offset 16)
            # into the grid header at bit offset 128, then output to this router's module.
            assert (pof_wire.u16(b,384),pof_wire.u16(b,390),pof_wire.u16(b,392),pof_wire.u16(b,396))==(2,128,8,16)
            assert pof_wire.u16(b,432)==0 and pof_wire.u32(b,444)==module
            ingress_rules+=1
        if b[8]==3 and b[32]==table:
            deletes.append(pof_wire.u32(b,40))
        if (b[8] not in (0,1) or b[32]!=table or b[56:59]!=b"\x88\xb5"+bytes([net.LOOKUP])
            or b[72:76]!=b"\xff"*4):continue
        key=b[59]
        if key not in (net.KEY,32,33):continue
        # Two field SET actions followed by GOTO: output byte then lookup generation.
        assert (pof_wire.u16(b,390),pof_wire.u16(b,392),pof_wire.u16(b,438),pof_wire.u16(b,440))==(136,8,184,32)
        port,tag=b[396],pof_wire.u32(b,444)
        if key==net.KEY:
            if verify_name_hashes:
                assert pof_wire.u16(b,90)==280 and pof_wire.u16(b,92)==32
                assert b[96:100]==net.name_hashes(net.PREFIX) and b[112:116]==bytes.fromhex("ffffff00")
            if tag in writes:raise ValueError(("duplicate authoritative write",node,tag))
            writes[tag]=(port,pof_wire.u32(b,40),b[8])
        elif b[8]==1:background[tag].append(key)
    assert ingress_rules==1
    return app,writes,deletes,background,shape,pdu_bytes

def check_devices(archive, topology, meta):
    data, modules = net.link_pairs()
    assert {tuple(x) for x in topology["module"]} == set(modules)
    namespaces = topology["namespaces"]
    assert set(namespaces) == set(net.DEVICES) and len(set(namespaces.values())) == 10
    assert set(meta["containers"]) == set(net.DEVICES) and len(set(meta["containers"].values())) == 10
    endpoints, addresses = {}, {}
    for role in net.DEVICES:
        device = json.loads(archive.read("device-" + role + ".json"))
        assert device["role"] == role and device["netns"] == namespaces[role]
        expected = {i for pair in data + modules for i in pair if net.owner(i) == role}
        if role in net.ROUTERS + ("controller",):
            expected.add("eth0")
            eth = next(i for i in topology["interfaces"][role] if i["ifname"] == "eth0")
            addresses[role], = [a["local"] for a in eth["addr_info"] if a["family"] == "inet"]
        assert set(device["interfaces"]) == expected | {"lo"}
        procs = device["processes"]
        if "cpp_libraries" in meta:
            for proc in procs:
                if proc["exe"].startswith("/cpp-module/"):
                    target = Path(proc["exe"]).name
                    if proc.get("bundled_libraries") != meta["cpp_libraries"][target]:
                        raise ValueError("loaded private libraries differ from the native build: " + role)
        assert all(p["netns"] == device["netns"] for p in procs)
        switches = [p for p in procs if p["exe"] == "/inputs/pofswitch"]
        cpp = [p for p in procs if p["exe"] == "/cpp-module/statim-pof-module"]
        control = [p for p in procs if "pox.py" in p["argv"]]
        hosts = [p["argv"][-1] for p in procs if p["argv"][1:3] == ["/study/device.py", "serve"]]
        assert len(switches) == len(cpp) == int(role in net.ROUTERS)
        assert len(control) == int(role == "controller")
        assert hosts == ([role] if role in net.HOSTS else [])
        if "endpoint_architecture" in meta:
            names = [Path(p["exe"]).name for p in procs]
            assert names.count("nfd") == int(role in net.HOSTS)
            assert names.count("header-processor") == int(role in net.HOSTS)
            if meta.get("official_kite"):
                assert names.count("kiterv")==int(role=="rv") and names.count("kiteproducer")==int(role=="producer")
            else:
                assert names.count("kite-endpoint") == int(role in ("rv","producer"))
            assert names.count("ndn-traffic-server") == int(role == "producer")
            if role in net.HOSTS and meta.get("ingress_name_hashes"):
                counters = json.loads(archive.read(role+"-bridge-counters.json"))
                assert counters["encapsulated"] and counters["decapsulated"] and counters["rejected"]==0
            if role in net.HOSTS:
                assert "udp4://127.0.0.1:16363" in archive.read(role+"-nfd-faces.txt").decode()
        if cpp:
            assert cpp[0]["argv"][1] == role[1:]
            flags = switches[0]["argv"]
            assert flags[flags.index("-d")+1] == role[1:]
            assert {flags[j+1] for j,x in enumerate(flags) if x=="-a"} == set(net.ports(int(role[1:])))
        for iface in expected - {"eth0"}:
            endpoints[iface] = device["interfaces"][iface]
    assert len(set(addresses.values())) == 7
    for a, b in data + modules:
        assert endpoints[a]["ifindex"] == endpoints[b]["iflink"]
        assert endpoints[b]["ifindex"] == endpoints[a]["iflink"]
    return addresses


def audit(block):
    meta=json.loads((block/"run-meta.json").read_text())
    z=ZipFile(block/"raw.zip")
    read=lambda name:[json.loads(s) for s in z.read(name+".jsonl").splitlines()]
    plan=json.loads(z.read("plan.json"));rate=plan["rate"];block_no=plan["block"];mbps=plan["mbps"]
    peers={};ports={}
    for i in range(1,7):
        ports[i]=json.loads(z.read("ports-%d.json"%i))
        assert set(ports[i])==set(net.ports(i))
        peers[i]={v:net.ports(i)[k] for k,v in ports[i].items()}
        assert len(peers[i])==len(ports[i])
    topology=json.loads(z.read("network.json"))
    links,_=net.link_pairs()
    assert {tuple(x) for x in topology["data"]}==set(links)
    qdisc={q["dev"]:q for q in topology["qdiscs"] if q["kind"]=="netem"}
    for link in links:
        for iface in link:
            options=qdisc[iface]["options"]
            assert options["limit"]==10000 and options["delay"]["delay"]==.01 and options["rate"]["rate"]==125000000
    assert all(qdisc[q]["options"]["loss-random"]["loss"]==1 for q in ("hostb","r6b"))
    lastq={q["dev"]:q["options"] for q in json.loads(z.read("final-qdiscs.json")) if q["kind"]=="netem"}
    for a in ("hosta","r3a"):assert lastq[a]["loss-random"]["loss"]==1
    for b in ("hostb","r6b"):assert lastq[b].get("loss-random",{}).get("loss",0)==0
    control=json.loads(z.read("control-shaping.json"))
    assert control["aggregate_mbps"]==mbps==0 and control["device"]=="controller"
    assert all(q["kind"] not in ("netem","tbf","htb") for q in control["qdisc"])
    addresses = check_devices(z, topology, meta)
    with z.open("southbound.pcap") as f:
        wire=pof_wire.parse(f, addresses["controller"], {i:addresses["R%d"%i] for i in range(1,7)})
    controller=read("controller")
    mods={i:read("R%d"%i) for i in range(1,7)}
    producer=read("producer");rv=read("rv")
    native_clients=(list(csv.DictReader(io.StringIO(z.read("native-results.csv").decode())))
                    if "native-results.csv" in z.namelist() else [])
    at=lambda events,kind,g:[e for e in events if e["event"]==kind and e.get("g")==g]
    ctrl_by=defaultdict(list)
    for r in controller:ctrl_by[r["node"]].append(r)
    decoded={}
    wire_summary=[]
    for i in range(1,7):
        config=unique([j for j in ctrl_by[i] if j["event"]=="configured"],"single connection per DPID")
        assert config["ports"]==ports[i]
        decoded[i]=wire_events(wire[i],i,ports[i][net.interface(i,"m")],config["first"],ports[i])
        ws=decoded[i]
        # Every locally requested deletion must be present on that device's actual TCP stream.
        requested=[r for r in ctrl_by[i] if r["event"]=="delete"]
        assert ws[2]==[r["entry"] for r in requested[:len(ws[2])]]
        # Teardown stops the sniffer first; later final-lease timers may still log while the archive is copied.
        beyond_capture=requested[len(ws[2]):]
        final_generation=(max(e["g"] for e in producer if e["event"]=="trace_sent")
                          if meta.get("official_kite") else plan["trials"][-1].get("initial_sequence",0)+100*plan["trials"][-1]["trial"]+4)
        assert all(r["reason"]=="deadline" and r["g"]==final_generation for r in beyond_capture)
        wire_summary.append(dict(block=block_no,mbps=mbps,node=i,control=ws[4][net.CONTROL],writes=len(ws[1]),
            deletes=len(ws[2]),witness_packetins=ws[4][net.WITNESS],ack_packetouts=ws[4][net.ACK],
            wire_bg_writes=sum(len(v) for v in ws[3].values()),bytes_control=ws[5][net.CONTROL],
            bytes_probe=ws[5][net.PROBE],bytes_witness=ws[5][net.WITNESS],bytes_ack=ws[5][net.ACK]))
    roles=["R%d"%i for i in range(1,7)]+["producer","consumer","rv"]
    streams={r:PacketGroups(z,r) for r in roles}
    rows=[];updates=[];paths=[];leases=[]
    replay, _ = replay_endpoints(z,meta)
    for trial in plan["trials"]:
        i=trial["trial"];base=i*UNIT;old=trial.get("initial_sequence",0)+i*100+1;new=old+1
        if meta.get("official_kite"):
            traces=[e for e in producer if e["event"]=="trace_sent" and e["trial"]==i]
            old, new, refresh1, refresh2 = [e["g"] for e in traces]
        else:
            refresh1, refresh2 = new+1, new+2
        common={k:trial[k] for k in ("trial","pair","enabled","hold_ms","burst")}
        common.update(block=block_no,mbps=mbps)
        p_move=unique([e for e in producer if e["event"]=="reattach" and e["trial"]==i],"real reattachment")
        move=p_move["when"]
        assert p_move["detach_started"]<=p_move["detached"]<=move
        byrole={r:t.read(i) for r,t in streams.items()}
        restore_endpoint_faces(byrole,replay,i,meta.get("endpoint_wire_routes"))
        consumer=byrole["consumer"];prod=byrole["producer"]
        issued={r[1]:r[0] for r in consumer if r[2]==I_SENT}
        assert len(issued)==sum(r[2]==I_SENT for r in consumer)
        for external in native_clients:
            seq=int(external["seq"])
            if seq//UNIT==i:
                assert seq not in issued and seq%UNIT in (920001,920002)
                issued[seq]=int(external["send_ns"])
        ans={r[1]:r for r in consumer if r[2]==D_RX}
        mp={r[1]:r for r in prod if r[2]==I_RX}
        assert len(ans)==sum(r[2]==D_RX for r in consumer) and ans.keys()<=mp.keys()
        assert all(r[0]>=mp[seq][0] for seq,r in ans.items())
        arrivals=defaultdict(list);returns=defaultdict(list);decisions=defaultdict(list)
        for node in range(1,7):
            for rec in byrole["R%d"%node]:
                seq=rec[1]
                if rec[2]==ARRIVAL:arrivals[seq].append((rec[0],node,rec[3],rec[6]))
                elif rec[2]==D_RX:returns[seq].append((rec[0],node,rec[3],rec[4]))
                elif rec[2]==I_RX:decisions[seq].append((rec[0],node,rec[5],rec[6]))
        for g in (old,new,refresh1,refresh2):
            route=net.OLD_NEXT if g==old else net.NEW_NEXT
            path=net.OLD_PATH if g==old else net.NEW_PATH
            assert {n for n in range(1,7) if at(mods[n],"local",g)}==set(route)
            current=unique(at(producer,"trace_sent",g),"producer trace");trace_rx=unique(at(producer,"trace_return",g),"returned TD")
            assert current["face"]==trace_rx["face"]==("a" if g==old else "b")
            response=unique(at(rv,"td",g),"RV Data")
            ti_ticks=[];td_ticks=[]
            for node in path:
                target=ports[node][net.interface(node,route[node])]
                parent=ports[node][net.interface(node,net.PARENT_PEER[node])]
                ti=unique(at(mods[node],"ti",g),"router TI");l=unique(at(mods[node],"local",g),"router local write")
                ok=unique(at(mods[node],"confirmed",g),"local clear")
                pin=unique(at(ctrl_by[node],"packetin",g),"controller update")
                mod=unique(at(ctrl_by[node],"write",g),"controller modification")
                got=unique([r for r in at(ctrl_by[node],"witness",g) if r["flag"]==net.VERIFY],"confirming witness")
                assert ti["ing"]==l["port"]==ok["port"]==target and ti["rv_face"]==l["ing"]==parent
                assert l["deadline"]==ok["deadline"]==mod["deadline"]==pin["deadline"] and l["ttl"]==5000
                assert 4990e6 < l["deadline"]-l["ns"] <= 5000e6
                assert l["ns"]<=pin["ns"]<=mod["ns"]<=got["ns"]<=ok["ns"]<l["deadline"]
                app,writes,_,bg,_,_=decoded[node]
                assert writes[g]==(target,mod["entry"],0 if mod["op"]=="add" else 1)
                assert app[net.CONTROL,g]==[(0,target,trial["hold_ms"],l["deadline"])]
                good=(net.VERIFY,target,g,l["deadline"])
                assert good in app[net.WITNESS,g] and good in app[net.ACK,g]
                ti_ticks.append(ti["ns"]);td_ticks.append((l["ns"],node))
                updates.append(dict(common,node=node,generation=g,stage={old:"old",new:"move",refresh1:"refresh1",refresh2:"refresh2"}[g],
                    peer=route[node],port=target,ti_ns=ti["ns"],local_ns=l["ns"],installed_witness_ns=got["ns"],
                    ctrl_packetin_ns=pin["ns"],ctrl_post_write_ns=mod["ns"],ack_clear_ns=ok["ns"],deadline_ns=l["deadline"],
                    local_to_witness_ms=(got["ns"]-l["ns"])/1e6,
                    local_to_clear_ms=(ok["ns"]-l["ns"])/1e6,polls=got["polls"]))
            assert ti_ticks==sorted(ti_ticks) and current["ns"]<=ti_ticks[0]<=ti_ticks[-1]<=response["ns"]
            assert [node for stamp,node in sorted(td_ticks)]==list(reversed(path))
            assert response["ns"]<=min(t for t,node in td_ticks)<=max(t for t,node in td_ticks)<=trace_rx["ns"]
        # Direct evidence that R3 lost its old dynamic rule and that two same-port renewals acquired their own tags.
        expired=unique(at(mods[3],"expiry_verified",old),"expired old branch")
        deletion=unique([x for x in at(ctrl_by[3],"delete",old) if x["reason"]=="deadline"],"DELETE")
        assert expired["deadline"]<=deletion["ns"]<=expired["ns"]
        assert unique(at(mods[3],"local",old),"old R3")["deadline"]==expired["deadline"]
        old_parent=ports[3][net.interface(3,2)]
        assert (net.EXPIRY_CHECK,old_parent,0,expired["deadline"]) in decoded[3][0][net.WITNESS,old]
        back=unique([x for x in mods[3] if x["event"]=="branch_data" and x["seq"]==base+910000],"old-branch probe")
        assert back["ns"]>=expired["ns"] and back["peer"]=="2" and mp[base+910000][3]==2
        leases.append(dict(common,old_deadline_ns=expired["deadline"],delete_enqueued_ns=deletion["ns"],
            fallback_witnessed_ns=expired["ns"],branch_data_ns=back["ns"],old_face_parent=2,
            fallback_readback_after_deadline_ms=(expired["ns"]-expired["deadline"])/1e6))
        if trial["burst"]:
            for node,ws in decoded.items():assert sorted(ws[3][new])==[32,33]
        else:assert all(not ws[3].get(new) for ws in decoded.values())
        observations = at(ctrl_by[6],"background",new)
        if observations or trial["burst"] or "endpoint_architecture" not in meta:
            assert unique(observations,"background trigger")["updates"]==6*trial["burst"]
        for suffix,end in ((1,1),(900000,2)):
            assert ans[base+suffix][3]==mp[base+suffix][3]==end
        ns_end=move+plan["window_ms"]*1000000
        ordinary={q:t for q,t in issued.items() if 1000<=q-base<900000}
        cohort=[q for q,t in ordinary.items() if move<=t<ns_end]
        assert cohort
        good=[q for q in cohort if q in ans and ans[q][0]-issued[q]<=2000000000]
        first=min((r for q,r in mp.items() if q in ordinary and r[3]==2 and r[0]>=move),default=None)
        first_data=min((r for q,r in ans.items() if q in ordinary and r[3]==2 and r[0]>=move),default=None)
        post_first=min((mp[q] for q in cohort if q in mp and mp[q][3]==2),default=None)
        # Verify actual ordinary forward and reverse physical faces for each satisfied post-attachment request.
        cache={}
        def reconstruct(seq,start_peer="c"):
            if seq in cache:return cache[seq]
            end_face=mp[seq][3]
            end_router=3 if end_face==1 else 6
            chain=sorted(arrivals[seq])
            assert chain and chain[-1][1]==end_router
            prev=start_peer
            forward=[]
            for stamp,node,port,_ in chain:
                assert peers[node][port]==prev,(i,seq,node,prev,port)
                prev=str(node);forward.append(node)
            if seq in ans or seq==base+910000:
                reverse=sorted(returns[seq])
                expected_reverse=list(reversed(forward))
                if start_peer!="c":expected_reverse.append(int(start_peer))
                data_face=ans[seq][3] if seq in ans else end_face
                if data_face==end_face:
                    assert [node for _,node,_,_ in reverse]==expected_reverse
                else:
                    assert reverse and reverse[0][1]==(3 if data_face==1 else 6)
                    assert reverse[-1][1]==expected_reverse[-1]
                last="a" if data_face==1 else "b"
                for j,(stamp,node,port,target) in enumerate(reverse):
                    assert peers[node][port]==last
                    expected=str(reverse[j+1][1]) if j+1<len(reverse) else start_peer
                    if target:assert peers[node][target]==expected
                    last=str(node)
            cache[seq]=forward
            return forward
        assert reconstruct(base+1)==[4,5,2,3] and reconstruct(base+900000)==[4,5,6]
        for q in good:reconstruct(q)
        branch=reconstruct(base+910000,"3")
        assert branch==[2,5,6]
        for name,r in (("old",mp[base+1]),("first_new",first),("post_check",mp[base+900000]),("expired_branch",mp[base+910000])):
            if r is None:continue
            chain=reconstruct(r[1],"3" if name=="expired_branch" else "c")
            paths.append(dict(common,which=name,seq=r[1],forward=">".join(map(str,chain)),
                              producer_face=r[3],return_routers=">".join(str(x[1]) for x in sorted(returns[r[1]]))))
        srcs={node:path for _,node,path,_ in decisions[first[1]]} if first else {}
        first_r5=next((r for r in updates[-15:] if r['trial']==i and r['node']==5 and r['stage']=="move"),None)
        assert first_r5
        rows.append(dict(common,planned_rate=rate,issued=len(cohort),satisfied=len(good),isr_pct=100*len(good)/len(cohort),
            first_interest_ms=(first[0]-move)/1e6 if first else "",first_data_ms=(first_data[0]-move)/1e6 if first_data else "",
            post_issue_first_interest_ms=(post_first[0]-move)/1e6 if post_first else "",
            goodput_mbps=sum(1 for q,r in ans.items() if q in ordinary and move<=r[0]<ns_end)*1024*8/(plan["window_ms"]*1000),
            new_face_all_receipts=sum(r[3]==2 and q in ordinary for q,r in mp.items()),
            old_face_post_drop=sum(r[2]==STALE_FACE for r in prod),recovery_R5_lookup=srcs.get(5,""),
            first_before_R5_hold_elapsed=(int(first[0]<first_r5["ctrl_packetin_ns"]+trial["hold_ms"]*1000000)
                                          if first and trial["hold_ms"] else ""),
            first_new_issued_after_reattach=int(issued[first[1]]>=move) if first else "",
            R5_local_ms=(first_r5["local_ns"]-move)/1e6,R5_authority_witness_ms=(first_r5["installed_witness_ns"]-move)/1e6,
            trace_dispatch_ms=(unique(at(producer,"trace_sent",new),"TI")["ns"]-move)/1e6,
            data_paths_checked=len(good),old_branch_fallback=1,
            reattach_schedule_lag_ms=(move-p_move["scheduled"])/1e6,
            gated_transition_ms=(move-p_move["detach_started"])/1e6))
    z.close()
    return rows,updates,paths,leases,wire_summary


def summarize(rows):
    groups=defaultdict(list)
    pairs=defaultdict(dict)
    for r in rows:
        key=(r["mbps"],r["hold_ms"],r["burst"])
        groups[key+(r["enabled"],)].append(r)
        pairs[key+(r["block"],r["pair"])][r["enabled"]]=r
    group_rows=[];pair_rows=[]
    for (cap,hold,burst,en),items in sorted(groups.items()):
        result=dict(control_mbps=cap,hold_ms=hold,background_per_router=burst,enabled=int(en),runs=len(items),
                    complete_first=sum(r["first_interest_ms"]!="" for r in items),cold_starts=len({r["block"] for r in items}))
        for field in ("first_interest_ms","post_issue_first_interest_ms","first_data_ms","isr_pct","goodput_mbps","issued",
                      "R5_local_ms","R5_authority_witness_ms","trace_dispatch_ms","gated_transition_ms"):
            vals=[r[field] for r in items if r[field]!=""]
            result[field+"_median"]=median(vals) if vals else ""
            result[field+"_p95"]=q95(vals)
        result["total_issued"]=sum(r["issued"] for r in items)
        result["total_satisfied"]=sum(r["satisfied"] for r in items)
        result["pooled_isr_pct"]=100*result["total_satisfied"]/result["total_issued"]
        result["first_using_R5_temp"]=sum(r["recovery_R5_lookup"]==TEMP for r in items)
        result["first_before_R5_hold_elapsed"]=sum(r["first_before_R5_hold_elapsed"]==1 for r in items) if hold else ""
        group_rows.append(result)
    for (cap,hold,burst,block,pair),modes in sorted(pairs.items()):
        assert set(modes)=={False,True}
        off,on=modes[False],modes[True]
        delta=lambda k:off[k]-on[k] if off[k]!="" and on[k]!="" else ""
        pair_rows.append(dict(control_mbps=cap,hold_ms=hold,background_per_router=burst,block=block,pair=pair,
            producer_improvement_ms=delta("first_interest_ms"),data_improvement_ms=delta("first_data_ms"),
            satisfaction_gain_pp=on["isr_pct"]-off["isr_pct"],issued_on_minus_off=on["issued"]-off["issued"]))
    return group_rows,pair_rows

def main():
    p=argparse.ArgumentParser();p.add_argument("output",type=Path);p.add_argument("blocks",nargs="+",type=Path);a=p.parse_args()
    a.output.mkdir(parents=True,exist_ok=True)
    tables=[[],[],[],[],[]]
    for b in a.blocks:
        for source,dest in zip(audit(b),tables):dest.extend(source)
    for name,items in zip(("trials","updates","paths","expiry","pof-sessions"),tables):csvout(a.output/(name+".csv"),items)
    gr,pr=summarize(tables[0]);csvout(a.output/"summary.csv",gr);csvout(a.output/"paired.csv",pr)
    paired_summary=[]
    for keys,group in itertools.groupby(pr,key=lambda r:(r["control_mbps"],r["hold_ms"],r["background_per_router"])):
        items=list(group)
        result=dict(control_mbps=keys[0],hold_ms=keys[1],background_per_router=keys[2],pairs=len(items))
        for field in ("producer_improvement_ms","data_improvement_ms","satisfaction_gain_pp"):
            vals=[r[field] for r in items if r[field]!=""]
            result[field+"_median"]=median(vals) if vals else ""
            result[field+"_positive"]=sum(v>0 for v in vals)
            result[field+"_by_block"]="/".join("{:.3f}".format(median(r[field] for r in items if r["block"]==b and r[field]!=""))
                for b in sorted({r["block"] for r in items}) if any(r[field]!="" for r in items if r["block"]==b))
        paired_summary.append(result)
    csvout(a.output/"paired-summary.csv",paired_summary)
    print("Verified {} trials, {} node updates and {} paired contrasts".format(len(tables[0]),len(tables[1]),len(pr)))

if __name__=="__main__":main()
