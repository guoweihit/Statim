"""Local launch of the native forwarder and its out-of-band scheduler connection."""
import json
import os
import socket

import network


def run_module(node, out, command_socket):
    ports = json.loads((out / ("ports-%d.json" % node)).read_text())
    peers = network.ports(node)
    if set(peers) != set(ports):
        raise ValueError("POFSwitch ports differ from this router's veth interfaces")
    binary = "/cpp-module/statim-pof-module"
    parent = ports[network.interface(node, network.PARENT_PEER[node])]
    command_socket.set_inheritable(True)
    args = [binary, str(node), str(command_socket.fileno()), str(out), str(parent)]
    for iface, peer in peers.items():
        args.extend([str(ports[iface]), peer])
    os.execve(binary, args, dict(os.environ, LD_LIBRARY_PATH="/cpp-module/lib"))


class RouterConnection:
    def __init__(self, path):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            self.socket.connect(str(path))
        except BaseException:
            self.socket.close()
            raise

    def fileno(self):
        return self.socket.fileno()

    def send(self, message):
        fields = [str(int(value)) if isinstance(value, bool) else str(value) for value in message]
        self.socket.sendall(" ".join(fields).encode("ascii"))

    def recv(self):
        payload = self.socket.recv(4096)
        if not payload:
            raise EOFError("router module closed its command socket")
        event = json.loads(payload)
        return event["event"], event

    def close(self):
        self.socket.close()
