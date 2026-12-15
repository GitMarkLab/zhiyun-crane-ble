#!/usr/bin/env python3
"""phonecam.py - phone camera image on the Jetson via scrcpy screen mirroring (USB/adb).

Usage: python3 phonecam.py [OUT.jpg]     test: grab one frame after 3 s and save it

The Galaxy A40 runs Android 11, and scrcpy's direct camera source needs Android 12, so
the phone's camera app is opened and the screen is mirrored instead (raw H.264 over an adb
tunnel, decoded with OpenCV/FFmpeg through a FIFO). Black UI bars are cropped away by
preview_box().
Needs: adb (env ADB), scrcpy-server-v5.1 from the official scrcpy release (env SCRCPY_SERVER,
sha256 7adb82c9634e015df3b34d7eef44a2a0fde4cd2a5d302a886e438e47f15c1739).
"""
import os, sys, time, socket, subprocess, threading, tempfile
import numpy as np
import cv2

ADB = os.environ.get("ADB", "adb")
JAR = os.path.expanduser(os.environ.get("SCRCPY_SERVER", "~/tools/scrcpy/scrcpy-server-v5.1"))
PORT = 27183


class PhoneCam:
    def __init__(self, max_size=960, fps=30, open_camera_app=True):
        self.frame = None; self.t = 0.0; self.running = True; self.rx = 0
        self.max_size, self.fps = max_size, fps
        self.box = None; self._box_t = 0
        if open_camera_app:
            subprocess.run([ADB, "shell", "input", "keyevent", "KEYCODE_WAKEUP"], capture_output=True)
            subprocess.run([ADB, "shell", "am", "start", "-a", "android.media.action.STILL_IMAGE_CAMERA"],
                           capture_output=True)
            time.sleep(1.5)
        threading.Thread(target=self._run, daemon=True).start()

    def _start_server(self):
        subprocess.run([ADB, "push", JAR, "/data/local/tmp/scrcpy-server.jar"], capture_output=True, check=True)
        subprocess.run([ADB, "forward", "tcp:%d" % PORT, "localabstract:scrcpy"], capture_output=True, check=True)
        self.srv = subprocess.Popen([ADB, "shell", "CLASSPATH=/data/local/tmp/scrcpy-server.jar", "app_process", "/",
                                     "com.genymobile.scrcpy.Server", "5.1", "tunnel_forward=true",
                                     "video_source=display", "max_size=%d" % self.max_size, "max_fps=%d" % self.fps,
                                     "audio=false", "control=false", "raw_stream=true", "send_dummy_byte=true",
                                     "video_bit_rate=4000000",
                                     "video_codec_options=i-frame-interval=1"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(30):
            time.sleep(0.2)
            try:                                  # adb accepts at once even before the server listens:
                so = socket.create_connection(("127.0.0.1", PORT), timeout=5)
                if so.recv(1) == b"\x00":            # the server's dummy byte proves a real connection
                    so.settimeout(10); return so
                so.close()
            except OSError:
                pass
        raise RuntimeError("scrcpy server not reachable")

    def _run(self):
        while self.running:
            d = tempfile.mkdtemp(prefix="phonecam"); fifo = os.path.join(d, "v.h264"); os.mkfifo(fifo)
            try:
                s = self._start_server()

                def pump():
                    with open(fifo, "wb", buffering=0) as w:
                        while self.running:
                            x = s.recv(65536)
                            if not x:
                                break
                            self.rx += len(x); w.write(x)
                threading.Thread(target=pump, daemon=True).start()
                os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "f;h264|flags;low_delay|probesize;32768"
                cap = cv2.VideoCapture(fifo, cv2.CAP_FFMPEG)
                while self.running:
                    ok, f = cap.read()
                    if not ok:
                        break
                    self.frame, self.t = f, time.time()
            except Exception as e:
                print("phonecam:", e, flush=True)
            finally:
                try: self.srv.kill()
                except Exception: pass
                try: os.unlink(fifo); os.rmdir(d)
                except Exception: pass
            time.sleep(2)

    def preview_box(self, f):
        """Bounding box (x0, y0, x1, y1) of the camera preview: the area that is not black UI."""
        if time.time() - self._box_t > 2 or self.box is None:
            g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY)
            rows = np.where((g > 25).mean(axis=1) > 0.6)[0]; cols = np.where((g > 25).mean(axis=0) > 0.6)[0]
            if len(rows) > 20 and len(cols) > 20:
                self.box = (int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1)
            else:
                self.box = (0, 0, f.shape[1], f.shape[0])
            self._box_t = time.time()
        return self.box

    def stop(self):
        self.running = False
        try: self.srv.kill()
        except Exception: pass


if __name__ == "__main__":
    c = PhoneCam(); time.sleep(4)
    if c.frame is None:
        print("no frame"); c.stop(); sys.exit(1)
    print("frame", c.frame.shape, "preview", c.preview_box(c.frame))
    cv2.imwrite(sys.argv[1] if len(sys.argv) > 1 else "phonecam.jpg", c.frame); c.stop()
