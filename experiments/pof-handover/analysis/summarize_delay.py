"""Compare the cold-start software curve to the published no-retransmission handover sweep."""
import argparse
import csv
from collections import defaultdict
import json
import math
from pathlib import Path
from statistics import mean, median, stdev

from .audit import csvout
from control_delay_campaign import DELAYS, PAIRS
from run import parse_cpus, sha


def read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def observed(rows, key):
    return [float(row[key]) for row in rows if row[key]!=""]


def optional_median(values):
    return median(values) if values else ""


def r5_source(row):
    if "r5_first_source" in row:
        return row["r5_first_source"]
    if not row["first_interest_ms"]:
        return "no_arrival"
    path, tag = row["r5_lookup"], row["r5_first_delivered_tag"]
    if path == "3":
        return "fallback"
    if not tag:
        return "unknown"
    if path == "1":
        return "authority" if int(tag) else "fallback"
    return "temporary" if path == "2" and int(tag)>0 else "unknown"


def generation_class(row):
    if not row["first_interest_ms"]:
        return "no_arrival"
    tags=[row["r5_first_delivered_tag"],row["r6_first_delivered_tag"]]
    if row.get("r6_wire_tag_recorded")=="0" or any(t in ("","0") for t in tags):
        return "unknown"
    if "first_route_round" in row:
        if not row["first_route_round"]:
            return "other"
        return "initial" if int(row["first_route_round"])==1 else "later"
    moved=int(row.get("moved_generation") or int(row["trial"])*100+21)
    values=list(map(int,tags))
    if min(values)<moved:
        return "other"
    return "initial" if max(values)==moved else "later"


def estimate(values):
    # Same pointwise Student interval as the main study: 30 separately started observations.
    assert len(values)==30
    return mean(values), 2.045229642132703*stdev(values)/math.sqrt(len(values))


def fit(xs, ys):
    xb,yb=mean(xs),mean(ys)
    den=sum((x-xb)**2 for x in xs)
    slope=sum((x-xb)*(y-yb) for x,y in zip(xs,ys))/den
    intercept=yb-slope*xb
    ss=sum((y-yb)**2 for y in ys)
    return slope, intercept, 1-sum((y-intercept-slope*x)**2 for x,y in zip(xs,ys))/ss if ss else None


