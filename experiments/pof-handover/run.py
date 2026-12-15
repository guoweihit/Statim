"""One cold start of the ten-device POFSwitch / C++ handover testbed."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import subprocess
import time
import uuid
from zipfile import BadZipFile, ZipFile

from containers.endpoint_sources import image_tag, sha
from testbed import network as n

ROOT = Path(__file__).resolve().parent
PUBLIC = ROOT.parent.parent
NATIVE = ROOT / "native"
TESTBED = ROOT / "testbed"
CONTROL_IMAGE = "statim-pof-reproducer:20261105"
DEVICE_IMAGE = "statim-grid-network-tools:20261108"


def docker(args, timeout=90):
    result = subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", timeout=timeout)
    if result.returncode:
        raise RuntimeError("{}: {}".format(" ".join(args[:4]), result.stdout[-3500:]))
    return result.stdout.strip()


def runtime_images(control=CONTROL_IMAGE, device=DEVICE_IMAGE):
    tags = (control, device, image_tag())
    return check_images({tag: docker(["image", "inspect", "-f", "{{.Id}}", tag]) for tag in tags})


def check_images(images, expected=None):
    if not isinstance(images, dict) or not images or any(
            not isinstance(value, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value)
            for value in images.values()):
        raise ValueError("missing or invalid immutable Docker image identities")
    if expected is not None and images != expected:
        raise ValueError("runtime Docker image identities differ")
    return images


def parse_cpus(spec):
    cpus = set()
    if spec is None:
        return cpus
    for item in spec.split(","):
        if not re.fullmatch(r"[0-9]+(?:-[0-9]+)?", item):
            raise ValueError("invalid CPU range: " + item)
        start, _, end = item.partition("-")
        first, last = int(start), int(end or start)
        if last < first:
            raise ValueError("invalid CPU range: " + item)
        cpus.update(range(first, last+1))
    return cpus


def select_attempt(parent, *, flat_first=False):
    attempts = sorted(parent.glob("attempt-*"))
    candidates = ([parent] if flat_first else []) + attempts
    completed = [path for path in candidates if (path/"complete.json").is_file()]
    if len(completed) > 1:
        raise ValueError("multiple completed attempts: " + str(parent))
    from analysis.outcomes import disposition
    for path in candidates:
        if path in completed or not any((path/name).is_file() for name in ("raw.zip", "disposition.json")):
            continue
        if disposition(path)["disposition"] == "unresolved":
            raise ValueError("unresolved post-reattachment attempt; cannot substitute another sample: " + str(path))
    if completed:
        return completed[0], True
    if flat_first and not parent.exists():
        return parent, False
    number = max((int(p.name[8:]) for p in attempts if p.name[8:].isdigit()),
                 default=int(flat_first)) + 1
    return parent / ("attempt-%02d" % number), False


def bind(source, target):
    return ["--mount", "type=bind,source={},target={},readonly".format(source, target)]


def parallel(action, items, workers=4):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(action, items))


def start_process(device, log, argv):
    # Preserve argv across sh, including paths. The logs and PCs live with the cold block.
    docker(["exec", "-d", device, "sh", "-c", 'log=$1; shift; exec "$@" >"$log" 2>&1',
            "launcher", "/run-grid/" + log, *argv])


def switch_recipe(inputs):
    recipes = ROOT / "containers" / "upstream"
    expected = {name: sha(recipes / name) for name in ("statim-lease.c", "build-inputs.sh")}
    manifest = inputs / "switch-recipe.sha256"
    if not manifest.is_file():
        raise ValueError("missing switch recipe fingerprints; prepare a fresh build directory")
    rows = [line.split() for line in manifest.read_text().splitlines()]
    if sorted(rows) != sorted([digest, name] for name, digest in expected.items()):
        raise ValueError("switch recipe fingerprints differ; prepare a fresh build directory")
    return expected


def local_files(inputs, runtime, *, control_delay=False):
    state = PUBLIC / "src/ndnSIM/statim/state"
    sources = {path.relative_to(PUBLIC).as_posix(): path for path in state.glob("*.[ch]pp")}
    sources.update({"experiments/pof-handover/" + name: NATIVE / name for name in
                    ("module.cpp", "pof-frame.hpp", "kite-wire.hpp", "header-processor.cpp", "build-module.sh")})
    executables = ("statim-pof-module", "header-processor")
    libraries = {name: [] for name in executables}
    program = None
    for line in (runtime / "builder-ldd.txt").read_text().splitlines():
        if line.endswith(":"):
            program = Path(line.rstrip(":")).name
            if program not in libraries:
                raise ValueError("unexpected program in builder dependency inventory")
        elif "=>" in line:
            soname, location = line.split("=>", 1)
            soname = soname.strip()
            if not program or not location.strip().startswith("/") or "/" in soname:
                raise ValueError("missing or invalid builder dependency inventory; prepare a fresh build")
            if not re.fullmatch(r"lib(c|pthread|dl|m|rt|resolv|gcc_s|stdc\+\+)\.so\..+", soname):
                libraries[program].append(soname)
    if not all(any(s.startswith("libndn-cxx.so.") for s in deps) for deps in libraries.values()):
        raise ValueError("missing native dependency inventory; prepare a fresh build")
    bundled = {s for deps in libraries.values() for s in deps}
    if bundled != {p.name for p in (runtime/"lib").iterdir()}:
        raise ValueError("bundled libraries differ from the builder dependency inventory")
    binaries = {name: runtime/name for name in executables}
    binaries.update({"lib/"+s: runtime/"lib"/s for s in bundled})

    def verified_manifest(name, expected):
        rows = [line.split(maxsplit=1) for line in (runtime/name).read_text().splitlines()]
        if (len(rows) != len(expected) or any(len(row) != 2 for row in rows) or
                {row[1] for row in rows} != expected.keys()):
            raise ValueError("incomplete or duplicate native manifest entries: " + name)
        for recorded, filename in rows:
            if sha(expected[filename]) != recorded:
                raise ValueError("module build fingerprint mismatch: " + filename)
        return {filename: digest for digest, filename in rows}
    scripts = (
        "run.py", "analysis/audit.py", "analysis/pof_wire.py", "containers/endpoint_sources.py",
        "testbed/actors.py", "testbed/capture.py", "testbed/compat.py", "testbed/device.py",
        "testbed/endpoint_records.py", "testbed/grid_control.py", "testbed/module_process.py",
        "testbed/network.py", "testbed/schedule.py", "testbed/setup_net.py",
    )
    if control_delay:
        scripts += ("testbed/calibrate_control.py", "testbed/delay_trial.py",
                    "analysis/lease.py", "analysis/analyze_delay.py", "analysis/timed_pof.py",
                    "analysis/control_chain.py", "analysis/conditions.py", "analysis/outcomes.py",
                    "control_delay_campaign.py")
    return {
        **({"trace_trigger_clock": True, "traffic_stop_clock": True} if control_delay else {}),
        "switch_authority_leases": True, "switch_lease_recipe": switch_recipe(inputs),
        "endpoint_wire_routes": True, "official_kite": True, "kite_rv_policy": sha(TESTBED / "rv.conf"),
        "ingress_name_hashes": True, "endpoint_config": sha(TESTBED / "nfd-endpoint.conf"),
        "endpoint_software": image_tag(), "cpp_sources": verified_manifest("source-sha256.txt", sources),
        "cpp_runtime": verified_manifest("runtime-sha256.txt", binaries),
        "cpp_libraries": {name: sorted(deps) for name, deps in libraries.items()},
        "bootstrap": {f: sha(inputs / f) for f in ("pofswitch", "pctrl.tar")},
        "harness": {Path(script).name: sha(ROOT / script) for script in scripts},
    }


def wait_file(device, filename, proc=None, timeout=50):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError("workload exited during startup; see driver.log and per-device logs")
        if docker(["exec", device, "sh", "-c", 'if test -f "$1"; then echo ready; fi',
                   "wait", "/run-grid/" + filename]) == "ready":
            return
        time.sleep(.1)
    raise RuntimeError("device startup timed out waiting for " + filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--block", type=int, default=0)
    parser.add_argument("--pairs", type=int, default=1)
    parser.add_argument("--paper-order", action="store_true")
    parser.add_argument("--control-rtt-ms", type=int, choices=(0,50,100,250,500,1000,2000),
                        help="run the control-delay sweep protocol with half this added RTT on each POF/TCP direction")
    parser.add_argument("--sweep-pair", type=int, choices=range(30))
    parser.add_argument("--sweep-mode", choices=("off","on"))
    parser.add_argument("--runtime-images", type=json.loads, help=argparse.SUPPRESS)
    parser.add_argument("--control-image", default=CONTROL_IMAGE)
    parser.add_argument("--device-image", default=DEVICE_IMAGE)
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--cpus", help="Docker engine CPU list for every device in this cold block")
    args = parser.parse_args()
    if args.block < 0 or args.pairs < 1 or (args.paper_order and args.pairs != 10):
        parser.error("a paper block has 10 pairs; block numbers start at zero")
    if args.control_rtt_ms is not None:
        if args.sweep_pair is None or args.sweep_mode is None or args.pairs!=1 or args.paper_order or args.block!=0:
            parser.error("each delay-sweep boot takes one --sweep-pair and --sweep-mode")
    elif args.sweep_pair is not None or args.sweep_mode is not None:
        parser.error("--sweep-pair/--sweep-mode require --control-rtt-ms")
    inputs, runtime, out = (x.resolve() for x in (args.inputs, args.runtime, args.output))
    meta = local_files(inputs, runtime, control_delay=args.control_rtt_ms is not None)
    uid = "statim-" + uuid.uuid4().hex[:10]
    names = {role: uid + "-" + role.lower() for role in n.DEVICES}
    control_net, volume = uid + "-control", uid + "-records"
    label = ["--label", "statim.grid.run=" + uid]
    study = bind(TESTBED, "/study")
    volume_mount = ["--mount", "type=volume,source=" + volume + ",target=/run-grid"]
    common = [*label, *study, *volume_mount, "-e", "PYTHONDONTWRITEBYTECODE=1"]
    if args.cpus:
        common += ["--cpuset-cpus", args.cpus]
    endpoint_image = image_tag()
    meta["endpoint_architecture"] = "NFD/UDP/header-processor"
    images = (check_images(args.runtime_images) if args.runtime_images is not None
              else runtime_images(args.control_image, args.device_image))
    if set(images) != {args.control_image, args.device_image, endpoint_image}:
        parser.error("image lock does not cover the requested device and controller images")
    meta.update(clock="Linux CLOCK_MONOTONIC", containers=names, images=images,
                args={"block": args.block, "pairs": args.pairs, "paper_order": args.paper_order, "rate": 1000})
    if args.control_rtt_ms is not None:
        # Retain engine facts without archiving credentials, proxies or endpoint addresses.
        info = json.loads(docker(["info", "--format", "{{json .}}"]))
        meta["engine"] = {key: info.get(key) for key in
                          ("ServerVersion", "OperatingSystem", "KernelVersion", "Architecture", "NCPU", "MemTotal")}
        meta["args"]["control_rtt_ms"] = args.control_rtt_ms
        meta["args"].update(sweep_pair=args.sweep_pair,sweep_mode=args.sweep_mode)
        meta["args"]["cpus"] = args.cpus
    out.mkdir(parents=True, exist_ok=False)
    (out / "run-meta.json").write_text(json.dumps(meta, indent=2))
    docker(["volume", "create", *label, volume])
    archived = False
    proc = None
    try:
        docker(["network", "create", "--internal", *label, control_net])

        role_images = {r: images[endpoint_image if r in n.HOSTS else
                                 (args.control_image if r == "controller" else args.device_image)]
                       for r in n.DEVICES}

        def create(role):
            router = role in n.ROUTERS
            net = control_net if router or role == "controller" else "none"
            opts = []
            if router:
                opts += ["-e", "STATIM_LEASE_LOG=/run-grid/"+role+"-switch-leases.tsv"]
            if router or role == "controller":
                opts.extend(bind(inputs, "/inputs"))
            if router or role in n.HOSTS:
                opts.extend(bind(runtime, "/cpp-module"))
            if role == "controller":
                opts += ["-e", "PYTHONPATH=/study", "-e", "GRID_OUT=/run-grid"]
            if role in ("R3", "R6", "producer"):
                opts += ["--cap-add", "NET_ADMIN"]
            docker(["run", "-d", "--name", names[role], "--hostname", role.lower(), "--network", net,
                    *common, *opts, "--entrypoint", "sleep", role_images[role], "21600"])
        parallel(create, n.DEVICES)
        inspection = json.loads(docker(["inspect", *names.values()]))
        actual = {d["Name"].lstrip("/"): d["Image"] for d in inspection}
        if any(actual[names[r]] != image for r, image in role_images.items()):
            raise RuntimeError("started container image differs from its pinned image")
        pids = {d["Config"]["Hostname"]: d["State"]["Pid"] for d in inspection}
        pid_map = {r: pids[r.lower()] for r in n.DEVICES}
        ctrl = next(d for d in inspection if d["Name"] == "/" + names["controller"])
        ctrl_ip = ctrl["NetworkSettings"]["Networks"][control_net]["IPAddress"]
        # A short-lived installer moves veth devices into the ten freshly inspected namespaces.
        # It exits before packet capture, switch startup or any measurement.
        docker(["run", "--rm", "--network", "none", "--pid=host", "--cap-add", "SYS_ADMIN",
                "--cap-add", "NET_ADMIN", *common, "--entrypoint", "python3", images[args.device_image],
                "/study/setup_net.py", "provision", json.dumps(pid_map)] +
               ([] if args.control_rtt_ms is None else [str(args.control_rtt_ms)]), timeout=90)
        start_process(names["controller"], "capture.log", ["python3", "/study/capture.py", "/run-grid/southbound.pcap"])
        wait_file(names["controller"], "southbound.ready")
        ctl = ("mkdir /tmp/pctrl && cd /tmp/pctrl && tar xf /inputs/pctrl.tar && "
               "python3 /study/compat.py /tmp/pctrl && mkdir -p ext && cp /study/grid_control.py ext/ && exec python2 pox.py grid_control")
        start_process(names["controller"], "controller.log", ["sh", "-ec", ctl])

        # Each endpoint owns its private key. Only the public certificates are shared.
        for host, identity in (("producer","/rv/alice/photo"),("rv","/rv")):
            docker(["exec",names[host],"sh","-ec",
                    'umask 077; ndnsec key-gen -t e "$1" > "/run-grid/$2.cert"', "identity",identity,host])
        docker(["exec",names["rv"],"sh","-ec",
                "mkdir -p /usr/local/etc/ndn && cp /study/rv.conf /usr/local/etc/ndn/rv.conf"])

        def start(role):
            if role in n.HOSTS:
                start_process(names[role], role+"-nfd.log", ["nfd", "-c", "/study/nfd-endpoint.conf"])
                ifaces = {"rv": ["hostv"], "consumer": ["hostc"], "producer": ["hosta", "hostb"]}
                start_process(names[role], role+"-bridge.log", ["env", "LD_LIBRARY_PATH=/cpp-module/lib",
                              "/cpp-module/header-processor", role, *ifaces[role]])
                wait_file(names[role], role+"-bridge.ready")
                uplink="udp4://127.0.0.1:16363"
                docker(["exec",names[role],"sh","-ec",
                        'for i in $(seq 1 100); do test ! -S /var/run/nfd.sock || break; sleep .05; done; exec nfdc face create "$1"',
                        "face",uplink])
                if role!="rv":
                    docker(["exec",names[role],"nfdc","route","add","/rv",uplink])
            if role in n.ROUTERS:
                i = int(role[1:])
                flags = [v for iface in sorted(n.ports(i)) for v in ("-a", iface)]
                start_process(names[role], role + "-switch.log", ["/inputs/pofswitch", "-d", str(i), "-i", ctrl_ip,
                              "-p", "6633", "-L", str(7500+i), "-V", "mute", *flags])
                if role in ("R3", "R6"):
                    start_process(names[role], role + "-gate.log", ["python3", "/study/setup_net.py", "gate", role])
            start_process(names[role], role + "-worker.log", ["python3", "/study/device.py", "serve", role])
        parallel(start, n.ROUTERS + n.HOSTS)
        sched = ["docker", "exec", names["consumer"], "python3", "-u", "/study/schedule.py", "--out", "/run-grid",
                 "--block", str(args.block), "--pairs", str(args.pairs)]
        if args.paper_order:
            sched.append("--paper-order")
        if args.control_rtt_ms is not None:
            sched += ["--control-rtt-ms", str(args.control_rtt_ms),
                      "--sweep-pair",str(args.sweep_pair),"--sweep-mode",args.sweep_mode]
        with (out / "driver.log").open("w") as log:
            proc = subprocess.Popen(sched, stdout=log, stderr=subprocess.STDOUT)
            wait_file(names["consumer"], "actors.ready", proc, timeout=100 if args.control_rtt_ms else 50)
            parallel(lambda role: docker(["exec", names[role], "python3", "/study/device.py", "inspect", role]), n.DEVICES)
            if args.control_rtt_ms is not None:
                parallel(lambda r: docker(["exec", names[r], "python3", "/study/calibrate_control.py", r, ctrl_ip]), n.ROUTERS, 6)
            docker(["exec", names["consumer"], "touch", "/run-grid/inventory.ready"])
            if proc.wait(timeout=args.timeout):
                raise RuntimeError("workload failed; see " + str(out / "driver.log"))
        docker(["exec",names["consumer"],"python3","/study/endpoint_records.py","/run-grid"])
        for role in n.HOSTS:
            docker(["exec",names[role],"sh","-ec",'nfdc face list > "/run-grid/$1-nfd-faces.txt"; '
                    '{ nfd --version; kiterv --version; kiteproducer --version; '
                    'sha256sum /opt/kite/bin/nfd /opt/kite/bin/kiterv /opt/kite/bin/kiteproducer; } > "/run-grid/$1-kite-versions.txt"',
                    "snapshot",role])
        if args.control_rtt_ms is not None:
            docker(["run", "--rm", "--network", "none", "--pid=host", "--cap-add", "SYS_ADMIN",
                    "--cap-add", "NET_ADMIN", *common, "--entrypoint", "python3", images[args.device_image],
                    "/study/setup_net.py", "control-stats", json.dumps(pid_map)])
        def final_queues(role):
            return json.loads(docker(["exec", names[role], "tc", "-s", "-j", "qdisc", "show"]))
        queues = [q for group in parallel(final_queues, n.ROUTERS + n.HOSTS) for q in group]
        pending = out / "final-qdiscs.json"
        pending.write_text(json.dumps(queues))
        docker(["cp", str(pending), names["consumer"] + ":/run-grid/final-qdiscs.json"])
        pending.unlink()
    finally:
        try:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
            running = docker(["ps", "--filter", "label=statim.grid.run=" + uid, "--format", "{{.Names}}"]).splitlines()
            if names["controller"] in running:
                docker(["exec", names["controller"], "sh", "-c", "pkill -TERM -f '[p]ython3 /study/capture.py' || true"])
            if names["consumer"] in running:
                docker(["exec", names["consumer"], "python3", "/study/device.py", "archive", "consumer"], timeout=240)
                docker(["cp", names["consumer"] + ":/tmp/raw.zip", str(out / "raw.zip")], timeout=240)
                archived = True
            elif not running:
                archived = True
        finally:
            ids = docker(["ps", "-aq", "--filter", "label=statim.grid.run=" + uid]).split()
            if ids:
                docker(["rm", "-f", *ids], timeout=120)
            if docker(["network", "ls", "-q", "--filter", "name=^" + control_net + "$"]):
                docker(["network", "rm", control_net])
            if archived:
                docker(["volume", "rm", volume])
            else:
                print("Raw evidence retained in Docker volume " + volume, flush=True)
    finalize_archive(out, control_delay=args.control_rtt_ms is not None)
    print("Finished " + str(out), flush=True)


def finalize_archive(out, *, control_delay):
    """Publish the endpoint measurement even when its recorded protocol outcome is adverse."""
    try:
        with ZipFile(out / "raw.zip") as records:
            actual_plan = json.loads(records.read("plan.json"))
            corrupt = records.testzip()
            if corrupt:
                raise BadZipFile("CRC failure for " + corrupt)
            records.getinfo("final-qdiscs.json")
        receipt = {"trials": len(actual_plan["trials"]), "archive_sha256": sha(out / "raw.zip")}
        if control_delay:
            if not __debug__:
                raise RuntimeError("enable Python assertions for protocol validation")
            from analysis.analyze_delay import extract
            trials, _ = extract(out, receipt=receipt)
            row, = trials
            receipt.update(protocol_status=row["protocol_status"], protocol_findings=json.loads(row["protocol_findings"]),
                           protocol_audit_version=2, inflight_install_count=row["inflight_install_count"],
                           inflight_forwarded_hops=row["inflight_forwarded_hops"],
                           first_interest_ms=row["first_interest_ms"], first_data_ms=row["first_data_ms"])
    except (AssertionError, KeyError, ValueError, OSError, IndexError, BadZipFile) as error:
        if control_delay:
            from analysis.outcomes import incomplete_attempt
            status = incomplete_attempt(out)
            status["reason"] = type(error).__name__ + ": " + str(error)
            if isinstance(error, BadZipFile) or isinstance(error, KeyError) and "in the archive" in str(error):
                status["disposition"] = "technical_failure"
            (out/"disposition.json").write_text(json.dumps(status, indent=2) + "\n")
        raise
    pending_receipt = out / "complete.json.tmp"
    pending_receipt.write_text(json.dumps(receipt, indent=2) + "\n")
    pending_receipt.replace(out / "complete.json")


if __name__ == "__main__":
    main()
