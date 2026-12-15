"""Timestamp complete POF messages at the controller NIC, including segmented messages."""
from array import array
from collections import defaultdict
from dataclasses import dataclass
from socket import inet_ntoa
import struct

from .pof_wire import PDU, identify_sessions, u16


@dataclass
class TimedPDU(PDU):
    first_us: int
    complete_us: int


def decode_capture(source, controller_ip, router_ips):
    assert source.read(24)[:4] == b"\xd4\xc3\xb2\xa1"
    directions = defaultdict(list)
    starts = {}
    while True:
        head = source.read(16)
        if not head:
            break
        sec, micro, n, orig = struct.unpack("<IIII", head)
        frame = source.read(n)
        assert n == orig == len(frame) and frame[12:14] == b"\x08\0"
        ip = frame[14:]
        assert ip[9] == 6
        tcp = ip[4*(ip[0] & 15):u16(ip,2)]
        sport, dport, sequence = struct.unpack_from("!HHI", tcp)
        direction = ((inet_ntoa(ip[12:16]),sport),(inet_ntoa(ip[16:20]),dport))
        assert (controller_ip,6633) in direction
        if tcp[13] & 2:
            first = (sequence+1) % 2**32
            assert starts.setdefault(direction,first) == first
        payload = tcp[4*(tcp[12] >> 4):]
        if payload:
            directions[direction].append((sequence,payload,sec*1_000_000+micro))
    # A switch can send an unanswered SYN while PCTRL is still opening its listener.
    assert len(directions)==12 and directions.keys()<=starts.keys()
    assert all((b,a) in directions for a,b in directions)
    messages = defaultdict(list)
    tails = []
    for direction, pieces in directions.items():
        incoming = direction[1] == (controller_ip,6633)
        endpoint = direction[0] if incoming else direction[1]
        segments = [((s-starts[direction]) % 2**32,p,t) for s,p,t in pieces]
        data = bytearray()
        for offset, payload, tick in sorted(segments,key=lambda p:p[0]):
            if offset > len(data):
                raise ValueError("gap in POF TCP payload at "+str(direction))
            overlap = min(len(data)-offset,len(payload))
            assert data[offset:offset+overlap] == payload[:overlap]
            data.extend(payload[overlap:])
        # Assign the timestamp of the earliest capture containing each byte.
        # Filling in reverse capture order handles partial and full retransmissions.
        stamps = array("Q",[0])*len(data)
        for offset,payload,tick in sorted(segments,key=lambda p:p[2],reverse=True):
            stamps[offset:offset+len(payload)] = array("Q",[tick])*len(payload)
        pos = 0
        while pos < len(data):
            remaining = len(data)-pos
            if remaining < 8:
                tails.append((endpoint,incoming,None,remaining,None))
                break
            version,kind,size,_ = struct.unpack_from("!BBHI",data,pos)
            assert version==4 and size>=8
            if size>remaining:
                tails.append((endpoint,incoming,kind,remaining,size))
                break
            raw = bytes(data[pos:pos+size])
            ticks = stamps[pos:pos+size]
            messages[endpoint].append(TimedPDU(incoming,kind,raw,endpoint,min(ticks),max(ticks)))
            pos += size
    return identify_sessions(messages, router_ips),tails
