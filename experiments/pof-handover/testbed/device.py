"""Start and inspect processes from inside their owning device container."""
import json
from multiprocessing.connection import Listener
import os
from pathlib import Path
import socket
import sys

import network as n

OUT = Path("/run-grid")


def serve(role):
    path = str(OUT / (role + ".sock"))
    os.umask(0o077)
    if role in n.ROUTERS:
        from module_process import run_module
        with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
            listener.bind(path)
            listener.listen()
            conn, _ = listener.accept()
        run_module(int(role[1:]), OUT, conn)
    else:
        from actors import worker
        with Listener(path, family="AF_UNIX") as listener:
            with listener.accept() as conn:
                worker(role, conn, OUT)


def inventory(role):
    processes = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            argv = [s.decode() for s in (proc / "cmdline").read_bytes().split(b"\0") if s]
            if not argv or os.path.basename(argv[0]) in ("sh", "sleep"):
                continue
            exe = os.readlink(str(proc / "exe"))
            ns = os.readlink(str(proc / "ns/net"))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        entry = {"pid": int(proc.name), "exe": exe, "argv": argv, "netns": ns}
        if exe in ("/cpp-module/statim-pof-module", "/cpp-module/header-processor"):
            paths = [line.split(maxsplit=5)[-1] for line in (proc/"maps").read_text().splitlines()]
            entry["bundled_libraries"] = sorted({Path(p).name for p in paths if p.startswith("/cpp-module/lib/")})
        processes.append(entry)
    interfaces = {}
    for dev in Path("/sys/class/net").iterdir():
        interfaces[dev.name] = {k: int((dev / k).read_text()) for k in ("ifindex", "iflink")}
    cpus = next(line.split()[-1] for line in Path("/proc/self/status").read_text().splitlines()
                if line.startswith("Cpus_allowed_list:"))
    record = {
        "cpus_allowed": cpus,
        "role": role, "netns": os.readlink("/proc/self/ns/net"), "processes": processes,
        "interfaces": interfaces}
    if role == "controller":
        record["cpu_models"] = sorted({line.partition(":")[2].strip() for line in
                                       Path("/proc/cpuinfo").read_text().splitlines()
                                       if line.partition(":")[0].strip() == "model name"})
    (OUT / ("device-" + role + ".json")).write_text(json.dumps(record, indent=2))


if __name__ == "__main__":
    mode, role = sys.argv[1:]
    if role not in n.DEVICES:
        raise ValueError(role)
    if mode == "serve":
        serve(role)
    elif mode == "inspect":
        inventory(role)
    elif mode == "archive":
        from zipfile import ZIP_DEFLATED, ZipFile
        with ZipFile("/tmp/raw.zip", "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
            for path in sorted(OUT.iterdir()):
                if path.is_file():
                    archive.write(path, path.name)
