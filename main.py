#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to /output/PREDICTED.json.

Runs offline with no secrets. In the make.fun sandbox the repo is
mounted at /bot and the output directory is /output; locally it
falls back to the PREDICTED.json beside this file and ./output.
"""

import os
import sys


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = ["/bot/PREDICTED.json", os.path.join(here, "PREDICTED.json")]
    source = next((p for p in candidates if os.path.exists(p)), None)
    if source is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    out_dir = "/output" if os.path.isdir("/output") else os.path.join(here, "output")
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, "PREDICTED.json")
    with open(source, "rb") as fh:
        payload = fh.read()
    with open(dest, "wb") as fh:
        fh.write(payload)
    print(f"copied {source} -> {dest} ({len(payload)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
