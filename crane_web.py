#!/usr/bin/env python3
"""crane_web.py - small web dashboard for the Zhiyun Crane (original) over BLE.

Usage: python3 crane_web.py [PORT]      (default 8110) -> http://<jetson>:8110/
Joystick axes 1/2/3 are streamed app-style every 50 ms (pairs 1+2 / 2+3).
Deadman: if the browser sends nothing for 0.4 s, all axes go back to centre.
Object follow: phone camera via phonecam.py (scrcpy over adb), detection via the Objektfinder
gateway (YOLOE, 127.0.0.1:8105), pan/tilt in mode 1 driven from the target's offset to the image centre.
"""
import os, sys, time, json, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.argv = sys.argv[:1] + sys.argv[1:]
import crane as C
import base64, urllib.request
try:                     # only needed for the optional object-follow tab
    import numpy as np
    import cv2
except ImportError:
    np = cv2 = None

follow = {"cam": False, "on": False, "name": "person", "rot": 0, "sx": 1, "sy": 1, "gain": 0.6,
          "pick": None, "target": None, "boxes": [], "err": None, "t": 0.0, "jpg": None, "fps": 0.0, "msg": ""}
cam = None

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8110
lock = threading.Lock()
state = {"ax": [0.0, 0.0, 0.0], "t": 0.0, "cmds": []}
status = {"connected": False, "regs": {}}
PAGE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "crane_page.html")
py = {"running": False, "stop": False, "out": []}
last_ang = {}


# ---------- Python tab: small sandbox (AST whitelist, only the gimbal functions) ----------
import ast
PY_NODES = (ast.Module, ast.Expr, ast.Call, ast.Name, ast.Load, ast.Store, ast.Constant, ast.keyword,
            ast.BinOp, ast.UnaryOp, ast.BoolOp, ast.Compare, ast.If, ast.For, ast.While, ast.Assign,
            ast.AugAssign, ast.Pass, ast.Break, ast.Continue, ast.List, ast.Tuple, ast.IfExp,
            ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod, ast.Pow, ast.USub, ast.UAdd, ast.Not,
            ast.And, ast.Or, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.JoinedStr, ast.FormattedValue)
AXIS = {"pan": 0, "roll": 1, "tilt": 2}
REG = {"pan": 0x22, "tilt": 0x24, "roll": 0x23}


class PyStop(Exception):
    pass


def py_check():
    if py["stop"]:
        raise PyStop()
    if not status["connected"]:
        raise RuntimeError("Gimbal nicht verbunden")


def py_sleep(sec):
    end = time.time() + sec
    while time.time() < end:
        py_check(); time.sleep(0.05)


def py_busy_wait():
    py_sleep(1.0)
    end = time.time() + 60
    while status.get("home") and time.time() < end:
        py_sleep(0.2)


def py_goto(pan=None, tilt=None, roll=None):
    f = lambda v: "" if v is None else "%g" % float(v)
    with lock:
        state["cmds"].append("goto:%s,%s,%s" % (f(pan), f(tilt), f(roll)))
    py_busy_wait()


def py_move(axis, speed, sec):
    a = [0.0, 0.0, 0.0]; a[AXIS[str(axis)]] = max(-1.0, min(1.0, float(speed) / 100.0))
    end = time.time() + float(sec)
    try:
        while time.time() < end:
            py_check()
            with lock:
                state["ax"] = list(a); state["t"] = time.time()
            time.sleep(0.05)
    finally:
        with lock:
            state["ax"] = [0, 0, 0]; state["t"] = time.time()
    time.sleep(0.3)


def py_mode(m):
    if int(m) not in (0, 1, 2):
        raise ValueError("mode 0, 1 oder 2")
    with lock:
        state["cmds"].append("mode%d" % int(m))
    py_sleep(0.8)


def py_home():
    with lock:
        state["cmds"].append("homeall")
    py_busy_wait()


def py_angle(axis):
    return last_ang.get(REG[str(axis)])


def py_print(*a):
    py["out"].append(" ".join(str(x) for x in a)); del py["out"][:-200]


def py_range(*a):
    r = range(*a)
    if len(r) > 10000:
        raise ValueError("range zu groß")
    return r


