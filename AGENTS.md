# pyLukeRoberts: guide for AI agents

Async Python library that controls Luke Roberts "Luvo" (Model F) lamps over Bluetooth Low Energy.
Published on PyPI as `pylukeroberts`. Its main consumer is the Home Assistant custom component in the sibling repo.

| Repo | Local path | GitHub | Role |
|---|---|---|---|
| Library (this one) | `../pyLukeRoberts` | `tpulatha/pyLukeRoberts` | BLE protocol, connection handling, typed errors |
| HA integration | `../pyLukeRoberts_hacs` | `tpulatha/pyLukeRoberts_hacs` | HACS custom component `luke_roberts`, depends on a pinned release of this library |

Read [PROTOCOL.md](PROTOCOL.md) before touching anything that builds or parses bytes.
It is the in-repo reference for the wire protocol; the vendor PDFs in `docs/` are gitignored and exist only on the maintainer's machine.

## Layout

```
src/pylukeroberts/
  __init__.py        public exports, __version__, deprecated LUVOLAMP alias
  const.py           UUIDs, opcodes, status codes, limits (no logic)
  exceptions.py      LukeRobertsError hierarchy, error_for_status()
  pylukeroberts.py   everything else: LuvoLamp, dataclasses, find_lamp, byte helpers
tests/test_pylukeroberts.py   one file, bleak fully mocked
examples/            runnable scripts that need a real lamp
PROTOCOL.md          wire protocol reference
CHANGELOG.md         per-release notes; add an entry for every user-visible change
```

## Commands

```bash
poetry install                                       # once; the dev group brings pytest, pytest-cov, ruff, mypy
poetry run pytest -q                                 # under a second, no Bluetooth needed
poetry run pytest -q --cov=pylukeroberts --cov-report=term-missing   # what CI runs
poetry run ruff check src tests examples
poetry run ruff format --check src tests examples
poetry run mypy                                      # strict, src/pylukeroberts only
poetry build
```

CI (`.github/workflows/ci.yml`) runs `ruff check`, `ruff format --check` (on src, tests and examples) and mypy on Python 3.14, and pytest with coverage on 3.10, 3.12 and 3.14.
The code must stay compatible with Python 3.10, so no `type` statements, no `asyncio.timeout`, and `asyncio.TimeoutError` instead of the builtin.

## Architecture of `LuvoLamp`

One instance per lamp. Public methods are coroutines that connect on demand.

**Connection lifecycle.**
`_connect_locked()` uses `bleak_retry_connector.establish_connection` with `BleakClientWithServiceCache`, then subscribes to indications on the API characteristic.
The connection stays open for `disconnect_delay` (default 4 s) after the last operation, because reconnecting per command is slow and the lamp itself drops the connection 6 s after the last command.
If the connection drops before the write of a command was acknowledged, `_exchange_locked()` reconnects and sends it once more.
`ble_device_callback` is asked for a fresh `BLEDevice` on every connect attempt, which is how Home Assistant picks the best adapter or proxy.

**Serialization.**
Every GATT interaction runs inside `async with self._operation():`, which takes `self._lock`, cancels the idle timer, and re-arms it on exit.
Only one command is ever in flight, and the idle timer can never fire mid-operation.
Methods suffixed `_locked` assume the lock is held; never call them outside `_operation()` and never call a public method from inside one (the lock is not reentrant).

**Request and response.**
`_write_and_wait()` writes with response, then waits for one indication through the `self._pending` future.
`_exchange_locked(command, require_response=...)` wraps that, maps transport errors, and checks the status byte.

- `require_response=True` (ping, scene query): the payload is needed, so a missing indication within 5 s is a `LukeRobertsConnectionError`.
- `require_response=False` (plain commands): the write was already acknowledged at the GATT level, so a missing status indication within 2 s is logged once per lamp and treated as success.

If the status of a plain command is missing, the connection is closed before the next exchange, so a late indication cannot be taken as the answer to another command.

