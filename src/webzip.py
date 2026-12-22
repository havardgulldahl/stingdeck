#!/usr/bin/env python3
"""Turn the deck WAVs into mp3s in a password protected zip for the webapp (docs/index.html)."""
import argparse
import getpass
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCHEME = re.compile(r"^(?:song[12]|timeout|sting\d+)_\d+_.+\.wav$")
DEFAULT_BITRATE = "192k"
PASSWORD_ENV = "DECK_ZIP_PASSWORD"


def missing_tools():
    return [tool for tool in ("ffmpeg", "7z") if not shutil.which(tool)]


def ask_password():
    password = os.environ.get(PASSWORD_ENV)
    if password:
        return password
    if not sys.stdin.isatty():
        sys.exit(f"Set {PASSWORD_ENV} or run from a terminal to enter the zip password.")
    while True:
        password = getpass.getpass("Zip password: ")
        if password and password == getpass.getpass("Repeat password: "):
            return password
        print("Empty or mismatching passwords, try again.")


def build(output, zip_path, password, bitrate=DEFAULT_BITRATE):
    """Encode output/*.wav as mp3 and write an AES-256 encrypted zip. Returns the file count."""
    if (gone := missing_tools()):
        sys.exit(f"Need {' and '.join(gone)} installed to build the web zip.")
    wavs = sorted(p for p in Path(output).glob("*.wav") if SCHEME.match(p.name))
    if not wavs:
        sys.exit(f"No deck WAV files in {output}; run collect.py first.")

    zip_path = Path(zip_path).resolve()
    with tempfile.TemporaryDirectory(prefix="deckweb-") as tmp:
        tmp = Path(tmp)
        for n, wav in enumerate(wavs, 1):
            print(f"mp3 {n}/{len(wavs)} {wav.name}", flush=True)
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(wav), "-vn",
                 "-codec:a", "libmp3lame", "-b:a", bitrate,
                 str(tmp / f"{wav.stem}.mp3")],
                capture_output=True, text=True)
            if result.returncode:
                sys.exit(f"ffmpeg failed on {wav.name}: {result.stderr.strip()}")

        zip_path.parent.mkdir(parents=True, exist_ok=True)
        zip_path.unlink(missing_ok=True)
        # 7z only takes the password as an argument, so it is briefly visible in `ps`.
        result = subprocess.run(
            ["7z", "a", "-tzip", "-mem=AES256", f"-p{password}", "-mx=0",
             str(zip_path), "*.mp3"],
            cwd=tmp, capture_output=True, text=True)
        if result.returncode:
            sys.exit(f"7z failed: {result.stderr.strip() or result.stdout.strip()}")
    size = zip_path.stat().st_size / 1e6
    print(f"{len(wavs)} sounds, {size:.1f} MB written to {zip_path}")
    return len(wavs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("output"),
                        help="folder with the deck WAVs made by collect.py")
    parser.add_argument("--zip", type=Path, default=Path("sounds.zip"), dest="zip_path",
                        help="zip file to write (default sounds.zip)")
    parser.add_argument("--bitrate", default=DEFAULT_BITRATE,
                        help=f"mp3 bitrate (default {DEFAULT_BITRATE})")
    args = parser.parse_args()
    build(args.output, args.zip_path, ask_password(), args.bitrate)


if __name__ == "__main__":
    main()
