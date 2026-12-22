#!/usr/bin/env python3
"""Check WAV files, sort them by length, level them, fade raw cuts and name them for the deck."""
import argparse
import hashlib
import math
import operator
import re
import shutil
import subprocess
import sys
import unicodedata
import wave
from array import array
from pathlib import Path

import webzip

# The only format accepted.
SAMPLE_RATES = (44100, 48000)
SAMPLE_BYTES = 2  # 16-bit
CHANNELS = 2  # stereo

# Sorting by length, in seconds.
STING_MAX = 30  # up to this: sting
TIMEOUT_MAX = 90  # up to this: timeout song; longer: full song

SILENT_DB = -60  # peak below this: rejected as silent
QUIET_DB = -12  # peak below this: warning (only when not normalising)
CLIPPED_MAX = 10  # more samples than this at full scale: warning
LEAD_IN_MAX = 0.3  # seconds of silence at the start before a warning

# Loudness levelling (RMS, so short stings and long songs sound alike).
TARGET_RMS_DB = -18  # default target loudness
PEAK_CEILING_DB = -1  # gain never pushes the peak above this
MAX_BOOST_DB = 12  # never boost more than this
MIN_GAIN_DB = 0.5  # smaller corrections are skipped

# Fades, in seconds.
FADE_IN = 0.01  # always applied; removes the click of a raw cut
FADE_OUT = {"sting": 1.0, "timeout": 3.0, "song": 3.0}
ABRUPT_DB = -40  # fade out only if the last TAIL seconds are louder than this
TAIL = 0.1

# Where the sounds live on the Pi.
PI_SOUNDS = "/opt/deck/sounds"
PI_SERVICE = "deck"

PI_PROGRAM = "/opt/deck/deck.py"
DECK_SOURCE = Path(__file__).resolve().parent / "deck.py"  # next to collect.py

RESERVED_KEYS = 6  # song1, song2, timeout, shutdown, stop, mute
SCHEME = re.compile(r"^(song[12]|timeout|sting\d+)_\d+_.*\.wav$")


