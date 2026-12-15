"""Capture both directions of POF/TCP at the controller's dedicated control NIC."""
from pathlib import Path
import socket
import struct
import sys
import time

output = Path(sys.argv[1])
with output.open("wb", buffering=0) as out:
    out.write(struct.pack("<IHHIIII", 0xa1b2c3d4, 2, 4, 0, 0, 65535, 1))
    with socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        sock.bind(("eth0", 0))
        output.with_suffix(".ready").touch()
        while True:
            frame, _ = sock.recvfrom(65535)
            if len(frame) < 54 or frame[12:14] != b"\x08\x00" or frame[23] != 6:
                continue
            tcp = 14 + (frame[14] & 15) * 4
            if 6633 not in struct.unpack_from("!HH", frame, tcp):
                continue
            tick = time.time()
            sec = int(tick)
            out.write(struct.pack("<IIII", sec, int((tick-sec)*1e6), len(frame), len(frame)) + frame)
