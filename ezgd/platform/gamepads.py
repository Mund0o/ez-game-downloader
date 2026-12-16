"""Read Linux gamepad capabilities without opening any input devices."""

import struct
from pathlib import Path

BTN_JOYSTICK, BTN_GAMEPAD = 0x120, 0x130
BTN_DPAD = {0x220: "up", 0x221: "down", 0x222: "left", 0x223: "right"}
ABS_X, ABS_Y, ABS_Z, ABS_RZ, ABS_HAT0X, ABS_HAT0Y = 0x00, 0x01, 0x02, 0x05, 0x10, 0x11


def _sys_id(sys_event_dir: Path) -> tuple[int, int]:
    try:
        d = sys_event_dir / "device" / "id"
        return int((d / "vendor").read_text(), 16), int((d / "product").read_text(), 16)
    except (OSError, ValueError):
        return 0, 0


def _bits(text: str) -> int:
    """A /sys capabilities bitmap ("hex words, most significant first") as one integer."""
    n = 0
    for word in text.split():
        n = (n << (8 * struct.calcsize("l"))) | int(word, 16)
    return n


def is_gamepad(sys_event_dir: Path) -> bool:
    return has_gamepad_controls(sys_event_dir / "device")


def has_gamepad_controls(device_dir: Path) -> bool:
    """Use the same device criteria for navigation and in-game diagnostics."""
    try:
        caps = device_dir / "capabilities"
        keys = _bits((caps / "key").read_text())
        axes = _bits((caps / "abs").read_text())
    except (OSError, ValueError):
        return False
    buttons = bool(keys >> BTN_GAMEPAD & 1 or keys >> BTN_JOYSTICK & 1)
    # Some retro USB pads have a digital D-pad and no analog axes. Exclude keyboards
    # advertising an entire key range (including emulated controller buttons).
    digital = all(keys >> code & 1 for code in BTN_DPAD) and not (keys >> 30 & 1)
    return buttons and bool(axes >> ABS_X & 1 or axes >> ABS_HAT0X & 1 or digital)


def gamepad_nodes() -> list[tuple[str, str]]:
    """(/dev/input/eventN, name) of every game controller, found through /sys."""
    return [(path, name) for path, name, _v, _p, _k in gamepad_info()]


def gamepad_info() -> list[tuple[str, str, int, int, int]]:
    """(/dev/input/eventN, name, vendor, product, key bits) of every game controller."""
    out = []
    base = Path("/sys/class/input")
    if not base.is_dir():
        return out
    for d in sorted(base.glob("event*")):
        if is_gamepad(d):
            try:
                name = (d / "device" / "name").read_text().strip()
            except OSError:
                name = d.name
            try:
                keys = _bits((d / "device" / "capabilities" / "key").read_text())
            except (OSError, ValueError):
                keys = 0
            vendor, product = _sys_id(d)
            out.append((f"/dev/input/{d.name}", name, vendor, product, keys))
    return out
