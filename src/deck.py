import math
import re
import signal
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
from StreamDeck.DeviceManager import DeviceManager
from StreamDeck.ImageHelpers import PILHelper
from StreamDeck.Transport.Transport import TransportError

SOUNDS = Path("/opt/deck/sounds")
ICONS = Path("/opt/deck/icons")

SCHEME = re.compile(r"^(song[12]|timeout|sting\d+)_(\d+)_(.+)\.wav$")

SHUTDOWN_HOLD = 3             # seconds to hold the on-deck shutdown key
LED_PIN = 17                  # BCM numbering - physical pin 11
LED_SYSFS = Path("/sys/class/leds/deck-status")  # kernel LED, see README
status_led = None
UNDO_WINDOW = 3               # early STOP re-cues the interrupted track
MUTE_GUARD = 1.0              # suppress an accidental second mute press
CLOCK_CHECK = 0.2             # repaint STOP only if its label changes

MIXER_CARD = "IQaudIODAC"     # Set this to match your system - check `aplay -l`
MIXER_SWITCH = "name='Digital Playback Switch'"     # this too.

FONT_PATH = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_SIZE = 12
MARGIN = 4

COLOURS = {
    "song": "#006633",
    "timeout": "#664400",
    "sting": "#222222",
    "stop": "#4B0082",
    "shutdown": "#330000",
    "mute": "#39E75F",        # sound live
    "muted": "#FF0000",       # sound muted
    "blank": "black",
}

deck = None
keys = {}
control_images = {}
font = None
clock_font = None
caption_font = None
stop_key = None

muted = False
muted_at = float("-inf")
player = None
player_deadline = None
last_played = None            # (key, index, monotonic start time)

hold_timers = {}
stopping = threading.Event()
shutdown_pending = threading.Event()
player_lock = threading.Lock()
hold_lock = threading.Lock()
shutdown_lock = threading.Lock()


# ---------- Sound files and key layout ----------

def wav_duration(path):
    try:
        with wave.open(str(path), "rb") as wav:
            rate = wav.getframerate()
            if rate <= 0:
                raise ValueError("invalid sample rate")
            return wav.getnframes() / rate
    except (OSError, EOFError, ValueError, wave.Error) as exc:
        print(f"no duration for {path.name}: {exc}", flush=True)
        return None


def load_groups():
    groups = {}
    for path in sorted(SOUNDS.glob("*.wav")):
        match = SCHEME.fullmatch(path.name)
        if not match:
            print(f"skipping {path.name}: expected a name like "
                  "sting01_01_title.wav", flush=True)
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


LEFT_KEYS = {
    0: "song1",
    5: "song2",
    10: "timeout",
}

RIGHT_KEYS = {
    4: "shutdown",
    9: "stop",
    14: "mute",
}


def build_keys(count):
    required = max(*LEFT_KEYS, *RIGHT_KEYS) + 1
    if count < required:
        raise ValueError(f"need at least {required} keys for this layout")

    groups = load_groups()
    layout = {}

    for key, name in LEFT_KEYS.items():
        layout[key] = {
            "kind": name.rstrip("0123456789"),
            "name": name,
            "tracks": groups.get(name, []),
            "next": 0,
        }

    for key, kind in RIGHT_KEYS.items():
        layout[key] = {"kind": kind}

    stings = sorted(
        (name for name in groups if name.startswith("sting")),
        key=lambda name: int(name[5:]),
    )
    sting_slots = [k for k in range(count) if k not in layout]

    for key, name in zip(sting_slots, stings):
        layout[key] = {
            "kind": "sting",
            "name": name,
            "tracks": groups.get(name, []),
            "next": 0,
        }

    for name in stings[len(sting_slots):]:
        print(f"not assigned: {name} ({len(groups.get(name, []))} tracks); "
              f"all {len(sting_slots)} sting keys are allocated", flush=True)

    return layout



# ---------- Rendering ----------

def load_font(base_size):
    width = deck.key_image_format()["size"][0]
    size = max(base_size, width * base_size // 72)
    try:
        return ImageFont.truetype(FONT_PATH, size)
    except OSError:
        return ImageFont.load_default()


def clock_text(seconds):
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes}:{seconds:02d}"


