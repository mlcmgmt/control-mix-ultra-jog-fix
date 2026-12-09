"""Offline checks for apply_patch.py against every image in the parent folder."""
import hashlib
import itertools
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Firmware images are never committed. Point this at the folder that holds your
# own dumps: python tools/test_apply_patch.py D:\path\to\images
IMAGE_DIR = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT
if not (IMAGE_DIR / "firmware_original.bin").is_file():
    raise SystemExit(
        f"firmware_original.bin not found in {IMAGE_DIR}. Pass the folder that "
        "holds your firmware images as the first argument."
    )
import apply_patch as ap

stock = (IMAGE_DIR / "firmware_original.bin").read_bytes()
firmware = ap.load(stock)

REFERENCE = {
    "jog": "firmware_patch3.bin",
    "jog + pitch": "firmware_patch4.bin",
    "jog + pitch + deadzone": "firmware_patch5.bin",
}

failures = 0


def check(label, condition, detail=""):
    global failures
    status = "ok  " if condition else "FAIL"
    if not condition:
        failures += 1
    print(f"{status} {label}{('  ' + detail) if detail and not condition else ''}")


ALL_GROUPS = {"jog", "pitch", "deadzone"}


def as_state(groups):
    return {name: name in groups for name in ("jog", "pitch", "deadzone")}


for count in range(len(ALL_GROUPS) + 1):
    for combo in itertools.combinations(sorted(ALL_GROUPS), count):
        groups = set(combo)
        image, changes = ap.build(firmware, groups)
        ap.verify(firmware, image, as_state(groups))
        rebuilt = ap.load(stock[:firmware.start] + image)
        check(f"build {ap.describe(groups):26s} -> state matches",
              rebuilt.state() == as_state(groups))
        name = ap.describe(groups)
        if name in REFERENCE:
            ref = (IMAGE_DIR / REFERENCE[name]).read_bytes()
            check(f"build {name:26s} -> byte-identical to {REFERENCE[name]}",
                  image == ref)

# Every patched group can be removed again.
for groups in ({"jog"}, {"jog", "pitch"}, ALL_GROUPS):
    image, _ = ap.build(firmware, groups)
    patched = ap.load(stock[:firmware.start] + image)
    reverted, changes = ap.build(patched, set())
    expected = 2 * ("jog" in groups) + 2 * ("pitch" in groups) + 12 * ("deadzone" in groups)
    check(f"revert {ap.describe(groups):26s} -> stock",
          reverted == firmware.image and len(changes) == expected,
          f"{len(changes)} changes, expected {expected}")

# Re-applying is a no-op.
for groups in ({"jog"}, {"pitch"}, {"deadzone"}, ALL_GROUPS):
    image, _ = ap.build(firmware, groups)
    patched = ap.load(stock[:firmware.start] + image)
    again, changes = ap.build(patched, groups)
    check(f"idempotent {ap.describe(groups):24s} -> no changes", again == image and not changes)

# Groups never touch each other's bytes.
gates = {g.offset for g in firmware.gates}
zones = set(firmware.zones)
jog_only, _ = ap.build(firmware, {"jog"})
diff = {i for i in range(ap.FLASH_SIZE) if jog_only[i] != firmware.image[i]}
check("jog-only build touches only the two gate bytes", diff == gates)
zones_only, _ = ap.build(firmware, {"pitch", "deadzone"})
diff = {i for i in range(ap.FLASH_SIZE) if zones_only[i] != firmware.image[i]}
check("zone patches touch only table entries", diff == zones)

# Sectors reported for erase. The jog gates sit in sector 1 (0x08004000), so
# the vector table in sector 0 stays intact.
sectors = ap.changed_sectors(firmware, jog_only)
check("jog patch erases only sector 1", sectors == [0x08004000], str(sectors))
check("jog patch leaves the vector table untouched",
      0x08000000 not in sectors, str(sectors))
all_image, _ = ap.build(firmware, ALL_GROUPS)
sectors = ap.changed_sectors(firmware, all_image)


def sector_of(offset: int) -> int:
    return max(base for base in ap.SECTORS if base - ap.FLASH_BASE <= offset)


expected = sorted({sector_of(g.offset) for g in firmware.gates}
                  | {sector_of(z) for z in firmware.zones})
check("all groups erase exactly the sectors they touch",
      sectors == expected, f"{sectors} vs {expected}")
check("the vector table sector is never erased",
      ap.FLASH_BASE not in sectors, str(sectors))
check("the 64K and 128K sectors are never erased",
      not any(s >= 0x08010000 for s in sectors), str(sectors))
# Refusals: anything unexpected must stop, never guess.
corrupt = bytearray(stock)
corrupt[0x608D] = 0xD0
try:
    ap.load(bytes(corrupt))
    check("refuses an unknown gate byte", False)
except ap.PatchRefused as exc:
    check("refuses an unknown gate byte", "unexpected branch byte 0xD0" in str(exc), str(exc))

corrupt = bytearray(stock)
corrupt[0xB756 + 4] = 0x20
try:
    ap.load(bytes(corrupt))
    check("refuses an unknown dead-zone value", False)
except ap.PatchRefused as exc:
    check("refuses an unknown dead-zone value", "dead-zone table" in str(exc), str(exc))

try:
    ap.load(b"\x00" * ap.FLASH_SIZE)
    check("refuses a non-Mix-Ultra image", False)
except ap.PatchRefused as exc:
    check("refuses a non-Mix-Ultra image", exc.code == 1, str(exc))

try:
    ap.load(b"\x01\x02\x03")
    check("refuses a tiny file", False)
except ap.PatchRefused as exc:
    check("refuses a tiny file", exc.code == 1, str(exc))

# A wrapped .dfu is accepted, and the patched output keeps the same wrapper.
element = (b"\x01\x00" + b"\x00" * 3 + (0x08000000).to_bytes(4, "little")
           + len(stock).to_bytes(4, "little") + stock)
wrapped = element
firmware_df = ap.load(wrapped)
check(".dfu wrapper is located", firmware_df.start == 13, str(firmware_df.start))
image, _ = ap.build(firmware_df, {"jog"})
check(".dfu build matches the raw build", image == jog_only)

# Two handlers in one container must not be treated as a single image.
doubled = bytearray(stock)
doubled[0x10000:0x10000 + len(ap.HANDLER_PROLOGUE)] = ap.HANDLER_PROLOGUE
try:
    ap.load(bytes(doubled) + b"")
    check("refuses a duplicated handler", False)
except ap.PatchRefused as exc:
    check("refuses a duplicated handler", "appears 2 times" in str(exc), str(exc))

print()
print("FAILURES:", failures)
sys.exit(1 if failures else 0)

