import re
import subprocess
import sys
import textwrap
import threading
import signal
from pathlib import Path

from PIL import ImageDraw
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper

SOUNDS = Path("/opt/deck/sounds")
SCHEME = re.compile(r"^(song[12]|timeout|sting\d+)_(\d+)_(.*)\.wav$")
PANIC_PIN = 27
SHUTDOWN_HOLD = 3  # seconds
COLOURS = {
    "song": "#003366",
    "timeout": "#664400",
    "sting": "#222222",
    "mute": "#990000",
    "shutdown": "#330000",
    "blank": "black",
    "unmute": "#176B35",
}

import time

stopping = threading.Event()
panic_button = None
deck = None
player = None
player_lock = threading.Lock()
output_lock = threading.Lock()
hold_timer = None


def load_groups():
    groups = {}
    for path in SOUNDS.glob("*.wav"):
        m = SCHEME.match(path.name)
        if m:
            title = m[3].replace("-", " ")
            groups.setdefault(m[1], []).append((int(m[2]), title, path))
        else:
            print("ignoring", path.name, flush=True)
    return {name: sorted(tracks) for name, tracks in groups.items()}


def build_keys(count):
    if count < 3:
        raise ValueError("At least three keys are required")

    groups = load_groups()
    names = ["song1", "song2", "timeout"]
    names += sorted(n for n in groups if n.startswith("sting"))

    # Reserve the final three keys for controls.
    sound_slots = count - 3
    keys = {}

    for index, name in enumerate(names[:sound_slots]):
        kind = name.rstrip("0123456789")
        number = name[len(kind):]
        header = f"{kind} {int(number)}" if number else kind

        keys[index] = {
            "kind": kind,
            "header": header.upper(),
            "tracks": groups.get(name, []),
            "next": 0,
        }

    for name in names[sound_slots:]:
        print("no key left for", name, flush=True)

    keys[count - 3] = {"kind": "unmute"}
    keys[count - 2] = {"kind": "shutdown"}
    keys[count - 1] = {"kind": "mute"}

    return keys


def draw(key):
    k = keys.get(key, {"kind": "blank"})
    kind = k["kind"]

    if kind == "blank":
        text = ""
    elif kind == "mute":
        text = "MUTE"
    elif kind == "unmute":
        text = "UNMUTE"
    elif kind == "shutdown":
        text = f"SHUTDOWN\n(hold {SHUTDOWN_HOLD} s)"
    elif not k["tracks"]:
        text = k["header"] + "\n(empty)"
    else:
        title = k["tracks"][k["next"]][1]
        lines = textwrap.wrap(title, 11)[:2]
        counter = f"{k['next'] + 1}/{len(k['tracks'])}"
        text = "\n".join([k["header"], *lines, counter])

    image = PILHelper.create_key_image(
        deck,
        background=COLOURS[kind],
    )
    ImageDraw.Draw(image).text((4, 4), text, fill="white")

    with deck:
        deck.set_key_image(
            key,
            PILHelper.to_native_key_format(deck, image),
        )



def play(wav=None):
    """Stop deck playback, then optionally start a new track."""
    global player

    with player_lock:
        if player is not None:
            old = player

            if old.poll() is None:
                old.terminate()
                try:
                    old.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    old.kill()
                    old.wait(timeout=1.0)
            else:
                old.wait()  # Reap the finished child.

            player = None

        if wav is not None and not stopping.is_set():
            player = subprocess.Popen(
                ["aplay", "-q", str(wav)],
                stdin=subprocess.DEVNULL,
            )

