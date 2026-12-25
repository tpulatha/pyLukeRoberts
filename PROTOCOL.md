# Luke Roberts BLE protocol reference

Condensed from the vendor's "Lamp Control API" v1.6 (2021-05-18), plus behaviour observed on real lamps.
Statements marked *observed* are not in the vendor document. Unless noted otherwise they were measured on 2026-12-25 on one lamp: LRF01D, software 1.3.1, firmware 0300, hardware 6.
The "Library" column and notes say how `pylukeroberts` uses each item.

All numbers are hex unless stated. Multi-byte values are big endian.

## Device behaviour

- Bluetooth LE 4.0 or later. One central connection at a time.
- The vendor document says the lamp ends a connection after 8 s of inactivity (firmware 1.1.1+). *Observed:* it drops the connection 6.0 s after the last command, and reads do not count as activity (dropped after 6.2 s with a read every second). The library disconnects itself after 4 s idle.
- The Luke Roberts phone app holds connections to all lamps in range while it is in the foreground, which blocks every other central. Conversely, a third-party connection makes the lamp show as "Offline" in the app, so connections should be short.
- If a security code is set in the app (firmware 1.1.0+), the lamp still accepts connections but answers every API command with status `FC`.
- A scene is a full LED configuration created in the app, identified by a one-byte id. Id `00` is the fixed Off scene. Ids can be reused after a scene is deleted.
- Hardware: the uplight (indirect) has 16 RGB+white segments; the downlight (direct) has 84 white spots, 2700 to 4000 K.

## GATT

