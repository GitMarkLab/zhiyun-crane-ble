# Zhiyun Crane (original) protocol notes

Gimbal: original Zhiyun Crane, boards MZ HW0510 FW1.10, MY HW0520 FW1.20, MX HW0530 FW1.60
(1.60 is the last firmware Zhiyun published for it, 2021-02-19).

## BLE

- Name `Crane` + 4 digits, Quintic BLE module, no pairing.
- Service `FEE9` (Quintic UART):
  - write `d44bc439-abfd-45a2-b575-925416129600` (write without response)
  - notify `d44bc439-abfd-45a2-b575-925416129601` (replies), `…129610` (status `c0 20 00 xx`)
- Service `FEE8` = Quintic OTA (firmware update). **Never write to it.**

### Frame

7 bytes:

```
06  CMD  REG  VAL_HI  VAL_LO  CRC_HI  CRC_LO
```

CRC16, polynomial 0x1021, init 0 (XMODEM), big-endian, over the first 5 bytes.
The gimbal echoes write commands; read replies carry the value.

| CMD | meaning |
|---|---|
| `01` | read register (reply `06 01 REG VAL`) |
| `10` | write joystick register |
| `81` | set register (mode, motors) |
| `C1` | special command |

### Joystick

Registers `01`, `02`, `03`: centre `0x0800`, range `0x0000…0x0FFF`; the distance from centre is the speed.

- Send it as a **stream**: the Zhiyun Assistant sends every ~50 ms, alternating the pairs
  `01+02` and `02+03`, **both frames in one 14-byte write**. Single frames written back to back
  get lost, and a one-off write barely moves the gimbal.
- Which register moves which axis depends on the mode (see below).
- Positive values: axis 1 increases the pan angle, axis 3 increases the tilt angle,
  axis 2 makes the roll angle more negative.

### Registers / commands

| Frame | meaning |
|---|---|
| `06 81 27 00 0N` | mode: 0 = pan only, 1 = follow (pan + tilt), 2 = "full" (roll only), 3 = all locked (from frifox) |
| `06 81 07 00 01` / `00 00` | motors on / off (register 07 follows immediately) |
| `06 C1 03 AA 55` / `06 C1 04 55 AA` | Zhiyun Assistant "Run" / "Stop". Stop works; Run after Stop was ignored in our tests, so use `81 07` |
| `06 C1 21 00 01` / `00 00` | selfie (turn 180°) / back ("Restore" button in the app) |
| `06 C1 20 00 xx` | camera control via cable (frifox: 36 record, 3D photo, 07/08 zoom, 27 stop zoom); untested here |

Read-only registers (read with `06 01 REG 00 00`):

| Reg | meaning |
|---|---|
| `22` | pan angle, signed 16 bit, 1/100 ° |
| `24` | tilt angle, same |
| `23` | roll angle, same (only changes in mode 2) |
| `27` | mode |
| `07` | motors on (1) / off (0) |
| `06` | battery voltage in 10 mV (~6.9-7.0 V at rest; the app showed 21 % at 6.9 V; drops to 5.1-6.4 V under motor load) |
| `02` | `0x0500` (version?) |
| `04` | `0x00A0` |

### Settings registers (Zhiyun Assistant "Settings" page)

Captured from the app, then verified by writing distinct values from Linux and reading them back in the app.
Write with `06 81 REG VAL`; the app sends `06 C1 05 A1 51` afterwards, which is most likely "save". Values written without it
are live but (presumably) lost at power-off. Axis order for each triple: pitch (tilt), roll, pan.

| Reg | setting | unit / range |
|---|---|---|
| `5B` `5C` `5D` | control dead zone | 1/100 ° (default 200 / 500 / 500 = 2.0 / 5.0 / 5.0°) |
| `5E` `5F` `60` | following rate | 1/100 °/s, max 12000 = 120 °/s (higher values are ignored) |
| `61` `62` `63` | degree of smoothness | plain number (default 100) |
| `64` `65` `66` | control rate (joystick speed) | 1/100 °/s, max 10000 = 100 °/s (higher values are ignored) |
| `67` | 0 (probably the joystick reverse switches) | not tested |
| `68` | 2 (probably camera manufacturer, app showed "Sony") | not tested |
| `69` | electric motor intensity | 2 = "Strong" (seen when the app changed it from 1 to 2; probably 0 weak, 1 medium) |

The gimbal has no "go to angle" command that we know of: only speed via the joystick registers.
`crane_web.py` closes the loop itself on the angle registers (see README).

## USB (CP2102, 115200 8N1)

Seen between Zhiyun Gimbal Tools v1.52 and the gimbal (with `tools/com_spy.py` on a com0com pair):

- **New frames:** `24 3C` ("$<", tool→gimbal) / `24 3E` ("$>", reply), length u16 LE, payload,
  CRC16-XMODEM over the payload, LE.
  - `11 00` = device info → `11 00 4d 5a 00 00 00 04 38 00 02 00 00 05 10 05 6e 00 74 8a c2 77` ("MZ")
  - `18 10 XX YY 00 00 00` = register read, polled every 200 ms; on this model it only echoes `18 04 XX YY`
  - `78 18 15` and `19 00`: sent by the tool ~4 s after opening the port; **afterwards the gimbal is silent**
- **Old frames:** `01 C0 xx xx xx` + CRC16-XMODEM BE, only right after power-on/USB connect (probably the bootloader).
- Firmware `.ptz` files are encrypted (entropy 8.0, header `PTZ 01 10 c0 01`).
- Settings and calibration needed the old tool v1.2.2, which is no longer available; BLE is the practical way.