def inspect(path):
    """Return (seconds, errors, warnings, stats) for one file.

    stats holds peak_db and rms_db when the file is readable and not silent.
    """
    try:
        w = wave.open(str(path), "rb")
    except (wave.Error, EOFError, OSError) as e:
        return 0, [f"not a plain PCM WAV file ({e})"], [], {}

    with w:
        errors, warnings = [], []
        rate, width, channels = w.getframerate(), w.getsampwidth(), w.getnchannels()
        claimed = w.getnframes()
        if width != SAMPLE_BYTES:
            errors.append(f"{width * 8}-bit, need 16-bit")
        if rate not in SAMPLE_RATES:
            errors.append(f"{rate} Hz, need 44100 or 48000")
        if channels != CHANNELS:
            errors.append(f"{channels} channel(s), need stereo")
        if claimed == 0:
            errors.append("header says it contains no audio")
        if errors:
            return 0, errors, warnings, {}

        floor = 10 ** (SILENT_DB / 20) * 32768
        frames = peak = clipped = 0
        square_sum = 0
        lead_in = None
        while True:
            data = w.readframes(rate)  # one second at a time
            samples = array("h")
            samples.frombytes(data[: len(data) // 2 * 2])
            if not samples:
                break
            if sys.byteorder == "big":
                samples.byteswap()
            chunk_peak = max(max(samples), -min(samples))
            if lead_in is None and chunk_peak > floor:
                first = next(i for i, s in enumerate(samples) if abs(s) > floor)
                lead_in = (frames + first // channels) / rate
            peak = max(peak, chunk_peak)
            clipped += samples.count(32767) + samples.count(-32768)
            square_sum += sum(map(operator.mul, samples, samples))
            frames += len(samples) // channels

        if frames < claimed:
            errors.append(
                f"truncated: header promises {claimed / rate:.1f} s, "
                f"file holds {frames / rate:.1f} s"
            )
        stats = {}
        if peak <= floor:
            errors.append("silent")
        else:
            stats["peak_db"] = 20 * math.log10(peak / 32768)
            stats["rms_db"] = 10 * math.log10(
                square_sum / (frames * channels) / 32768**2
            )
            if clipped > CLIPPED_MAX:
                warnings.append(f"{clipped} clipped samples (distorted source)")
            if lead_in > LEAD_IN_MAX:
                warnings.append(f"{lead_in:.1f} s of silence at the start")
        return frames / rate, errors, warnings, stats


def gain_for(stats, target_db):
    """dB to apply so the file's RMS hits target_db without clipping."""
    gain = min(target_db - stats["rms_db"], PEAK_CEILING_DB - stats["peak_db"])
    gain = min(gain, MAX_BOOST_DB)
    return 0.0 if abs(gain) < MIN_GAIN_DB else gain


def fade(samples, start, count, channels, curve):
    """Scale `count` frames from frame `start` by curve(0..1)."""
    for f in range(count):
        gain = curve(f / count)
        for i in range((start + f) * channels, (start + f + 1) * channels):
            samples[i] = int(samples[i] * gain)


def process(src, dst, fade_out, gain_db):
    """Write src to dst with gain and fades. Return True if a fade-out was added.

    fade_out=None skips the fades; gain_db=0 leaves the level alone.
    """
    with wave.open(str(src), "rb") as w:
        rate, channels = w.getframerate(), w.getnchannels()
        data = w.readframes(w.getnframes())
    frame_bytes = SAMPLE_BYTES * channels
    samples = array("h")
    samples.frombytes(data[: len(data) // frame_bytes * frame_bytes])
    if sys.byteorder == "big":
        samples.byteswap()
    frames = len(samples) // channels

    if gain_db:
        factor = 10 ** (gain_db / 20)
        for i, sample in enumerate(samples):
            samples[i] = max(-32768, min(32767, round(sample * factor)))

    abrupt = False
    if fade_out is not None:
        # Always: a fade-in too short to hear, to remove the click of a raw cut.
        count = min(int(FADE_IN * rate), frames // 2)
        fade(samples, 0, count, channels, lambda x: x)

        # Only if the file stops while still loud: a real fade-out.
        tail = samples[-int(TAIL * rate) * channels:]
        abrupt = max(max(tail), -min(tail)) > 10 ** (ABRUPT_DB / 20) * 32768
    if abrupt:
        count = min(int(fade_out * rate), frames // 2)
        fade(samples, frames - count, count, channels, lambda x: (1 - x) ** 2)

    if sys.byteorder == "big":
        samples.byteswap()
    with wave.open(str(dst), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(SAMPLE_BYTES)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    return abrupt


def check_deck():
    """Return the local deck.py if it exists and has no syntax errors, else None."""
    if not DECK_SOURCE.is_file():
        print(f"\n{DECK_SOURCE} not found, so only the sounds will be copied.")
        return None
    try:
        compile(DECK_SOURCE.read_bytes(), str(DECK_SOURCE), "exec")
    except (SyntaxError, ValueError) as e:
        print(f"\n{DECK_SOURCE.name} has a syntax error ({e}),")
        print("so only the sounds will be copied.")
        return None
    return DECK_SOURCE


def offer_sync(output, target):
    """Ask whether to copy the sounds and deck.py to the Pi and restart the deck."""
    if not sys.stdin.isatty():
        return
    if not shutil.which("rsync") or not shutil.which("ssh"):
        print("\nrsync or ssh not found on this computer, so copy the files by hand.")
        return

    deck = check_deck()
    print(f"\nCopying replaces the deck sounds in {PI_SOUNDS},")
    if deck:
        print(f"installs {deck.name} as {PI_PROGRAM},")
    print("and restarts the deck, which stops any sound that is playing.")
    if target:
        if input(f"Copy to {target} now? [y/N] ").strip().lower() not in ("y", "yes"):
            return
    else:
        target = input("Pi address, e.g. dietpi@192.168.1.50 (Enter to skip): ").strip()
        if not target:
            return

    sounds = [
        "rsync", "-rcv", "--delete",
        "--include=song[12]_*.wav", "--include=timeout_*.wav",
        "--include=sting*_*.wav", "--exclude=*",
        f"{output}/", f"{target}:{PI_SOUNDS}/",
    ]
    if subprocess.run(sounds).returncode != 0:
        print("rsync failed, the deck was not restarted.")
        return

    if deck:
        program = ["rsync", "-cv", str(deck), f"{target}:{PI_PROGRAM}"]
        if subprocess.run(program).returncode != 0:
            print(f"Sounds copied, but {deck.name} could not be installed.")
            print("The deck was not restarted.")
            return

    done = "Sounds copied" + (f", {deck.name} installed" if deck else "")
    restart = ["ssh", "-t", target, "sudo", "systemctl", "restart", PI_SERVICE]
    if subprocess.run(restart).returncode != 0:
        print(f"{done}, but the restart failed. Restart the deck by hand.")
    else:
        print(f"{done} and deck restarted.")

def offer_webzip(output, zip_path):
    """Ask whether to build the password protected mp3 zip used by the webapp."""
    if not sys.stdin.isatty():
        return
    if webzip.missing_tools():
        print(f"\n{' and '.join(webzip.missing_tools())} not found, so the web zip "
              "was not offered.")
        return
    print(f"\nThe webapp (docs/index.html) loads its sounds from {zip_path.name}, "
          "an encrypted zip of mp3s.")
    if input(f"Build {zip_path} now? [y/N] ").strip().lower() not in ("y", "yes"):
        return
    webzip.build(output, zip_path, webzip.ask_password())
    print(f"Attach it to a GitHub release, e.g.\n  gh release upload <tag> {zip_path} --clobber")


def slug(name):
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    return text[:24].strip("-") or "untitled"


def clock(seconds):
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    pwd = Path(".")
    parser.add_argument("--source", type=Path, help="folder with your WAV files", default=pwd / "source")
    parser.add_argument("--output", type=Path, help="folder to copy to the Pi", default=pwd / "output")
    parser.add_argument("--keys", type=int, default=15,
                        help="number of keys on the Stream Deck (default 15)")
    parser.add_argument("--pi", metavar="USER@HOST", default="dietpi@gudrundeck.lan",
                        help="Pi to offer an rsync copy to, e.g. dietpi@192.168.1.50")
    parser.add_argument("--no-fade", action="store_true",
                        help="skip the fades")
    parser.add_argument("--no-normalize", action="store_true",
                        help="keep the original loudness")
    parser.add_argument("--target-db", type=float, default=TARGET_RMS_DB,
                        help=f"target RMS loudness in dBFS (default {TARGET_RMS_DB})")
    parser.add_argument("--web-zip", type=Path, default=pwd / "sounds.zip", metavar="FILE",
                        help="where to write the password protected mp3 zip for the "
                             "webapp (default sounds.zip)")
    args = parser.parse_args()

    source, output = args.source.resolve(), args.output.resolve()
    if not source.is_dir():
        sys.exit(f"{source} is not a folder")
    if output == source or source in output.parents or output in source.parents:
        sys.exit("The output folder must be separate from the source folder.")
    sting_keys = args.keys - RESERVED_KEYS
    if sting_keys < 1:
        sys.exit(f"Need at least {RESERVED_KEYS + 1} keys.")

    files = sorted(
        (p for p in source.rglob("*")
         if p.is_file() and p.suffix.lower() == ".wav" and not p.name.startswith(".")),
        key=lambda p: str(p).lower(),
    )
    if not files:
        sys.exit(f"No .wav files found in {source}")

    for path in sorted(source.rglob("*")):
        if (path.is_file() and path.suffix.lower() != ".wav"
                and not path.name.startswith(".")):
            print(f"SKIP                  {path.relative_to(source)}: not a .wav file")

    kinds = {"sting": [], "timeout": [], "song": []}
    rejected = 0
    digests, titles = {}, {}
    for path in files:
        seconds, errors, warnings, stats = inspect(path)
        name = path.relative_to(source)
        if errors:
            rejected += 1
            print(f"REJECT                {name}: {'; '.join(errors)}")
            continue
        if seconds <= STING_MAX:
            kind = "sting"
        elif seconds <= TIMEOUT_MAX:
            kind = "timeout"
        else:
            kind = "song"
        if args.no_normalize and stats["peak_db"] < QUIET_DB:
            warnings.append(f"quiet (peak {stats['peak_db']:.0f} dBFS)")
        digest = hashlib.sha1(path.read_bytes()).hexdigest()
        title = slug(path.stem)
        if digest in digests:
            warnings.append(f"identical to {digests[digest]}")
        elif title in titles:
            warnings.append(f"same title as {titles[title]}")
        digests.setdefault(digest, name)
        titles.setdefault(title, name)
        kinds[kind].append((path, seconds, stats))
        note = f"   WARNING: {'; '.join(warnings)}" if warnings else ""
        print(f"ok  {kind:<8}{clock(seconds):>7}   {name}{note}")

    songs, stings = kinds["song"], kinds["sting"]
    groups = {"song1": songs[0::2], "song2": songs[1::2], "timeout": kinds["timeout"]}
    used = min(sting_keys, len(stings))
    for n in range(used):
        groups[f"sting{n + 1:02d}"] = stings[n::used]  # deal out like cards

    if not any(groups.values()):
        sys.exit("\nNo usable files, nothing written.")
    for key in ("song1", "song2", "timeout"):
        if not groups[key]:
            print(f"\nNote: no files for {key}; its key will show (empty).")

    output.mkdir(parents=True, exist_ok=True)
    for old in output.glob("*.wav"):
        if SCHEME.match(old.name):
            old.unlink()

    print()
    copied = faded = leveled = 0
    for key, items in groups.items():
        kind = key.rstrip("0123456789")
        total = sum(item[1] for item in items)
        print(f"{key:<8}{len(items):>4} file(s){clock(total):>8}")
        for number, (path, _, stats) in enumerate(items, 1):
            target = output / f"{key}_{number:02d}_{slug(path.stem)}.wav"
            gain = 0.0 if args.no_normalize else gain_for(stats, args.target_db)
            fade_out = None if args.no_fade else FADE_OUT[kind]
            shown = path.relative_to(source)
            if gain == 0 and fade_out is None:
                shutil.copyfile(path, target)
            else:
                if gain:
                    leveled += 1
                    print(f"            {gain:+.1f} dB: {shown}")
                if process(path, target, fade_out, gain):
                    faded += 1
                    print(f"            fade-out added: {shown}")
            copied += 1

    print(f"\n{copied} written to {output}, {rejected} rejected, "
          f"{leveled} leveled, {faded} given a fade-out.")
    if used < sting_keys:
        print(f"Only {used} of {sting_keys} sting keys are used.")

    offer_sync(output, args.pi)
    offer_webzip(output, args.web_zip)


if __name__ == "__main__":
    main()

