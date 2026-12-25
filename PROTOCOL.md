# Luke Roberts BLE protocol reference

Condensed from the vendor's "Lamp Control API" v1.6 (2021-05-18), plus behaviour observed on real lamps.
Sections marked *observed* are not in the vendor document.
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
| `44092847-…`, `44092848-…` | `UNKNOWNONE_UUID`, `UNKNOWNTWO_UUID` | Unknown, unused |
| `0000180a-0000-1000-8000-00805f9b34fb` | `MANUFACTURER_NAME_UUID`, `MODEL_NUMBER_UUID`, `SERIAL_NUMBER_UUID`, `HARDWARE_REVISION_UUID`, `FIRMWARE_REVISION_UUID`, `SOFTWARE_REVISION_UUID` | Standard Device Information Service (characteristics `2A29`, `2A24`, `2A25`, `2A27`, `2A26`, `2A28`), read-only UTF-8 strings. The library reads whichever of them the lamp exposes with `read_device_info()` |

`CURRENTSCENE_UUID`: the vendor document only describes *writing* one byte to select a scene, and marks that as deprecated in favour of opcode `05`.
*Observed:* reading it returns the id of the active scene. This is the only way to learn the lamp's state, and the library relies on it.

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
| Query Scene | 01 | 01 | `II` scene id | see below | 1.0.6 | `update_scenes()`, `update()` |
| Immediate Light | 01 | 02 | `XX DD DD` + sub-packets | `00` | 1.0.6 | `set_immediate_light()`, `set_hue()`, `set_downlight()` |
| Brightness | 01 | 03 | `PP` percent 0..100 | `00` | 1.0.7 | `set_brightness()` |
| Color Temperature | 01 | 04 | `KK KK` Kelvin | `00` | 1.0.7 | `set_color_temperature()` |
| Select Scene | 02 | 05 | `II` scene id | `00` | 1.0.7 | `select_scene()`, `switch_on()`, `switch_off()` |
| Next Scene by Brightness | 02 | 06 | `DD` signed, 1 or -1 | `00` | 1.0.7 | `next_scene_by_brightness()` |
| Adjust Color Temperature | 02 | 07 | `KK KK` signed Kelvin delta | `00` | 1.0.7 | `adjust_color_temperature()` |
| Relative Brightness | 02 | 08 | `PP` signed percent | `00` | 1.0.7 | `set_relative_brightness()` |

### 00 Ping

`A0 02 00` returns `00 VV`, where `VV` is the highest API version the lamp supports.
The library sends V2 first and retries with `A0 01 00` if the lamp answers `87`, returning 1 in that case.
Ping is also the cheapest way to detect a security code (`FC`).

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
| `SS` | 00..FF | Uplight saturation |
| `HH HH` | 0000..FFFF | Uplight hue, full circle. If `SS` is 00 this field is instead a Kelvin value 2700..4000 for white uplight |
| `KK KK` | 2700..4000 decimal | Downlight color temperature |
| `BB` | 00..FF | Brightness of that part; 00 turns it off |

With a duration above zero the scene reverts on its own after that time.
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
Scales the whole current scene down; the change is reverted when a different scene is selected.
`set_brightness(50)` sends `A0 01 03 32`.

### 04 Color Temperature

`A0 01 04 KK KK`. Sets the downlight color temperature of the current scene, clamped by the lamp to 2700..4000 K, reverted on scene change.
`set_color_temperature(3000)` sends `A0 01 04 0B B8`. The library rejects out-of-range values before sending.

### 05 Select Scene

`A0 02 05 II`. `00` is Off. `FF` selects the default scene, the one shown at power-up; the library then reads `CURRENTSCENE_UUID` to learn which id that was.
An unknown id returns `84`.

### 06 Next Scene by Brightness

`A0 02 06 DD`: `01` selects the next brighter scene, `FF` (-1) the next dimmer one. The library reads the current scene back afterwards.

### 07 Adjust Color Temperature

`A0 02 07 KK KK` with a signed 16-bit Kelvin delta. The lamp clamps the result to 2700..4000 K without reporting an error.

### 08 Relative Brightness

`A0 02 08 PP` with `PP` as signed 8-bit percent. The current brightness factor is changed by `PP / 100` and clamped to 0..1.
Unlike `03`, this builds on brightness set by earlier `03` and `08` commands.
`set_relative_brightness(-10)` sends `A0 02 08 F6`.

## Deduplication (not implemented in the library)

The lamp keeps a buffer of the last 5 deduplication ids to avoid executing non-idempotent commands twice.
To use it, set bit 7 of the opcode and insert a 16-bit id between opcode and parameters, for example `A0 02 85 II II FF` for "select default scene".
A repeated id is answered with status `88`.
