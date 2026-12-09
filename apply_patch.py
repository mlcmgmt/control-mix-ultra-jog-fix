#!/usr/bin/env python3
"""Apply DJControl Mix Ultra jog, pitch, and dead-zone patches to a stock dump.

The patcher is version agnostic. It does not compare the SHA-256 of the whole
dump with a known image. It finds the code that needs changing by signature,
checks every byte it touches, and refuses anything that does not look exactly
like the code it already knows.

Default behavior is the jog-ring fix only, matching the original project.

Examples:
    python apply_patch.py firmware_original.bin firmware_patched.bin
    python apply_patch.py --pitch firmware_original.bin firmware_patched.bin
    python apply_patch.py --jog --pitch --deadzone firmware_original.bin out.bin
    python apply_patch.py --all firmware_original.bin out.bin
    python apply_patch.py --revert firmware_patched.bin out.bin

Use --inspect to only report what the patcher found, without writing a file.

Exit codes:
    0  image written, or all requested groups were already applied
    1  the image is not a Mix Ultra firmware image
    2  an anchor was missing, ambiguous, or its bytes were unexpected
    3  the patched image failed its own check, nothing was written
"""

import argparse
import hashlib
import sys
from dataclasses import dataclass
from pathlib import Path

FLASH_BASE = 0x08000000
FLASH_SIZE = 0x40000

# F4 flash sectors of the DJControl Mix Ultra (4 x 16K, 64K, 128K).
SECTORS = [0x08000000, 0x08004000, 0x08008000, 0x0800C000, 0x08010000, 0x08020000]