def py_run(src):
    py["out"] = []; py["stop"] = False; py["running"] = True
    try:
        tree = ast.parse(src, "<dashboard>")
        for n in ast.walk(tree):
            if not isinstance(n, PY_NODES):
                raise SyntaxError("nicht erlaubt: %s (Zeile %s)" % (type(n).__name__, getattr(n, "lineno", "?")))
            if isinstance(n, ast.Name) and n.id.startswith("_"):
                raise SyntaxError("nicht erlaubt: Name %s" % n.id)
        env = {"__builtins__": {}, "goto": py_goto, "move": py_move, "wait": py_sleep, "mode": py_mode,
               "home": py_home, "angle": py_angle, "print": py_print, "range": py_range, "abs": abs,
               "min": min, "max": max, "round": round, "int": int, "float": float, "len": len, "str": str}
        exec(compile(tree, "<dashboard>", "exec"), env)
        py_print("— fertig —")
    except PyStop:
        py_print("— gestoppt —")
    except Exception as e:
        py_print("Fehler: %s: %s" % (type(e).__name__, e))
    finally:
        with lock:
            state["ax"] = [0, 0, 0]
        py["running"] = False

ble = {"mac": C.MAC, "pause": False, "scan": [], "scanning": False}


def bt_scan():
    """5 s LE scan with bluetoothctl (own process, does not disturb the BLE thread)."""
    import subprocess, re
    ble["scanning"] = True
    try:
        sc = subprocess.run(["bluetoothctl", "--timeout", "5", "scan", "le"], capture_output=True, text=True, timeout=12).stdout
        seen = {}                                  # RSSI only shows up in the live scan output
        for mm in re.finditer(r"Device ([0-9A-F:]{17}) RSSI: (?:0x[0-9a-f]+ )?\(?(-?\d+)\)?", re.sub(r"\x1b\[[0-9;]*m", "", sc)):
            seen[mm.group(1)] = int(mm.group(2))
        out = subprocess.run(["bluetoothctl", "devices"], capture_output=True, text=True, timeout=5).stdout
        found = []
        for line in out.splitlines():
            m = re.match(r"Device ([0-9A-F:]{17}) (.*)", line.strip())
            if not m:
                continue
            info = subprocess.run(["bluetoothctl", "info", m.group(1)], capture_output=True, text=True, timeout=5).stdout
            r = re.search(r"RSSI: (?:0x[0-9a-f]+ )?\(?(-?\d+)\)?", info)
            name = m.group(2)
            found.append({"addr": m.group(1), "name": name, "rssi": int(r.group(1)) if r else seen.get(m.group(1)),
                          "crane": name.startswith("Crane")})
        found.sort(key=lambda d: (not d["crane"], -(d["rssi"] if d["rssi"] is not None else -999)))
        ble["scan"] = found[:15]
    except Exception as e:
        print("scan:", e, flush=True)
    ble["scanning"] = False


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, body, ctype="application/json"):
        b = body.encode()
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_POST(self):
        p = self.path.partition("?")[0]
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0)).decode("utf-8", "replace")
        if p == "/py":
            if py["running"]:
                self._send(json.dumps({"error": "läuft schon"}))
            else:
                threading.Thread(target=py_run, args=(body,), daemon=True).start()
                self._send("{}")
        else:
            self._send("{}")

    def do_GET(self):
        p, _, q = self.path.partition("?")
        args = dict(x.split("=", 1) for x in q.split("&") if "=" in x)
        if p == "/":
            self._send(open(PAGE_FILE, encoding="utf-8").read(), "text/html; charset=utf-8")
        elif p == "/joy":
            try:
                v = [max(-1.0, min(1.0, float(x))) for x in args.get("a", "").split(",")][:3]
            except ValueError:
                v = [0, 0, 0]
            with lock:
                state["ax"] = (v + [0, 0, 0])[:3]; state["t"] = time.time()
            self._send("{}")
        elif p == "/cmd":
            with lock:
                state["cmds"].append(args.get("c", ""))
            self._send("{}")
        elif p == "/follow":
            global cam
            with lock:
                if "cam" in q:
                    follow["cam"] = not follow["cam"]
                    if follow["cam"] and cam is None:
                        try:
                            import phonecam; cam = phonecam.PhoneCam()
                        except ImportError as e:
                            follow["cam"] = False; self._send(json.dumps({"error": "follow needs numpy + opencv: %s" % e})); return
                        threading.Thread(target=detect_loop, daemon=True).start()
                    if not follow["cam"]:
                        follow["on"] = False
                        if cam is not None: cam.stop(); cam = None
                elif q == "on":
                    follow["on"] = not follow["on"] and follow["cam"]; follow["target"] = None
                    if follow["on"]: state["cmds"].append("mode1")
                elif q == "rot": follow["rot"] = (follow["rot"] + 90) % 360; follow["target"] = None
                elif q == "sx": follow["sx"] *= -1
                elif q == "sy": follow["sy"] *= -1
                elif "name" in args:
                    follow["name"] = urllib.parse.unquote(args["name"])[:40] or "person"; follow["target"] = None
                elif "gain" in args: follow["gain"] = max(0.1, min(1.0, float(args["gain"])))
                elif "pick" in args:
                    x, y = (float(t) for t in args["pick"].split(","))
                    follow["pick"] = (x, y); follow["target"] = None
            self._send("{}")
        elif p == "/fstatus":
            with lock:
                self._send(json.dumps({k: follow[k] for k in ("cam", "on", "name", "rot", "fps", "msg")} |
                                      {"err": follow["err"] if time.time() - follow["t"] < 0.6 else None}))
        elif p == "/cam.mjpg":
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=fr"); self.end_headers()
            try:
                last = None
                while follow["cam"]:
                    j = follow["jpg"]
                    if j is not None and j is not last:
                        self.wfile.write(b"--fr\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(j) + j + b"\r\n")
                        last = j
                    time.sleep(0.05)
            except Exception:
                pass
        elif p == "/status":
            with lock:
                self._send(json.dumps({"connected": status["connected"], "regs": status["regs"], "home": status.get("home", ""),
                                       "mac": ble["mac"], "pause": ble["pause"], "scan": ble["scan"], "scanning": ble["scanning"],
                                       "py": {"running": py["running"], "out": py["out"][-60:]}}))
        elif p == "/scan":
            if not ble["scanning"]:
                threading.Thread(target=bt_scan, daemon=True).start()
            self._send("{}")
        elif p == "/connect":
            mac = urllib.parse.unquote(args.get("mac", "")).upper()
            if len(mac) == 17:
                ble["mac"] = mac
            ble["pause"] = False
            self._send("{}")
        elif p == "/pystop":
            py["stop"] = True
            with lock:
                state["cmds"].append("homestop")
            self._send("{}")
        elif p == "/disconnect":
            ble["pause"] = True
            self._send("{}")
        else:
            self.send_error(404)


def detect(img, name):
    ok, j = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    body = json.dumps({"jpg": base64.b64encode(j.tobytes()).decode(), "names": [name], "conf": 0.3}).encode()
    r = json.load(urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8105/detect", body,
                                         {"Content-Type": "application/json"}), timeout=60))
    if "err" in r: raise RuntimeError(r["err"])
    return [(b["x0"], b["y0"], b["x1"], b["y1"], b["conf"]) for b in r.get("boxes", [])]


