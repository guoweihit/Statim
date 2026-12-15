"""Shared wire layout and deterministic topology (imported by Python 2 PCTRL and Python 3)."""
import struct
import zlib

ETH = 0x88b5
KEY = 7
LEASE_COOKIE_MAGIC = 0x53544d01
NET, LOOKUP, FORWARD, PARENT, CONTROL, ACK, PROBE, WITNESS, RESET = range(0x51,0x5a)
BACKGROUND=0x5b  # Historical capture decoder only.
TRAFFIC, VERIFY, RESET_CHECK, EXPIRY_CHECK, RESET_REPLY, EXPIRY_REPLY = range(6)
SHIM = struct.Struct("!BBBBBIIQ")  # stage, key, actual input port, selected port, diagnostic flag, request generation, installed generation, deadline
PREFIX = (b"rv",b"alice",b"photo")
def name_hashes(components):
    result = bytearray(4)
    for index, component in enumerate(components[:4]):
        # The configured forwarding prefix uses short generic components.
        wire = b"\x08" + struct.pack("B", len(component)) + component
        result[index] = zlib.crc32(wire) & 255
    return struct.pack("!4B", *result)


WIRE_HEADER_SIZE = SHIM.size + 4
PREFIX_TLV = b"\x07\x12\x08\x02rv\x08\x05alice\x08\x05photo"
# Adjacent peer names are keyed by *local* interface. A module never derives ingress from an Ethernet address.
EDGES = [(1,2),(2,3),(4,5),(5,6),(2,5),(3,6)]
ATTACH = {1:"v",3:"a",6:"b",4:"c"}
PARENT_PEER = {1:"v",2:1,3:2,4:5,5:2,6:5}
OLD_PATH = (3,2,1)
NEW_PATH = (6,5,2,1)
OLD_NEXT = {3:"a",2:3,1:2}
NEW_NEXT = {6:"b",5:6,2:5,1:2}

def interface(router,peer):
    return "r%d%s" % (router,peer)

def ports(router):
    links = {}
    for a,b in EDGES:
        if router in (a,b):
            peer = b if router==a else a
            links[interface(router,peer)]=str(peer)
    if router in ATTACH:
        peer=ATTACH[router]
        links[interface(router,peer)]=peer
    links[interface(router,"m")]="m"
    return links

def link_pairs():
    backbone=[(interface(a,b),interface(b,a)) for a,b in EDGES]
    access=[(interface(node,role),"host"+role) for node,role in sorted(ATTACH.items())]
    modules=[(interface(i,"m"),"m%d"%i) for i in range(1,7)]
    return backbone+access,modules


ROUTERS = tuple("R%d" % i for i in range(1, 7))
HOSTS = ("rv", "producer", "consumer")
DEVICES = ROUTERS + ("controller",) + HOSTS


def owner(iface):
    if iface.startswith("host"):
        return {"v": "rv", "a": "producer", "b": "producer", "c": "consumer"}[iface[4:]]
    if iface[0] in ("r", "m") and iface[1] in "123456":
        return "R" + iface[1]
    raise ValueError("unknown topology interface " + iface)
