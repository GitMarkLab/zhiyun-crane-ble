#!/usr/bin/env python3
"""Xbox pad (/dev/input/js0) -> Crane gimbal via the dashboard crane_web.py (must be running).

Usage: python3 crane_pad.py [URL] [DEV]     (default http://127.0.0.1:8110, /dev/input/js0)

Follow mode (switched on at start):
  left stick: forward/back -> pan (axis 1), left/right -> tilt (axis 3)
  full speed by default, RB held -> slow (30 %)
  A = mode 1 follow   X = mode 0 pan only   Y = mode 2 full (roll on left stick Y)
  B = all axes to 0 deg   Back = cancel reset
Motors on/off is NOT on the pad (motors off drops the camera): use the dashboard.
"""
import fcntl, os, select, struct, sys, time, urllib.request

URL = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8110"
DEV = sys.argv[2] if len(sys.argv) > 2 else "/dev/input/js0"
DZ = 0.15

def get(path):
    try:
        urllib.request.urlopen(URL + path, timeout=0.5).read()
    except Exception as e:
        print("http:", e, flush=True)

def shape(v, lim):
    if abs(v) < DZ: return 0.0
    s = (abs(v) - DZ) / (1 - DZ)
    return round((1 if v > 0 else -1) * s * s * lim, 3)    # quadratic: fine control near centre

def open_pad():
    while True:                                     # wait for the pad (replug-safe)
        try:
            return os.open(DEV, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            time.sleep(1)

fd = open_pad()
axes = [0.0] * 8; btn = [0] * 11
mode = 1
get("/cmd?c=mode1")
print("pad -> %s, follow mode" % URL, flush=True)
BTN = {0: ("mode1", 1), 2: ("mode0", 0), 3: ("mode2", 2), 1: ("homeall", None), 6: ("homestop", None)}
last = 0; was_zero = True
while True:
    r, _, _ = select.select([fd], [], [], 0.05)
    if r:
        try:
            d = os.read(fd, 4096)
        except BlockingIOError:
            d = b""
        except OSError:                             # pad unplugged: stop the gimbal, wait for replug
            get("/joy?a=0,0,0"); os.close(fd); print("pad weg, warte", flush=True)
            axes = [0.0] * 8; btn = [0] * 11; fd = open_pad(); print("pad wieder da", flush=True); continue
        for i in range(0, len(d) - 7, 8):
            _, v, ty, n = struct.unpack("IhBB", d[i:i + 8])
            if ty & 0x02 and n < 8: axes[n] = v / 32767.0
            if ty & 0x01 and n < 11:
                if v and not btn[n] and not ty & 0x80 and n in BTN:
                    c, m = BTN[n]; get("/cmd?c=" + c); print("cmd", c, flush=True)
                    if m is not None: mode = m
                btn[n] = v
    lim = 0.3 if btn[5] else 1.0                    # full speed by default, RB held = slow/fine
    pan = shape(axes[1], lim)                        # stick forward/back -> pan
    tilt = shape(axes[0], lim) if mode != 2 else 0.0  # stick left/right -> tilt
    roll = shape(-axes[1], lim) if mode == 2 else 0.0
    zero = not (pan or tilt or roll)
    now = time.time()
    # stream while moving (dashboard drops input after 0.4 s); one zero packet when released
    if (not zero and now - last > 0.05) or (zero and not was_zero):
        get("/joy?a=%s,%s,%s" % (pan, roll, tilt)); last = now
    was_zero = zero
