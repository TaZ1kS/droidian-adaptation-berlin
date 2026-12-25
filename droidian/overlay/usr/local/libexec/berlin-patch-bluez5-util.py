#!/usr/bin/env python3
"""Patch PulseAudio 14.2 libbluez5-util.so to prevent unrelated BlueZ device
removals from tearing down active HFP audio cards.

In libbluez5-util.so (14.2-2+droidian4), device_unlink_cb (0x9660) never
checks whether the unlinked device matches card->transport->device before
calling hf_audio_agent_card_removed (0x9548). Real headset disconnects are
already reported by berlin-hfp-ag via org.ofono.HandsfreeAudioManager.CardRemoved.

Writes a patched copy to /usr/local/lib/berlin-pulse/libbluez5-util.so without
modifying the dpkg-owned original.
"""

import os
import sys

SRC = "/usr/lib/pulse-14.2/modules/libbluez5-util.so"
DST_DIR = "/usr/local/lib/berlin-pulse"
DST = os.path.join(DST_DIR, "libbluez5-util.so")

OFFSET = 0x9670
ORIG_SEQ = bytes.fromhex(
    "210100b4"  # cbz x1, 0x9694
    "220300b4"  # cbz x2, 0x96d8
    "400440a9"  # ldp x0, x1, [x2]
    "b3ffff97"  # bl  0x9548 (hf_audio_agent_card_removed)
)
PATCH_SEQ = bytes.fromhex(
    "210100b4"  # cbz x1, 0x9694
    "220300b4"  # cbz x2, 0x96d8
    "400440a9"  # ldp x0, x1, [x2]
    "1f2003d5"  # nop
)


def main():
    with open(SRC, "rb") as f:
        data = bytearray(f.read())

    actual = bytes(data[OFFSET : OFFSET + len(ORIG_SEQ)])
    if actual == PATCH_SEQ:
        print("Already patched in source.")
    elif actual == ORIG_SEQ:
        data[OFFSET : OFFSET + len(ORIG_SEQ)] = PATCH_SEQ
    else:
        print(
            f"ERROR: unexpected bytes at {hex(OFFSET)}: {actual.hex()}",
            file=sys.stderr,
        )
        return 1

    os.makedirs(DST_DIR, exist_ok=True)
    tmp = DST + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, DST)
    print(f"Wrote patched library: {DST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
