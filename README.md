# pyLukeRoberts

Async Python library to control [Luke Roberts](https://www.luke-roberts.com/) Luvo (Model F) lamps locally over Bluetooth Low Energy.

It powers the [Luke Roberts integration for Home Assistant](https://github.com/tpulatha/pyLukeRoberts_hacs) and can be used on its own.

## Capabilities

- Discover lamps: the first one found, or all lamps in range
- Switch on and off
- Read the configured scenes, the current scene, brightness, color temperature and whether the lamp is on
- Select a scene, or step to the next or previous one in the scene list
- Set brightness, absolute or relative
- Set the color temperature, absolute or relative
- Activate scene, brightness and color temperature in one step, checked by reading the state back
- Set the uplight color, or white at a color temperature
- Immediate Light: uplight color and downlight white in one command, optionally reverting after a duration
- Ping with API version and security-code detection
- Read firmware and model information (Device Information Service)
- Status codes of every command are checked and raised as typed exceptions

## Installation

```bash
pip install pylukeroberts
```

Requires Python 3.10 or newer. Bluetooth access comes from [bleak](https://github.com/hbldh/bleak) and [bleak-retry-connector](https://github.com/Bluetooth-Devices/bleak-retry-connector).

## Usage

```python
import asyncio

from pylukeroberts import LuvoLamp, find_lamp


async def main():
    device = await find_lamp()
    if device is None:
        print("No Luke Roberts lamp found")
        return
    async with LuvoLamp(device) as lamp:
        state = await lamp.update()
        print(f"{state.current_scene_name} (id {state.current_scene_id})")
        print(f"on: {state.is_on}, {state.brightness} %, {state.kelvin} K")
        for scene in state.scenes:
            print(scene.id, scene.name)

        await lamp.select_scene(12)
        await lamp.set_brightness(50)                              # percent
        await lamp.set_color_temperature(3000)                     # Kelvin, 2700-4000
        await lamp.activate(12, brightness=50, kelvin=3000)        # all three in one step
        await lamp.set_hue(hue=139, saturation=100, brightness=4)  # degrees, percent, percent
        await lamp.switch_off()


if __name__ == "__main__":
    asyncio.run(main())
```

More scripts are in [`examples/`](examples).

The lamp accepts one Bluetooth connection at a time.
The library connects on demand and disconnects after 4 seconds of inactivity; close the Luke Roberts phone app if the lamp cannot be reached.

Brightness and color changes modify the active scene temporarily.
The lamp reverts them on a scene change, when the active scene is selected again, and on a power cycle.
The brightness of the whole lamp and the color temperature of the downlight can be read; the uplight color and the state of the single parts cannot.
On some firmware `brightness` and `kelvin` may be `None`.

A brightness of 100 % is sent as 99 %, because after dimming the lamp can switch its downlight off at 100 %.
After a brightness of 0 % the lamp reports 1 %; use `switch_off()` to switch it off.

## Error handling

All errors derive from `LukeRobertsError`:

| Exception | Meaning |
|---|---|
| `LukeRobertsError` itself | Unusable answer, or the lamp did not take over the requested state after two attempts |
| `LukeRobertsConnectionError` | Lamp not reachable, BLE operation failed or timed out |
| `LukeRobertsResponseError` | The lamp answered with a non-success status (`.status` holds the code); base class of the following |
| `LukeRobertsForbiddenError` | Status FC: a security code is set in the Luke Roberts app |
| `LukeRobertsInvalidIdError` | Status 84: unknown scene id |
| `LukeRobertsInvalidParametersError` | Status 81 |
| `LukeRobertsInvalidVersionError` | Status 87: firmware does not support this API version |
| `LukeRobertsBadCommandError` | Status BC |
| `LukeRobertsDuplicateError` | Status 88 |

Arguments out of range raise `ValueError` before anything is sent.

## Documentation

- [PROTOCOL.md](PROTOCOL.md): the BLE wire protocol
- [CHANGELOG.md](CHANGELOG.md): release notes
- [AGENTS.md](AGENTS.md): architecture and conventions, written for AI coding agents and useful for human contributors too

## Development

```bash
poetry install
poetry run pytest -q
poetry run ruff check src tests examples
poetry run ruff format --check src tests examples
poetry run mypy
```

Pull requests are welcome.

## License

MIT, see [LICENSE.txt](LICENSE.txt).

## Contact

Timur Pulathaneli - [timur@koeln.de](mailto:timur@koeln.de)

Project link: [https://github.com/tpulatha/pylukeroberts](https://github.com/tpulatha/pylukeroberts)