def detect_loop():
    """Grab phone frames, detect follow['name'], pick the target, compute its offset, render the preview."""
    n = 0; t0 = time.time()
    while follow["cam"]:
        c = cam
        if c is None or c.frame is None:
            time.sleep(0.1); continue
        f = c.frame; x0, y0, x1, y1 = c.preview_box(f); img = f[y0:y1, x0:x1]
        rot = follow["rot"]
        if rot: img = cv2.rotate(img, {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}[rot])
        img = np.ascontiguousarray(img); h, w = img.shape[:2]
        try:
            boxes = detect(img, follow["name"]); follow["msg"] = ""
        except Exception as e:
            boxes = []; follow["msg"] = "Erkennung: %s" % e
        tgt = None
        if boxes:
            if follow["pick"]:
                px, py = follow["pick"][0] * w, follow["pick"][1] * h
                tgt = min(boxes, key=lambda b: ((b[0] + b[2]) / 2 - px) ** 2 + ((b[1] + b[3]) / 2 - py) ** 2)
                follow["pick"] = None
            elif follow["target"]:
                tx, ty = follow["target"]
                tgt = min(boxes, key=lambda b: ((b[0] + b[2]) / 2 - tx) ** 2 + ((b[1] + b[3]) / 2 - ty) ** 2)
                if ((tgt[0] + tgt[2]) / 2 - tx) ** 2 + ((tgt[1] + tgt[3]) / 2 - ty) ** 2 > (0.35 * w) ** 2:
                    tgt = None                     # too far from the last position: not our target
            else:
                tgt = max(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]) * b[4])
        if tgt:
            cx, cy = (tgt[0] + tgt[2]) / 2, (tgt[1] + tgt[3]) / 2
            follow["target"] = (cx, cy)
            follow["err"] = ((cx - w / 2) / (w / 2), (cy - h / 2) / (h / 2)); follow["t"] = time.time()
        vis = img.copy()
        for b in boxes:
            col = (0, 220, 0) if b is tgt else (0, 200, 255)
            cv2.rectangle(vis, (int(b[0]), int(b[1])), (int(b[2]), int(b[3])), col, 2)
        cv2.drawMarker(vis, (w // 2, h // 2), (255, 255, 255), cv2.MARKER_CROSS, 30, 1)
        if follow["on"]: cv2.putText(vis, "FOLGEN", (8, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (0, 220, 0), 2)
        follow["jpg"] = cv2.imencode(".jpg", vis, [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes()
        n += 1
        if time.time() - t0 > 2: follow["fps"] = n / (time.time() - t0); n = 0; t0 = time.time()


def ble_loop():
    v = lambda q: max(0, min(0x0fff, int(0x800 + q * 0x7ff)))
    while True:
        try:
            while ble["pause"]:                       # "Trennen": leave the gimbal to the phone app
                status["connected"] = False; time.sleep(0.3)
            C.MAC = ble["mac"]; mac_now = ble["mac"]
            c = C.Crane(); c.verbose = False; status["connected"] = True
            n = 0; last_poll = 0; last_move = 0; polls = [0x27, 0x22, 0x24, 0x07, 0x23, 0x06]; pi = 0
            # homing: axis index -> (angle register, sign joystick->angle, mode it needs)
            HOME = {0: (0x22, +1, (0, 1)), 1: (0x23, -1, (2,)), 2: (0x24, +1, (1,))}
            queue = []; hm = None
            while True:
                with lock:
                    ax = list(state["ax"]) if time.time() - state["t"] < 0.4 else [0, 0, 0]
                    cmds, state["cmds"] = state["cmds"], []
                for k in list(cmds):
                    if k.startswith("goto:"):                # goto:PAN,TILT,ROLL in degrees, empty field = leave that axis
                        cmds.remove(k); f = (k[5:].split(",") + ["", "", ""])[:3]; q = []
                        try:
                            if f[2].strip(): q.append((1, float(f[2])))     # roll first (needs mode 2)
                            if f[0].strip(): q.append((0, float(f[0])))
                            if f[1].strip(): q.append((2, float(f[1])))
                        except ValueError: q = []
                        queue = q; hm = None
                    elif k.startswith("home"):
                        cmds.remove(k)
                        if k == "homestop": queue = []; hm = None
                        elif k == "homeall": queue = [(1, 0.0), (0, 0.0), (2, 0.0)]; hm = None   # roll first (mode 2), then pan + tilt in mode 1
                        elif k[4:] in ("0", "1", "2"): queue = [(int(k[4:]), 0.0)]; hm = None
                if hm is None and queue:
                    a, tgt = queue.pop(0); reg, sg, modes = HOME[a]
                    cur = c.regs.get(0x27, (0, None))[1]
                    if cur not in modes:           # switch to the mode this axis works in
                        f = C.frame(0x81, 0x27, modes[-1])
                        for _ in range(3): c.send(f); c.pump(0.15)
                    c.regs.pop(reg, None)
                    hm = {"a": a, "reg": reg, "sg": sg, "tgt": tgt, "until": time.time() + 25, "ok": 0, "t0": time.time()}
                if hm is not None:
                    if any(ax) and state["t"] > hm["t0"]:   # user moves a slider after reset started -> cancel
                        queue = []; hm = None
                    else:
                        r = c.regs.pop(hm["reg"], (0, None))[1]   # pop: only act on fresh readings
                        if r is not None:
                            now = time.time(); ang = (r - 65536 if r > 32767 else r) / 100.0
                            last_ang[hm["reg"]] = ang; last_ang[-hm["reg"]] = r
                            if "lt" in hm and now - hm["lt"] > 0.02:     # angular speed from consecutive readings
                                hm["vel"] = 0.6 * hm.get("vel", 0.0) + 0.4 * (ang - hm["la"]) / (now - hm["lt"])
                            hm["la"], hm["lt"] = ang, now
                            err = ang - hm["tgt"]
                            # predict where we will be after the BLE + gimbal delay (~0.35 s): avoids overshoot
                            ep = err + hm.get("vel", 0.0) * 0.35
                            u = max(-0.4, min(0.4, -hm["sg"] * 0.03 * ep))
                            umin = 0.05 if hm["a"] == 0 else 0.03     # tilt/roll are fast: tiny minimum
                            tol = 0.6 if hm["a"] == 0 else 0.8         # tilt reading wobbles ~1 deg under load
                            if abs(ep) > tol and abs(u) < umin: u = umin if u > 0 else -umin
                            if abs(err) <= tol and abs(ep) <= tol: u = 0; hm["ok"] += 1
                            else: hm["ok"] = 0
                            hm["u"] = u
                        ax[hm["a"]] = hm.get("u", 0.0)
                        if hm["ok"] >= 3 or time.time() > hm["until"]:
                            hm = None
                if follow["on"] and hm is None and not any(ax) and time.time() - follow["t"] < 0.5 and follow["err"]:
                    ex, ey = follow["err"]
                    dz = lambda e: 0.0 if abs(e) < 0.05 else e - 0.05 * (1 if e > 0 else -1)
                    lim = lambda u: max(-0.6, min(0.6, u))
                    ax[0] = lim(follow["sx"] * follow["gain"] * dz(ex) * 1.5)
                    ax[2] = lim(-follow["sy"] * follow["gain"] * dz(ey) * 1.5)
                status["home"] = "" if hm is None and not queue else "Achse %d" % ((hm or {"a": queue[0][0] if queue else 0})["a"] + 1)
                for k in cmds:                     # special commands: send alone, 3x, with pauses (like the app)
                    f = (C.frame(0x81, 0x07, 1) if k == "run" else C.frame(0x81, 0x07, 0) if k == "stop"
                         else C.frame(0x81, 0x27, int(k[4:])) if k[:4] == "mode" and k[4:] in ("0", "1", "2", "3") else None)
                    for _ in range(3 if f else 0):
                        c.send(f); c.pump(0.15)
                pr = (1, 2) if n % 2 == 0 else (2, 3); n += 1
                if any(ax): last_move = time.time()
                if time.time() - last_move < 1.0 or n % 10 in (0, 5):   # idle: every 5th frame, alternating pairs (1,2)/(2,3) so pan gets centre too
                    c.send(C.frame(0x10, pr[0], v(ax[pr[0] - 1])) + C.frame(0x10, pr[1], v(ax[pr[1] - 1])))
                if hm is not None and n % 2 == 0:
                    c.send(C.frame(0x01, hm["reg"]))
                elif time.time() - last_poll > 0.15:
                    c.send(C.frame(0x01, polls[pi % len(polls)])); pi += 1; last_poll = time.time()
                c.pump(0.05)
                with lock:
                    status["regs"] = {k: val for k, (cm, val) in c.regs.items()}
                    for k in (0x22, 0x23, 0x24):
                        if k in c.regs:
                            rv = c.regs[k][1]; last_ang[k] = (rv - 65536 if rv > 32767 else rv) / 100.0
                            last_ang[-k] = rv
                        elif -k in last_ang:              # popped by the goto controller: keep showing the last value
                            status["regs"][k] = last_ang[-k]
                if ble["pause"] or ble["mac"] != mac_now:
                    raise RuntimeError("getrennt (Knopf)" if ble["pause"] else "anderes Gerät")
                if not c.prop("Connected"):
                    raise RuntimeError("disconnected")
        except (Exception, SystemExit) as e:    # crane.py sys.exit()s on BLE setup errors: retry instead
            status["connected"] = False
            print("BLE:", e, flush=True)
            try: c.close()
            except Exception: pass
            time.sleep(3)


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("http://0.0.0.0:%d/" % PORT, flush=True)
    ble_loop()
