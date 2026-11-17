# Changelog

## 0.9.0 (unreleased)

### Fixed
- `connect()` raised raw bleak errors instead of `LukeRobertsConnectionError`.
- `disconnect()` and `stop()` could raise when the transport failed.
- A hung GATT operation blocked all later commands; every GATT call now times
  out after 10 s.
- A status indication arriving after the 2 s wait was taken as the answer to
  the next scene query.
- A scene name cut off inside a multi-byte character ended in a replacement
  character.

### Added
- `LuvoLamp` can be used as an async context manager.
- `read_device_info()` reads the standard Device Information Service and
  returns a `LampInfo` (manufacturer, model, serial number, hardware, firmware
  and software version); the last result is available as `device_info`.
- White uplight: `Uplight.white(kelvin, brightness)` and
  `set_uplight_white(kelvin, brightness)`.
- `discover_lamps()` returns every lamp in range, not just the first.
- `examples/hardware_check.py` for manual verification against a real lamp.

## 0.8.0

### Breaking
- Transport failures now raise `LukeRobertsConnectionError` instead of raw
  `BleakError` / `OSError` / `TimeoutError`.
- A rejected scene query raises `LukeRobertsResponseError` (or a subclass such
  as `LukeRobertsForbiddenError` for a set security code) instead of
  `RuntimeError`.
- `LUVOLAMP` and `get_current_scene()` now emit a `DeprecationWarning`.

### Fixed
- The idle-disconnect timer could fire in the middle of a scene list query
  with many scenes or a slow Bluetooth proxy, failing the query after 30 s.
- A command sent while the scene list was being read had its reply parsed as
  a scene response. All GATT traffic is now serialized by one lock.
- `switch_on()` left the current scene stale; the default scene id is now
  read back from the lamp.
- Invalid UTF-8 in scene names no longer aborts the scene query.

### Added
- Status indications are checked for every command; error codes map to
  `LukeRobertsForbiddenError` (FC), `LukeRobertsInvalidIdError` (84),
  `LukeRobertsInvalidParametersError` (81), `LukeRobertsInvalidVersionError`
  (87), `LukeRobertsBadCommandError` (BC), `LukeRobertsDuplicateError` (88).
- `ping()` returns the highest supported API version and detects a security
  code.
- `next_scene_by_brightness()` (opcode 06) and `adjust_color_temperature()`
  (opcode 07).
- `set_immediate_light()` with `Uplight` / `Downlight` packets in raw wire
  ranges (0-255), both in one command.
- `update(refresh_scenes=..., disconnect_after=...)` returning a `LampState`
  snapshot; `state` property.
- `ble_device_callback` and `disconnect_delay` constructor options.
- ruff and mypy --strict configuration, GitHub Actions CI.