def duration_text(duration):
    return "?:??" if duration is None else clock_text(math.ceil(duration))


def build_control_images():
    """Composite PNGs onto solid key colours, then cache deck-native bytes."""
    result = {}
    resampling = getattr(Image, "Resampling", Image).LANCZOS

    for state in ("shutdown", "mute", "muted"):
        image = PILHelper.create_key_image(deck, background=COLOURS[state])
        width, height = image.size
        caption = f"HOLD {SHUTDOWN_HOLD}s" if state == "shutdown" else ""
        caption_area = height // 4 if caption else 0
        artwork_height = height - caption_area    # Set this to match your system
        path = ICONS / f"{state}.png"   # this too.

        try:
            with Image.open(path) as source:
                icon = source.convert("RGBA")

            # Crop transparent padding before sizing. This works for both
            # the small Lucide originals and the padded 72x72 exports.
            alpha_box = icon.getchannel("A").getbbox()
            if alpha_box is None:
                raise ValueError("image is fully transparent")
            icon = icon.crop(alpha_box)

            # Preserve aspect ratio and leave breathing room on the key.
            scale = min(
                (width * 2 / 3) / icon.width,
                (artwork_height - 2 * MARGIN) / icon.height,
            )
            size = (
                max(1, round(icon.width * scale)),
                max(1, round(icon.height * scale)),
            )
            icon = icon.resize(size, resampling)
            pos = ((width - icon.width) // 2,
                   (artwork_height - icon.height) // 2)
            image.paste(icon, pos, icon.getchannel("A"))
        except (OSError, ValueError) as exc:
            print(f"cannot use {path}: {exc}; using text", flush=True)
            label = {
                "shutdown": "SHUT\nDOWN",
                "mute": "MUTE",
                "muted": "MUTED",
            }[state]
            ImageDraw.Draw(image).multiline_text(
                (width // 2, artwork_height // 2), label,
                font=font, fill="white", anchor="mm", align="center",
            )

        if caption:
            ImageDraw.Draw(image).text(
                (width // 2, height - MARGIN), caption,
                font=caption_font, fill="white", anchor="mb",
            )

        result[state] = PILHelper.to_native_key_format(deck, image)
    return result


def send_native(key, data):
    with deck:
        deck.set_key_image(key, data)


def send_image(key, image):
    send_native(key, PILHelper.to_native_key_format(deck, image))


def wrap_title(measure, title, max_width, max_lines):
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


def draw_stop(label):
    image = PILHelper.create_key_image(deck, background=COLOURS["stop"])
    pen = ImageDraw.Draw(image)
    width, height = image.size
    centre = width // 2
    side = height // (3 if label is None else 4)
    top = height // 8
    left = centre - side // 2
    pen.rectangle((left, top, left + side - 1, top + side - 1), fill="white")
    pen.text((centre, top + side + 3), "STOP",
             font=font, fill="white", anchor="mt")

    if label is not None:
        chosen = clock_font
        if pen.textlength(label, font=chosen) > width - 2 * MARGIN:
            chosen = font
        pen.text((centre, height - MARGIN), label,
                 font=chosen, fill="white", anchor="mb")
    send_image(stop_key, image)


def draw(key):
    k = keys.get(key, {"kind": "blank"})
    kind = k["kind"]

    if kind in ("mute", "shutdown"):
        state = "muted" if kind == "mute" and muted else kind
        send_native(key, control_images[state])
        return

    if kind == "stop":
        draw_stop(playback_label())
        return

    image = PILHelper.create_key_image(deck, background=COLOURS[kind])
    if kind == "blank":
        send_image(key, image)
        return

    pen = ImageDraw.Draw(image)
    lines = ["TIMEOUT"] if kind == "timeout" else []
    if not k["tracks"]:
        lines.append("(empty)")
    else:
        index = k["next"]
        track = k["tracks"][index]
        space = image.width - 2 * MARGIN
        lines.extend(wrap_title(
            lambda s: pen.textlength(s, font=font),
            track["title"], space, 2 if kind == "timeout" else 3,
        ))
        counter = f"{index + 1}/{len(k['tracks'])}"
        duration = duration_text(track["duration"])
        bottom = image.height - MARGIN
        if pen.textlength(counter + " " + duration, font=font) <= space:
            pen.text((MARGIN, bottom), counter,
                     font=font, fill="white", anchor="lb")
        pen.text((image.width - MARGIN, bottom), duration,
                 font=font, fill="white", anchor="rb")

    pen.multiline_text((MARGIN, MARGIN), "\n".join(lines),
                       font=font, fill="white", spacing=2)
    send_image(key, image)


# ---------- Playback and DAC ----------

def play(wav=None, duration=None):
    """Stop the current aplay process, then optionally start another."""
    global player, player_deadline
    with player_lock:
        if player is not None:
            if player.poll() is None:
                player.terminate()
                try:
                    player.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    player.kill()
                    player.wait()
            player = None
        player_deadline = None

        if wav is None or stopping.is_set() or shutdown_pending.is_set():
            return None

        player = subprocess.Popen(
            ["aplay", "-q", str(wav)], stdin=subprocess.DEVNULL,
        )
        started = time.monotonic()
        if duration is not None:
            player_deadline = started + duration
        return started


def playback_label():
    with player_lock:
        if player is None or player.poll() is not None:
            return None
        if player_deadline is None:
            return "--:--"
        seconds = max(1, math.ceil(player_deadline - time.monotonic()))
        return clock_text(seconds)


def amixer(*args):
    try:
        result = subprocess.run(
            ["amixer", "-c", MIXER_CARD, *args],
            stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=1.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"amixer failed: {exc}", flush=True)
        return None

    if result.returncode:
        print(f"amixer failed: {result.stderr.strip()}", flush=True)
        return None
    return result.stdout


def read_output_muted():
    output = amixer("cget", MIXER_SWITCH)
    match = re.search(r"^\s*:\s*values=(\S+)", output or "", re.MULTILINE)
    if not match:
        print("could not read DAC mute state; assuming unmuted", flush=True)
        return False
    return all(value == "off" for value in match[1].split(","))


def toggle_mute(key):
    global muted, muted_at, last_played
    if muted and time.monotonic() - muted_at < MUTE_GUARD:
        print("ignoring repeat press on MUTE", flush=True)
        return

    want_mute = not muted
    switch = "off,off" if want_mute else "on,on"
    if amixer("-q", "cset", MIXER_SWITCH, switch) is not None:
        muted = want_mute
        if muted:
            muted_at = time.monotonic()
        print("DAC muted" if muted else "DAC unmuted", flush=True)
    else:
        print("DAC switch change failed; leaving displayed state unchanged",
              flush=True)

    # A mute press still stops the track if the hardware switch fails.
    if want_mute:
        last_played = None
        play()
    draw(key)


def stop_playback():
    global last_played
    pressed_at = time.monotonic()
    recent, last_played = last_played, None
    with player_lock:
        was_playing = player is not None and player.poll() is None
    play()
    if recent and was_playing:
        key, index, started = recent
        if pressed_at - started <= UNDO_WINDOW:
            keys[key]["next"] = index
            draw(key)
            print("re-cued", keys[key]["tracks"][index]["path"].name,
                  flush=True)


# ---------- Shutdown and input ----------

def shutdown():
    if not shutdown_lock.acquire(blocking=False):
        return
    try:
        if stopping.is_set() or shutdown_pending.is_set():
            return
        shutdown_pending.set()
        if status_led is not None:
            if hasattr(status_led, "kernel_blink"):
                status_led.kernel_blink()
            else:
                status_led.blink(on_time=0.2, off_time=0.2)
        print("shutting down", flush=True)
        try:
            play()
            result = subprocess.run(["sudo", "-n", "poweroff"])
            # systemd stopping this service kills the poweroff child too;
            # that is the shutdown working, not a refusal.
            if result.returncode and not stopping.is_set():
                print("poweroff refused; check sudo rights", flush=True)
                shutdown_pending.clear()
                if status_led is not None:
                    status_led.on()
                return
        except Exception as exc:
            print(f"shutdown failed: {exc}", flush=True)
            if stopping.is_set():
                return
            shutdown_pending.clear()
            if status_led is not None:
                status_led.on()
            return

        try:
            with deck:
                deck.set_brightness(0)
        except Exception:
            pass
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
    if stopping.is_set() or shutdown_pending.is_set():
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
        toggle_mute(key)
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
    if started is not None:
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


class KernelLed:
    """LED owned by the kernel (gpio-led overlay) so it stays lit until the
    Pi halts. A gpiozero pin is released when this process exits, which
    turns the LED off while the system is still shutting down."""

    def __init__(self, path):
        self.path = path
        self.keeps_state = True
        self._blinker = None
        self._blink_stop = threading.Event()
        self._write("trigger", "none")  # fail early if not writable

    def _write(self, name, value):
        (self.path / name).write_text(str(value))

    def _stop_blinking(self):
        if self._blinker is not None:
            self._blink_stop.set()
            self._blinker.join()
            self._blinker = None

    def on(self):
        self._stop_blinking()
        self._write("trigger", "none")
        self._write("brightness", 1)

    def off(self):
        self._stop_blinking()
        self._write("trigger", "none")
        self._write("brightness", 0)

    def blink(self, on_time, off_time):
        """Blink from this process; stops when the process exits."""
        self._stop_blinking()
        self._write("trigger", "none")
        stop = self._blink_stop = threading.Event()

        def run():
            lit = True
            while True:
                try:
                    self._write("brightness", int(lit))
                except OSError:
                    return
                if stop.wait(on_time if lit else off_time):
                    return
                lit = not lit

        self._blinker = threading.Thread(target=run, daemon=True)
        self._blinker.start()

    def kernel_blink(self):
        """Blink at the kernel's 500 ms default; survives this process.
        The timer files are root-owned, so the rate can't be changed."""
        self._stop_blinking()
        self._write("trigger", "timer")

    def close(self):
        self._stop_blinking()


def setup_gpio_led():
    global status_led
    try:
        if LED_SYSFS.exists():
            status_led = KernelLed(LED_SYSFS)
            return
        from gpiozero import LED
        status_led = LED(LED_PIN)
    except Exception as exc:
        print(f"Status LED unavailable: {exc}", flush=True)

# ---------- Startup and cleanup ----------

def request_stop(_signum, _frame):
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
    if status_led is not None:
        # Leave a kernel LED blinking when powering off.
        if not (getattr(status_led, "keeps_state", False)
                and shutdown_pending.is_set()):
            actions.append(("status LED", status_led.off))
        actions.append(("status LED close", status_led.close))
    actions.append(("audio player", play))
    if deck is not None:
        actions.extend([
            ("display", clear_deck),
            ("deck", deck.close),
        ])
    for name, action in actions:
        try:
            action()
        except Exception as exc:
            print(f"cleanup failed for {name}: {exc}", flush=True)


def main():
    global deck, keys, font, clock_font, caption_font
    global control_images, stop_key, muted

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    try:
        setup_gpio_led()
        if status_led is not None:
            status_led.blink(on_time=0.5, off_time=0.5)
        decks = DeviceManager().enumerate()
        if not decks:
            print("no Stream Deck found; waiting for one", flush=True)
            if status_led is not None:
                status_led.blink(on_time=0.1, off_time=0.1)  # fast = failure
            while not stopping.wait(2):
                decks = DeviceManager().enumerate()
                if decks:
                    break
            if not decks:
                return 1
            if status_led is not None:
                status_led.blink(on_time=0.5, off_time=0.5)

        deck = decks[0]
        deck.open()
        deck.reset()
        deck.set_brightness(40)

        font = load_font(FONT_SIZE)
        clock_font = load_font(21)
        caption_font = load_font(11)
        keys = build_keys(deck.key_count())
        stop_key = next(i for i, k in keys.items() if k["kind"] == "stop")
        control_images = build_control_images()

        # Respect the existing DAC switch state on a service restart.
        muted = read_output_muted()
        if muted:
            print("DAC is muted at startup; tap the red speaker to unmute",
                  flush=True)

        for key in range(deck.key_count()):
            draw(key)

        shown_label = None
        deck.set_key_callback(on_key)
        if status_led is not None:
            status_led.on()
        print("Deck ready.", flush=True)

        while not stopping.wait(CLOCK_CHECK):
            if not deck.read_thread.is_alive():
                print("Stream Deck reader stopped", flush=True)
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
