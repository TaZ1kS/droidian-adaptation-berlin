#!/usr/bin/env python3
"""Extract a diagnostic bundle from a Berlin USB monitor log."""
import argparse
import base64
import io
from pathlib import Path
import re
import tarfile

p = argparse.ArgumentParser()
p.add_argument('log', type=Path)
p.add_argument('output', type=Path)
args = p.parse_args()
lines = re.findall(rb'BERLIN_DIAG_B64 ([A-Za-z0-9+/=]+)', args.log.read_bytes())
if not lines:
    raise SystemExit('No diagnostic bundle found')
data = base64.b64decode(b''.join(lines), validate=True)
args.output.mkdir(parents=True, exist_ok=True)
with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
    for member in archive:
        if not member.isfile() or Path(member.name).name != member.name:
            raise SystemExit('Unexpected archive member')
        with archive.extractfile(member) as source:
            (args.output / member.name).write_bytes(source.read())
print(args.output)
