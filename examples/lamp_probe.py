"""Interactive lamp test: runs actions, asks what you saw, prints a report.

Close the Luke Roberts phone app first, then run:
    poetry run python examples/lamp_probe.py

Takes about 10 minutes. With --status it runs a second, 3-minute round that
checks the lamp's status characteristic instead.

The scene that was active at the start is restored at the end, also after "q"
or Ctrl+C. The report leaves out the lamp's address, serial number and scene
names.
"""

import asyncio
import contextlib
import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from importlib.metadata import version
from pathlib import Path

from bleak import BleakScanner

from pylukeroberts import Downlight, LukeRobertsError, LuvoLamp, Uplight
from pylukeroberts.const import SERVICE_UUID, STATUS_UUID, UNKNOWNTWO_UUID

SCAN_SECONDS = 5.0
SETTLE = 1.0
BLUE, GREEN, RED = 240, 120, 0


class Quit(Exception):
    """The user wants to finish early."""


class Trace(logging.Handler):
    """Collects the bytes the library sends and receives."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        text = str(record.msg)
        args = record.args or ()
        if text.startswith("Sending"):
            self.lines.append(f"> {args[0]}")
        elif text.startswith("Response"):
            self.lines.append(f"< {args[0]}")
        elif "did not send a status" in text:
            self.lines.append("< (no status within 2 s)")
        elif text.startswith(("Unexpected indication", "Ignoring stale")):
            self.lines.append(f"< {args[0]} (unexpected)")

    def take(self):
        lines, self.lines = self.lines, []
        return " ".join(lines)


def compare(samples):
    """Describe how byte strings differ, without printing the constant bytes."""
    present = {label: raw for label, raw in samples.items() if raw is not None}
    missing = [label for label in samples if label not in present]
    note = f"; missing in: {', '.join(missing)}" if missing else ""
    if not present:
        return "never present"
    lengths = {len(raw) for raw in present.values()}
    if len(lengths) > 1:
        sizes = ", ".join(f"{label}={len(raw)}" for label, raw in present.items())
        return f"length differs: {sizes}{note}"
    changed = [
        i for i in range(lengths.pop()) if len({raw[i] for raw in present.values()}) > 1
    ]
    if not changed:
        return f"identical, {len(next(iter(present.values())))} bytes{note}"
    values = ", ".join(
        f"{label}={bytes(raw[i] for i in changed).hex(' ')}"
        for label, raw in present.items()
    )
    return f"bytes {changed} differ: {values}{note}"


class Probe:
    def __init__(self, lamp, trace):
        self.lamp = lamp
        self.trace = trace
        self.report = []
        self.answers = {}
        self.errors = []
        self.original = None
        self.scene = None
        self.other = 0

    # --- talking to the user ----------------------------------------------

    async def prompt(self, text):
        # In a thread, so the idle disconnect keeps working while we wait.
        try:
            answer = (await asyncio.to_thread(input, text)).strip()
        except EOFError:
            raise Quit from None
        if answer.lower() in ("q", "quit"):
            raise Quit
        return answer

    def add(self, key, value):
        print(f"  {key}: {value}")
        self.report.append(f"{key}: {value}")

    async def choose(self, question, options, extra="r = repeat, s = skip, q = finish"):
        """Return (index or 'r' or 's', free text note)."""
        print(f"\n  {question}")
        for number, option in enumerate(options, 1):
            print(f"    {number}) {option}")
        while True:
            answer = await self.prompt(
                f"  Number, plus a comment if you like ({extra}): "
            )
            head, _, note = answer.partition(" ")
            if head.lower() in ("r", "s"):
                return head.lower(), note
            if head.isdigit() and 1 <= int(head) <= len(options):
                return int(head) - 1, note.strip()
            print("  Please type one of the numbers above.")

    # --- talking to the lamp ----------------------------------------------

    async def do(self, name, coro):
        """Run one lamp call; return (ok, value) and remember errors."""
        try:
            return True, await coro
        except (LukeRobertsError, ValueError) as err:
            text = f"{name}: {self.redact(err)}"
            self.errors.append(text)
            print(f"  ! {text}")
            return False, None

    def redact(self, err):
        return f"{type(err).__name__}: {err}".replace(self.lamp.address, "<lamp>")

    async def fresh(self):
        """Select the test scene without relying on re-selecting the same one."""
        await self.do("select other scene", self.lamp.select_scene(self.other))
        await asyncio.sleep(0.5)
        await self.do("select test scene", self.lamp.select_scene(self.scene))
        await asyncio.sleep(SETTLE)

    async def up(self, hue, brightness=255, duration_ms=0):
        await self.do(
            "uplight",
            self.lamp.set_immediate_light(
                uplight=Uplight(hue, 255, brightness), duration_ms=duration_ms
            ),
        )

    async def down(self, kelvin, brightness=255):
        await self.do(
            "downlight",
            self.lamp.set_immediate_light(downlight=Downlight(kelvin, brightness)),
        )

    async def dim(self, percent):
        await self.do("brightness", self.lamp.set_brightness(percent))

    async def scene_now(self):
        ok, _ = await self.do("read scene", self.lamp.update_current_scene())
        return self.lamp.current_scene_id if ok else "read failed"

    async def look(self, key, title, prepare, before, action, question, options):
        """Prepare, wait for Enter, act, ask. 'r' runs the whole step again."""
        print(f"\n--- {title} ---")
        while True:
            self.errors.clear()
            self.trace.take()
            print("  Preparing the lamp ...")
            await prepare()
            answer = await self.prompt(
                f"  {before}\n  Look at the lamp, then press Enter (s = skip): "
            )
            if answer.lower() == "s":
                self.report.append(f"{key}: SKIPPED")
                return None
            self.trace.take()
            await action()
            sent = self.trace.take()
            scene = await self.scene_now()
            choice, note = await self.choose(question, options)
            if choice == "r":
                continue
            if choice == "s":
                self.report.append(f"{key}: SKIPPED")
                return None
            line = f"{key}: [{choice + 1}] {options[choice]}"
            if note:
                line += f" | comment: {note}"
            self.report.append(line)
            self.report.append(f"    bytes: {sent or 'none'} | scene after: {scene}")
            if self.errors:
                self.report.append(f"    errors: {'; '.join(self.errors)}")
            self.answers[key] = choice
            return choice

    # --- automatic part ----------------------------------------------------

    async def read_raw(self, *uuids):
        """Read characteristics the library has no method for."""
        values = {}
        async with self.lamp._operation():
            client = await self.lamp._connect_locked()
            for uuid in uuids:
                char = client.services.get_characteristic(uuid)
                values[uuid] = None
                if char is not None and "read" in char.properties:
                    with contextlib.suppress(Exception):
                        values[uuid] = bytes(
                            await asyncio.wait_for(client.read_gatt_char(char), 10)
                        )
        return values

    async def basics(self):
        print("\n--- Reading basic information ---")
        started = time.monotonic()
        ok, api = await self.do("ping", self.lamp.ping())
        if not ok:
            self.report.append(f"ping failed: {'; '.join(self.errors)}")
            print("  The lamp does not answer. Is the phone app closed?")
            raise Quit
        self.add("connect and ping", f"{time.monotonic() - started:.1f} s")
        self.add("api version", api)
        _, info = await self.do("device info", self.lamp.read_device_info())
        if info is not None:
            self.add("manufacturer / model", f"{info.manufacturer} / {info.model}")
            self.add("firmware", info.firmware_version)
            self.add("software", info.software_version)
            self.add("hardware", info.hardware_version)
            self.add("serial number present", info.serial_number is not None)

        async with self.lamp._operation():
            client = await self.lamp._connect_locked()
            with contextlib.suppress(Exception):
                self.add("mtu", client.mtu_size)
            for service in client.services:
                chars = "; ".join(
                    f"{char.uuid[:8]} {'/'.join(char.properties)}"
                    for char in service.characteristics
                )
                self.report.append(f"service {service.uuid[:8]}: {chars}")

        ok, state = await self.do("scenes", self.lamp.update(refresh_scenes=True))
        if not ok:
            self.report.append(f"scene list failed: {'; '.join(self.errors)}")
            raise Quit
        self.original = state.current_scene_id
        sizes = ", ".join(f"{s.id}:{len(s.name.encode())}" for s in state.scenes)
        self.add("current scene", state.current_scene_id)
        self.add("scenes (id:name length)", sizes)
        await self.pick_scene(state)

    async def pick_scene(self, state):
        lit = [scene for scene in state.scenes if scene.id != 0]
        if not lit:
            self.report.append("no scenes besides Off")
            raise Quit
        print("\n  Pick a BRIGHT scene that lights BOTH the ceiling (uplight)")
        print("  and the table (downlight):")
        while self.scene is None:
            choice, _ = await self.choose(
                "Which scene?", [s.name for s in lit], extra="q = finish"
            )
            if isinstance(choice, int):
                self.scene = lit[choice].id
        self.other = next((s.id for s in lit if s.id != self.scene), 0)
        self.report.append(f"test scene: {self.scene}, other scene: {self.other}")

    async def hidden_state(self):
        """Does the lamp expose brightness or color anywhere?"""
        print("\n--- Automatic: looking for readable state (no answer needed) ---")
        uuids = (STATUS_UUID, UNKNOWNTWO_UUID)
        samples = {uuid: {} for uuid in uuids}

        async def sample(label):
            await asyncio.sleep(SETTLE)
            ok, values = await self.do("raw read", self.guard(self.read_raw(*uuids)))
            for uuid in uuids:
                samples[uuid][label] = values[uuid] if ok else None

        await self.fresh()
        await sample("scene")
        await sample("scene again")
        await self.dim(20)
        await sample("dimmed")
        await self.up(BLUE)
        await sample("blue")
        await self.do("off", self.lamp.switch_off())
        await sample("off")
        for uuid in uuids:
            self.add(f"characteristic {uuid[:8]}", compare(samples[uuid]))

        await self.do("on", self.lamp.switch_on())
        first = self.lamp.current_scene_id
        await asyncio.sleep(1.5)
        later = await self.scene_now()
        self.add("default scene, read at once / after 1.5 s", f"{first} / {later}")

    async def automatic(self, part):
        """Run a part without questions and report its errors."""
        self.errors.clear()
        await part()
        for error in dict.fromkeys(self.errors):
            self.report.append(f"    error: {error}")
        self.errors.clear()

    async def guard(self, coro):
        """Turn raw bleak errors into library errors, so do() handles them."""
        try:
            return await coro
        except LukeRobertsError:
            raise
        except Exception as err:
            raise LukeRobertsError(repr(err)) from err

    async def advertisements(self):
        """Does the advertisement change with the lamp's state?"""
        print("\n--- Automatic: comparing advertisements, about 30 s ---")
        samples = {}

        async def sample(label):
            await self.lamp.disconnect()
            await asyncio.sleep(SETTLE)
            found = await scan()
            samples[label] = found.get(self.lamp.address, (None, None))[1]

        await self.fresh()
        await sample("scene")
        await sample("scene again")
        await self.do("other scene", self.lamp.select_scene(self.other))
        await sample("other scene")
        await self.do("off", self.lamp.switch_off())
        await sample("off")

        seen = {label: adv for label, adv in samples.items() if adv is not None}
        self.add("advertisement seen in", ", ".join(seen) or "no state")
        for field in ("manufacturer_data", "service_data"):
            keys = {key for adv in seen.values() for key in getattr(adv, field)}
            if not keys:
                self.add(field, "none")
            for key in sorted(keys, key=str):
                values = {
                    label: getattr(adv, field).get(key) for label, adv in seen.items()
                }
                self.add(f"{field} {key}", compare(values))

    # --- questions -----------------------------------------------------------

    async def visual(self):
        lamp = self.lamp

        async def blue_up():
            await self.up(BLUE)

        await self.look(
            "uplight_only",
            "1/11 Uplight on its own",
            self.fresh,
            "The uplight should turn BLUE.",
            blue_up,
            "What happened?",
            [
                "Uplight blue, downlight unchanged",
                "Uplight blue, downlight went off",
                "Uplight blue, downlight changed in another way",
                "Uplight did not turn blue",
            ],
        )

        async def both():
            await self.do(
                "both parts",
                lamp.set_immediate_light(
                    uplight=Uplight(GREEN, 255, 255), downlight=Downlight(4000, 40)
                ),
            )

        await self.look(
            "both_in_one_command",
            "2/11 Both parts in one command",
            self.fresh,
            "The uplight should turn GREEN and the downlight DIM, at the same time.",
            both,
            "What happened?",
            [
                "Both changed together",
                "Both changed, one after the other",
                "Only the uplight changed",
                "Only the downlight changed",
                "Nothing",
            ],
        )

        async def white():
            print("  Warm white now ...")
            await self.do(
                "warm white", lamp.set_immediate_light(uplight=Uplight.white(2700, 255))
            )
            await asyncio.sleep(4)
            print("  Cool white now ...")
            await self.do(
                "cool white", lamp.set_immediate_light(uplight=Uplight.white(4000, 255))
            )
            await asyncio.sleep(SETTLE)

        async def start_blue():
            await self.fresh()
            await self.up(BLUE)

        await self.look(
            "white_uplight",
            "3/11 White uplight",
            start_blue,
            "The uplight is blue. It should turn WARM white, 4 s later COOL white.",
            white,
            "What did the uplight do?",
            [
                "Warm white, then cool white",
                "White, but no visible difference between the two",
                "Changed, but not to white (please comment)",
                "Stayed blue",
                "Went off",
            ],
        )

        async def color_temperature():
            print("  2700 K now ...")
            await self.do("2700 K", lamp.set_color_temperature(2700))
            await asyncio.sleep(4)
            print("  4000 K now ...")
            await self.do("4000 K", lamp.set_color_temperature(4000))
            await asyncio.sleep(SETTLE)

        await self.look(
            "color_temperature",
            "4/11 Color temperature of the scene",
            self.fresh,
            "The light should turn WARM, 4 s later COOL.",
            color_temperature,
            "Which part changed?",
            ["Only the downlight", "Uplight and downlight", "Only the uplight", "None"],
        )

        async def both_bright():
            await self.fresh()
            await self.up(BLUE)
            await self.down(4000)

        async def dim_15():
            await self.dim(15)

        await self.look(
            "brightness_scales_changes",
            "5/11 Scene brightness after changing both parts",
            both_bright,
            "Uplight blue and downlight white, both bright. Brightness goes to 15 %.",
            dim_15,
            "What got darker?",
            ["Both parts", "Only the downlight", "Only the uplight", "Nothing"],
        )

        async def start_dimmed():
            await self.fresh()
            await self.dim(15)

        async def green_up():
            await self.up(GREEN)

        await self.look(
            "uplight_after_dimming",
            "6/11 Uplight while the scene is dimmed",
            start_dimmed,
            "The whole lamp is at 15 %. The uplight should turn GREEN.",
            green_up,
            "How bright is it?",
            [
                "Green is dim, downlight still dim",
                "Green is bright, downlight still dim",
                "The whole lamp is bright again",
                "Uplight did not turn green",
            ],
        )

        async def start_modified():
            await self.fresh()
            await self.up(BLUE)
            await self.dim(15)

        async def same_scene():
            await self.do("same scene", lamp.select_scene(self.scene))

        await self.look(
            "reselect_same_scene",
            "7/11 Selecting the scene that is already active",
            start_modified,
            "The lamp is dim with a blue uplight. The same scene is selected again.",
            same_scene,
            "What happened?",
            [
                "Everything back to the normal scene",
                "Only the brightness came back",
                "Only the color came back",
                "Nothing changed",
            ],
        )

        async def start_red():
            await self.fresh()
            await self.up(RED)

        async def timed():
            await self.up(BLUE, duration_ms=4000)
            await asyncio.sleep(6)

        await self.look(
            "timed_change",
            "8/11 Change with a time limit",
            start_red,
            "The uplight is RED. It should turn BLUE for 4 s. Watch what follows.",
            timed,
            "What came after the blue?",
            [
                "Back to red",
                "Back to the normal scene",
                "Stayed blue",
                "It never turned blue",
                "Something else (please comment)",
            ],
        )

        async def off():
            await self.do("off", lamp.switch_off())
            await asyncio.sleep(SETTLE)

        lit = await self.look(
            "uplight_while_off",
            "9/11 Uplight while the lamp is off",
            off,
            "The lamp is OFF. The uplight command for BLUE is sent.",
            blue_up,
            "What happened?",
            [
                "Only the uplight lit up in blue",
                "The lamp came on in another way (please comment)",
                "The lamp stayed dark",
            ],
        )

        if lit in (0, 1):

            async def off_but_lit():
                await off()
                await self.up(BLUE)

            await self.look(
                "off_while_off_scene_lit",
                "10/11 Switching off again",
                off_but_lit,
                "The lamp was off and then lit in blue. It is switched off again.",
                off,
                "What happened?",
                ["The lamp went dark", "The lamp stayed lit"],
            )
        else:
            self.report.append("off_while_off_scene_lit: not needed")

        async def full():
            await self.dim(100)

        await self.look(
            "brightness_while_off",
            "11/11 Brightness while the lamp is off",
            off,
            "The lamp is OFF. Brightness 99 % is sent.",
            full,
            "What happened?",
            ["The lamp stayed dark", "The lamp came on"],
        )

    # --- second round: the status characteristic ------------------------------

    async def status_table(self):
        """Read the undocumented status bytes in known states."""
        print("\n--- Automatic: reading the lamp's status, about 30 s ---")

        async def sample(label):
            await asyncio.sleep(SETTLE)
            scene = await self.scene_now()
            ok, values = await self.do(
                "raw read", self.guard(self.read_raw(STATUS_UUID))
            )
            raw = values[STATUS_UUID] if ok else None
            text = raw.hex(" ") if raw is not None else "not readable"
            self.add(f"status, {label}", f"{text} | scene {scene}")

        lamp = self.lamp
        await self.fresh()
        await sample("test scene")
        await self.do("3300 K", lamp.set_color_temperature(3300))
        await sample("color temperature 3300")
        await self.dim(42)
        await sample("brightness 42")
        await self.down(3500, 128)
        await sample("downlight 3500 K half")
        await self.up(BLUE)
        await sample("uplight blue")
        await self.do("same scene", lamp.select_scene(self.scene))
        await sample("same scene selected again")
        await self.do("other scene", lamp.select_scene(self.other))
        await sample("other scene")
        await self.do("brighter scene", lamp.next_scene_by_brightness(1))
        await sample("next brighter scene")
        await self.do("off", lamp.switch_off())
        await sample("off")
        await self.up(BLUE)
        await sample("off, then uplight blue")
        await self.do("off", lamp.switch_off())
        await self.down(3500, 128)
        await sample("off, then downlight 3500 K half")
        await self.do("off", lamp.switch_off())
        await self.dim(30)
        await sample("off, then brightness 30")

    async def status_visual(self):
        lamp = self.lamp

        async def off():
            await self.do("off", lamp.switch_off())
            await asyncio.sleep(SETTLE)

        async def dim_20():
            await self.dim(20)

        await self.look(
            "dim_start",
            "1/4 Switching on dimmed",
            off,
            "The lamp is OFF. Brightness 20 % is sent.",
            dim_20,
            "What happened?",
            [
                "It came on dim",
                "It came on bright",
                "It came on bright, then got dim",
                "It stayed dark",
            ],
        )

        async def blue_up():
            await self.fresh()
            await self.up(BLUE)

        async def warm():
            await self.do("2700 K", lamp.set_color_temperature(2700))

        await self.look(
            "color_temperature_on_blue",
            "2/4 Color temperature with a colored uplight",
            blue_up,
            "The uplight is BLUE. Color temperature 2700 K is sent.",
            warm,
            "What happened to the uplight?",
            [
                "It turned warm white",
                "It stayed blue",
                "It went back to the look of the normal scene",
                "Something else (please comment)",
            ],
        )

        async def green_over_dim():
            await self.fresh()
            await self.dim(15)
            await self.up(GREEN)

        async def dim_14():
            await self.dim(14)

        await self.look(
            "dim_after_override",
            "3/4 Dimming after a bright uplight",
            green_over_dim,
            "The uplight is bright GREEN, the rest is dim. Brightness 14 % is sent.",
            dim_14,
            "What happened to the green uplight?",
            ["It got dim too", "It stayed bright", "It is no longer green"],
        )

        async def blue_then_dim():
            await self.fresh()
            await self.up(BLUE)
            await self.down(4000)
            await self.dim(15)

        async def full():
            await self.dim(100)

        await self.look(
            "undim",
            "4/4 Back to full brightness",
            blue_then_dim,
            "Uplight blue, downlight white, both dim. Brightness 99 % is sent.",
            full,
            "What happened?",
            [
                "Both bright again, uplight still blue",
                "Bright again, but with the colors of the normal scene",
                "Only the downlight got bright",
                "Only the uplight got bright",
                "Nothing changed",
            ],
        )

    async def outcome(self, name, coro):
        """Run a call and report success or the error, for the security test."""
        self.trace.take()
        before = len(self.errors)
        ok, value = await self.do(name, coro)
        result = "OK" if ok else self.errors[before]
        suffix = "" if value is None or not isinstance(value, int) else f" ({value})"
        self.report.append(f"with code, {name}: {result}{suffix}")
        self.report.append(f"    bytes: {self.trace.take() or 'none'}")
        return ok

    async def security_code(self):
        print("\n--- Last part: security code (optional) ---")
        print("  You set a Bluetooth security code in the Luke Roberts app, the")
        print("  script checks what still works, then you remove the code again.")
        choice, _ = await self.choose(
            "Do this test?", ["Yes", "No, skip it"], extra="q = finish"
        )
        if choice != 0:
            self.report.append("security_code: SKIPPED")
            return
        await self.lamp.disconnect()
        await self.prompt(
            "\n  1. Open the app and set a security code for this lamp.\n"
            "  2. Close the app completely.\n"
            "  Then press Enter: "
        )
        self.report.append("security_code: tested")
        try:
            blocked = not await self.outcome("ping", self.lamp.ping())
            await self.outcome("read current scene", self.read_scene_id())
            await self.outcome("read scene list", self.lamp.update_scenes())
            await self.outcome("brightness command", self.lamp.set_brightness(100))
            if not blocked:
                print("  Ping still worked, so the code may not be active.")
        finally:
            await self.lamp.disconnect()
            print("\n  !! REMOVE THE SECURITY CODE NOW: open the app, remove the")
            print("  !! code, and close the app completely.")
        while True:
            answer = await self.prompt("  Press Enter when done (s = don't check): ")
            if answer.lower() == "s":
                self.report.append("code removed: not checked")
                return
            ok, _ = await self.do("ping", self.lamp.ping())
            if ok:
                self.report.append("code removed: yes, commands work again")
                print("  Commands work again.")
                return
            print("  The lamp still refuses. Is the code removed and the app closed?")

    async def read_scene_id(self):
        await self.lamp.update_current_scene()
        return self.lamp.current_scene_id

    async def restore(self):
        if self.original is None:
            return
        print("\nRestoring the scene from the start ...")
        # Another scene first, so test colors and brightness are surely gone.
        if self.original != 0:
            await self.do("restore", self.lamp.select_scene(0))
        await self.do("restore", self.lamp.select_scene(self.original))


