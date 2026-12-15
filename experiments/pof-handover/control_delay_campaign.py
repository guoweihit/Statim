"""Independent ten-device cold start for every arm of every matched handover."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import random
import subprocess
import sys
import time
from zipfile import BadZipFile, ZipFile

from run import ROOT, docker, local_files, parse_cpus, runtime_images, select_attempt, sha

DELAYS = (0, 50, 100, 250, 500, 1000, 2000)
PAIRS = 30


def randomized_pairs(count=PAIRS):
    rng=random.Random(20261121)
    first_on={}
    for delay in DELAYS:
        order=([False,True]*(count//2) + ([bool(rng.getrandbits(1))] if count%2 else []))
        rng.shuffle(order)
        first_on[delay]=order
    plan=[]
    # Each pair sees all seven delays in a randomized order, with equal numbers
    # of enabled-first and disabled-first pairs at each delay.
    ids=list(range(count)); rng.shuffle(ids)
    for pair in ids:
        grid=list(DELAYS); rng.shuffle(grid)
        for delay in grid:
            modes=["on","off"] if first_on[delay][pair] else ["off","on"]
            plan.append(dict(pair=pair,added_rtt_ms=delay,modes=modes,phase_ns=pair*1255043%1000000))
    return plan


def acquire_attempt(command, dest):
    started = time.time_ns()
    code = None
    try:
        subprocess.run(command, check=True)
        code = 0
    except subprocess.CalledProcessError as exc:
        code = exc.returncode
        raise
    finally:
        record = dict(started_unix_ns=started, finished_unix_ns=time.time_ns(), exit_code=code)
        dest.mkdir(parents=True, exist_ok=True)
        if code != 0:
            # A partial log can establish that the move occurred. Missing evidence is inconclusive.
            record["reattachment_recorded"] = None
            try:
                with ZipFile(dest / "raw.zip") as archive:
                    record["reattachment_recorded"] = any(json.loads(line)["event"] == "reattach"
                                                         for line in archive.read("producer.jsonl").splitlines())
            except (OSError, KeyError, ValueError, BadZipFile):
                pass
        (dest / "attempt-timing.json").write_text(json.dumps(record, indent=2) + "\n")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--worker-cpus", nargs="+", help="optional disjoint Docker-engine CPU sets for concurrent independent testbeds")
    parser.add_argument("--pairs-per-delay",type=int,choices=range(1,PAIRS+1),default=PAIRS)
    args=parser.parse_args()
    if not __debug__:
        parser.error("assertions are needed to verify completed acquisitions")
    build,out=args.build.resolve(),args.output.resolve()
    sets=[parse_cpus(s) for s in args.worker_cpus] if args.worker_cpus else []
    if sets and sum(map(len,sets)) != len(set.union(*sets)):
        parser.error("worker CPU sets overlap")
    cpus=args.worker_cpus or [None]
    inputs,runtime=build/"pof-inputs",build/"runtime"
    meta=local_files(inputs,runtime,control_delay=True)
    meta["images"]=runtime_images()
    plan=randomized_pairs(args.pairs_per_delay)
    out.mkdir(parents=True,exist_ok=True)
    design=dict(unit="one reattachment per independent ten-device cold start", controller_rtt_ms=DELAYS,
                pairs_per_delay=args.pairs_per_delay, worker_cpus=cpus, clock="Linux CLOCK_MONOTONIC",
                cpus_engine=int(docker(["info","-f","{{.NCPU}}"])), half_rtt_on_each_control_egress=True,
                post_attach_traffic_s=10, primary="reattachment to first ordinary Interest on the producer's new face",
                seed=20261121, pairs=plan, fingerprints=meta, enforce_pair_order=True)
    file=out/"design.json"
    serialized=json.dumps(design,indent=2)+"\n"
    if file.exists():
        previous=json.loads(file.read_text())
        previous_cpus=previous.get("worker_cpus", [])
        if [parse_cpus(c) for c in previous_cpus] == [parse_cpus(c) for c in cpus]:
            previous["worker_cpus"]=cpus
        if previous != json.loads(serialized):
            raise ValueError("existing acquisition has a different design, source snapshot or runtime images")
    else:
        with file.open("x") as stream:
            stream.write(serialized)
    def worker(worker_id):
        failures=[]
        for index,row in enumerate(plan):
            pair,delay=row["pair"],row["added_rtt_ms"]
            if (pair if args.pairs_per_delay>=len(cpus) else index)%len(cpus)!=worker_id:
                continue
            pair_root=out/"raw"/("rtt-%04d"%delay)/("pair-%02d"%pair)
            first, second = row["modes"]
            if select_attempt(pair_root/second)[1] and not select_attempt(pair_root/first)[1]:
                raise ValueError("completed second arm has no preceding valid first arm: " + str(pair_root))
            for mode in row["modes"]:
                parent=pair_root/mode
                parent.mkdir(parents=True,exist_ok=True)
                dest,completed=select_attempt(parent)
                if not completed:
                    cmd=[sys.executable,"-B",str(ROOT/"run.py"),str(inputs),str(dest),"--runtime",str(runtime),
                         "--control-rtt-ms",str(delay),"--sweep-pair",str(pair),"--sweep-mode",mode,"--timeout","180",
                         "--runtime-images",json.dumps(meta["images"])]
                    if cpus[worker_id]:
                        cmd+=["--cpus",cpus[worker_id]]
                    try:
                        acquire_attempt(cmd,dest)
                    except subprocess.CalledProcessError:
                        failures.append(str(dest))
                        print("Incomplete acquisition: "+str(dest),flush=True)
                        break
                rec=json.loads((dest/"complete.json").read_text())
                seen=json.loads((dest/"run-meta.json").read_text())
                a=seen["args"]
                if (rec["trials"]!=1 or sha(dest/"raw.zip")!=rec["archive_sha256"] or
                        (a["control_rtt_ms"],a["sweep_pair"],a["sweep_mode"])!=(delay,pair,mode) or
                        parse_cpus(a["cpus"])!=parse_cpus(cpus[worker_id]) or
                        any(seen[k]!=v for k,v in meta.items())):
                    raise ValueError("acquisition mismatch: "+str(dest))
                if completed:
                    from analysis.analyze_delay import extract
                    extract(dest)
        return failures
    with ThreadPoolExecutor(max_workers=len(cpus)) as pool:
        jobs=[pool.submit(worker,i) for i in range(len(cpus))]
        failures=[name for job in jobs for name in job.result()]
    if failures:
        raise RuntimeError("incomplete starts: "+", ".join(failures))
    print("Archived {} independent handovers.".format(2*len(plan)),flush=True)


if __name__=="__main__":
    main()
