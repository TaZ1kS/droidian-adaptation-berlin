#!/usr/bin/env python3
"""Create /etc/pulse/default.pa from default.pa.droid without legacy fake.sco devices."""
from pathlib import Path
import sys

SRC = Path("/usr/lib/pulseaudio-config-droid/default.pa.droid")
DST = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/etc/pulse/default.pa")

OLD_BLOCK = (
    "### Fake sink and source used by HSP\n"
    "load-module module-null-sink sink_name=sink.fake.sco rate=8000 channels=1\n"
    "load-module module-null-source source_name=source.fake.sco rate=8000 channels=1"
)

NEW_BLOCK = (
    "### Fake sink and source used by HSP\n"
    "# Disabled on berlin: legacy Ubuntu Touch HSP dummy sink/source\n"
    "#load-module module-null-sink sink_name=sink.fake.sco rate=8000 channels=1\n"
    "#load-module module-null-source source_name=source.fake.sco rate=8000 channels=1"
)


def main() -> None:
    if not SRC.is_file():
        raise SystemExit(f"Missing source: {SRC}")

    text = SRC.read_text(encoding="utf-8")
    if NEW_BLOCK in text:
        updated = text
    elif OLD_BLOCK in text:
        updated = text.replace(OLD_BLOCK, NEW_BLOCK, 1)
    else:
        raise SystemExit("Expected fake.sco block not found in default.pa.droid")

    if ".ifexists /etc/pulse/arm_droid_card_custom.pa" not in updated:
        raise SystemExit("arm_droid_card_custom.pa hook missing in default.pa.droid")

    if DST.is_symlink():
        DST.unlink()
    DST.write_text(updated, encoding="utf-8")
    DST.chmod(0o644)
    print(f"Wrote patched PulseAudio config -> {DST}")


if __name__ == "__main__":
    main()
