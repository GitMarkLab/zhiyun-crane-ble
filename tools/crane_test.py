"""crane_test.py - talk to the Zhiyun Crane (original) over its CP2102 port.

Usage: python crane_test.py PORT [SECONDS] [ITEM ...]
  ITEM = old:HEX3   -> send 01 C0 + 3 bytes + CRC16-XMODEM (BE)   e.g. old:07a153
         new:HEX    -> send 24 3C + len + payload + CRC16-XMODEM (LE) e.g. new:1100
         raw:HEX    -> send bytes as given
         wait:S     -> listen S seconds
Every received frame is decoded and printed. Default listen at the end: SECONDS (2).
"""
import sys, time, serial

def crc16(d, c=0):
    for b in d:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xffff if c & 0x8000 else (c << 1) & 0xffff
    return c

def old(p3):  return bytes([1, 0xc0]) + p3 + crc16(bytes([1, 0xc0]) + p3).to_bytes(2, 'big')
def new(p):   return b'$<' + len(p).to_bytes(2, 'little') + p + crc16(p).to_bytes(2, 'little')

buf = bytearray()
t0 = time.time()
def parse():
    global buf
    while buf:
        if buf[0] == 1 and len(buf) >= 2 and buf[1] == 0xc0:
            if len(buf) < 7: return
            f = bytes(buf[:7]); ok = crc16(f[:5]).to_bytes(2, 'big') == f[5:]
            print('%7.3f RX old %s %s' % (time.time()-t0, f[2:5].hex(' '), '' if ok else 'CRCBAD')); del buf[:7]
        elif buf[:2] in (b'$>', b'$<'):
            if len(buf) < 4: return
            n = buf[2] | buf[3] << 8
            if len(buf) < 6 + n: return
            p = bytes(buf[4:4+n]); ok = crc16(p).to_bytes(2, 'little') == bytes(buf[4+n:6+n])
            txt = ''.join(chr(c) if 32 <= c < 127 else '.' for c in p)
            print('%7.3f RX %s %s  |%s| %s' % (time.time()-t0, buf[:2].decode(), p.hex(' '), txt, '' if ok else 'CRCBAD')); del buf[:6+n]
        else:
            print('%7.3f RX junk %02x' % (time.time()-t0, buf[0])); del buf[:1]

def listen(s, port):
    end = time.time() + s
    while time.time() < end:
        d = port.read(256)
        if d: buf.extend(d); parse()

port = serial.Serial(sys.argv[1], 115200, timeout=0.02)
secs = float(sys.argv[2]) if len(sys.argv) > 2 else 2
for it in sys.argv[3:]:
    k, v = it.split(':', 1)
    if k == 'wait': listen(float(v), port); continue
    f = old(bytes.fromhex(v)) if k == 'old' else new(bytes.fromhex(v)) if k == 'new' else bytes.fromhex(v)
    print('%7.3f TX %s' % (time.time()-t0, f.hex(' ')))
    port.write(f); listen(0.3, port)
listen(secs, port)
