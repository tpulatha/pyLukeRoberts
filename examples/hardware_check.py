"""Manual check against a real lamp.

Close the Luke Roberts phone app first, then run:
    poetry run python examples/hardware_check.py

The script changes the light for about a minute and restores the scene that
was active when it started. Watch the lamp and compare with the LOOK lines.
"""

import asyncio

import pylukeroberts
from pylukeroberts import (
    Downlight,
    LukeRobertsError,
    LuvoLamp,
    Uplight,
    discover_lamps,
)
from pylukeroberts.const import SCENE_DEFAULT

PAUSE = 3.0
results: list[tuple[str, str]] = []


async def step(name, coro, look=None):
    try:
        value = await coro
    except LukeRobertsError as err:
        results.append((name, f"FAIL {err!r}"))
        print(f"[FAIL] {name}: {err!r}")
        return None
    results.append((name, "ok"))
    print(f"[ ok ] {name}" + ("" if value is None else f": {value}"))
    if look is not None:
        print(f"       LOOK: {look}")
        await asyncio.sleep(PAUSE)
    return value


async def main():
    print(f"pylukeroberts {pylukeroberts.__version__}")
    lamps = await discover_lamps(timeout=10.0)
    print(f"Found {len(lamps)} lamp(s): {[(d.name, d.address) for d in lamps]}")
    if not lamps:
        print("No lamp found. Is the phone app closed and the lamp powered?")
        return
    async with LuvoLamp(lamps[0]) as lamp:
        await step("ping (API version)", lamp.ping())
        await step("device info", lamp.read_device_info())
        state = await step("scene list", lamp.update(refresh_scenes=True))
        if state is None:
            return
        original = state.current_scene_id
        if not state.is_on:
            await step("switch on", lamp.switch_on(), "lamp turns on")
        await step("brightness 30 %", lamp.set_brightness(30), "whole lamp dim")
        await step("brightness 100 %", lamp.set_brightness(100), "whole lamp bright")
        await step(
            "white uplight 2700 K",
            lamp.set_immediate_light(uplight=Uplight.white(2700, 255)),
            "uplight is WARM WHITE",
        )
        await step(
            "white uplight 4000 K",
            lamp.set_immediate_light(uplight=Uplight.white(4000, 255)),
            "uplight is COOL WHITE",
        )
        await step(
            "colored uplight",
            lamp.set_immediate_light(uplight=Uplight(0, 255, 255)),
            "uplight is RED",
        )
        await step(
            "downlight 3000 K at 50 %",
            lamp.set_immediate_light(downlight=Downlight(3000, 127)),
            "downlight is half bright",
        )
        await step(
            "next scene in the list", lamp.next_scene_by_brightness(1), "scene changed"
        )
        await step(
            "brightness 0 %", lamp.activate(brightness=0), "whole lamp at its dimmest"
        )
        await step("switch off", lamp.switch_off(), "lamp is off")
        await step(
            "from off: default scene, 30 %, 2700 K",
            lamp.activate(SCENE_DEFAULT, brightness=30, kelvin=2700),
            "lamp comes on dim and warm",
        )
        await step("restore scene", lamp.select_scene(original), "back to the start")
    print("\nSummary")
    for name, outcome in results:
        print(f"  {outcome:<6} {name}")


if __name__ == "__main__":
    asyncio.run(main())
