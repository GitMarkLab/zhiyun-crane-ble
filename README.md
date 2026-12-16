# zhiyun-crane-ble: control the original Zhiyun Crane gimbal over Bluetooth LE

The **original Zhiyun Crane** (2016, 3-axis handheld gimbal, engraving "Crane …") is no longer
supported by Zhiyun's current app. This project controls it **directly over BLE from Linux**:
no app, no account.

- `crane.py`: command-line tool (read registers, joystick, mode, raw frames)
- `crane_web.py`: web dashboard (motors on/off, modes, three joystick sliders, live angles and battery,
  "go to 0°" per axis and for all axes, optional object follow with a phone camera)
- `phonecam.py`: Android phone camera image on Linux via scrcpy (used by the follow feature)
- `docs/PROTOCOL.md`: the BLE protocol (frames, registers, commands)
- `tools/`: what was used to recover it (btsnoop parser, USB serial spy/tester)

> Independent, unofficial work for interoperability with hardware you own.
> "Zhiyun" and "Crane" are trademarks of their owners; this project is not affiliated with them.
> No app binaries, firmware files or raw Bluetooth captures are distributed here.

## Which app worked (for capturing the protocol)

Tested on an Android phone (Galaxy A40, Android 11):

| App | Version | Result with the original Crane |
|---|---|---|
| **Zhiyun Assistant** (智云掌上助手, package `com.zhiyun.gimbal`) | **1.64** | **works**: connects over BLE, joystick, modes, motor on/off, restore |
| ZY Play | 2.13.7 | does not find the gimbal |
| ZY Play | 2.10.5 | does not find the gimbal |
| ZY Play | 2.8.3 | does not find the gimbal |

The phone's own Bluetooth scan does see it (name `Crane` + 4 digits). Zhiyun's download page
still lists ZY Play for the Crane, but only the old **Zhiyun Assistant** talks to this model.
Get the APK yourself from an APK archive; it is not included here.

To capture: enable *Bluetooth HCI snoop log* in the Android developer options, use the app,
then `adb bugreport br.zip` and take `FS/data/log/bt/btsnoop_hci.log` from the zip.
`tools/parse_crane.py btsnoop_hci.log` prints the gimbal writes/notifications with timestamps.
Do one app action at a time and note the clock time; that makes each command easy to find.

## Install and start the web interface

**What goes where:** the four files must sit together in **one folder** (any folder, e.g.
`~/crane/`), because `crane_web.py` imports `crane.py` and loads `crane_page.html` from its own folder:

```
~/crane/
├── crane.py          # BLE layer (required)
├── crane_web.py      # web server (required)
├── crane_page.html   # the page (required)
├── crane_pad.py      # optional: gamepad
└── phonecam.py       # optional: phone camera for the "Follow" tab
```

The simplest way is to clone the repo and run it from there:

```bash
git clone https://github.com/<you>/zhiyun-crane-ble.git ~/crane
cd ~/crane
```

**Requirements** (Linux with a Bluetooth LE adapter, tested on Ubuntu 22.04 / Jetson):

```bash
sudo apt install bluez python3-dbus python3-gi     # BlueZ + Python D-Bus/GLib bindings
# optional, only for the "Follow" tab:
sudo apt install python3-numpy python3-opencv scrcpy adb
```

No root is needed at runtime; the user only has to be allowed to use Bluetooth via BlueZ
(normal desktop users are).

**Start:**

1. Switch the gimbal on. Disconnect it from the phone app (only one BLE connection at a time).
2. Run the server from the folder:
   ```bash
   cd ~/crane
   python3 crane_web.py 8110          # port is optional, default 8110
   ```
   To keep it running after logout: `nohup python3 crane_web.py 8110 > crane_web.log 2>&1 &`
3. Open `http://localhost:8110/` (or `http://<ip-of-the-linux-machine>:8110/` from a phone/PC in the
   same network). Press **Scan**, then **verbinden** next to the `Crane…` entry. The status line
   shows mode, motors, battery and the three angles once it is connected.
4. Optional gamepad, in a second terminal (needs the dashboard running):
   ```bash
   python3 crane_pad.py               # reads /dev/input/js0, sends to http://127.0.0.1:8110
   ```

Stop with Ctrl+C (or `kill` the process). The page has no login: run it only in a network you trust.

## Quick start

Linux with **BlueZ** and the Python `dbus`/`PyGObject` bindings.
Power the gimbal on (it must not be connected to the phone app at the same time).

```bash
bluetoothctl --timeout 8 scan le          # look for "Crane…", BlueZ then knows it
export CRANE_MAC=AA:BB:CC:DD:EE:FF        # optional, otherwise the first "Crane…" device is used

python3 crane.py read 06                  # battery voltage in 10 mV
python3 crane.py mode 1 joy 0.3 0 2       # follow mode, pan right at 30 % for 2 s
python3 crane.py angles 3                 # pan / roll / tilt angles for 3 s

python3 crane_web.py 8110                 # dashboard on http://<host>:8110/
```