async def scan():
    return await BleakScanner.discover(
        timeout=SCAN_SECONDS, return_adv=True, service_uuids=[SERVICE_UUID]
    )


async def find(ask):
    print("Searching for lamps ...")
    found = [
        device
        for device, adv in (await scan()).values()
        if SERVICE_UUID in adv.service_uuids
    ]
    if len(found) <= 1:
        return found[0] if found else None
    for number, device in enumerate(found, 1):
        print(f"  {number}) {device.name} ({device.address})")
    while True:
        answer = await asyncio.to_thread(ask, "Which lamp? ")
        if answer.strip().isdigit() and 1 <= int(answer) <= len(found):
            return found[int(answer) - 1]


def finish(lines):
    """Print the report, save it, and offer to copy it."""
    text = "\n".join(["=== LAMP REPORT v1 ===", *lines, "=== END OF REPORT ==="])
    path = Path(tempfile.gettempdir()) / "lamp_report.txt"
    path.write_text(text + "\n", encoding="utf-8")
    print(f"\n\n{text}\n\nCopy everything from the first === to the last ===.")
    print(f"Also saved as {path}")
    if shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=text.encode(), check=False)
        print("It is already in your clipboard.")


async def main():
    print(__doc__)
    trace = Trace()
    logger = logging.getLogger("pylukeroberts")
    logger.setLevel(logging.DEBUG)
    logger.addHandler(trace)
    logger.propagate = False

    device = await find(input)
    if device is None:
        print("No lamp found. Is the phone app closed and the lamp powered?")
        return
    print(f"Using {device.name}")
    lamp = LuvoLamp(device)
    probe = Probe(lamp, trace)
    versions = ", ".join(
        f"{name} {version(name)}"
        for name in ("pylukeroberts", "bleak", "bleak-retry-connector")
    )
    probe.report.append(f"{versions}, {platform.platform()}")
    ending = "complete"
    try:
        await probe.basics()
        if "--status" in sys.argv[1:]:
            probe.report.append("round: status")
            await probe.status_visual()
            await probe.automatic(probe.status_table)
        else:
            await probe.visual()
            await probe.automatic(probe.hidden_state)
            await probe.automatic(probe.advertisements)
            await probe.security_code()
    except Quit:
        ending = "finished early"
    except asyncio.CancelledError:
        ending = "interrupted with Ctrl+C"
    except Exception as err:
        ending = f"stopped by an error: {probe.redact(err)}"
    probe.report.append(f"run: {ending}")
    await probe.restore()
    await lamp.stop()
    finish(probe.report)
    if "Ctrl+C" in ending:
        # A thread may still wait for input; a normal exit would hang on it.
        sys.stdout.flush()
        os._exit(130)


if __name__ == "__main__":
    asyncio.run(main())
