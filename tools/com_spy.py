"""com_spy.py - transparent serial bridge with logging (for the Zhiyun tool).

Usage: python com_spy.py VIRT_PORT REAL_PORT [BAUD] [LOGFILE]
  e.g. python com_spy.py COM21 COM5 115200 spy.log
The Zhiyun tool opens the other end of the com0com pair (COM20).
Every chunk is logged as: time  dir(T>G tool->gimbal, G>T gimbal->tool)  hex
Baud changes made by the tool are not propagated: set BAUD to what the tool uses.
"""
import sys, time, threading, serial

virt, real = sys.argv[1], sys.argv[2]
baud = int(sys.argv[3]) if len(sys.argv) > 3 else 115200
logf = open(sys.argv[4] if len(sys.argv) > 4 else 'spy.log', 'a', buffering=1)
a = serial.Serial(virt, baud, timeout=0.01)
b = serial.Serial(real, baud, timeout=0.01)
t0 = time.time()
lock = threading.Lock()

def log(tag, txt):
    with lock:
        logf.write('%10.4f %s %s\n' % (time.time() - t0, tag, txt))

rlock = threading.Lock()

def reopen_real():
    global b
    if not rlock.acquire(blocking=False):
        time.sleep(1); return          # other thread is already reopening
    try:
        _reopen()
    finally:
        rlock.release()

def _reopen():
    global b
    try: b.close()
    except Exception: pass
    while True:
        try:
            b = serial.Serial(real, baud, timeout=0.01); log('---', 'real port reopened'); return
        except Exception:
            time.sleep(1)

def pump(get_src, get_dst, tag):
    while True:
        try:
            d = get_src().read(4096)
            if d:
                get_dst().write(d)
                log(tag, d.hex(' '))
        except serial.SerialException as e:
            log('---', 'error %s: %s' % (tag, e))
            reopen_real()

logf.write('# start %s %s<->%s %d\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), virt, real, baud))
threading.Thread(target=pump, args=(lambda: a, lambda: b, 'T>G'), daemon=True).start()
pump(lambda: b, lambda: a, 'G>T')
