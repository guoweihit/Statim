"""Correlate application callbacks and independent header-processor observations by NDN name."""
import csv
import json
from pathlib import Path
import struct
import sys
from urllib.parse import unquote_to_bytes

RECORD = struct.Struct("<QQBBBBI")
PREFIX = "/rv/alice/photo/data/"


def sequence(uri, prefix=PREFIX):
    if not uri.startswith(prefix):
        return None
    suffix=uri[len(prefix):]
    if suffix.startswith("seq=") and suffix[4:].isdigit():
        return int(suffix[4:])
    if suffix.startswith("58="):
        return int.from_bytes(unquote_to_bytes(suffix[3:]),"big")
    component = unquote_to_bytes(suffix)
    if component.startswith(b"\xfe"):
        return int.from_bytes(component[1:], "big")
    return int(component) if component.isdigit() else None


def app_events(read, role, prefix):
    for line in read(role + "-app.tsv").decode().splitlines():
        tick, kind, uri = line.split("\t")
        seq = sequence(uri, prefix)
        if seq is not None:
            yield int(tick), kind, seq


def link_events(read, role, prefix):
    for line in read(role + "-edge.tsv").decode().splitlines():
        tick, direction, face, kind, uri = line.split("\t")
        seq = sequence(uri, prefix)
        if seq is not None:
            yield int(tick), direction, int(face), int(kind), seq


def write_records(directory, role, rows):
    with (directory / (role + ".bin")).open("wb") as out:
        for row in sorted(rows):
            out.write(RECORD.pack(*row))


def unique(events):
    result = {}
    for key, value in events:
        if key in result:
            raise ValueError("duplicate endpoint observation " + str(key))
        result[key] = value
    return result


def kite_observations(directory):
    def edge_lines(role):
        events={}
        for line in (directory/(role+"-kite.tsv")).read_text().splitlines():
            tick,direction,face,kind,stamp,lease,prefix,name=line.split("\t")
            if (prefix!="/rv/alice/photo" or not name.startswith("/rv/32=KITE/alice/photo/") or
                    int(lease)!=5000):
                raise ValueError("unexpected signed KITE announcement")
            key=(direction,kind,name)
            if key in events:
                raise ValueError("duplicate KITE observation")
            events[key]=(int(tick),int(stamp))
        return events
    def names(events,direction,kind):
        return {n for d,k,n in events if (d,k)==(direction,kind)}
    producer,rv=edge_lines("producer"),edge_lines("rv")
    sent,seen=names(producer,"T","request"),names(rv,"R","request")
    acked,returned=names(rv,"T","ack"),names(producer,"R","ack")
    def logged(role, marker):
        return [line.split(marker,1)[1].strip() for line in
                (directory/(role+"-kite-app.log")).read_text().splitlines() if marker in line]
    offered=logged("producer","Sending Request: ")
    valid=logged("rv","Verification success for: ")
    app_acks=logged("producer","Received Ack for: ")
    if not (returned<=acked<=set(valid)<=seen<=sent<=set(offered)):
        raise ValueError("KITE application and boundary observations disagree")
    if not all(n=="/rv/alice/photo" for n in app_acks) or len(app_acks)>len(returned):
        raise ValueError("unexpected KITE producer acknowledgment")
    for name in returned:
        path=[producer["T","request",name], rv["R","request",name],
              rv["T","ack",name], producer["R","ack",name]]
        if sorted(t for t,_ in path)!=[t for t,_ in path] or len({s for _,s in path})!=1:
            raise ValueError("KITE wire timestamp or physical time order")
    return dict(app_requests=len(offered),sent=len(sent),arrived_rv=len(seen),validated_rv=len(valid),
                announced=len(acked),returned=len(returned),app_acks=len(app_acks))


