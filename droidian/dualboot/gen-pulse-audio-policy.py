#!/usr/bin/env python3
"""Generate trimmed PulseAudio droid audio policy XML without touching baselines."""
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

SRC = Path("/usr/local/share/berlin-voice/audio_policy_configuration.xml")
DST = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("/etc/pulse/berlin-audio-policy.xml")

REMOVE_ATTACHED = {
    "Built-In Back Mic",
    "FM tuner",
}

REMOVE_DEVICE_PORTS = {
    "Line Out",
    "Dock Headset",
    "BT SCO",
    "BT SCO Headset",
    "BT SCO Car Kit",
    "Proxy",
    "HDMI Out",
    "USB Device Out",
    "USB Headset Out",
    "Built-In Back Mic",
    "BT SCO Headset Mic",
    "FM tuner",
    "USB Device In",
    "USB Headset In",
}

REMOVE_ROUTE_SINKS = {
    "Line Out",
    "Dock Headset",
    "BT SCO",
    "BT SCO Headset",
    "BT SCO Car Kit",
    "USB Device Out",
    "USB Headset Out",
    "Proxy",
    "HDMI Out",
    "fm input",
    "hifi_input",
}

REMOVE_MIX_PORTS = {
    "deep_buffer",
}

REMOVE_ROUTE_SOURCES = {
    "deep_buffer",
    "Built-In Back Mic",
    "BT SCO Headset Mic",
    "USB Device In",
    "USB Headset In",
}


def main() -> None:
    if not SRC.is_file():
        raise SystemExit(f"Missing source: {SRC}")

    tree = ET.parse(SRC)
    root = tree.getroot()

    primary = None
    for module in root.findall("./modules/module"):
        if module.get("name") == "primary":
            primary = module
            break
    if primary is None:
        raise SystemExit("primary module not found in audio_policy_configuration.xml")

    attached = primary.find("attachedDevices")
    if attached is not None:
        for item in list(attached.findall("item")):
            if (item.text or "").strip() in REMOVE_ATTACHED:
                attached.remove(item)

    mix_ports = primary.find("mixPorts")
    if mix_ports is not None:
        for port in list(mix_ports.findall("mixPort")):
            if port.get("name") in REMOVE_MIX_PORTS:
                mix_ports.remove(port)

    device_ports = primary.find("devicePorts")
    if device_ports is not None:
        for port in list(device_ports.findall("devicePort")):
            if port.get("tagName") in REMOVE_DEVICE_PORTS:
                device_ports.remove(port)

    routes = primary.find("routes")
    if routes is not None:
        for route in list(routes.findall("route")):
            if route.get("sink") in REMOVE_ROUTE_SINKS:
                routes.remove(route)
                continue
            sources = route.get("sources")
            if sources is not None:
                kept = [
                    s.strip()
                    for s in sources.split(",")
                    if s.strip() and s.strip() not in REMOVE_ROUTE_SOURCES
                ]
                route.set("sources", ",".join(kept))

    DST.parent.mkdir(parents=True, exist_ok=True)
    tree.write(DST, encoding="utf-8", xml_declaration=True)
    DST.chmod(0o644)
    ET.parse(DST)
    print(f"Wrote trimmed PulseAudio policy -> {DST} (XML_OK)")


if __name__ == "__main__":
    main()
