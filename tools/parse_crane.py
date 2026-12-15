"""parse_crane.py btsnoop_hci.log - print Crane GATT writes/notifications with timestamps."""
import sys, struct, datetime
d = open(sys.argv[1], 'rb').read()
assert d[:8] == b'btsnoop\x00'
p = 16; t0 = None
while p + 24 <= len(d):
    ol, il, flags, drops, ts = struct.unpack_from(">IIIIq", d, p); p += 24
    pkt = d[p:p+il]; p += il
    if len(pkt) < 9 or pkt[0] != 2: continue
    l2len, cid = struct.unpack_from("<HH", pkt, 5)
    pl = pkt[9:9+l2len]
    if cid != 4 or not pl: continue
    op = pl[0]
    if op in (0x12, 0x52, 0x1b, 0x1d) and len(pl) >= 4:
        ah, = struct.unpack_from("<H", pl, 1); val = pl[3:]
        t = (ts - 0x00dcddb30f2f8000) / 1e6
        if t0 is None: t0 = t
        tag = "TX" if op in (0x12, 0x52) else "RX"
        print(f"{t - t0:9.3f} {datetime.datetime.fromtimestamp(t).strftime('%H:%M:%S')} {tag} h{ah:#06x} {val.hex(' ')}")