What each mode lets the joystick move (original Crane, firmware 1.60):

| Mode (reg 0x27) | Joystick axis 1 | axis 2 | axis 3 |
|---|---|---|---|
| 0 | pan | – | – |
| 1 (follow) | pan | – | tilt |
| 2 ("full") | – | roll | – |

All three at once is not possible: the firmware holds the locked axes. Set roll in mode 2,
then pan/tilt in mode 1; roll stays where it is.

## Dashboard

- **Run / Stop**: motors on/off (`81 07 0001 / 0000`). Hold the camera before Stop.
- **Modes 0/1/2**, a speed slider, one slider per joystick axis (springs back to centre).
- **→ 0°** per axis and **all axes to 0°**: closed loop on the angle registers (roll first in mode 2,
  then pan and tilt in mode 1). Touching a slider cancels it.
- Deadman: when the browser stops sending, all axes go back to centre after 0.4 s.
- **Object follow** (optional): phone camera via `phonecam.py`, detection through an HTTP detector
  (`POST /detect {"jpg": base64, "names": [...]}` → boxes, here a local YOLOE service on port 8105;
  adapt `detect()` to your own). Pan/tilt follow the target's offset from the image centre in mode 1,
  with dead zone and speed limit; buttons to rotate the image and to reverse pan/tilt.
  Not yet tested with the phone mounted on the gimbal.
- **Go to angle**: target fields for pan/tilt/roll and four stored positions (P1-P4, kept in the
  browser). Also scriptable: `GET /cmd?c=goto:PAN,TILT,ROLL` in degrees, an empty field leaves that axis
  alone. Closed loop on the angle registers with delay compensation (the angle is predicted ~0.35 s ahead
  from its measured speed, because BLE + gimbal smoothing lag): targets reached in 4-7 s within ~0.5°.

- The page (`crane_page.html`, served by `crane_web.py`) has tabs:
  - **Blocks**: "go to angle", "move axis at speed for N s", "wait", "mode", "all to 0°" in a list,
    reordered by drag and drop, repeated N times.
  - **Flow**: the same steps as nodes on a canvas, wired in order from left to right (LabVIEW style).
  - **Python**: a text editor with a palette of functions (tap or drag them in):
    `goto(pan=, tilt=, roll=)`, `move("pan"|"tilt"|"roll", speed_percent, seconds)`, `wait(s)`,
    `mode(0|1|2)`, `home()`, `angle("pan")`, `print()`, plus `for`/`while`/`if` and `range`.
    The code runs on the server in a small sandbox: the AST is checked against a whitelist (no
    imports, no attribute access, no names starting with `_`) and only these functions are
    available. Blocks and flows can be exported to Python with one button.
  Blocks, flows and the Python text are stored in the browser (localStorage).
- **Scan / connect / disconnect**: 5 s LE scan (Crane devices first), connect to any listed address,
  and "disconnect" to leave the gimbal free for the phone app.

### Screenshots

| Control | Blocks |
|---|---|
| ![Control tab](docs/img/tab_control.jpg) | ![Blocks tab](docs/img/tab_blocks.jpg) |
| **Flow** | **Python** |
| ![Flow tab](docs/img/tab_flow.jpg) | ![Python tab](docs/img/tab_python.jpg) |

Scan and connect (address masked):

![Scan / connect](docs/img/connect.jpg)

## Gamepad

`crane_pad.py` reads a Linux joystick (`/dev/input/js0`, tested with an Xbox 360 pad) and drives the
gimbal through the running dashboard: left stick forward/back = pan, left/right = tilt, full speed by
default and RB held = slow; A / X / Y = mode 1 / 0 / 2 (roll on the stick in mode 2), B = all axes to 0°.
Unplugging the pad stops the gimbal; the script waits for it to come back.

## Notes from testing

- Pan via the joystick was much slower than tilt (about 9 °/s vs. more than 50 °/s), even with the
  control rate at its maximum. Cause unknown.
- The BLE link dropped every few seconds (link supervision timeout) with the gimbal 1 m from a cheap
  USB Bluetooth adapter, and was stable with the gimbal right next to it: use a good adapter or a USB
  extension cable.

## Prior work

[frifox/zhiyun](https://github.com/frifox/zhiyun) documented the same frame format for the
**Crane Plus** (captured from ZY Play on iOS): joystick registers, mode register, motors on/off,
camera control (`C1 20`) and selfie rotate (`C1 21`). This project confirms that for the original
Crane and adds the angle and battery registers, the per-mode axis map, the Zhiyun Assistant
Run/Stop commands, the paired joystick writes, and the USB side.

## USB side (for reference)

The gimbal also has a CP2102 USB serial port (115200). The Zhiyun Gimbal Tools v1.52 only does
firmware updates for this model; frames and findings are in `docs/PROTOCOL.md`.
**Do not scan commands blindly on USB**: `0x78` / `0x19` make the gimbal go silent until power-cycled.
The BLE OTA service `FEE8` is for firmware updates: never write to it.

## License

MIT, see [LICENSE](LICENSE).
