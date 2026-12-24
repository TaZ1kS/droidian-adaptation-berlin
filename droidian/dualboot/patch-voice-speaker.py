#!/usr/bin/env python3
"""Generate boosted voice-call speakerphone mixer_paths.xml without touching baseline."""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

SRC = Path("/usr/lib/berlin-audio/mixer_paths.xml")
DST = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/usr/local/share/berlin-voice/mixer_paths.xml")

OLD_BLOCK = (
    '    <path name="voice-speaker">\n'
    '        <ctl name="SPK PCM Soft Ramp" value="15ms" />\n'
    '        <path name="speaker-mono" />\n'
    '    </path>'
)

NEW_BLOCK = (
    '    <path name="voice-speaker">\n'
    '        <ctl name="SPK PCM Soft Ramp" value="15ms" />\n'
    '        <path name="speaker-mono" />\n'
    '        <ctl name="SPK Digital PCM Volume" value="849" />\n'
    '        <ctl name="SPK AMP PCM Gain" value="19" />\n'
    '    </path>'
)


def main() -> None:
    if not SRC.is_file():
        raise SystemExit(f"Missing source: {SRC}")

    text = SRC.read_text(encoding="utf-8")
    if NEW_BLOCK in text:
        updated = text
        print("Source already contains boosted voice-speaker block.")
    elif OLD_BLOCK in text:
        updated = text.replace(OLD_BLOCK, NEW_BLOCK, 1)
    else:
        raise SystemExit("Expected voice-speaker block not found")

    ET.fromstring(updated)
    DST.parent.mkdir(parents=True, exist_ok=True)
    DST.write_text(updated, encoding="utf-8")
    DST.chmod(0o644)
    ET.parse(DST)
    print(f"Wrote boosted mixer_paths.xml -> {DST} (XML_OK)")


if __name__ == "__main__":
    main()
