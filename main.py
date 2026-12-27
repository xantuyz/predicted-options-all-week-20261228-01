#!/usr/bin/env python3
"""Sandbox entrypoint: copy PREDICTED.json to the output directory.

The grader runs this twice offline with no secrets and expects
byte-identical output, so the copy is verbatim and nothing else is
written.  Live trading happens in bot.py, run by the entrant
against predicted.gg during the five NYSE sessions.
"""
import os
import sys


def find_bind_file():
    here = os.path.dirname(os.path.abspath(__file__))
    for path in ("/bot/PREDICTED.json",
                 os.path.join(here, "PREDICTED.json"),
                 os.path.join(os.getcwd(), "PREDICTED.json")):
        if os.path.isfile(path):
            return path
    raise FileNotFoundError("PREDICTED.json not found next to the entry")


def output_file():
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or (
        sys.argv[1] if len(sys.argv) > 1 else "/output")
    os.makedirs(out_dir, exist_ok=True)
    return os.path.join(out_dir, "PREDICTED.json")


def main():
    with open(find_bind_file(), "rb") as fh:
        payload = fh.read()
    if not payload.strip().startswith(b"{"):
        raise ValueError("PREDICTED.json is not a JSON object")
    dst = output_file()
    with open(dst, "wb") as fh:
        fh.write(payload)
    print(f"copied {len(payload)} bytes to {dst}")


if __name__ == "__main__":
    main()
