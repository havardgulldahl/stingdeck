import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from PIL import ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
from StreamDeck.Transport.Transport import TransportError

SOUNDS = Path("/opt/deck/sounds")
SCHEME = re.compile(r"^(song[12]|timeout|sting\d+)_(\d+)_(.*)\.wav$")

SHUTDOWN_PIN = 27
SHUTDOWN_HOLD = 3  # seconds
UNDO_WINDOW = 3    # seconds; STOP this soon after a start re-cues the track
MUTE_GUARD = 1.0   # seconds; ignore repeat presses this soon after muting

MIXER_CARD = "IQaudIODAC"
MIXER_SWITCH = "name='Digital Playback Switch'"

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_SIZE = 12  # pixels on a 72-pixel key; scaled up for larger keys
MARGIN = 4      # pixels

# The final keys of the deck, in this order.
CONTROLS = ("stop", "shutdown", "mute")

COLOURS = {
    "song": "#003366",
    "timeout": "#664400",
    "sting": "#222222",
    "stop": "#4B0082",
    "shutdown": "#330000",
    "mute": "#990000",
    "muted": "#FF0000",
    "blank": "black",
}

stopping = threading.Event()
deck = None
keys = {}
font = None
muted = False
muted_at = float("-inf")  # when the output was last muted by the deck
player = None
last_played = None  # (key, track index, start time) of the latest start
shutdown_button = None
hold_timers = {}    # one timer per source ("deck" or "gpio")

player_lock = threading.Lock()
output_lock = threading.Lock()
hold_lock = threading.Lock()
shutdown_lock = threading.Lock()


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
    if count < len(CONTROLS):
        raise ValueError(f"At least {len(CONTROLS)} keys are required")

    groups = load_groups()
    names = ["song1", "song2", "timeout"]
    names += sorted(
        (n for n in groups if n.startswith("sting")),
        key=lambda n: int(n[len("sting"):]),
    )

    # Reserve the final keys for controls.
    sound_slots = count - len(CONTROLS)
    layout = {}

    for index, name in enumerate(names[:sound_slots]):
        kind = name.rstrip("0123456789")
        number = name[len(kind):]
        header = f"{kind} {int(number)}" if number else kind

        layout[index] = {
            "kind": kind,
            "header": header.upper(),
            "tracks": groups.get(name, []),
            "next": 0,
        }

    for name in names[sound_slots:]:
        print("no key left for", name, flush=True)

    for offset, kind in enumerate(CONTROLS):
        layout[sound_slots + offset] = {"kind": kind}

    return layout


