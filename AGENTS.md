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
examples/            three runnable scripts that need a real lamp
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

`_command(*payload)` is the shortcut for a plain command: it prepends `0xA0` and runs the exchange inside `_operation()`.

**State.**
The lamp can report only its scene list and current scene id.
Brightness, color and color temperature cannot be read back, so the library does not track them.
`is_on` is derived as `current_scene_id != 0`.
`select_scene()` updates the cached scene id locally, except for `0xFF` (default scene) and `next_scene_by_brightness()`, where the resulting id is read back from the lamp.
`state` returns an immutable `LampState` snapshot; `update()` refreshes and returns it.

**Errors.**
Everything raised to callers derives from `LukeRobertsError`:

- `LukeRobertsConnectionError`: any of `BleakError`, `OSError`, `EOFError`, `asyncio.TimeoutError` during connect, write or read. The connection is torn down first.
- `LukeRobertsResponseError` and its subclasses: non-zero status byte, mapped in `exceptions._STATUS_EXCEPTIONS`.
- Plain `LukeRobertsError`: malformed or looping scene list, empty response.
- `ValueError`: argument out of range. Validation happens before connecting, and the tests assert that no connection is made.

## Units, the usual source of bugs

| API | Unit passed by the caller | On the wire |
|---|---|---|
| `set_brightness(p)` | percent 0..100 | raw percent byte |
| `set_relative_brightness(p)` | percent -100..100 | signed byte, two's complement |
| `set_hue(h, s, b)` | degrees 0..360, percent, percent | hue scaled to 0..65535, s and b scaled to 0..255 |
| `set_downlight(k, b)` | Kelvin, percent | Kelvin as uint16, b scaled to 0..255 |
| `set_uplight_white(k, b)` | Kelvin 2700..4000, percent | saturation `00`, Kelvin as uint16 in the hue field, b scaled to 0..255 |
| `Uplight(h, s, b)`, `Downlight(k, b)` | degrees or Kelvin, **raw 0..255** | as given |
| `Uplight.white(k, b)` | Kelvin 2700..4000, **raw 0..255** | saturation `00`, Kelvin as uint16, b as given |
| `set_color_temperature(k)` | Kelvin 2700..4000 | uint16 |
| `adjust_color_temperature(d)` | Kelvin delta | int16 |

The convenience methods take percent; the dataclasses take raw wire values.
All multi-byte numbers are big endian.
`percent_as_byte` and `hue_to_bytes` truncate with `int()` rather than rounding; tests pin the resulting bytes.

## Testing pattern

`FakeLamp` in the test file simulates the device: `establish_connection` is patched to return a mock client whose `write_gatt_char` schedules an indication through the callback registered by `start_notify`.

- `fake.responses[command_bytes] = answer_bytes` sets a canned answer; the default answer is `b"\x00"`, and `None` means no indication at all.
- `fake.responder = fn` computes answers dynamically.
- `fake.latency` delays indications, used for the timer and serialization tests.
- `fake.written()` returns every command sent, for exact byte assertions.
- `scene_chain(fake, {id: (next_id, name_bytes)})` sets up a scene list.

New commands need a test asserting the exact bytes from PROTOCOL.md, plus one showing that invalid arguments do not connect.

## Adding a command

1. Add the opcode or constant to `const.py`.
2. Add the method to `LuvoLamp`, validating arguments first, then calling `_command(API_Vx, OPCODE, *params)`. Use `_operation()` with `_exchange_locked(..., require_response=True)` only if the reply carries a payload.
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
- Constants from `pylukeroberts.const`: `SERVICE_UUID`, `MIN_KELVIN`, `MAX_KELVIN`, `SCENE_OFF`.
- `LuvoLamp` members: the `ble_device_callback` constructor argument, `address`, `name`, `is_on`, `is_connected`, `state`, `device_info`, `ping()`, `read_device_info()`, `stop()`, `update_scenes()`, `update(refresh_scenes=, disconnect_after=)`, `select_scene()`, `switch_on()`, `switch_off()`, `set_brightness()`, `set_color_temperature()`, `set_immediate_light()`, `set_ble_device_and_advertisement_data()`.

The integration's test suite has its own `FakeLamp` in `tests/conftest.py` that mirrors this surface and must be extended when the integration starts using a new method.

## Known gaps

- Command deduplication (opcode bit 7) is not implemented.
- No MTU negotiation: scene names can arrive truncated at the default MTU, which is only logged at debug level.
- Characteristics `44092847` and `44092848` (`UNKNOWNONE_UUID`, `UNKNOWNTWO_UUID`) are undocumented and unused.
- The Cloud REST API (second vendor PDF) is not implemented.
- `find_lamp()` returns only the first lamp found; use `discover_lamps()` for all lamps in range.
