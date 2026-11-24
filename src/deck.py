import math
import re
import signal
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from PIL import ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
from StreamDeck.Transport.Transport import TransportError


SOUNDS = Path("/opt/deck/sounds")
SCHEME = re.compile(r"^(song[12]|timeout|sting\d+)_(\d+)_(.*)\.wav$")

SHUTDOWN_PIN = 27
SHUTDOWN_HOLD = 3  # seconds
UNDO_WINDOW = 3    # STOP this soon after a start re-cues the track
MUTE_GUARD = 1.0   # ignore repeat presses this soon after muting

# The main loop checks playback five times a second, but sends a STOP
# image only when its displayed value changes.
CLOCK_CHECK = 0.2

MIXER_CARD = "IQaudIODAC"
MIXER_SWITCH = "name='Digital Playback Switch'"

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_SIZE = 12  # pixels on a 72-pixel key; scaled up on larger decks
MARGIN = 4

# Final three keys, in this order.
CONTROLS = ("stop", "shutdown", "mute")

COLOURS = {
    "song": "#006633",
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
clock_font = None
stop_key = None

muted = False
muted_at = float("-inf")

player = None
player_deadline = None  # monotonic time, or None if duration is unknown
last_played = None      # (key, track index, monotonic start time)

shutdown_button = None
hold_timers = {}

player_lock = threading.Lock()
output_lock = threading.Lock()
hold_lock = threading.Lock()
shutdown_lock = threading.Lock()


def wav_duration(path):
    """Read the WAV header only. An unknown duration needn't block playback."""
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            if rate > 0:
                return wav.getnframes() / rate
            raise ValueError("invalid sample rate")
    except (OSError, EOFError, ValueError, wave.Error) as exc:
        print(f"no duration for {path.name}: {exc}", flush=True)
        return None


def load_groups():
    groups = {}

    for path in SOUNDS.glob("*.wav"):
        match = SCHEME.match(path.name)
        if not match:
            print("ignoring", path.name, flush=True)
            continue

        group, number, title = match.groups()
        track = {
            "number": int(number),
            "title": title.replace("-", " "),
            "path": path,
            "duration": wav_duration(path),
        }
        groups.setdefault(group, []).append(track)

    for tracks in groups.values():
        tracks.sort(key=lambda t: (t["number"], t["path"].name))

    return groups


def build_keys(count):
    if count < len(CONTROLS):
        raise ValueError(f"At least {len(CONTROLS)} keys are required")

    groups = load_groups()
    names = ["song1", "song2", "timeout"]
    names += sorted(
        (name for name in groups if name.startswith("sting")),
        key=lambda name: int(name[len("sting"):]),
    )

    sound_slots = count - len(CONTROLS)
    layout = {}

    for key, name in enumerate(names[:sound_slots]):
        layout[key] = {
            "kind": name.rstrip("0123456789"),
            "name": name,  # retained for logs, not drawn as a header
            "tracks": groups.get(name, []),
            "next": 0,
        }

    for name in names[sound_slots:]:
        print("no key left for", name, flush=True)

    for offset, kind in enumerate(CONTROLS):
        layout[sound_slots + offset] = {"kind": kind}

    return layout


def load_font(base_size):
    width = deck.key_image_format()["size"][0]
    size = max(base_size, width * base_size // 72)
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except OSError as exc:
        print(f"using built-in font ({FONT_PATH}: {exc})", flush=True)
        return ImageFont.load_default()


def clock_text(seconds):
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


def duration_text(duration):
    if duration is None:
        return "?:??"
    return clock_text(math.ceil(duration))


def wrap_title(measure, title, max_width, max_lines):
    """Wrap by pixel width; split a long word rather than losing its start."""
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


def send_image(key, image):
    native = PILHelper.to_native_key_format(deck, image)
    with deck:
        deck.set_key_image(key, native)


def draw(key):
    """Draw a sound, mute, shutdown or blank key. STOP has its own renderer."""
    k = keys.get(key, {"kind": "blank"})
    kind = k["kind"]
    state = "muted" if kind == "mute" and muted else kind

    image = PILHelper.create_key_image(deck, background=COLOURS[state])
    pen = ImageDraw.Draw(image)

    if kind == "blank":
        pass

    elif kind in ("mute", "shutdown"):
        if kind == "mute":
            text = "MUTED\ntap to\nunmute" if muted else "MUTE"
        else:
            text = f"SHUT\nDOWN\n(hold {SHUTDOWN_HOLD} s)"

        pen.multiline_text(
            (MARGIN, MARGIN), text, font=font, fill="white", spacing=2
        )

    else:
        # No SONG or STING header. Only TIMEOUT keeps its name.
        lines = ["TIMEOUT"] if kind == "timeout" else []

        if not k["tracks"]:
            lines.append("(empty)")
        else:
            index = k["next"]
            track = k["tracks"][index]
            lines.extend(
                wrap_title(
                    lambda s: pen.textlength(s, font=font),
                    track["title"],
                    image.width - 2 * MARGIN,
                    max_lines=2 if kind == "timeout" else 3,
                )
            )

            # Separate bottom corners: queue position left, duration right.
            counter = f"{index + 1}/{len(k['tracks'])}"
            duration = duration_text(track["duration"])
            bottom = image.height - MARGIN

            # On an unusually large playlist, prioritise the duration
            # instead of letting the counter overlap it.
            space = image.width - 2 * MARGIN
            if pen.textlength(counter + " " + duration, font=font) <= space:
                pen.text(
                    (MARGIN, bottom), counter, font=font,
                    fill="white", anchor="lb",
                )
            pen.text(
                (image.width - MARGIN, bottom), duration, font=font,
                fill="white", anchor="rb",
            )

        pen.multiline_text(
            (MARGIN, MARGIN), "\n".join(lines),
            font=font, fill="white", spacing=2,
        )

    send_image(key, image)


def draw_kind(kind):
    for key, k in keys.items():
        if k["kind"] == kind:
            draw(key)


def draw_stop(label):
    """Keep STOP recognisable, even when it is acting as the clock."""
    image = PILHelper.create_key_image(deck, background=COLOURS["stop"])
    pen = ImageDraw.Draw(image)
    width, height = image.size
    centre = width // 2

    # Draw the stop square directly; no bitmap or symbol font required.
    side = height // (3 if label is None else 4)
    top = height // 8
    left = centre - side // 2
    pen.rectangle(
        (left, top, left + side - 1, top + side - 1),
        fill="white",
    )

    pen.text(
        (centre, top + side + 3), "STOP",
        font=font, fill="white", anchor="mt",
    )

    if label is not None:
        chosen = clock_font
        if pen.textlength(label, font=chosen) > width - 2 * MARGIN:
            chosen = font
        pen.text(
            (centre, height - MARGIN), label,
            font=chosen, fill="white", anchor="mb",
        )

    send_image(stop_key, image)


def play(wav=None, duration=None):
    """Stop the old player, then optionally start a new one."""
    global player, player_deadline

    with player_lock:
        if player is not None:
            if player.poll() is None:
                player.terminate()
                try:
                    player.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    player.kill()
                    player.wait(timeout=1.0)
            else:
                player.wait()

            player = None

        player_deadline = None

        if wav is None or stopping.is_set():
            return None

        player = subprocess.Popen(
            ["aplay", "-q", str(wav)],
            stdin=subprocess.DEVNULL,
        )
        started = time.monotonic()
        if duration is not None:
            player_deadline = started + duration
        return started


def playback_label():
    """Return None for idle, or the text to show below STOP."""
    with player_lock:
        if player is None or player.poll() is not None:
            return None

        if player_deadline is None:
            return "--:--"

        # This is a duration estimate, not a reading from the DAC.
        # Don't show zero while aplay is still finishing the track.
        remaining = max(1, math.ceil(player_deadline - time.monotonic()))
        return clock_text(remaining)


def is_playing():
    with player_lock:
        return player is not None and player.poll() is None


def amixer(*args):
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
    state = "off,off" if value else "on,on"
    if amixer("-q", "cset", MIXER_SWITCH, state) is None:
        return False

    print("DAC muted" if value else "DAC unmuted", flush=True)
    return True


def read_output_muted():
    output = amixer("cget", MIXER_SWITCH)
    match = re.search(r"^\s*:\s*values=(\S+)", output or "", re.MULTILINE)

    if not match:
        print("could not read DAC mute state; assuming unmuted", flush=True)
        return False

    return all(value == "off" for value in match[1].split(","))


def panic():
    global muted, muted_at

    if set_output_muted(True):
        muted = True
        muted_at = time.monotonic()
    else:
        print("WARNING: output mute failed; audio may still be audible",
              flush=True)

    # Stop the deck track so it won't resume when unmuted.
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

    pressed_at = time.monotonic()
    recent, last_played = last_played, None
    was_playing = is_playing()
    play()

    if not (recent and was_playing):
        return

    key, index, started = recent
    if pressed_at - started <= UNDO_WINDOW:
        keys[key]["next"] = index
        draw(key)
        track = keys[key]["tracks"][index]
        print("re-cued", track["path"].name, flush=True)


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
    with hold_lock:
        timer = hold_timers.pop(source, None)
        if timer is not None:
            timer.cancel()

        if pressed and not stopping.is_set():
            timer = threading.Timer(SHUTDOWN_HOLD, shutdown)
            timer.daemon = True
            hold_timers[source] = timer
            timer.start()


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
        print("output is muted; ignoring", k["name"].upper(), flush=True)
        return

    index = k["next"]
    track = k["tracks"][index]
    print("playing", track["path"].name, flush=True)

    started = play(track["path"], track["duration"])
    if started is None:
        return

    last_played = (key, index, started)
    k["next"] = (index + 1) % len(k["tracks"])
    draw(key)


def on_key(_deck, key, pressed):
    try:
        handle_key(key, pressed)
    except TransportError:
        raise
    except Exception as exc:
        print(f"key {key} failed: {exc!r}", flush=True)


def request_stop(signum, frame):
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
    global deck, font, clock_font, keys, stop_key, muted, shutdown_button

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

        font = load_font(FONT_SIZE)
        clock_font = load_font(21)

        # Read, don't change, the DAC switch on a service restart.
        muted = read_output_muted()
        if muted:
            print("DAC is muted at start-up; press MUTED to restore audio",
                  flush=True)

        keys = build_keys(deck.key_count())
        stop_key = next(key for key, k in keys.items() if k["kind"] == "stop")

        shown_label = None
        for key in range(deck.key_count()):
            if key == stop_key:
                draw_stop(shown_label)
            else:
                draw(key)

        deck.set_key_callback(on_key)

        try:
            from gpiozero import Button

            shutdown_button = Button(
                SHUTDOWN_PIN,
                pull_up=True,
                bounce_time=0.05,
            )
            shutdown_button.when_pressed = lambda: hold_shutdown("gpio", True)
            shutdown_button.when_released = lambda: hold_shutdown("gpio", False)
        except Exception as exc:
            print(f"GPIO shutdown button not available: {exc}", flush=True)

        print("Deck ready.", flush=True)

        # Only this thread paints STOP. No per-track timer can overwrite
        # the clock for a newly started track.
        while not stopping.wait(CLOCK_CHECK):
            if not deck.read_thread.is_alive():
                print("Stream Deck reader stopped; service will retry.",
                      flush=True)
                return 1

            label = playback_label()
            if label != shown_label:
                draw_stop(label)
                shown_label = label

        return 0

    finally:
        cleanup()


if __name__ == "__main__":
    sys.exit(main())