`_command(*payload)` is the shortcut for a plain command that changes the light: it prepends `0xA0`, runs the exchange inside `_operation()` and reads the state back.

**Scene, brightness, color temperature.**
`activate(scene_id, brightness=, kelvin=)` is the only place that sends these three. `select_scene()`, `switch_on()`, `switch_off()`, `set_brightness()` and `set_color_temperature()` call it.
It sends the commands back to back (a pause or a read in between can make the lamp fall back to its default scene), reads the state back, repeats everything once if a value differs, and then raises `LukeRobertsError`.
It sends brightness 100 as 99 (`MAX_SAFE_BRIGHTNESS`), because 100 can switch the downlight off.
The lamp reports 1 % after brightness 0, which counts as success.
`set_immediate_light()` waits until 0.5 s after Off (`OFF_SETTLE_TIME`), because the lamp confirms but drops an earlier one.

**State.**
The lamp reports its scene list, the current scene id and eight status bytes: brightness of the whole lamp, color temperature of the downlight and an on flag.
The uplight color and the state of the single parts cannot be read, so the library does not track them.
`_read_state_locked()` reads the scene id and then the status through ping V7, or through a plain ping plus `STATUS_UUID` on lamps without V7. `update()` and every command that changes the light use it.
`is_on` is the on flag when known, otherwise `current_scene_id != 0`. It is also true when only a part is lit on scene 0.
`state` returns an immutable `LampState` snapshot (`is_on`, `current_scene_id`, `current_scene_name`, `scenes`, `brightness`, `kelvin`); `update()` refreshes and returns it. `brightness` and `kelvin` are `None` when the lamp does not report valid values.
`update_current_scene()` reads only the scene id and forgets the status if the scene changed.

**Errors.**
Everything raised to callers derives from `LukeRobertsError`:

- `LukeRobertsConnectionError`: any of `BleakError`, `OSError`, `EOFError`, `asyncio.TimeoutError` during connect, write or read. The connection is torn down first.
- `LukeRobertsResponseError` and its subclasses: non-zero status byte, mapped in `exceptions._STATUS_EXCEPTIONS`.
- Plain `LukeRobertsError`: malformed or looping scene list, empty response, or the lamp reports another state than requested after two attempts of `activate()`.
- `ValueError`: argument out of range. Validation happens before connecting, and the tests assert that no connection is made.

## Units, the usual source of bugs

| API | Unit passed by the caller | On the wire |
|---|---|---|
| `set_brightness(p)`, `activate(brightness=p)` | percent 0..100 | raw percent byte, 100 is sent as 99 |
| `set_relative_brightness(p)` | percent -100..100 | signed byte, two's complement |
| `set_hue(h, s, b)` | degrees 0..360, percent, percent | hue scaled to 0..65535, s and b scaled to 0..255 |
| `set_downlight(k, b)` | Kelvin, percent | Kelvin as uint16, b scaled to 0..255 |
| `set_uplight_white(k, b)` | Kelvin 2700..4000, percent | saturation `00`, Kelvin as uint16 in the hue field, b scaled to 0..255 |
| `Uplight(h, s, b)`, `Downlight(k, b)` | degrees or Kelvin, **raw 0..255** | as given |
| `Uplight.white(k, b)` | Kelvin 2700..4000, **raw 0..255** | saturation `00`, Kelvin as uint16, b as given |
| `set_color_temperature(k)`, `activate(kelvin=k)` | Kelvin 2700..4000 | uint16 |
| `adjust_color_temperature(d)` | Kelvin delta | int16 |

The convenience methods take percent; the dataclasses take raw wire values.
All multi-byte numbers in commands are big endian; the status bytes are little endian.
`Uplight` rejects saturation 0 without `kelvin`, because the lamp would read the hue as a color temperature.
`percent_as_byte` and `hue_to_bytes` truncate with `int()` rather than rounding; tests pin the resulting bytes.