def references(path):
    native=None
    sim={}
    for row in read(path):
        params=json.loads(row["parameters"])
        if (row["metric"]!="handover_delay_ms" or "handover_quality" not in json.loads(row["experiments"])
                or params["consumer_retransmissions"] or params["interest_reforwarding"]):
            continue
        assert int(row["n"])==int(row["total"])==PAIRS and params["trace_lifetime_s"]==5
        if row["target"]=="kite-grid":
            assert native is None
            native=float(row["mean"])
        elif row["target"]=="statim-grid":
            assert params["stateful_delay_us"]==params["completion_notice_loss"]==0
            key=(round(params["controller_delay_s"]*1000),int(params["temporary_forwarding"]))
            assert key not in sim
            sim[key]=float(row["mean"])
    assert native is not None and set(sim)=={(t,m) for t in DELAYS for m in (0,1)}
    return sim,native


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("analysis",type=Path)
    p.add_argument("simulation_summary",nargs="?",type=Path,help="optional simulation reference from analysis-full/summary.csv")
    args=p.parse_args()
    if not __debug__:
        p.error("run with Python assertions enabled for sample and pairing checks")
    rows=read(args.analysis/"trials.csv")
    updates=read(args.analysis/"control-updates.csv")
    for row in rows:
        latency = row["first_interest_ms"]
        if latency == "" or float(latency) > 10000:
            if row.get("ordinary_window_complete") != "1":
                raise ValueError("ten-second censoring needs a verified full workload window; re-extract the raw trial")
    cells=defaultdict(list); pairs=defaultdict(dict); ctrl=defaultdict(list)
    for row in rows:
        t,pair,m=(int(row[k]) for k in ("added_rtt_ms","pair","enabled"))
        assert m not in pairs[t,pair]
        cells[t,m].append(row);pairs[t,pair][m]=row
    for u in updates:
        ctrl[int(u["added_rtt_ms"]),int(u["enabled"]),int(u["node"])].append(u)
    assert set(cells)=={(t,m) for t in DELAYS for m in (0,1)}
    assert len(rows)==420 and len(updates)==1680 and len({r["start_id"] for r in rows})==420
    evidence={r.get("lease_evidence") or "unrecorded" for r in rows}
    if len(evidence)!=1:
        raise ValueError("mixed switch lease evidence in a sweep")
    lease_evidence=evidence.pop()
    assert set(pairs)=={(t,pair) for t in DELAYS for pair in range(PAIRS)}
    sim,native=references(args.simulation_summary) if args.simulation_summary else ({},None)
    restricted=any(r["first_interest_ms"]=="" or float(r["first_interest_ms"])>10000 for r in rows)
    def primary(row):
        if not row["first_interest_ms"]:
            return 10000.
        return min(10000.,float(row["first_interest_ms"])) if restricted else float(row["first_interest_ms"])
    summary=[]; paired=[]; diagnostics=[]; regressions=[]; timing_check=[]
    by_start_node={(r["start_id"],int(r["node"])):r for r in updates}
    if set(by_start_node) != {(r["start_id"], node) for r in rows for node in (1,2,5,6)}:
        raise ValueError("control records must cover the four routers in every cold start")
    for t in DELAYS:
        line=dict(added_rtt_ms=t,one_way_ms=t/2,restricted_at_10s=int(restricted))
        if sim:
            line.update(simulated_off_ms=sim[t,0],simulated_on_ms=sim[t,1],simulated_nfd_kite_ms=native)
        for mode,label in ((0,"off"),(1,"on")):
            group=cells[t,mode]
            vals=[primary(r) for r in group]
            mu,half=estimate(vals)
            data_times=observed(group,"first_data_ms")
            line[label+"_observed_data"]=len(data_times)
            line[label+"_workload_gap_trials"]=sum(r.get("workload_quality")=="one_second_gap" for r in group)
            line[label+"_protocol_violations"]=sum(r.get("protocol_status")=="observed_violation" for r in group)
            line[label+"_protocol_limited_or_unreported"]=sum(r.get("protocol_status") not in
                ("observed_violation", "no_violation_observed") for r in group)
            line[label+"_first_data_mean_ms"]=mean(data_times) if data_times else ""
            line.update({label+"_mean_ms":mu,label+"_ci95_half_ms":half,label+"_median_ms":median(vals),
                         label+"_p95_ms":sorted(vals)[math.ceil(.95*len(vals))-1],
                         label+"_recovered_10s":sum(r["first_interest_ms"]!="" and float(r["first_interest_ms"])<=10000 for r in group),
                         label+"_first_temp_at_r5":sum(r5_source(r)=="temporary" for r in group)})
            values=observed(group,"r5_learn_to_first_authority_ms")
            diag=dict(added_rtt_ms=t,enabled=mode,starts=len(group),calibration_median_ms=median(observed(group,"cal_rtt_ms")),
                      qdisc_drops=sum(int(r["control_qdisc_drops"]) for r in group),
                      issued_4s_min=min(observed(group,"issued_4s")),issued_4s_max=max(observed(group,"issued_4s")),
                      trace_dispatch_median_ms=median(observed(group,"trace_dispatch_ms")),
                      r5_local_median_ms=optional_median(observed(group,"r5_local_ms")),
                      r5_authority_packet_observed=len(values),r5_first_authority_median_ms=median(values) if values else "",
                      first_r5_decision_median_ms=optional_median(observed(group,"r5_learn_to_first_ms")),
                      first_r6_decision_median_ms=optional_median(observed(group,"r6_learn_to_first_ms")),
                      starts_with_early_r5_packets_at_r6=sum(v>0 for v in observed(group,"r5_installed_path_packets_at_r6_before_first")),
                      first_via_R456=sum(r["first_path"]=="4>5>6" for r in group),
                      first_generation_writes=sum(int(u["authoritative_flowmod_seen"]) for node in (1,2,5,6) for u in ctrl[t,mode,node]),
                      received_trace_replies=sum(int(r["trace_returns"]) for r in group))
            diag["lease_evidence"]=lease_evidence
            for field in ("lease_tagged_hops","lease_proven_expired_hops","lease_straddling_hops",
                          "lease_unmatched_hops","lease_installed_writes","lease_rejected_writes",
                          "lease_expired_candidates","lease_switch_business_hits","inflight_install_count","inflight_forwarded_hops"):
                diag[field]=sum(int(r[field]) for r in group) if all(r.get(field) not in (None,"") for r in group) else ""
            for node in (5,6):
                for name in ("local_to_controller_ms","controller_processing_ms","local_to_write_submission_ms",
                             "local_to_readback_ms","packetin_payload_span_ms","flowmod_payload_span_ms","wire_packetin_to_flowmod_ms"):
                    v=observed(ctrl[t,mode,node],name)
                    diag["r%d_%s_median"%(node,name)]=median(v) if v else ""
            for source in ("authority","temporary","fallback","unknown","no_arrival"):
                diag["first_r5_"+source]=sum(r5_source(r)==source for r in group)
            for kind in ("initial","later","unknown","other","no_arrival"):
                diag["first_generation_"+kind]=sum(generation_class(r)==kind for r in group)
            diag["first_interest_on_initial_moved_generation"]=diag["first_generation_initial"]
            delivery=[float(r["first_interest_ms"])-float(r["r5_local_ms"]) for r in group
                      if r["first_interest_ms"] and r["r5_local_ms"]]
            diag["r5_local_to_delivery_median_ms"]=median(delivery) if delivery else ""
            if not mode:
                # Predict the earliest producer arrival using independent controller
                # timestamps and the known remaining control and data propagation.
                errors=[]
                for r in group:
                    entries=[by_start_node[r["start_id"],n] for n in (5,6)]
                    if (r["first_path"]!="4>5>6" or generation_class(r)!="initial" or any(e["local_to_write_submission_ms"]=="" for e in entries)):
                        continue
                    submit=[float(e["local_from_move_ms"])+float(e["local_to_write_submission_ms"]) for e in entries]
                    at_producer=[u+t/2+ms for u,ms in zip(submit,(20,10))]
                    predicted=max(at_producer)
                    actual=float(r["first_interest_ms"])
                    errors.append(actual-predicted)
                    timing_check.append(dict(added_rtt_ms=t,pair=r["pair"],r5_write_submit_from_move_ms=submit[0],
                        r6_write_submit_from_move_ms=submit[1],later_requirement_node=(5,6)[at_producer.index(predicted)],
                        estimated_arrival_ms=predicted,observed_arrival_ms=actual,residual_ms=actual-predicted))
                diag["eligible_write_timing_trials"]=len(errors)
                diag["write_timing_signed_residual_median_ms"]=median(errors) if errors else ""
                diag["write_timing_absolute_residual_median_ms"]=median(abs(e) for e in errors) if errors else ""
            else:
                diag.update(eligible_write_timing_trials="",write_timing_signed_residual_median_ms="",
                            write_timing_absolute_residual_median_ms="")
            diagnostics.append(diag)
        gains=[]
        for j in range(PAIRS):
            off,on=(pairs[t,j][m] for m in (0,1))
            assert off["phase_ns"]==on["phase_ns"] and off["start_id"]!=on["start_id"]
            if parse_cpus(off["worker_cpus"] or None) != parse_cpus(on["worker_cpus"] or None):
                raise ValueError("CPU affinity differs within a workload pair")
            gain=primary(off)-primary(on);gains.append(gain)
            paired.append(dict(added_rtt_ms=t,pair=j,off_ms=off["first_interest_ms"],on_ms=on["first_interest_ms"],
                               gain_ms=gain,restricted=int(restricted),phase_ns=on["phase_ns"]))
        line.update(gain_mean_ms=mean(gains),gain_median_ms=median(gains),on_earlier_pairs=sum(g>0 for g in gains))
        summary.append(line)
    for j in range(PAIRS):
        for mode in (0,1):
            result=fit(DELAYS,[primary(pairs[t,j][mode]) for t in DELAYS])
            regressions.append(dict(pair=j,enabled=mode,slope_ms_per_ms=result[0],intercept_ms=result[1],r_squared=result[2]))
    slopes={}
    for m,label in ((0,"off"),(1,"on")):
        estimate_slope,half=estimate([r["slope_ms_per_ms"] for r in regressions if r["enabled"]==m])
        overall=fit(DELAYS,[r[label+"_mean_ms"] for r in summary])
        slopes[label]=dict(mean_slope=estimate_slope,ci95=[estimate_slope-half,estimate_slope+half],
                           fit_of_means_intercept_ms=overall[1],fit_of_means_r_squared=overall[2])
    for name,data in (("curve-summary",summary),("paired-gains",paired),("control-diagnostics",diagnostics),
                      ("pair-slopes",regressions)):
        csvout(args.analysis/(name+".csv"),data)
    timing_fields=("added_rtt_ms","pair","r5_write_submit_from_move_ms","r6_write_submit_from_move_ms",
                   "later_requirement_node","estimated_arrival_ms","observed_arrival_ms","residual_ms")
    csvout(args.analysis/"write-timing-check.csv",timing_check,timing_fields)
    exceptions=[r for r in rows if generation_class(r)=="later"]
    csvout(args.analysis/"later-generation-recovery.csv",exceptions,rows[0].keys())
    (args.analysis/"comparison.json").write_text(json.dumps(dict(statistic="mean of 30 independent starts per arm per setting",
        ci="Pointwise 95% Student t intervals with 29 degrees of freedom. Each workload pair contributes one slope across seven settings.",
        lease_evidence=lease_evidence,restricted_at_10s=restricted,simulation_input_sha256=sha(args.simulation_summary) if sim else None,slopes=slopes,
        simulation_slopes={label:fit(DELAYS,[sim[t,m] for t in DELAYS])[0] for m,label in ((0,"off"),(1,"on"))} if sim else {},
        simulated_nfd_kite_mean_ms=native),indent=2)+"\n")


if __name__=="__main__":
    main()
