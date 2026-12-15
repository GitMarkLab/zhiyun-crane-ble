#!/usr/bin/env python3
"""crane_web.py - small web dashboard for the Zhiyun Crane (original) over BLE.

Usage: python3 crane_web.py [PORT]      (default 8110) -> http://<jetson>:8110/
Joystick axes 1/2/3 are streamed app-style every 50 ms (pairs 1+2 / 2+3).
Deadman: if the browser sends nothing for 0.4 s, all axes go back to centre.
Object follow: phone camera via phonecam.py (scrcpy over adb), detection via the Objektfinder
gateway (YOLOE, 127.0.0.1:8105), pan/tilt in mode 1 driven from the target's offset to the image centre.
"""
import sys, time, json, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.argv = sys.argv[:1] + sys.argv[1:]
import crane as C
import base64, urllib.request
import numpy as np
import cv2

follow = {"cam": False, "on": False, "name": "person", "rot": 0, "sx": 1, "sy": 1, "gain": 0.6,
          "pick": None, "target": None, "boxes": [], "err": None, "t": 0.0, "jpg": None, "fps": 0.0, "msg": ""}
cam = None

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8110
lock = threading.Lock()
state = {"ax": [0.0, 0.0, 0.0], "t": 0.0, "cmds": []}
status = {"connected": False, "regs": {}}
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


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
<title>Crane</title><style>
body{font-family:sans-serif;background:#111;color:#eee;margin:12px;max-width:640px}
h2{margin:6px 0}.row{margin:10px 0}button{font-size:18px;padding:10px 14px;margin:3px;border-radius:8px;border:0;background:#333;color:#eee}
button.on{background:#2a6}.stop{background:#a22}input[type=range]{width:100%;height:40px}
.lbl{display:flex;justify-content:space-between}#st{font-family:monospace;white-space:pre;background:#222;padding:8px;border-radius:6px}
.blk{background:#2b3b55;border-radius:8px;padding:8px 10px;margin:6px 0;cursor:grab}.blk.mv{background:#4a3a1a}.blk.wt{background:#333}.blk.md{background:#2a4a3a}
.blk input,.blk select{font-size:16px;width:4em}.blk .x{float:right;cursor:pointer;padding:0 6px}
table.sc td{padding:3px 8px}td.cr{color:#6f6;font-weight:bold}
</style></head><body><h2>Zhiyun Crane</h2>
<div class=row><span id=cst>...</span><br><button onclick="fetch('/scan')">🔍 Scan</button><button onclick="fetch('/connect')">Verbinden</button><button onclick="fetch('/disconnect')">Trennen (für Handy-App)</button>
<div id=scl style="font-size:15px"></div></div>
<div class=row><button onclick="cmd('run')">Run (Motoren an)</button><button class=stop onclick="if(confirm('Motoren aus? Kamera festhalten!'))cmd('stop')">Stop (Motoren aus)</button></div>
<div class=row>Modus: <button id=m0 onclick="cmd('mode0')">0</button><button id=m1 onclick="cmd('mode1')">1 Follow</button><button id=m2 onclick="cmd('mode2')">2 Full</button></div>
<div class=row><button onclick="cmd('homeall')">Alle Achsen auf 0° (Reset)</button> <button onclick="cmd('homestop')">Reset abbrechen</button></div>
<div class=row>Ziel: Pan <input id=tp size=4 style="font-size:18px;width:4em"> Tilt <input id=tt size=4 style="font-size:18px;width:4em"> Roll <input id=tr size=4 style="font-size:18px;width:4em"> °
 <button onclick="go(tp.value,tt.value,tr.value)">Anfahren</button> <button onclick="takeCur()">aktuelle übernehmen</button>
 <div style="font-size:13px">leeres Feld = Achse bleibt; Roll fährt in Modus 2, Pan/Tilt in Modus 1</div></div>
<div class=row id=slots></div>
<h2>Ablauf (Flow)</h2>
<div class=row style="font-size:14px">Schritte der Reihe nach anfahren: Pan / Tilt / Roll in °, dann Pause in s. Leeres Feld = Achse bleibt.</div>
<div id=flow></div>
<div class=row><button onclick="flowAdd(true)">+ aktuelle Lage</button><button onclick="flowAdd(false)">+ leerer Schritt</button>
 <label style="font-size:16px"><input type=checkbox id=floop> Endlos</label></div>
<div class=row><button id=fplay onclick="flowRun()">▶ Ablauf starten</button><button class=stop onclick="flowStop()">■ Stopp</button> <span id=fstat></span></div>
<h2>Blöcke</h2>
<div class=row><button onclick="addB('goto')">+ Fahre zu</button><button onclick="addB('move')">+ Bewege</button><button onclick="addB('wait')">+ Warten</button><button onclick="addB('mode')">+ Modus</button><button onclick="addB('home')">+ Alle auf 0°</button></div>
<div id=blist></div>
<div class=row>Wiederholen <input id=brep type=number min=1 value=1 style="font-size:16px;width:3em">× &nbsp;<button id=bplay onclick="runBlocks()">▶ Blöcke starten</button><button class=stop onclick="flowStop()">■ Stopp</button><button onclick="BL=[];saveB();renderB()">Leeren</button> <span id=bstat></span></div>
<div class=row style="font-size:13px">Blöcke ziehen zum Umsortieren. "Bewege" = Joystick mit Tempo (−100…100 %) für eine Zeit.</div>
<div class=row>Tempo: <input id=gain type=range min=10 max=100 value=50 style="width:60%"> <span id=gv>50</span>%</div>
<div id=axes></div>
<div class=row id=st>...</div>
<h2>Objekt folgen (Handy-Kamera)</h2>
<div class=row><button id=bcam onclick="fset('cam')">Kamera an/aus</button><button id=bfol onclick="fset('on')">Folgen an/aus</button></div>
<div class=row>Objekt: <input id=oname value="person" style="font-size:18px;width:9em"> <button onclick="fset('name='+encodeURIComponent(oname.value))">setzen</button>
 <span style="font-size:13px">(z. B. person, gesicht, tasse, katze; Ziel im Bild antippen)</span></div>
<div class=row><button onclick="fset('rot')">Bild drehen 90°</button><button onclick="fset('sx')">Pan umkehren</button><button onclick="fset('sy')">Tilt umkehren</button></div>
<div class=row>Folge-Tempo: <input id=fg type=range min=10 max=100 value=60 style="width:55%" onchange="fset('gain='+fg.value/100)"></div>
<div class=row id=fst style="font-family:monospace">...</div>
<img id=cam style="max-width:100%;border:1px solid #444" onclick="pick(event)">
<script>
const ax=[0,0,0],names=['Achse 1 = Pan (Modus 0, 1)','Achse 2 = Roll (nur Modus 2 Full)','Achse 3 = Tilt (Modus 1 Follow)'];
let h='';for(let i=0;i<3;i++)h+=`<div class=row><div class=lbl><span>${names[i]} <button style='font-size:14px;padding:4px 10px' onclick="cmd('home${i}')">→ 0°</button></span><span id=v${i}>0</span></div>
<input type=range min=-100 max=100 value=0 id=s${i}></div>`;document.getElementById('axes').innerHTML=h;
const g=document.getElementById('gain');g.oninput=()=>gv.textContent=g.value;
for(let i=0;i<3;i++){const s=document.getElementById('s'+i);
 s.oninput=()=>{ax[i]=s.value/100;document.getElementById('v'+i).textContent=s.value};
 const back=()=>{s.value=0;ax[i]=0;document.getElementById('v'+i).textContent=0};
 s.addEventListener('pointerup',back);s.addEventListener('touchend',back);s.addEventListener('pointercancel',back);}
function cmd(c){fetch('/cmd?c='+c)}
let cur=[null,null,null];
function go(p,t,r){cmd('goto:'+[p,t,r].map(x=>String(x).trim().replace(',','.')).join(','))}
function takeCur(){if(cur[0]!=null){tp.value=cur[0];tt.value=cur[1];tr.value=cur[2]}}
function drawSlots(){const S=JSON.parse(localStorage.craneSlots||'{}');let h='Positionen: ';
 for(let i=1;i<=4;i++){const v=S[i];h+=`<button onclick="slotGo(${i})" ${v?'':'disabled'} title="${v?v.join(' / '):'leer'}">P${i}${v?' ('+v.map(x=>Math.round(x)).join('/')+')':''}</button><button style="font-size:13px;padding:4px 8px" onclick="slotSave(${i})">💾</button> `}
 slots.innerHTML=h}
function slotSave(i){if(cur[0]==null)return;const S=JSON.parse(localStorage.craneSlots||'{}');S[i]=cur.slice();localStorage.craneSlots=JSON.stringify(S);drawSlots()}
function slotGo(i){const v=JSON.parse(localStorage.craneSlots||'{}')[i];if(v)go(v[0],v[1],v[2])}
drawSlots();
let F=JSON.parse(localStorage.craneFlow||'[]'),frun=false,fidx=-1;
function fsave(){localStorage.craneFlow=JSON.stringify(F)}
function flowDraw(){let h='';const inp=(i,k,w)=>`<input value="${F[i][k]??''}" style="font-size:16px;width:${w}em" onchange="F[${i}][${k}]=this.value;fsave()">`;
 F.forEach((st,i)=>{h+=`<div class=row style="${i==fidx?'background:#264;border-radius:6px':''}">${i+1}. ${inp(i,0,3.5)} ${inp(i,1,3.5)} ${inp(i,2,3.5)} ° &nbsp;Pause ${inp(i,3,2.5)} s
  <button style="font-size:14px;padding:4px 8px" onclick="flowMove(${i},-1)">↑</button><button style="font-size:14px;padding:4px 8px" onclick="flowMove(${i},1)">↓</button><button style="font-size:14px;padding:4px 8px" onclick="F.splice(${i},1);fsave();flowDraw()">✕</button></div>`});
 flow.innerHTML=h||'<div class=row style="font-size:14px">noch keine Schritte</div>'}
function flowAdd(c){F.push(c&&cur[0]!=null?[cur[0],cur[1],cur[2],1]:['','','',1]);fsave();flowDraw()}
function flowMove(i,d){const j=i+d;if(j<0||j>=F.length)return;[F[i],F[j]]=[F[j],F[i]];fsave();flowDraw()}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function busy(){try{return (await (await fetch('/status')).json()).home!=''}catch(e){return true}}
async function flowRun(){if(frun||!F.length)return;frun=true;fplay.className='on';
 do{for(fidx=0;fidx<F.length&&frun;fidx++){const st=F[fidx];flowDraw();fstat.textContent=`Schritt ${fidx+1}/${F.length}: fährt`;
   go(st[0],st[1],st[2]);await sleep(1200);const t0=Date.now();while(frun&&await busy()&&Date.now()-t0<45000)await sleep(300);
   const p=parseFloat(String(st[3]).replace(',','.'))||0;fstat.textContent=`Schritt ${fidx+1}/${F.length}: Pause ${p} s`;
   const t1=Date.now();while(frun&&Date.now()-t1<p*1000)await sleep(100)}}while(frun&&floop.checked);
 frun=false;fidx=-1;fplay.className='';fstat.textContent='fertig';flowDraw()}
function flowStop(){frun=false;cmd('homestop');fstat.textContent='gestoppt'}
flowDraw();
let BL=JSON.parse(localStorage.craneBlocks||'[]');
function saveB(){localStorage.craneBlocks=JSON.stringify(BL)}
function addB(t){const b={t};if(t=='goto'){b.p=cur[0]??0;b.ti=cur[1]??0;b.r='';}else if(t=='move'){b.ax=0;b.sp=30;b.sec=1}else if(t=='wait'){b.sec=1}else if(t=='mode'){b.m=1}
 BL.push(b);saveB();renderB()}
function bi(i,k,w,v){return `<input value="${v??''}" style="width:${w}em" oninput="BL[${i}].${k}=this.value;saveB()">`}
function renderB(){let h='';BL.forEach((b,i)=>{let c='',l='';
 if(b.t=='goto'){l='Fahre zu Pan '+bi(i,'p',3.5,b.p)+' Tilt '+bi(i,'ti',3.5,b.ti)+' Roll '+bi(i,'r',3.5,b.r)+' °'}
 else if(b.t=='move'){c='mv';l=`Bewege <select onchange="BL[${i}].ax=+this.value;saveB()">${['Pan','Roll','Tilt'].map((n,k)=>`<option value=${k} ${b.ax==k?'selected':''}>${n}</option>`).join('')}</select> Tempo `+bi(i,'sp',3,b.sp)+' % für '+bi(i,'sec',3,b.sec)+' s'}
 else if(b.t=='wait'){c='wt';l='Warten '+bi(i,'sec',3,b.sec)+' s'}
 else if(b.t=='mode'){c='md';l=`Modus <select onchange="BL[${i}].m=+this.value;saveB()">${['0 Pan','1 Follow','2 Full'].map((n,k)=>`<option value=${k} ${b.m==k?'selected':''}>${n}</option>`).join('')}</select>`}
 else {c='md';l='Alle Achsen auf 0°'}
 h+=`<div class="blk ${c}" draggable=true data-i=${i} style="${i==bidx?'outline:2px solid #6f6':''}"><span class=x onclick="BL.splice(${i},1);saveB();renderB()">✕</span>${i+1}. ${l}</div>`});
 blist.innerHTML=h||'<div class=row style="font-size:14px">noch keine Blöcke</div>';
 let dragI=null;blist.querySelectorAll('.blk').forEach(el=>{el.ondragstart=()=>{dragI=+el.dataset.i};el.ondragover=e=>e.preventDefault();
  el.ondrop=e=>{e.preventDefault();const to=+el.dataset.i;if(dragI==null||dragI==to)return;const m=BL.splice(dragI,1)[0];BL.splice(to,0,m);saveB();renderB()}})}
let bidx=-1;const num=x=>parseFloat(String(x).replace(',','.'))||0;
async function waitIdle(){await sleep(1200);const t0=Date.now();while(frun&&await busy()&&Date.now()-t0<60000)await sleep(300)}
async function runBlocks(){if(frun||!BL.length)return;frun=true;bplay.className='on';const n=Math.max(1,parseInt(brep.value)||1);
 for(let k=0;k<n&&frun;k++)for(bidx=0;bidx<BL.length&&frun;bidx++){const b=BL[bidx];renderB();bstat.textContent=`Runde ${k+1}/${n}, Block ${bidx+1}`;
  if(b.t=='goto'){go(b.p,b.ti,b.r);await waitIdle()}
  else if(b.t=='home'){cmd('homeall');await waitIdle()}
  else if(b.t=='mode'){cmd('mode'+b.m);await sleep(800)}
  else if(b.t=='wait'){const t=Date.now();while(frun&&Date.now()-t<num(b.sec)*1000)await sleep(100)}
  else if(b.t=='move'){const a=[0,0,0];a[b.ax]=Math.max(-1,Math.min(1,num(b.sp)/100));const t=Date.now();
   while(frun&&Date.now()-t<num(b.sec)*1000){fetch('/joy?a='+a.join(','));await sleep(80)}fetch('/joy?a=0,0,0');await sleep(300)}}
 frun=false;bidx=-1;bplay.className='';bstat.textContent='fertig';renderB()}
renderB();
function fset(c){fetch('/follow?'+c)}
function pick(e){const r=cam.getBoundingClientRect();fetch('/follow?pick='+((e.clientX-r.left)/r.width).toFixed(3)+','+((e.clientY-r.top)/r.height).toFixed(3))}
setInterval(async()=>{try{const f=await (await fetch('/fstatus')).json();
 bcam.className=f.cam?'on':'';bfol.className=f.on?'on':'';
 fst.textContent=`Kamera: ${f.cam?f.fps.toFixed(0)+' Bilder/s':'aus'}  Ziel: ${f.name}  ${f.err?'Abweichung '+f.err.map(x=>x.toFixed(2)).join('/'):'kein Ziel'}  Drehung ${f.rot}°  ${f.msg}`;
 if(f.cam&&!cam.src.includes('mjpg'))cam.src='/cam.mjpg?'+Date.now();if(!f.cam)cam.removeAttribute('src')}catch(e){}},700);
setInterval(()=>{const k=g.value/100;if(ax.some(x=>x!=0))fetch('/joy?a='+ax.map(x=>(x*k).toFixed(2)).join(','))},120);
setInterval(async()=>{try{const r=await (await fetch('/status')).json();
 const R=r.regs,f=x=>x==null?'-':(x>32767?x-65536:x)/100;
 if(R[34]!=null)cur=[f(R[34]),f(R[36]),f(R[35])];
 cst.textContent=(r.connected?'🟢 verbunden':r.pause?'⏸ getrennt (frei für die App)':'⚪ verbinde …')+'  '+r.mac+(r.scanning?'  · scanne …':'');
 if(r.scan&&r.scan.length)scl.innerHTML='<table class=sc>'+r.scan.map(d=>`<tr><td class="${d.crane?'cr':''}">${d.crane?'★ ':''}${d.name}</td><td>${d.addr}</td><td>${d.rssi!=null?d.rssi+' dBm':''}</td><td><button style="font-size:14px;padding:4px 10px" onclick="fetch('/connect?mac=${d.addr}')">verbinden</button></td></tr>`).join('')+'</table>';
 st.textContent=`BLE: ${r.connected?'verbunden':'getrennt'}\\nModus (27): ${R[39]}\\nStatus (07): ${R[7]}  Akku? (06): ${R[6]}\${r.home?'  RESET läuft: '+r.home:''}\nPan (22): ${f(R[34])}°  Tilt (24): ${f(R[36])}°  Roll (23): ${f(R[35])}°`;
 for(let m=0;m<3;m++)document.getElementById('m'+m).className=R[39]==m?'on':''}catch(e){}},500);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, body, ctype="application/json"):
        b = body.encode()
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store"); self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        p, _, q = self.path.partition("?")
        args = dict(x.split("=", 1) for x in q.split("&") if "=" in x)
        if p == "/":
            self._send(PAGE, "text/html; charset=utf-8")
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
                        import phonecam; cam = phonecam.PhoneCam()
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
                                       "mac": ble["mac"], "pause": ble["pause"], "scan": ble["scan"], "scanning": ble["scanning"]}))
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