def business_records(read, prefix, wire_routes):
    """Build endpoint records directly from raw clocks, attachment faces and on-wire tags."""
    producer = list(link_events(read, "producer", prefix))
    consumer = list(link_events(read, "consumer", prefix))
    ingress = unique((s, (t,f)) for t,d,f,k,s in producer if d=="R" and k==5)
    egress = unique((s, (t,f)) for t,d,f,k,s in producer if d=="T" and k==6)
    consumer_edge = unique((s,t) for t,d,f,k,s in consumer if d=="R" and k==6)
    delivered = unique((s,t) for t,k,s in app_events(read,"producer",prefix) if k=="P")
    cons = list(app_events(read,"consumer",prefix))
    issued = unique((s,t) for t,k,s in cons if k=="I")
    consumed = unique((s,t) for t,k,s in cons if k=="D")
    if not (delivered and consumed and consumed.keys() <= issued.keys() and consumed.keys() <= delivered.keys()):
        raise ValueError("incomplete NFD application exchange")
    for s,t in delivered.items():
        if s not in ingress or ingress[s][0]>t:
            raise ValueError("producer delivery lacks a preceding physical Interest: " + str(s))
    for s,t in consumed.items():
        if not (issued[s]<=ingress[s][0]<=delivered[s]<=egress[s][0]<=consumer_edge[s]<=t):
            raise ValueError("endpoint clock order for " + str(s))
    route = {}
    if wire_routes:
        lines = csv.DictReader(read("producer-interest-routes.tsv").decode().splitlines(), delimiter="\t")
        for line in lines:
            seq = sequence(line["name"], prefix)
            if seq is None:
                continue
            if seq in route or ingress.get(seq) != (int(line["time_ns"]), int(line["face"])):
                raise ValueError("last-hop record does not match physical Interest: " + str(seq))
            temp, installed = int(line["temporary_generation"]), int(line["installed_generation"])
            if temp and installed:
                raise ValueError("conflicting last-hop route tags")
            route[seq] = (2 if temp else 1 if installed else 0, temp or installed)
        if route.keys() != ingress.keys():
            raise ValueError("ordinary Interest missing its last-hop observation")

    records = {
        "producer": [(t,s,1,f,0,*route.get(s,(0,0))) for s,(t,f) in ingress.items()],
        "consumer": ([(t,s,3,0,0,0,0) for s,t in issued.items()] +
                     [(t,s,2,egress[s][1],ingress[s][1],0,0) for s,t in consumed.items()]),
        "rv": [(t,s,1,0,0,0,0) for t,d,f,k,s in link_events(read,"rv",prefix) if d=="R" and k==5],
    }
    events=[json.loads(line) for line in read("producer.jsonl").splitlines()]
    checks={}
    for move in (e for e in events if e["event"]=="reattach"):
        t0,trial=move["when"],move["trial"]
        def eligible(s):
            return s//1_000_000==trial and 1000<=s%1_000_000<900000
        arrivals=[(t,s) for s,t in delivered.items() if eligible(s) and ingress[s][1]==2 and ingress[s][0]>=t0]
        data=[(t,s) for s,t in consumed.items() if eligible(s) and egress[s][1]==2 and egress[s][0]>=t0]
        checks[str(trial)]=dict(producer_app_first_ms=(min(arrivals)[0]-t0)/1e6 if arrivals else None,
            producer_app_first_seq=min(arrivals)[1] if arrivals else None,
            consumer_edge_first_ms=(min(consumer_edge[s] for _,s in data)-t0)/1e6 if data else None,
            verified_application_returns=len(data), verified_producer_deliveries=len(arrivals),
            first_data_seq=min(data)[1] if data else None,
            first_data_interest_ingress=ingress[min(data)[1]][1] if data else None,
            first_data_egress=egress[min(data)[1]][1] if data else None)
    return {role: sorted(rows) for role,rows in records.items()}, checks


def correlate(directory):
    kite=kite_observations(directory)
    (directory/"official-kite.json").write_text(json.dumps(kite,indent=2)+"\n")
    records, checks = business_records(lambda name: (directory/name).read_bytes(), PREFIX, True)
    for role, rows in records.items():
        write_records(directory, role, rows)
    (directory/"endpoint-checks.json").write_text(json.dumps(checks,indent=2)+"\n")


if __name__=="__main__":
    correlate(Path(sys.argv[1]))