## Testing pattern

`FakeLamp` in the test file simulates the device: `establish_connection` is patched to return a mock client whose `write_gatt_char` schedules an indication through the callback registered by `start_notify`.

- `fake.responses[command_bytes] = answer_bytes` sets a canned answer; the default answer is `b"\x00"`, and `None` means no indication at all.
- `fake.responder = fn` computes answers dynamically.
- `fake.latency` delays indications, used for the timer and serialization tests.
- `fake.written()` returns every command sent, for exact byte assertions.
- The fake executes scene, brightness and color temperature commands and answers ping V7 with matching status bytes. `fake.raw_status` overrides them; `fake.responses[PING_V7]` replaces the whole answer.
- `fake.log` lists writes and reads in order with their time.
- `scene_chain(fake, {id: (next_id, name_bytes)})` sets up a scene list.

New commands need a test asserting the exact bytes from PROTOCOL.md, plus one showing that invalid arguments do not connect.

## Adding a command

1. Add the opcode or constant to `const.py`.
2. Add the method to `LuvoLamp`, validating arguments first, then calling `_command(API_Vx, OPCODE, *params)`, which also reads the state back. Never try opcodes above `08` on a lamp. Use `_operation()` with `_exchange_locked(..., require_response=True)` only if the reply carries a payload.
3. Export any new public name in `__init__.py` (`__all__` is sorted).
4. Add tests, a CHANGELOG entry, and a README line if it is user-facing.
5. If the HA integration should use it, see "Contract with the HA integration" below.

## Releasing

The version lives only in `pyproject.toml`; `__version__` reads it from the installed package metadata.
After changing the version locally, run `poetry install` so the metadata (and `__version__`) follows.
Add a CHANGELOG section, commit, and push a tag `vX.Y.Z`.
The tag triggers `.github/workflows/publish.yml`, which builds and publishes to PyPI via trusted publishing, and refuses to publish if the tag and the version in `pyproject.toml` differ.
Afterwards bump the pin in the HA repo (`manifest.json` and `requirements_test.txt`).

## Contract with the HA integration

The integration imports these names, so renaming or changing them is a breaking change that needs a coordinated release:

- Classes: `LuvoLamp`, `LampState`, `LampInfo`, `Scene`, `Uplight` (including `Uplight.white()`), `Downlight`, `LukeRobertsError`, `LukeRobertsForbiddenError`, `LukeRobertsConnectionError`.
- `LampState` fields: `is_on`, `current_scene_id`, `current_scene_name`, `scenes`, `brightness`, `kelvin`.
- Constants from `pylukeroberts.const`: `SERVICE_UUID`, `MIN_KELVIN`, `MAX_KELVIN`, `SCENE_OFF`, `SCENE_DEFAULT`.
- `LuvoLamp` members: the `ble_device_callback` constructor argument, `address`, `name`, `is_on`, `is_connected`, `state`, `device_info`, `ping()`, `read_device_info()`, `stop()`, `update_scenes()`, `update(refresh_scenes=, disconnect_after=)`, `activate()`, `next_scene_by_brightness()`, `select_scene()`, `switch_on()`, `switch_off()`, `set_brightness()`, `set_color_temperature()`, `set_immediate_light()`, `set_ble_device_and_advertisement_data()`.

The integration's test suite has its own `FakeLamp` in `tests/conftest.py` that mirrors this surface and must be extended when the integration starts using a new method.

## Known gaps

- Command deduplication (opcode bit 7) is not implemented.
- No MTU negotiation: scene names can arrive truncated at the default MTU, which is only logged at debug level.
- Characteristic `44092848` (`UNKNOWNTWO_UUID`) is unused, and so are the scene notifications on `44092844`.
- The uplight color and the state of the single parts cannot be read from the lamp.
- The Cloud REST API (second vendor PDF) is not implemented.
- `find_lamp()` returns only the first lamp found; use `discover_lamps()` for all lamps in range.
