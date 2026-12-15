"""Recorded ICMP round trips on the same two shaped Ethernet egresses as POF/TCP."""
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time


def checksum(packet):
    total = sum(struct.unpack("!%dH" % (len(packet)//2), packet))
    total = (total & 0xffff) + (total >> 16)
    return (~((total & 0xffff) + (total >> 16))) & 0xffff


def measure(role, address):
    ident = os.getpid() & 0xffff
    samples = []
    with socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP) as sock:
        sock.settimeout(8)
        for index in range(3):
            payload = b"Statim-control-calibration"
            head = struct.pack("!BBHHH", 8, 0, 0, ident, index)
            start = time.monotonic_ns()
            sock.sendto(struct.pack("!BBHHH", 8, 0, checksum(head+payload), ident, index)+payload, (address, 0))
            while time.monotonic_ns() < start+8_000_000_000:
                data, peer = sock.recvfrom(2048)
                off = (data[0] & 15)*4
                kind, code, _, rid, seq = struct.unpack_from("!BBHHH", data, off)
                if (peer[0],kind,code,rid,seq) == (address,0,0,ident,index) and data[off+8:] == payload:
                    samples.append((time.monotonic_ns()-start)/1e6)
                    break
            else:
                raise RuntimeError("control calibration did not return")
    Path("/run-grid/calibration-"+role+".json").write_text(json.dumps(samples))


if __name__ == "__main__":
    measure(*sys.argv[1:])
