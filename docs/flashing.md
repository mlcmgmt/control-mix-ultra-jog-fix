# Dumping, flashing, and reverting

The DJControl Mix Ultra exposes the STM32 ROM DFU bootloader at
`0483:DF11` when you hold **Neural Mix** while powering on. The application
firmware is at `0x08000000`, 256 KB, and is fully readable/writable when RDP is
Level 0 (the stock unit tested here was Level 0).

## Requirements

- [`dfu-util`](https://dfu-util.sourceforge.net/) 0.10 or newer. Windows: use
  the prebuilt binary. macOS: `brew install dfu-util`. Linux: install it from
  your package manager.
- Python 3.8 or newer for `apply_patch.py`. A dump/flash-only workflow does not
  need Python.
- A USB-C data cable. Charge-only cables will not enumerate the controller.
- USB only. Bluetooth cannot flash the firmware.

Driver notes:

- Windows: if `dfu-util` reports it cannot open `0483:DF11`, bind the device to
  WinUSB with [Zadig](https://zadig.akeo.ie/), or run the shell as
  administrator.
- Linux: use `sudo` or a udev rule for the DFU device.

## 1. Enter DFU

1. Power the controller off.
2. Hold **Neural Mix**.
3. Power on while still holding it.
4. Release when the device enumerates.

Check:

```sh
dfu-util -l
# Found DFU: [0483:df11] ... "STM32  BOOTLOADER"
```

## 2. Dump your firmware

```sh
dfu-util -a 0 -s 0x08000000:0x40000 -U firmware_original.bin
```

The dump must be exactly **262144 bytes**. Record its hash:

```sh
sha256sum firmware_original.bin
```

The hash identifies your build. It does not have to match any value published
here: Hercules ships more than one stock revision, and the patcher does not
care which one you have.

Keep this file. It is the exact copy of your unit and the safest revert image.

## 3. Build the patched image

```sh
# See what the patcher found, without writing a file
python apply_patch.py --inspect firmware_original.bin

# Default: jog only
python apply_patch.py firmware_original.bin firmware_patched.bin

# Or select groups:
python apply_patch.py --pitch firmware_original.bin out.bin
python apply_patch.py --jog --pitch --deadzone firmware_original.bin out.bin
python apply_patch.py --all firmware_original.bin out.bin
```

The output names every changed byte, its flash address, and the sectors that
need erasing. If the patcher cannot find the code it changes, it stops with a
message saying what it expected. Nothing is written in that case.

## 4. Flash

The browser page at <https://cmu-mlcmgmt.pages.dev> does the safest write:
it erases only the sectors that change, writes only those, and reads them back
before reboot.

With `dfu-util`, a flash write always erases the range you give it, so build a
sector-sized image for each changed sector and write that range:

```sh
# The patcher prints the sectors that change, for example:
#   sectors : 0x08004000  (only these must be erased to write this image)

python apply_patch.py --jog --only-changed 0x08004000 \
    firmware_original.bin sector-08004000.bin

dfu-util -a 0 -s 0x08004000:16384 -D sector-08004000.bin
```

Repeat for each sector the patcher listed (usually one, never more than two).

Writing the whole image also works, and erases every sector including the
vector table. That is what earlier versions documented and it is how the
first patches were validated, but it is less safe:

```sh
dfu-util -a 0 -s 0x08000000:0x40000 -D firmware_patched.bin
```

`dfu-util` may print `Warning: Invalid DFU suffix signature` for a raw `.bin`.
That is normal; the download still succeeds.

## 5. Verify the write

```sh
dfu-util -a 0 -s 0x08000000:0x40000 -U firmware_readback.bin
python apply_patch.py --inspect firmware_readback.bin
```

The patcher should report the groups you selected. Comparing the SHA-256 with
`firmware_patched.bin` is also fine. For a sector-granular write, read back the
same sector range instead of the whole flash:

```sh
dfu-util -a 0 -s 0x08004000:16384 -U sector-readback.bin
cmp sector-08004000.bin sector-readback.bin
```

Power-cycle normally. The patched firmware is now running.

## 6. Revert

Flash your own dump back. This restores exactly what your unit had, whatever
its hash:

```sh
dfu-util -a 0 -s 0x08000000:0x40000 -D firmware_original.bin
```

Or undo only the patches:

```sh
python apply_patch.py --revert firmware_patched.bin firmware_reverted.bin
```

## Notes

- The ROM bootloader lives in system memory and is not modified by this patch,
  so recovery does not depend on the application firmware booting.
- The patcher never rewrites the first sector (vector table and startup code).
  A failed write can still leave the controller unable to start normally; go
  back into update mode and write again.
- Do not interrupt power during a DFU write.
