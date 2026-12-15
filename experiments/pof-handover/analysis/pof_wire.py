"""Reassemble the six real southbound TCP connections and decode the experiment-specific POF fields."""
from collections import defaultdict
from dataclasses import dataclass
import struct
from socket import inet_ntoa
from testbed import network as net

def u16(b,pos):return struct.unpack_from("!H",b,pos)[0]
def u32(b,pos):return struct.unpack_from("!I",b,pos)[0]


def authoritative_write(pdu, table):
    """Return the generation in the port-and-tag action of a mobile-prefix FlowMod."""
    b = pdu.raw
    if (not pdu.incoming and pdu.kind == 15 and b[8] in (0, 1) and b[32] == table and
            b[56:60] == bytes([0x88, 0xb5, net.LOOKUP, net.KEY]) and b[72:76] == b"\xff" * 4):
        return u32(b, 444)
    return None

@dataclass
class PDU:
    incoming:bool
    kind:int
    raw:bytes
    endpoint:tuple


def identify_sessions(grouped, router_ips):
    devices = {}
    for endpoint, messages in grouped.items():
        features = {u32(m.raw, 8) for m in messages if m.incoming and m.kind == 6}
        if len(features) != 1:
            raise ValueError("missing or conflicting DPID in Features Reply for " + str(endpoint))
        node, = features
        if node in devices or router_ips.get(node) != endpoint[0]:
            raise ValueError("Features Reply does not match a unique router connection")
        if any(u32(m.raw, 24) != node for m in messages if m.incoming and m.kind == 10):
            raise ValueError("Packet-In DPID differs from Features Reply")
        devices[node] = messages
    if devices.keys() != router_ips.keys():
        raise ValueError("missing switch handshake")
    return devices

def parse(source, controller_ip, router_ips):
    assert source.read(24)[:4]==b"\xd4\xc3\xb2\xa1","invalid capture"
    segments=defaultdict(list)
    while True:
        hdr=source.read(16)
        if not hdr:break
        _,_,size,original=struct.unpack("<IIII",hdr)
        f=source.read(size)
        assert size==len(f)==original and f[12:14]==b"\x08\0"
        ip=f[14:]
        assert ip[9]==6
        src_ip, dst_ip = inet_ntoa(ip[12:16]), inet_ntoa(ip[16:20])
        tcp=ip[4*(ip[0]&15):u16(ip,2)]
        src,dst,seq=struct.unpack_from("!HHI",tcp)
        assert 6633 in (src,dst)
        body=tcp[4*(tcp[12]>>4):]
        if body:segments[(src_ip,src),(dst_ip,dst)].append((seq,body))
    assert len(segments)==12 and all((d,s) in segments for s,d in segments)
    grouped=defaultdict(list)
    for (src,dst),parts in segments.items():
        first=parts[0][0]
        stream=bytearray()
        for seq,part in sorted(parts,key=lambda x:(x[0]-first)%2**32):
            offset=(seq-first)%2**32
            if offset>len(stream):raise ValueError("TCP capture gap")
            overlap=min(len(stream)-offset,len(part))
            if part[:overlap]!=stream[offset:offset+overlap]:raise ValueError("conflicting TCP bytes")
            stream.extend(part[overlap:])
        inc=dst==(controller_ip,6633)
        assert inc or src==(controller_ip,6633)
        ep=src if inc else dst
        pos=0
        while pos<len(stream):
            version,kind,length,xid=struct.unpack_from("!BBHI",stream,pos)
            assert version==4 and 8<=length<=len(stream)-pos
            grouped[ep].append(PDU(inc,kind,bytes(stream[pos:pos+length]),ep));pos+=length
    return identify_sessions(grouped, router_ips)

def application(pdu):
    b=pdu.raw
    if pdu.kind==10 and pdu.incoming:
        frame=b[32:32+u16(b,12)]
    elif pdu.kind==14 and not pdu.incoming:
        frame=b[312:312+u32(b,20)]
    else:return None
    if len(frame)<14+net.SHIM.size or frame[12:14]!=b"\x88\xb5":return None
    return net.SHIM.unpack_from(frame,14)
