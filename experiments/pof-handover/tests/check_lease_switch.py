"""Exercise real late FlowMods and fallback after expiry.

Run after prepare.py. An isolated copy schedules the first moved controller
write near expiry and defers the following refresh. All wire messages, clocks,
switches, router modules and NFD endpoints follow the ordinary measurement path.
"""
import argparse
import csv
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

STUDY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(STUDY))
from analysis import audit
from analysis.analyze_delay import extract, one, parse_jsonl


def replace_once(path, before, after):
    text = path.read_text()
    if text.count(before) != 1:
        raise RuntimeError("unexpected fixture source in " + str(path))
    path.write_bytes(text.replace(before, after).encode())


def prepare_fixture(study):
    shutil.copytree(STUDY, study, ignore=shutil.ignore_patterns("__pycache__"))
    shared = Path("src/ndnSIM/statim")
    shutil.copytree(STUDY.parent.parent / shared, study.parent.parent / shared)
    replace_once(study / "testbed/actors.py", "REFRESH = 2_000_000_000", "REFRESH = 6_500_000_000")
    # Only the isolated diagnostic has this schedule. A normal acquisition always
    # validates the two-second refresh and cannot accept these diagnostic archives.
    replace_once(study / "run.py", "extract(out, receipt=receipt)",
                 "extract(out, receipt=receipt, trace_refresh_ns=6_500_000_000)")
    # R2 receives a MODIFY for the old path, R5 an ADD on the new path. Holding
    # both preserves R5 -> R2 traffic while R2's old lease expires.
    replace_once(study / "testbed/grid_control.py",
        "            if tag:core.callDelayed(tag/1000.,self.install,s,generation,port,deadline)",
        '''            late_peer = {2: 5, 5: 6}.get(s.id)
            if late_peer and port == s.ports[n.interface(s.id,late_peer)] and not getattr(s,"late_test_sent",False):
                s.late_test_sent = True
                core.callDelayed(max(0., (deadline-now())/1e9-.25), self.install, s, generation, port, deadline)
            elif tag:core.callDelayed(tag/1000.,self.install,s,generation,port,deadline)''')


def verify(output):
    trial = output / "trial"
    # Checks the cookies in reassembled TCP FlowMods and the switch's record of
    # their execution, packet routes, KITE exchanges and native endpoint records.
    rows, _ = extract(trial, trace_refresh_ns=6_500_000_000)
    row = one(rows, "handover")
    assert row["protocol_status"] == "no_violation_observed"
    assert row["lease_rejected_writes"] == 2 and row["lease_proven_expired_hops"] == 0
    assert row["first_route_round"] == 2 and row["first_path"] == "4>5>6"
    assert row["r5_first_source"] == row["r6_first_source"] == "authority"

    with ZipFile(trial / "raw.zip") as archive:
        producer = parse_jsonl(archive, "producer")
        move = one([e for e in producer if e["event"] == "reattach"], "reattachment")
        late, fresh = [e["g"] for e in producer if e["event"] == "trace_sent" and
                       e["face"] == "b" and e["ns"] >= move["when"]]
        assert row["r5_first_delivered_tag"] == row["r6_first_delivered_tag"] == fresh
        ctl = parse_jsonl(archive, "controller")
        result = dict(rejected_generation=late, later_generation=fresh, resumed_path=row["first_path"],
                      resumed_interest_seq=row["first_interest_seq"])
        for node, operation in ((2, "modify"), (5, "add")):
            name = "R%d" % node
            local = one([e for e in parse_jsonl(archive, name) if e["event"] == "local" and
                         e["g"] == late], "local acceptance of moved trace")
            write = one([e for e in ctl if e["node"] == node and e["event"] == "write" and
                         e["g"] == late], "controller write")
            assert write["op"] == operation and write["deadline"] == local["deadline"]
            data = archive.read(name + "-switch-leases.tsv").decode()
            events = list(csv.DictReader(io.StringIO(data), delimiter="\t"))
            reject = one([e for e in events if e["event"] == "reject" and int(e["generation"]) == late],
                         "switch rejection")
            assert write["ns"] < local["deadline"] <= int(reject["time_ns"])
            assert int(reject["deadline_ns"]) == local["deadline"]
            assert all(e is reject for e in events if int(e["generation"]) == late)
            installed = one([e for e in events if e["event"] == "install" and int(e["generation"]) == fresh],
                            "subsequent installation")
            result[name] = dict(operation=operation, learned_ns=local["ns"], submitted_ns=write["ns"],
                                deadline_ns=local["deadline"], rejected_ns=int(reject["time_ns"]),
                                subsequent_install_ns=int(installed["time_ns"]))
            if node == 2:
                # A newer locally learned lease must not extend the previous
                # generation at the actual match. Follow that name on its parent link.
                old = [e for e in events if e["event"] == "expired" and
                       int(e["generation"]) < late and local["ns"] < int(e["deadline_ns"]) <=
                       int(e["time_ns"]) < int(reject["time_ns"])]
                assert old, "no lookup exercised an expired old-generation candidate during overlap"
                prior = max(old, key=lambda e: int(e["generation"]))
                expired_ns = int(prior["time_ns"])
                ingress = json.loads(archive.read("ports-1.json"))["r12"]
                parent_hops = {r[1]: r for r in audit.REC.iter_unpack(archive.read("R1.bin"))
                               if r[2] == audit.ARRIVAL and r[3] == ingress and r[5:] == (audit.AUTH, 0)}
                # A readback probe and ordinary Interests compete in the same
                # lookup. If a probe withdrew the rule first, inspect the next
                # ordinary authoritative query and the actual frame at its parent.
                candidates = [(tick, seq) for tick, seq, kind, _, _, source, _ in
                              audit.REC.iter_unpack(archive.read("R2.bin"))
                              if kind == audit.I_RX and source == audit.AUTH and 1000 <= seq % audit.UNIT < 900000
                              and seq in parent_hops and expired_ns <= parent_hops[seq][0] < int(reject["time_ns"])
                              and (tick >= expired_ns or int(prior["flag"]) == 0 and seq == int(prior["seq"]))]
                assert candidates, "no ordinary Interest observed at the default parent after expiry"
                query, seq = min(candidates)
                arrival = parent_hops[seq]
                assert query <= arrival[0]
                result["fallback"] = dict(previous_generation=int(prior["generation"]),
                                          previous_deadline_ns=int(prior["deadline_ns"]),
                                          lookup_ns=expired_ns, expiry_probe_flag=int(prior["flag"]),
                                          module_query_ns=query, seq=seq, next_hop="R1",
                                          received_ns=arrival[0], received_tag=arrival[6])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--cpus")
    args = parser.parse_args()
    if not __debug__:
        parser.error("enable assertions for this check")
    build, output = args.build.resolve(), args.output.resolve()
    checkout = STUDY.parent.parent
    if output == checkout or checkout in output.parents:
        parser.error("use a new output directory outside the checkout")
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(dir=output) as temp:
        study = Path(temp) / "experiments/pof-handover"
        prepare_fixture(study)
        command = [sys.executable, "-B", str(study / "run.py"), str(build / "pof-inputs"),
                   str(output / "trial"), "--runtime", str(build / "runtime"), "--control-rtt-ms", "2000",
                   "--sweep-pair", "0", "--sweep-mode", "off"]
        if args.cpus:
            command.extend(["--cpus", args.cpus])
        subprocess.run(command, check=True)
    result = verify(output)
    (output / "lease-evidence.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
