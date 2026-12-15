#!/usr/bin/env python3
"""crane.py - control the Zhiyun Crane (original, 2016) over BLE from Linux (BlueZ/dbus).

Usage: python3 crane.py CMD [CMD ...]
  read REG            read register (hex), e.g. read 22
  angles [SEC]        print the three angle registers 0x22/0x23/0x24 (default 3 s)
  mode N              set mode register 0x27 (0/1/2)
  joy PAN TILT SEC    hold joystick for SEC seconds, PAN/TILT in -1..1 (0 = centre)
  wait SEC            just listen

Frame (7 bytes): 06 CMD REG VAL_HI VAL_LO CRC16-XMODEM(big-endian over the first 5 bytes).
CMD 0x01 = read, 0x10 = write (joystick regs 01/02/03, centre 0x0800, 0..0x0FFF), 0x81 = set (mode reg 0x27).
Joystick is always returned to centre at the end, also on Ctrl-C.
Gimbal address: CRANE_MAC=AA:BB:... python3 crane.py ...  (without it, the first BlueZ device
whose name starts with "Crane" is used: scan once with bluetoothctl so BlueZ knows it).
"""
import os, sys, time
import dbus
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib

MAC = os.environ.get("CRANE_MAC", "")
WR = "d44bc439-abfd-45a2-b575-925416129600"
NOTIFY = ("d44bc439-abfd-45a2-b575-925416129601", "d44bc439-abfd-45a2-b575-925416129610")
PROPS = "org.freedesktop.DBus.Properties"
DBusGMainLoop(set_as_default=True)
bus = dbus.SystemBus()


def find_mac():
    """CRANE_MAC, or the first device BlueZ knows whose name starts with 'Crane'."""
    if MAC:
        return MAC
    om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
    ad = dbus.Interface(bus.get_object("org.bluez", "/org/bluez/hci0"), "org.bluez.Adapter1")
    for attempt in range(2):
        for path, ifs in om.GetManagedObjects().items():
            d = ifs.get("org.bluez.Device1")
            if d and str(d.get("Name", d.get("Alias", ""))).startswith("Crane"):
                return str(d["Address"])
        if attempt == 0:                          # not known yet: scan for 8 s
            print("scanning for the gimbal ...", flush=True)
            ad.StartDiscovery(); loop = GLib.MainLoop(); GLib.timeout_add(8000, loop.quit); loop.run()
            try: ad.StopDiscovery()
            except dbus.DBusException: pass
    sys.exit("no Crane found: is it on and not connected to the phone app? Or set CRANE_MAC")


def crc16(d, c=0):
    for b in d:
        c ^= b << 8
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xffff if c & 0x8000 else (c << 1) & 0xffff
    return c


def frame(cmd, reg, val=0):
    f = bytes([0x06, cmd, reg, (val >> 8) & 0xff, val & 0xff])
    return f + crc16(f).to_bytes(2, "big")


def s16(v):
    return v - 0x10000 if v & 0x8000 else v


def objects():
    return dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager").GetManagedObjects()


class Crane:
    def __init__(self):
        self.regs = {}
        self.path = "/org/bluez/hci0/dev_" + find_mac().replace(":", "_")
        if self.path not in objects():
            ad = dbus.Interface(bus.get_object("org.bluez", "/org/bluez/hci0"), "org.bluez.Adapter1")
            ad.StartDiscovery(); self.pump(8); ad.StopDiscovery()
        self.dev = dbus.Interface(bus.get_object("org.bluez", self.path), "org.bluez.Device1")
        for n in range(4):
            if self.prop("Connected"):
                break
            try:
                self.dev.Connect()
            except dbus.DBusException as e:
                print("connect retry:", e.get_dbus_message()); self.pump(2)
        t0 = time.time()
        while not self.prop("ServicesResolved"):
            if time.time() - t0 > 10:
                sys.exit("services not resolved")
            self.pump(0.2)
        self.notify = []
        for p, ifs in objects().items():
            c = ifs.get("org.bluez.GattCharacteristic1")
            if not c or not p.startswith(self.path):
                continue
            u = str(c["UUID"]).lower()
            if u == WR:
                self.wr = dbus.Interface(bus.get_object("org.bluez", p), "org.bluez.GattCharacteristic1")
            elif u in NOTIFY:
                ch = dbus.Interface(bus.get_object("org.bluez", p), "org.bluez.GattCharacteristic1")
                bus.add_signal_receiver(self._changed, "PropertiesChanged", PROPS, path=p)
                for _ in range(5):
                    try:
                        ch.StartNotify(); break
                    except dbus.DBusException:
                        self.pump(0.5)
                self.notify.append(ch)
        print("connected")

    def prop(self, name):
        return bus.get_object("org.bluez", self.path).Get("org.bluez.Device1", name, dbus_interface=PROPS)

    def _changed(self, iface, changed, inval):
        if "Value" not in changed:
            return
        self.rxbuf = getattr(self, "rxbuf", b"") + bytes(changed["Value"])
        while len(self.rxbuf) >= 7:
            f = self.rxbuf[:7]
            if f[0] == 0x06 and crc16(f[:5]).to_bytes(2, "big") == f[5:7]:
                self.regs[f[2]] = (f[1], f[3] << 8 | f[4]); self.rxbuf = self.rxbuf[7:]
                if self.verbose:
                    print("RX", f.hex(" "))
            else:
                self.rxbuf = self.rxbuf[1:]          # resync

    verbose = True

    def pump(self, s):
        ctx = GLib.MainContext.default(); end = time.time() + s
        while time.time() < end:
            ctx.iteration(False); time.sleep(0.005)

    def send(self, f):
        self.wr.WriteValue(dbus.Array(f, signature="y"), {"type": "command"})

    def read(self, reg, wait=0.3):
        self.regs.pop(reg, None); self.send(frame(0x01, reg)); self.pump(wait)
        return self.regs.get(reg, (None, None))[1]

    def joy(self, pan, tilt):
        # like the app: pan + tilt frames in ONE write (14 bytes); separate writes get dropped
        v = lambda x: max(0, min(0x0fff, int(0x800 + x * 0x7ff)))
        self.send(frame(0x10, 1, v(pan)) + frame(0x10, 2, v(tilt)))

    def close(self):
        try:
            self.joy(0, 0); self.pump(0.2)
        finally:
            for ch in self.notify:
                try: ch.StopNotify()
                except dbus.DBusException: pass
            self.dev.Disconnect()


