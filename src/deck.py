import re
import subprocess
import sys
import textwrap
import threading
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
}

player = None
player_lock = threading.Lock()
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
    groups = load_groups()
    names = ["song1", "song2", "timeout"]
    names += sorted(n for n in groups if n.startswith("sting"))
    keys = {}
    for index, name in enumerate(names[: count - 2]):
        kind = name.rstrip("0123456789")
        number = name[len(kind):]
        header = f"{kind} {int(number)}" if number else kind
        keys[index] = {"kind": kind, "header": header.upper(),
                       "tracks": groups.get(name, []), "next": 0}
    for name in names[count - 2:]:
        print("no key left for", name, flush=True)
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
    elif kind == "shutdown":
        text = f"SHUTDOWN\n(hold {SHUTDOWN_HOLD} s)"
    elif not k["tracks"]:
        text = k["header"] + "\n(empty)"
    else:
        title = k["tracks"][k["next"]][1]
        lines = textwrap.wrap(title, 11)[:2]
        counter = f"{k['next'] + 1}/{len(k['tracks'])}"
        text = "\n".join([k["header"], *lines, counter])
    image = PILHelper.create_key_image(deck, background=COLOURS[kind])
    ImageDraw.Draw(image).text((4, 4), text, fill="white")
    with deck:
        deck.set_key_image(key, PILHelper.to_native_key_format(deck, image))


def play(wav=None):
    """Stop whatever is playing, then start wav if one is given."""
    global player
    with player_lock:
        if player and player.poll() is None:
            player.terminate()
            player.wait()
        if wav:
            player = subprocess.Popen(["aplay", "-q", str(wav)])


def panic():
    print("mute", flush=True)
    play()


def shutdown():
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
    k = keys.get(key)
    if k is None:
        return
    if k["kind"] == "shutdown":
        hold_shutdown(pressed)
        return
    if not pressed:
        return
    if k["kind"] == "mute":
        panic()
        return
    if not k["tracks"]:
        return
    wav = k["tracks"][k["next"]][2]
    k["next"] = (k["next"] + 1) % len(k["tracks"])
    print("playing", wav.name, flush=True)
    play(wav)
    draw(key)  # label now shows the next one cued


decks = DeviceManager().enumerate()
if not decks:
    sys.exit("No Stream Deck found")

deck = decks[0]
deck.open()
deck.reset()
deck.set_brightness(40)

keys = build_keys(deck.key_count())
for key in range(deck.key_count()):
    draw(key)

deck.set_key_callback(on_key)

# The physical panic button on GPIO27 is optional.
try:
    from gpiozero import Button
    panic_button = Button(PANIC_PIN, bounce_time=0.05)
    panic_button.when_pressed = panic
except Exception as e:
    print("GPIO panic button not available:", e, flush=True)

# Block until the deck's reader thread ends (e.g. the deck is unplugged).
deck.read_thread.join()