class PatchRefused(Exception):
    """The image cannot be patched safely."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# Container. Accepts a raw .bin, or a .dfu file with the DfuSe header intact.
# ---------------------------------------------------------------------------
def image_start(data: bytes) -> int:
    """Return the offset of the 0x08000000 flash content inside `data`."""
    if len(data) == FLASH_SIZE:
        _require_thumb_entry(data, 0)
        return 0
    # DfuSe element: bElementAddress[0:2] = 01 00, 3 reserved bytes, 4-byte
    # address, 4-byte size, then the data. Header elements (01 00) carry the
    # hardware ID; the image element holds the flash content.
    marker = bytes.fromhex("0100")
    pos = data.find(marker)
    while pos != -1:
        if pos + 1 + 3 + 4 + 4 <= len(data):
            address = int.from_bytes(data[pos + 5:pos + 9], "little")
            start = pos + 13
            if address == FLASH_BASE and start < len(data) and _looks_thumb(data, start):
                return start
        pos = data.find(marker, pos + 1)
    size_note = ("" if len(data) != FLASH_SIZE
                 else " The size is right but the first bytes are not a CPU entry point.")
    raise PatchRefused(
        "Not a DJControl Mix Ultra image: no valid CPU entry point for "
        "0x08000000. Use a raw 256 KB dump or the original .dfu file."
        + size_note,
        code=1,
    )


def _looks_thumb(data: bytes, offset: int) -> bool:
    sp = int.from_bytes(data[offset:offset + 4], "little")
    reset = int.from_bytes(data[offset + 4:offset + 8], "little")
    return bool(sp & 0x2FFE0000 == 0x20000000 and reset & 0xFFFF0001 == 0x08000001)


def _require_thumb_entry(data: bytes, offset: int) -> None:
    if not _looks_thumb(data, offset):
        raise PatchRefused(
            "Not a DJControl Mix Ultra image: the first bytes are not a valid "
            "stack pointer and reset vector for 0x08000000.",
            code=1,
        )


# ---------------------------------------------------------------------------
# Anchors. These are byte signatures, not addresses.
# ---------------------------------------------------------------------------
# Prologue of the function that turns encoder edges into MIDI.
# push {r1-r11, lr} ; movs r5,#0 ; ldr r6,=table ; ldr.w r9,=state ; movs r4,r0
# mov r10,r5 ; ldrb r0,[r3,r5] ; cmp r0,#0 ; beq <next channel> ; ...
HANDLER_PROLOGUE = bytes.fromhex(
    "2de9fc5f0025474edff81c910446aa46705d00287ed0775d06f805a04ff00008"
)
# Inside the handler, each channel does: load last tick, load current tick,
# subtract, compare with the minimum interval, then branch to the update path.
GATE_LEFT = bytes.fromhex("d4f8d811d4f8e001411a") + bytes.fromhex("0229")
GATE_RIGHT = bytes.fromhex("d4f8dc11d4f8e401411a") + bytes.fromhex("0229")
# What follows the branch: send the packet, then jump past the update path.
SEND_LEFT = bytes.fromhex("c4f8d80163e0d4f8e001c4f8d80111e0")
SEND_RIGHT = bytes.fromhex("c4f8dc0150e0d4f8e401c4f8dc01")
# The 16-bit branch uses the comparison register in its first byte. Stock is
# 0x02D9 (bls, "skip slow edges"). The fix is 0x02E0 (b, "always send").
GATE_STOCK = 0xD9
GATE_FIXED = 0xE0
GATE_KNOWN = {GATE_STOCK, GATE_FIXED}

# Dead-zone table: 14 absolute controls, 13 spaces of alignment padding before
# it, each entry a byte. Entries 4 and 5 are the two pitch faders.
DEADZONE_COUNT = 14
DEADZONE_PAD = b"\x20" * 13
PITCH_SLOTS = (4, 5)
OTHER_SLOTS = (0, 1, 2, 3, 6, 7, 8, 9, 10, 11, 12, 13)
STOCK_ZONE = 0x80
PITCH_FIXED = 0x40
ZONE_FIXED = 0x60
ZONE_KNOWN = {0x80, 0x40, 0x60}


def find_all(data: bytes, pattern: bytes, lo: int = 0) -> list[int]:
    out = []
    pos = data.find(pattern, lo)
    while pos != -1:
        out.append(pos)
        pos = data.find(pattern, pos + 1)
    return out


@dataclass
class JogGate:
    offset: int      # file offset of the branch byte (D9 / E0)
    side: str        # "left" or "right"

    @property
    def address(self) -> int:
        return FLASH_BASE + self.offset


def find_jog_gates(image: bytes) -> list[JogGate]:
    handlers = find_all(image, HANDLER_PROLOGUE)
    if not handlers:
        raise PatchRefused(
            "jog gates: the encoder handler was not found. This firmware does "
            "not contain the code this patch changes."
        )
    if len(handlers) > 1:
        raise PatchRefused(
            f"jog gates: the encoder handler appears {len(handlers)} times. "
            "This does not look like a single firmware image; refusing."
        )
    found: dict[str, list[int]] = {"left": [], "right": []}
    rejected: dict[str, list[int]] = {"left": [], "right": []}
    for handler in handlers:
        window = image[handler:handler + 0x400]
        for side, key, send in (("left", GATE_LEFT, SEND_LEFT),
                                ("right", GATE_RIGHT, SEND_RIGHT)):
            for rel in find_all(window, key):
                # The conditional branch sits right in front of the send path;
                # its second byte is the one that gets patched.
                send_at = window.find(send, rel)
                if send_at == -1 or send_at > rel + len(key) + 8:
                    continue
                branch = handler + send_at - 1
                if branch + 1 + len(send) > len(image):
                    continue
                if image[branch + 1:branch + 1 + len(send)] != send:
                    continue
                if image[branch] in GATE_KNOWN:
                    found[side].append(branch)
                else:
                    rejected[side].append(branch)
    gates = []
    for side, offsets in found.items():
        unique = sorted(set(offsets))
        if not unique and rejected[side]:
            branch = rejected[side][0]
            raise PatchRefused(
                f"jog {side} gate at 0x{branch:06X}: unexpected branch byte "
                f"0x{image[branch]:02X}. Expected 0x{GATE_STOCK:02X} (stock) "
                f"or 0x{GATE_FIXED:02X} (already patched). This firmware "
                "changed the jog code; refusing to guess."
            )
        if len(unique) != 1:
            raise PatchRefused(
                f"jog gates: the {side} gate matched {len(unique)} times. "
                "Refusing to guess which one is real."
            )
        gates.append(JogGate(unique[0], side))
    if gates[0].offset > gates[1].offset:
        gates.reverse()
    return gates


def find_deadzone(image: bytes) -> list[int]:
    """Return the 14 file offsets of the dead-zone table entries."""
    hits = []
    for pad in find_all(image, DEADZONE_PAD):
        start = pad + len(DEADZONE_PAD)
        chunk = image[start:start + DEADZONE_COUNT]
        if len(chunk) != DEADZONE_COUNT:
            continue
        if not all(value in ZONE_KNOWN for value in chunk):
            continue
        # The two pitch entries are followed by the other ten zones; the table
        # ends before the floating point constants, which are not entries.
        if chunk[PITCH_SLOTS[0]] not in (STOCK_ZONE, PITCH_FIXED) or \
           chunk[PITCH_SLOTS[1]] not in (STOCK_ZONE, PITCH_FIXED):
            continue
        if chunk[6] not in (STOCK_ZONE, ZONE_FIXED):
            continue
        hits.append(start)
    hits = sorted(set(hits))
    if len(hits) != 1:
        raise PatchRefused(
            f"dead-zone table: matched {len(hits)} times. Refusing to guess."
        )
    return [hits[0] + index for index in range(DEADZONE_COUNT)]


# ---------------------------------------------------------------------------
# Read and change state
# ---------------------------------------------------------------------------
@dataclass
class Firmware:
    data: bytes
    start: int
    gates: list[JogGate]
    zones: list[int]

    @property
    def image(self) -> bytes:
        return self.data[self.start:self.start + FLASH_SIZE]

    def state(self) -> dict[str, bool]:
        return {
            "jog": all(self.image[gate.offset] == GATE_FIXED for gate in self.gates),
            "pitch": all(self.image[self.zones[i]] == PITCH_FIXED for i in PITCH_SLOTS),
            "deadzone": all(self.image[self.zones[i]] == ZONE_FIXED for i in OTHER_SLOTS),
        }


def load(data: bytes) -> Firmware:
    start = image_start(data)
    image = data[start:start + FLASH_SIZE]
    if len(image) != FLASH_SIZE:
        raise PatchRefused(
            f"Not a DJControl Mix Ultra image: flash content is {len(image)} "
            f"bytes, expected {FLASH_SIZE}.",
            code=1,
        )
    return Firmware(data, start, find_jog_gates(image), find_deadzone(image))


def describe(state) -> str:
    names = ("jog", "pitch", "deadzone")
    if isinstance(state, dict):
        parts = [name for name in names if state[name]]
    else:
        parts = [name for name in names if name in state]
    return " + ".join(parts) if parts else "stock"


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
def build(firmware: Firmware, groups: set[str]) -> tuple[bytes, list[tuple[int, int, int]]]:
    """Return the patched image and a list of (offset, before, after).

    `groups` are switched on; every other group is switched off. Passing an
    empty set restores the stock bytes for all three groups.
    """
    image = bytearray(firmware.image)
    changes: list[tuple[int, int, int]] = []

    def write(index: int, value: int, label: str) -> None:
        before = image[index]
        if before == value:
            return
        image[index] = value
        changes.append((index, before, value))

    for gate in firmware.gates:
        before = image[gate.offset]
        if before not in GATE_KNOWN:
            raise PatchRefused(
                f"jog {gate.side} gate at 0x{gate.offset:06X}: unexpected byte "
                f"0x{before:02X}. Expected 0x{GATE_STOCK:02X} (stock) or "
                f"0x{GATE_FIXED:02X} (already patched)."
            )
        if "jog" in groups:
            write(gate.offset, GATE_FIXED, f"jog {gate.side}")
        elif before == GATE_FIXED:
            write(gate.offset, GATE_STOCK, f"jog {gate.side} (revert)")

    for slot_index, slot in enumerate(firmware.zones):
        before = image[slot]
        if before not in ZONE_KNOWN:
            raise PatchRefused(
                f"dead zone entry {slot_index} at 0x{slot:06X}: unexpected value "
                f"0x{before:02X}. Expected one of 0x80, 0x40, 0x60."
            )
        if slot_index in PITCH_SLOTS:
            group, target = "pitch", PITCH_FIXED
        else:
            group, target = "deadzone", ZONE_FIXED
        if group in groups:
            write(slot, target, f"{group} entry {slot_index}")
        elif before == target:
            write(slot, STOCK_ZONE, f"{group} entry {slot_index} (revert)")

    return bytes(image), changes


def verify(firmware: Firmware, image: bytes, expected: dict[str, bool]) -> None:
    """Re-run every check on the built image before anything is written."""
    if len(image) != FLASH_SIZE:
        raise PatchRefused("built image has the wrong size", code=3)
    rebuilt = load(firmware.data[:firmware.start] + image)
    if rebuilt.state() != expected:
        raise PatchRefused(
            f"built image reports {describe(rebuilt.state())} but "
            f"{describe(expected)} was requested",
            code=3,
        )
    # Only the patch bytes may differ from the input.
    allowed = {gate.offset for gate in firmware.gates}
    allowed |= set(firmware.zones)
    for index in range(FLASH_SIZE):
        if image[index] != firmware.image[index] and index not in allowed:
            raise PatchRefused(
                f"built image changed byte 0x{index:06X} outside the patches",
                code=3,
            )
    # The first sector holds the vector table and startup code; never rewrite it.
    if FLASH_BASE in changed_sectors(firmware, image):
        raise PatchRefused(
            "this build would rewrite the first flash sector (startup code); refusing",
            code=3,
        )
    # The nibble that selects the branch condition must survive: patched
    # branches are still `cmp r1,#2` + conditional branch.
    for gate in rebuilt.gates:
        if image[gate.offset - 1] != 0x02:
            raise PatchRefused(
                f"jog {gate.side} branch lost its comparison at 0x{gate.offset:06X}",
                code=3,
            )


def changed_sectors(firmware: Firmware, image: bytes) -> list[int]:
    """Flash sectors that the patch touches, as 0x08xxxxxx addresses."""
    sectors = []
    for index, base in enumerate(SECTORS):
        offset = base - FLASH_BASE
        end = (SECTORS[index + 1] - FLASH_BASE) if index + 1 < len(SECTORS) else FLASH_SIZE
        if firmware.image[offset:end] != image[offset:end]:
            sectors.append(base)
    return sectors


def sector_size(base: int) -> int:
    index = SECTORS.index(base)
    if index + 1 < len(SECTORS):
        return SECTORS[index + 1] - base
    return FLASH_BASE + FLASH_SIZE - base


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("source", nargs="?", default="firmware_original.bin")
    ap.add_argument("output", nargs="?", default="firmware_patched.bin")
    ap.add_argument("--jog", action="store_true", help="apply the jog-ring fix")
    ap.add_argument("--pitch", action="store_true", help="apply pitch dead-zone fix")
    ap.add_argument("--deadzone", action="store_true", help="apply the other 12 dead zones")
    ap.add_argument("--all", action="store_true", help="apply jog + pitch + deadzone")
    ap.add_argument("--revert", action="store_true",
                    help="remove every group present in the image")
    ap.add_argument("--inspect", action="store_true",
                    help="report what was found and exit without writing")
    ap.add_argument("--only-changed", metavar="SECTOR",
                    help="for dfu-util: write just one changed sector, padded to "
                         "its full size, to start at SECTOR. Use the sector "
                         "address printed by a normal run, for example 0x08004000.")
    args = ap.parse_args()

    src = Path(args.source)
    if not src.is_file():
        print(f"error: {src} not found", file=sys.stderr)
        return 1

    raw = src.read_bytes()
    try:
        firmware = load(raw)
        found = firmware.state()

        if args.revert:
            groups = set()
        elif args.all:
            groups = {"jog", "pitch", "deadzone"}
        else:
            groups = {name for name in ("jog", "pitch", "deadzone") if getattr(args, name)}
            if not groups:
                groups = {"jog"}  # backward-compatible default

        print(f"source   : {src}  {len(raw)} bytes  sha256 {hashlib.sha256(raw).hexdigest()}")
        print(f"image at : file offset 0x{firmware.start:06X}")
        print(f"detected : {describe(found)}")
        for gate in firmware.gates:
            print(f"  jog {gate.side:5s} gate   file 0x{gate.offset:06X}  "
                  f"flash 0x{gate.address:08X}  0x{firmware.image[gate.offset]:02X}")
        table = firmware.zones[0]
        values = " ".join(f"{firmware.image[z]:02X}" for z in firmware.zones)
        print(f"  dead zones     file 0x{table:06X}  flash 0x{FLASH_BASE + table:08X}  {values}")

        if args.inspect:
            print("inspect  : no file written")
            return 0

        image, changes = build(firmware, groups)
        verify(firmware, image, {name: name in groups
                                 for name in ("jog", "pitch", "deadzone")})
    except PatchRefused as exc:
        print(f"refused  : {exc}", file=sys.stderr)
        return exc.code

    out = Path(args.output)
    if changes and args.only_changed:
        base = args.only_changed.lower()
        try:
            sector = int(base, 0)
        except ValueError:
            sector = int(base, 16)
        if sector not in changed_sectors(firmware, image):
            raise SystemExit(
                f"--only-changed: sector 0x{sector:08X} is not changed by these "
                "groups. Changed sectors: "
                + ", ".join(f"0x{s:08X}" for s in changed_sectors(firmware, image))
            )
        begin = sector - FLASH_BASE
        size = sector_size(sector)
        out.write_bytes(bytes(image[begin:begin + size]))
        print(f"output   : {out}  {size} bytes for sector 0x{sector:08X}")
        print("flash    : dfu-util -a 0 -s "
              f"0x{sector:08X}:{size} -D {out.name}")
    elif changes:
        out.write_bytes(raw[:firmware.start] + image + raw[firmware.start + FLASH_SIZE:])
        sectors = changed_sectors(firmware, image)
        print(f"output   : {out}  sha256 {hashlib.sha256(out.read_bytes()).hexdigest()}")
        print(f"groups   : {describe(groups)}")
        for index, before, after in changes:
            print(f"  file 0x{index:06X}  flash 0x{FLASH_BASE + index:08X}  "
                  f"0x{before:02X} -> 0x{after:02X}")
        print(f"verify   : {len(changes)} bytes changed, all inside the patch anchors")
        print("sectors  : " + ", ".join(f"0x{base:08X}" for base in sectors)
              + "  (only these must be erased to write this image)")
    else:
        print(f"output   : nothing to do, image already {describe(groups)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