def main(a):
    if not a:
        print(__doc__); return
    c = Crane(); c.pump(0.5)
    try:
        i = 0
        while i < len(a):
            k = a[i]; i += 1
            if k == "read":
                r = int(a[i], 16); i += 1
                print("reg %02x = %s" % (r, c.read(r)))
            elif k == "angles":
                s = float(a[i]) if i < len(a) and a[i].replace('.', '').isdigit() else 3
                if i < len(a) and a[i].replace('.', '').isdigit(): i += 1
                c.verbose = False; end = time.time() + s
                while time.time() < end:
                    v = [c.read(r, 0.15) for r in (0x22, 0x23, 0x24)]
                    print("22/23/24:", ["%.2f" % (s16(x) / 100) if x is not None else None for x in v])
                c.verbose = True
            elif k == "mode":
                n = int(a[i]); i += 1
                c.send(frame(0x81, 0x27, n)); c.pump(0.5)
            elif k == "joy":
                pan, tilt, s = float(a[i]), float(a[i + 1]), float(a[i + 2]); i += 3
                c.verbose = False; end = time.time() + s
                while time.time() < end:
                    c.joy(pan, tilt); c.pump(0.1)
                c.joy(0, 0); c.pump(0.3); c.verbose = True
            elif k == "axis":                     # axis N X SEC: only joystick register N (1 pan, 2 tilt, 3 roll)
                n, x, s = int(a[i]), float(a[i + 1]), float(a[i + 2]); i += 3
                c.verbose = False; end = time.time() + s
                while time.time() < end:
                    c.send(frame(0x10, n, max(0, min(0x0fff, int(0x800 + x * 0x7ff))))); c.pump(0.1)
                c.send(frame(0x10, n, 0x800)); c.pump(0.4); c.verbose = True
            elif k == "appjoy":                   # appjoy PAN TILT ROLL SEC: app-style stream, pairs 1+2 / 2+3 every 50 ms
                x = [float(a[i]), float(a[i + 1]), float(a[i + 2])]; s = float(a[i + 3]); i += 4
                v = lambda q: max(0, min(0x0fff, int(0x800 + q * 0x7ff)))
                c.verbose = False; end = time.time() + s; n = 0
                while time.time() < end:
                    pr = (1, 2) if n % 2 == 0 else (2, 3); n += 1
                    c.send(frame(0x10, pr[0], v(x[pr[0] - 1])) + frame(0x10, pr[1], v(x[pr[1] - 1]))); c.pump(0.05)
                for pr in ((1, 2), (2, 3)):
                    c.send(frame(0x10, pr[0], 0x800) + frame(0x10, pr[1], 0x800)); c.pump(0.05)
                c.verbose = True
            elif k == "raw":                      # raw CMD REG VAL (hex), e.g. raw c1 03 aa55
                cm, rg, vl = int(a[i], 16), int(a[i + 1], 16), int(a[i + 2], 16); i += 3
                c.send(frame(cm, rg, vl)); c.pump(0.8)
            elif k == "wait":
                c.pump(float(a[i])); i += 1
    except KeyboardInterrupt:
        pass
    finally:
        c.close()


if __name__ == "__main__":
    main(sys.argv[1:])
