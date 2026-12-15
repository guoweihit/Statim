"""Wire only the ten named device namespaces. Each veth end is owned by its device."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

import network as n

OUT = Path("/run-grid")


def shaping(dev, down=False):
    return "qdisc replace dev %s root netem limit 10000 delay 10ms loss %s rate 1gbit" % (
        dev, "100%" if down else "0%")


def batch(commands, prefix=()):
    subprocess.run([*prefix, "tc", "-batch", "-"], input="\n".join(commands) + "\n",
                   text=True, check=True)


def gate(access, open_link):
    # The producer and its peer each own one egress qdisc. Wait for both before timestamping.
    router = {"a": "R3", "b": "R6"}[access]
    batch([shaping("host" + access, not open_link)])
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as sock:
        sock.settimeout(5)
        sock.connect(str(OUT / ("gate-" + router + ".sock")))
        sock.sendall(b"up" if open_link else b"down")
        if sock.recv(32) != b"ok":
            raise RuntimeError("peer failed to gate the attachment at " + router)


def serve_gate(router):
    iface = {"R3": "r3a", "R6": "r6b"}[router]
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as listener:
        listener.bind(str(OUT / ("gate-" + router + ".sock")))
        listener.listen()
        while True:
            connection, _ = listener.accept()
            with connection:
                cmd = connection.recv(32)
                if cmd not in (b"up", b"down"):
                    raise ValueError("invalid link-gate command")
                batch([shaping(iface, cmd == b"down")])
                connection.sendall(b"ok")


def provision(pids, control_rtt_ms=None):
    if set(pids) != set(n.DEVICES) or len(set(pids.values())) != len(pids):
        raise ValueError("expected a distinct Docker init PID for each device")
    namespaces = {role: os.readlink("/proc/%d/ns/net" % pid) for role, pid in pids.items()}
    if len(set(namespaces.values())) != len(n.DEVICES) or os.readlink("/proc/self/ns/net") in namespaces.values():
        raise ValueError("device network namespaces overlap")

    def in_device(role):
        return ["nsenter", "--target", str(pids[role]), "--net", "--"]

    data, modules = n.link_pairs()
    for a, b in data + modules:
        subprocess.run(["ip", "link", "add", a, "type", "veth", "peer", "name", b], check=True)
        for iface in (a, b):
            subprocess.run(["ip", "link", "set", iface, "netns", str(pids[n.owner(iface)])], check=True)
    interfaces, qdiscs, control_queues = {}, [], {}
    for role in n.DEVICES:
        prefix = in_device(role)
        ends = [i for pair in data + modules for i in pair if n.owner(i) == role]
        for iface in ends:
            # The experiment uses NDN Ethernet frames only on these point-to-point interfaces.
            subprocess.run([*prefix, "sysctl", "-qw", "net.ipv6.conf." + iface + ".disable_ipv6=1"], check=True)
            subprocess.run([*prefix, "ip", "link", "set", iface, "up"], check=True)
        commands = [shaping(i, i in ("hostb", "r6b")) for pair in data for i in pair if n.owner(i) == role]
        if commands:
            batch(commands, prefix)
        if role in n.ROUTERS + ("controller",):
            if control_rtt_ms:
                batch(["qdisc replace dev eth0 root netem limit 10000 delay %dus" %
                       (control_rtt_ms * 500)], prefix)
            control_queues[role] = json.loads(subprocess.check_output(
                [*prefix, "tc", "-s", "-j", "qdisc", "show", "dev", "eth0"]))
        interfaces[role] = json.loads(subprocess.check_output([*prefix, "ip", "-j", "addr"]))
        qdiscs.extend(json.loads(subprocess.check_output([*prefix, "tc", "-s", "-j", "qdisc", "show"])))
    control = {"aggregate_mbps": 0, "device": "controller", "interface": "eth0", "qdisc": control_queues["controller"]}
    if control_rtt_ms is not None:
        control.update(added_rtt_ms=control_rtt_ms, egress_delay_us=control_rtt_ms*500, devices=control_queues)
    (OUT / "control-shaping.json").write_text(json.dumps(control, indent=2))
    (OUT / "network.json").write_text(json.dumps(dict(data=data, module=modules, namespaces=namespaces,
                                                     interfaces=interfaces, qdiscs=qdiscs), indent=2))


if __name__ == "__main__":
    if sys.argv[1] == "provision":
        provision(json.loads(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else None)
    elif sys.argv[1] == "control-stats":
        pids = json.loads(sys.argv[2])
        topology = json.loads((OUT / "network.json").read_text())
        stats = {}
        for role in n.ROUTERS + ("controller",):
            if os.readlink("/proc/%d/ns/net" % pids[role]) != topology["namespaces"][role]:
                raise RuntimeError("control device namespace changed")
            stats[role] = json.loads(subprocess.check_output(
                ["nsenter", "--target", str(pids[role]), "--net", "--", "tc", "-s", "-j", "qdisc", "show", "dev", "eth0"]))
        (OUT / "final-control-queues.json").write_text(json.dumps(stats, indent=2))
    elif sys.argv[1] == "gate":
        serve_gate(sys.argv[2])