def load_font():
    width = deck.key_image_format()["size"][0]
    size = max(FONT_SIZE, width * FONT_SIZE // 72)
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except OSError as exc:
        print(f"using the built-in font ({FONT_PATH}: {exc})", flush=True)
        return ImageFont.load_default()


def wrap_title(measure, title, max_width, max_lines=2):
    """Wrap a title by pixel width, splitting words that are too long."""
    lines = []
    line = ""

    for word in title.split():
        candidate = f"{line} {word}".strip()
        if measure(candidate) <= max_width:
            line = candidate
            continue

        if line:
            lines.append(line)

        while len(word) > 1 and measure(word) > max_width:
            cut = len(word) - 1
            while cut > 1 and measure(word[:cut]) > max_width:
                cut -= 1
            lines.append(word[:cut])
            word = word[cut:]

        line = word

    if line:
        lines.append(line)

    return lines[:max_lines]


def draw(key):
    k = keys.get(key, {"kind": "blank"})
    kind = k["kind"]
    colour = COLOURS["muted" if kind == "mute" and muted else kind]

    image = PILHelper.create_key_image(deck, background=colour)
    pen = ImageDraw.Draw(image)

    if kind == "blank":
        text = ""
    elif kind == "mute":
        text = "MUTED\ntap to\nunmute" if muted else "MUTE"
    elif kind == "stop":
        text = "STOP"
    elif kind == "shutdown":
        text = f"SHUT\nDOWN\n(hold {SHUTDOWN_HOLD} s)"
    elif not k["tracks"]:
        text = k["header"] + "\n(empty)"
    else:
        title = k["tracks"][k["next"]][1]
        lines = wrap_title(
            lambda s: pen.textlength(s, font=font),
            title,
            image.width - 2 * MARGIN,
        )
        counter = f"{k['next'] + 1}/{len(k['tracks'])}"
        text = "\n".join([k["header"], *lines, counter])

    pen.text((MARGIN, MARGIN), text, font=font, fill="white", spacing=2)

    with deck:
        deck.set_key_image(
            key,
            PILHelper.to_native_key_format(deck, image),
        )


def draw_kind(kind):
    for key, k in keys.items():
        if k["kind"] == kind:
            draw(key)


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


def is_playing():
    with player_lock:
        return player is not None and player.poll() is None


def amixer(*args):
    """Run amixer on the DAC. Return its output, or None on failure."""
    with output_lock:
        try:
            result = subprocess.run(
                ["amixer", "-c", MIXER_CARD, *args],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"amixer failed: {exc}", flush=True)
            return None

    if result.returncode != 0:
        print(f"amixer failed: {result.stderr.strip()}", flush=True)
        return None

    return result.stdout


def set_output_muted(value):
    """Mute or unmute both channels of the IQaudIO DAC."""
    state = "off,off" if value else "on,on"

    if amixer("-q", "cset", MIXER_SWITCH, state) is None:
        return False

    print("DAC muted" if value else "DAC unmuted", flush=True)
    return True


def read_output_muted():
    """Return True if the DAC switch is currently off on every channel."""
    output = amixer("cget", MIXER_SWITCH)
    m = re.search(r"^\s*:\s*values=(\S+)", output or "", re.MULTILINE)

    if not m:
        print("could not read the DAC mute state; assuming unmuted",
              flush=True)
        return False

    return all(value == "off" for value in m[1].split(","))


def panic():
    global muted, muted_at

    # Mute the shared output first, including Bluetooth.
    if set_output_muted(True):
        muted = True
        muted_at = time.monotonic()
    else:
        print(
            "WARNING: output mute failed; Bluetooth may still be audible",
            flush=True,
        )

    # Also stop the deck track so it won't resume when unmuted.
    try:
        play()
    finally:
        draw_kind("mute")


def unmute_output():
    global muted

    if not stopping.is_set() and set_output_muted(False):
        muted = False
        draw_kind("mute")


def toggle_mute():
    if not muted:
        panic()
    elif time.monotonic() - muted_at >= MUTE_GUARD:
        unmute_output()
    else:
        print("ignoring repeat press on MUTE", flush=True)


def stop_playback():
    """Stop the track. If it had only just started, cue it again."""
    global last_played

    recent, last_played = last_played, None
    was_playing = is_playing()
    play()

    if not (recent and was_playing):
        return

    key, index, started = recent
    if time.monotonic() - started <= UNDO_WINDOW:
        keys[key]["next"] = index
        draw(key)
        print("re-cued", keys[key]["tracks"][index][2].name, flush=True)


def shutdown():
    if stopping.is_set() or not shutdown_lock.acquire(blocking=False):
        return

    try:
        print("shutting down", flush=True)

        try:
            play()
        except Exception as exc:
            print(f"could not stop playback: {exc}", flush=True)

        try:
            refused = subprocess.run(["sudo", "-n", "poweroff"]).returncode
        except OSError as exc:
            print(f"poweroff failed: {exc}", flush=True)
            return

        if refused:
            print("poweroff was refused (check sudo rights)", flush=True)
            return

        try:
            with deck:
                deck.set_brightness(0)
        except Exception:
            pass  # Cleanup may already have closed the deck.
    finally:
        shutdown_lock.release()


def hold_shutdown(source, pressed):
    """Shut down only if the control stays pressed for SHUTDOWN_HOLD seconds.

    Called from both the deck reader thread and the GPIO thread, so each
    source has its own timer and all access is locked.
    """
    with hold_lock:
        timer = hold_timers.pop(source, None)
        if timer is not None:
            timer.cancel()

        if pressed and not stopping.is_set():
            timer = threading.Timer(SHUTDOWN_HOLD, shutdown)
            timer.daemon = True
            timer.start()
            hold_timers[source] = timer


def handle_key(key, pressed):
    global last_played

    if stopping.is_set():
        return

    k = keys.get(key)
    if k is None:
        return

    kind = k["kind"]

    if kind == "shutdown":
        hold_shutdown("deck", pressed)
        return

    if not pressed:
        return

    if kind == "mute":
        toggle_mute()
        return

    if kind == "stop":
        stop_playback()
        return

    if not k["tracks"]:
        return

    if muted:
        print("output is muted; ignoring", k["header"], flush=True)
        return

    index = k["next"]
    wav = k["tracks"][index][2]
    print("playing", wav.name, flush=True)
    play(wav)
    last_played = (key, index, time.monotonic())

    k["next"] = (index + 1) % len(k["tracks"])
    draw(key)  # Label now shows the next track cued.


def on_key(_deck, key, pressed):
    # Any exception other than TransportError would kill the library's
    # reader thread, so log it and keep the deck alive.
    try:
        handle_key(key, pressed)
    except TransportError:
        raise  # Let the library close the deck so the service restarts.
    except Exception as exc:
        print(f"key {key} failed: {exc!r}", flush=True)


def request_stop(signum, frame):
    # Signal handlers should request cleanup, not perform USB/process I/O.
    stopping.set()


def clear_deck():
    if deck.is_open():
        with deck:
            deck.reset()


def cleanup():
    stopping.set()

    with hold_lock:
        for timer in hold_timers.values():
            timer.cancel()
        hold_timers.clear()

    # Attempt every cleanup step even if an earlier one fails.
    actions = []

    if shutdown_button is not None:
        actions.append(("GPIO button", shutdown_button.close))

    actions.append(("audio player", play))

    if deck is not None:
        actions.append(("Stream Deck display", clear_deck))
        actions.append(("Stream Deck", deck.close))

    for name, action in actions:
        try:
            action()
        except Exception as exc:
            print(f"cleanup failed for {name}: {exc}", flush=True)


def main():
    global deck, font, keys, muted, shutdown_button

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

        font = load_font()

        # Show the real DAC state rather than changing it: a restart
        # mid-show must not undo a panic mute.
        muted = read_output_muted()
        if muted:
            print("DAC is muted at start-up; press MUTED to restore audio",
                  flush=True)

        keys = build_keys(deck.key_count())
        for key in range(deck.key_count()):
            draw(key)

        deck.set_key_callback(on_key)

        try:
            from gpiozero import Button

            shutdown_button = Button(
                SHUTDOWN_PIN,
                pull_up=True,
                bounce_time=0.05,
            )

            # Same hold-to-shutdown action as the deck key.
            shutdown_button.when_pressed = lambda: hold_shutdown("gpio", True)
            shutdown_button.when_released = lambda: hold_shutdown("gpio", False)

        except Exception as exc:
            print(
                f"GPIO shutdown button not available: {exc}",
                flush=True,
            )

        print("Deck ready.", flush=True)

        # Unlike an unconditional join(), this lets the main thread
        # respond promptly to SIGTERM from systemd.
        # read_thread is a library internal; recheck it after upgrades.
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