| UUID | Name in `const.py` | Use |
|---|---|---|
| `44092840-0567-11e6-b862-0002a5d5c51b` | `SERVICE_UUID` | Control service; also advertised, so it is the discovery filter |
| `44092842-…` | `CHARACTERISTIC_UUID` | External API endpoint: write commands, receive responses as indications |
| `44092844-…` | `CURRENTSCENE_UUID` | Selected scene, one byte |
| `44092847-…` | `STATUS_UUID` | *Observed:* brightness, color temperature and on flag, see [Lamp status](#lamp-status-observed) |
| `44092848-…` | `UNKNOWNTWO_UUID` | Unused; orientation, according to the app analysis below |
| `0000180a-0000-1000-8000-00805f9b34fb` | `MANUFACTURER_NAME_UUID`, `MODEL_NUMBER_UUID`, `SERIAL_NUMBER_UUID`, `HARDWARE_REVISION_UUID`, `FIRMWARE_REVISION_UUID`, `SOFTWARE_REVISION_UUID` | Standard Device Information Service (characteristics `2A29`, `2A24`, `2A25`, `2A27`, `2A26`, `2A28`), read-only UTF-8 strings. The library reads whichever of them the lamp exposes with `read_device_info()` |

`CURRENTSCENE_UUID`: the vendor document only describes *writing* one byte to select a scene, and marks that as deprecated in favour of opcode `05`.
*Observed:* reading it returns the id of the active scene. The library relies on it.
*Observed:* with notifications enabled, the lamp pushes the new scene id while connected. The library does not use this, because it would need a permanent connection.

*Observed:* advertisements carry no state, so the lamp can only be polled.

### Characteristics that must never be written

According to `docs/app-2.4.0-findings.md` in `3DJupp/lukeroberts-homeassistant`, the vendor app also uses the following characteristics. They are listed only so that nobody writes to them by accident.

| UUID | Purpose |
|---|---|
| `…41` | Settings |
| `…43` | Scene records |
| `…45` | Live preview |
| `…46` | Security code |
| `…47` | Status (reading is fine) |
| `…48` | Orientation |
| `8e400001-…` | Firmware update |

## Lamp status (*observed*)

Eight bytes, **little endian**, unlike the command API:

| Bytes | Meaning |
|---|---|
| 0..3 | Constant `88 F4 18 71`, meaning unknown. The same bytes were seen on an LRF01A with software 1.2.2, so they are not an identifier |
| 4..5 | Color temperature of the downlight in Kelvin |
| 6 | Brightness of the whole lamp in percent |
| 7 | On flag, `00` or `01`. Also `01` when only one part is lit on scene 0 |

Example: `88 F4 18 71 E4 0C 2A 01` is 3300 K, 42 %, on.

There are two ways to get them:

- Ping V6 or V7 answers with `00` followed by these bytes. The library polls with V7, because every API command also detects a security code. If the lamp answers `87`, the library uses a normal ping and reads the characteristic, and remembers that for the instance.
- Reading `STATUS_UUID`.

Values are final right after a command; the lamp does not fade.
The color of the uplight and changes to a single part while a scene is on are not visible.
While only one part is lit on scene 0, the percentage is an estimate (blue uplight at full: 49 %).

The status can be invalid: `FF FF FF FF 00 FF FF FF` was seen once, before any command and after a scene had been edited in the app. It was valid again after the next scene selection.
The library treats a percentage above 100, an on flag other than 0 or 1 and short data as "unknown".

## Command framing

```
A0 VV OP [params...]
```

`A0` is the fixed prefix, `VV` the API version the opcode belongs to, `OP` the opcode.
The response arrives as one indication on the same characteristic, with the status code in byte 0.

| Status | Meaning | Exception |
|---|---|---|
| `00` | Success | none |
| `81` | Invalid parameters | `LukeRobertsInvalidParametersError` |
| `84` | Invalid id | `LukeRobertsInvalidIdError` |
| `87` | Invalid version | `LukeRobertsInvalidVersionError` |
| `88` | Filtered duplicate | `LukeRobertsDuplicateError` |
| `BC` | Bad command | `LukeRobertsBadCommandError` |
| `FC` | Forbidden (security code set) | `LukeRobertsForbiddenError` |

The library does not depend on the status indication for plain commands: the GATT write is already acknowledged, so if no indication arrives within 2 s it logs a warning once and assumes success.

## Commands

| Command | V | OP | Parameters | Response | Firmware | Library method |
|---|---|---|---|---|---|---|
| Ping | 01 | 00 | none | `00` | 1.0.6 | `ping()` fallback |
| Ping | 02 | 00 | none | `00 VV` | 1.0.7 | `ping()` |
| Ping (*observed*) | 06, 07 | 00 | none | `00` + 8 status bytes | 1.3.1 | V7: `update()` and the read-back after commands |
| Query Scene | 01 | 01 | `II` scene id | see below | 1.0.6 | `update_scenes()`, `update()` |
| Immediate Light | 01 | 02 | `XX DD DD` + sub-packets | `00` | 1.0.6 | `set_immediate_light()`, `set_hue()`, `set_downlight()` |
| Brightness | 01 | 03 | `PP` percent 0..100 | `00` | 1.0.7 | `set_brightness()`, `activate()` |
| Color Temperature | 01 | 04 | `KK KK` Kelvin | `00` | 1.0.7 | `set_color_temperature()`, `activate()` |
| Select Scene | 02 | 05 | `II` scene id | `00` | 1.0.7 | `select_scene()`, `switch_on()`, `switch_off()`, `activate()` |
| Next Scene by Brightness | 02 | 06 | `DD` signed, 1 or -1 | `00` | 1.0.7 | `next_scene_by_brightness()` |
| Adjust Color Temperature | 02 | 07 | `KK KK` signed Kelvin delta | `00` | 1.0.7 | `adjust_color_temperature()` |
| Relative Brightness | 02 | 08 | `PP` signed percent | `00` | 1.0.7 | `set_relative_brightness()` |

Opcodes above `08` are undocumented. **Never try them:** one could set a security code or start a firmware update.

### Command sequences (*observed*)

| Topic | Measured |
|---|---|
| Off, scene, brightness, sent back to back | Right in 61 of 61 |
| The same with a pause or a read in between | Wrong in 5 of 47: the lamp ends in the default scene |
| Lamp already on, scene, brightness | Right in 33 of 33 |
| Immediate Light less than about 0.3 s after Off | Confirmed with `00` but dropped. After 0.5 s: worked in 21 of 21 |

`activate()` therefore sends scene, brightness and color temperature without anything in between, reads the state back, and repeats the sequence once if it differs. `set_immediate_light()` waits until 0.5 s after Off.

### 00 Ping

`A0 02 00` returns `00 VV`, where `VV` is the highest API version the lamp supports.
The library sends V2 first and retries with `A0 01 00` if the lamp answers `87`, returning 1 in that case.
Ping is also the cheapest way to detect a security code (`FC`).

*Observed:* the lamp reports API version 8. Ping V6 and V7 answer with the [status bytes](#lamp-status-observed); ping V8 is refused with `87`.

### 01 Query Scene

Request `A0 01 01 II`. Response:

```
00 01 NN XX XX XX ...
│  │  │  └ scene name, UTF-8, up to 20 bytes, not null terminated
│  │  └ id of the next scene, FF = end of list
│  └ response version
└ status
```

To read the whole list, query id `00`, then keep querying `NN` until it is `FF`. The order matches the app.
An unknown id returns `84` with no payload.

The default ATT MTU of 23 leaves 20 bytes per indication, 3 of which are the header, so names longer than 17 bytes are cut off unless a larger MTU is negotiated.
*Observed:* an MTU of 181 on macOS, enough for every name.
The library does not negotiate; it decodes with `errors="replace"`, strips trailing NULs defensively (vendor document versions before 1.6 described the name as null terminated), and aborts if the chain loops.

### 02 Immediate Light

Changes the current scene temporarily. Lost on power-down and on scene change.

```
A0 01 02 XX DD DD [SS HH HH BB] [KK KK BB]
         │  │      │             └ downlight packet, present if XX bit 1 is set
         │  │      └ uplight packet, present if XX bit 0 is set
         │  └ duration in ms, 0000 = until the scene changes
         └ content flags: 01 uplight, 02 downlight, 03 both (uplight first)
```

| Field | Range | Meaning |
|---|---|---|
| `SS` | 00..FF | Uplight saturation. The library rejects a color with `00` |
| `HH HH` | 0000..FFFF | Uplight hue, full circle. If `SS` is 00 this field is instead a Kelvin value 2700..4000 for white uplight |
| `KK KK` | 2700..4000 decimal | Downlight color temperature |
| `BB` | 00..FF | Brightness of that part; 00 turns it off |

With a duration above zero the scene reverts on its own after that time.
*Observed:* it reverts to the plain scene, so brightness and color changes made before the timed command are lost too.
*Observed:* on a lamp that is off, only the addressed part lights up. The current scene stays 0 and the on flag becomes 1; Off works again.
The library converts hue as `int(degrees / 360 * 65535)`.
White uplight is sent with `Uplight.white(kelvin, brightness)` or `set_uplight_white(kelvin, percent)`, which write saturation `00` and the Kelvin value in the hue field.

Examples:

| Call | Bytes |
|---|---|
| `set_hue(139, 100, 4)` | `A0 01 02 01 00 00 FF 62 D7 0A` |
| `set_downlight(3000, 50)` | `A0 01 02 02 00 00 0B B8 7F` |
| `set_immediate_light(uplight=Uplight.white(3000, 255))` | `A0 01 02 01 00 00 00 0B B8 FF` |

### 03 Brightness

`A0 01 03 PP` with `PP` as a plain percentage 0..100 (not scaled to 255).
The change is reverted by the next scene selection. *Observed:* that includes selecting the active scene again, which reverts all brightness and color changes.

*Observed:*

- `PP` is an absolute percentage for the whole lamp. Every scene has its own value (7 to 100 % on the test lamp), and this command can raise it as well as lower it.
- It dims both parts, including an uplight that was set to a bright color before. An uplight set after dimming comes on bright while the downlight stays dim.
- On a lamp that is off, the default scene comes on dimmed (5 of 5).
- After `00` the lamp stays lit at its dimmest, and the status reports 1 % and on (tested on one lamp). The library accepts that as success. Use scene 0 to switch the lamp off.
- **100 is not safe.** After dimming to 15 %, sending 100 switched the downlight off (6 of 6, tested on one scene). The status still said 100 % and on, and a color temperature command did not bring it back. 99 and 50 worked (one round each). A scene whose own value is 100 % is fine. The library sends 99 instead (`MAX_SAFE_BRIGHTNESS`).

`set_brightness(50)` sends `A0 01 03 32`.

### 04 Color Temperature

`A0 01 04 KK KK`. Sets the color temperature of the current scene, clamped by the lamp to 2700..4000 K, reverted on scene change.
*Observed:* it changes the downlight and a white uplight; a colored uplight stays colored.
`set_color_temperature(3000)` sends `A0 01 04 0B B8`. The library rejects out-of-range values before sending.

### 05 Select Scene

`A0 02 05 II`. `00` is Off. `FF` selects the default scene, the one shown at power-up. The library reads `CURRENTSCENE_UUID` afterwards, which also tells which id that was.
An unknown id returns `84`.

### 06 Next Scene by Brightness

`A0 02 06 DD`: `01` selects the next brighter scene, `FF` (-1) the next dimmer one. The library reads the state back afterwards.
*Observed:* it follows the order of the scene list in the app, not the brightness, and stops at both ends. From Off, `01` selects the first scene.

### 07 Adjust Color Temperature

`A0 02 07 KK KK` with a signed 16-bit Kelvin delta. The lamp clamps the result to 2700..4000 K without reporting an error.

### 08 Relative Brightness

`A0 02 08 PP` with `PP` as signed 8-bit percent. The current brightness factor is changed by `PP / 100` and clamped to 0..1.
Unlike `03`, this builds on brightness set by earlier `03` and `08` commands.
The result can reach 100 %, which is not safe after dimming (see `03`).
`set_relative_brightness(-10)` sends `A0 02 08 F6`.

## Deduplication (not implemented in the library)

The lamp keeps a buffer of the last 5 deduplication ids to avoid executing non-idempotent commands twice.
To use it, set bit 7 of the opcode and insert a 16-bit id between opcode and parameters, for example `A0 02 85 II II FF` for "select default scene".
A repeated id is answered with status `88`.