def set_output_muted(muted):
    """Mute or unmute both channels of the IQaudIO DAC."""
    value = "off,off" if muted else "on,on"

    with output_lock:
        try:
            result = subprocess.run(
                [
                    "amixer", "-q",
                    "-c", "IQaudIODAC",
                    "cset", "name='Digital Playback Switch'",
                    value,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"DAC mute/unmute failed: {exc}", flush=True)
            return False

        if result.returncode != 0:
            print(
                f"DAC mute/unmute failed: {result.stderr.strip()}",
                flush=True,
            )
            return False

    print("DAC muted" if muted else "DAC unmuted", flush=True)
    return True


def panic():
    # Mute the shared output first, including Bluetooth.
    if not set_output_muted(True):
        print(
            "WARNING: output mute failed; Bluetooth may still be audible",
            flush=True,
        )

    # Also stop the deck track so it won't resume when unmuted.
    play()

def unmute_output():
    if not stopping.is_set():
        set_output_muted(False)


def shutdown():
    if stopping.is_set():
        return

    print("shutting down", flush=True)
    play()
    if subprocess.run(["sudo", "-n", "poweroff"]).returncode == 0:
        with deck:
            deck.set_brightness(0)
    else:
        print("poweroff was refused (check sudo rights)", flush=True)


def hold_shutdown(pressed):
    """Shut down only if the key stays pressed for SHUTDOWN_HOLD seconds."""
    global hold_timer
    if hold_timer:
        hold_timer.cancel()
        hold_timer = None
    if pressed:
        hold_timer = threading.Timer(SHUTDOWN_HOLD, shutdown)
        hold_timer.daemon = True
        hold_timer.start()


def on_key(deck, key, pressed):
    if stopping.is_set():
        return

    k = keys.get(key)
    if k is None:
        return

    kind = k["kind"]

    if kind == "shutdown":
        hold_shutdown(pressed)
        return

    if not pressed:
        return

    if kind == "mute":
        panic()
        return

    if kind == "unmute":
        unmute_output()
        return

    if kind == "blank" or not k["tracks"]:
        return

    wav = k["tracks"][k["next"]][2]
    print("playing", wav.name, flush=True)
    play(wav)

    k["next"] = (k["next"] + 1) % len(k["tracks"])
    draw(key)  # Label now shows the next track cued.


def request_stop(signum, frame):
    # Signal handlers should request cleanup, not perform USB/process I/O.
    stopping.set()


def cleanup():
    global hold_timer, panic_button

    stopping.set()

    if hold_timer is not None:
        hold_timer.cancel()
        hold_timer = None

    # Attempt every cleanup step even if an earlier one fails.
    actions = []

    if panic_button is not None:
        actions.append(("GPIO button", panic_button.close))

    actions.append(("audio player", lambda: play()))

    if deck is not None:
        actions.append(("Stream Deck", deck.close))

    for name, action in actions:
        try:
            action()
        except Exception as exc:
            print(f"cleanup failed for {name}: {exc}", flush=True)


def main():
    global deck, keys, panic_button

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    try:
        decks = DeviceManager().enumerate()
        if not decks:
            print("No Stream Deck found; service will retry.", flush=True)
            return 1

        deck = decks[0]
        deck.open()
        deck.reset()
        deck.set_brightness(40)

        keys = build_keys(deck.key_count())
        for key in range(deck.key_count()):
            draw(key)

        deck.set_key_callback(on_key)

        try:
            from gpiozero import Button

            panic_button = Button(
                PANIC_PIN,
                pull_up=True,
                bounce_time=0.05,
            )

            # Use the same hold-to-shutdown action as the deck key.
            panic_button.when_pressed = lambda: hold_shutdown(True)
            panic_button.when_released = lambda: hold_shutdown(False)

        except Exception as exc:
            print(
                f"GPIO shutdown button not available: {exc}",
                flush=True,
            )

        print("Deck ready.", flush=True)

        # Unlike an unconditional join(), this lets the main thread
        # respond promptly to SIGTERM from systemd.
        while not stopping.wait(0.2):
            if not deck.read_thread.is_alive():
                print("Stream Deck reader stopped; service will retry.",
                      flush=True)
                return 1

        return 0

    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
