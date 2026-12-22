# Sting Deck

A Raspberry Pi sound player (stings, timeout songs, full songs) driven by an
Elgato Stream Deck, with an optional status LED. Created as a compact solution
to add sounds and music to a sporting event.

- `src/deck.py` – the program that runs on the Pi (service `deck`).
- `src/collect.py` – runs on your computer: validates and sorts WAV files by
  length, applies fades, names them for the deck and rsyncs them to the Pi.
- `src/deck.service` – systemd unit (installed under `/opt/deck`).

## Audio board

The deck uses a SupTronics X400 v2.0 audio HAT (RCA outputs, headphone jack,
speaker terminals and volume knob) on the Pi's 40-pin header.

Top (components side):

![SupTronics X400 v2.0, top](assets/IMG-3630-01.jpeg)

Bottom (header side):

![SupTronics X400 v2.0, bottom](assets/IMG-1241-05.jpeg)

Jumpers and switch (vendor drawing):

![SupTronics X400 drawing](<assets/x400 drawing.png>)

## Wiring the status LED

The LED is driven through [gpiozero](https://gpiozero.readthedocs.io/) on
**BCM GPIO17 = physical pin 11** (`LED_PIN` in `src/deck.py`).

```
Pi pin 11 (GPIO17) ──[ 330 Ω ]──►|── Pi pin 9 (GND)
                     resistor    LED
```

| Part               | Connects to                        |
| ------------------ | ---------------------------------- |
| Resistor 220–470 Ω | Pin 11 (GPIO17) → LED anode (+)    |
| LED cathode (−)    | Pin 9 (GND), or any other GND pin  |

The anode is the longer leg; the cathode is the shorter leg, next to the flat
side of the LED body.

Relevant part of the 40-pin header (SD-card end up, pin 1 at top left):

```
 pin 1   3V3    ○ ○  5V      pin 2
 pin 3   SDA    ○ ○  5V      pin 4
 pin 5   SCL    ○ ○  GND     pin 6
 pin 7   GPIO4  ○ ○  TXD     pin 8
 pin 9   GND    ● ○  RXD     pin 10   ← LED cathode (GND)
 pin 11  GPIO17 ● ○  GPIO18  pin 12   ← LED anode via resistor
 pin 13  GPIO27 ○ ○  GND     pin 14
```

Notes:

- **Always use a series resistor** (330 Ω is a good default). A GPIO pin
  outputs 3.3 V and tolerates only a few mA; without a resistor you can
  damage the LED or the Pi.
- To use another pin, change `LED_PIN` (BCM numbering) in `src/deck.py`.
- No LED? Nothing to configure: if gpiozero or the pin is unavailable the
  deck logs "Status LED unavailable" and carries on.
- GPIO17/27 do not clash with an I²S DAC HAT such as the IQaudIO (GPIO18–21
  plus the ID/I²C pins). With a different HAT, check for conflicts.

### LED behaviour

| State                  | LED                 |
| ---------------------- | ------------------- |
| Deck ready             | solid on            |
| Shutting down          | fast blink (0.2 s)  |
| Service stopped        | off                 |

### LED that stays lit until the Pi halts (recommended)

A pin held by `gpiozero` is released when the service stops, which happens
early in shutdown, so the LED goes out before the green onboard LED. Let the
kernel own the pin instead, and `deck.py` will use it automatically:

1. Add to `/boot/config.txt` (`/boot/firmware/config.txt` on some images) and
   reboot:

   ```
   dtoverlay=gpio-led,gpio=17,label=deck-status,trigger=timer
   ```

2. Let the `gpio` group control it:

   ```
   sudo cp src/99-deck-led.rules /etc/udev/rules.d/
   sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=leds
   ```

`trigger=timer` makes the LED blink from early in boot; `deck.py` takes over
when it starts (blinking), and the LED goes solid once the deck is ready.

Without the overlay it falls back to gpiozero (LED goes out early on shutdown).

## Setup on the Pi

1. DietPi ships Python 3.13. Install the GPIO libraries from apt
   (`sudo apt install python3-gpiozero python3-lgpio libusb-1.0-0 libhidapi-libusb0`);
   `lgpio` has no wheel for the Zero's ARMv6 and building it needs `swig`.
   Install `streamdeck` and `pillow` into the venv. Install the Stream Deck udev rule
   (`60-python3-elgato-streamdeck.rules`).
2. Copy `src/deck.py` to `/opt/deck/` and create a venv at
   `/opt/deck/venv` with `python3 -m venv --system-site-packages` so it sees the apt GPIO packages.
3. Find your sound card with `aplay -l` and set `MIXER_CARD` / `MIXER_SWITCH`
   in `src/deck.py`.
4. Allow passwordless poweroff for the service user, e.g.
   `dietpi ALL=(ALL) NOPASSWD: /usr/sbin/poweroff`.
5. Install the service:

   ```
   sudo cp src/deck.service /etc/systemd/system/deck.service
   sudo systemctl enable --now deck
   ```

## Adding sounds

Put 16-bit stereo 44.1/48 kHz WAV files in `source/`, then:

```
uv run src/collect.py --pi dietpi@gudrundeck.lan
```

Files are sorted by length (≤30 s sting, ≤90 s timeout song, longer full
song), levelled, faded, written to `output/` and, if you confirm, rsynced to
`/opt/deck/sounds` and the deck restarted. Options: `--source`, `--output`,
`--keys` (default 15), `--pi`, `--no-fade`, `--no-normalize`, `--target-db`.

**Loudness:** each file is gain-adjusted so its RMS level hits `--target-db`
(default −18 dBFS), so quiet and loud sources sound alike on the deck. Peaks
are kept below −1 dBFS (no clipping) and boosts are capped at +12 dB, so a
very dynamic file may end up a little quieter than the target. The applied
gain is printed per file. Done on your computer; the Pi does no extra work.

**Checks:** besides format, truncation and silence, `collect.py` warns about
identical files, files with the same title, clipped (distorted) sources and
long silent lead-ins. It also lists skipped non-WAV files and notes song or
timeout keys that would be empty.

Names on the Pi follow `<group>_<number>_<title>.wav`, e.g.
`sting01_01_title.wav`, `song1_01_title.wav`, `timeout_01_title.wav`.

## Protecting the SD card

1. **Journal in RAM** (the deck's own logs are the main writer):

   ```
   sudo mkdir -p /etc/systemd/journald.conf.d
   sudo cp src/deck-journald.conf /etc/systemd/journald.conf.d/deck.conf
   sudo systemctl restart systemd-journald
   ```

   Logs are then lost on reboot; `journalctl -u deck -b` still works until then.

## Webapp deck

Sometimes, you need to run the deck without the hardware. That's why we have a 
light-weight deck running as a webapp on havardgulldahl.github.io/stingdeck.

It is a standalone html/javascript web app, designed for ipads and laptops, 
with a button array just like the hardware Elgato Stream Deck. The buttons work 
the same (except the poweroff-button).

The page is rebuilt on every git commit by Github Pages.

The app loads the sounds on startup from a password protected zip file.

Build the zip with `uv run src/collect.py` (it offers to at the end) or on its
own with `uv run src/webzip.py`. It needs `ffmpeg` and `7z`, converts the deck
WAVs in `output/` to 192 kbps mp3 and writes an AES-256 encrypted `sounds.zip`
(not checked in). Set `DECK_ZIP_PASSWORD` to skip the password prompt. Upload
it as an asset on a GitHub release:

```
gh release upload <tag> sounds.zip --clobber
```

The page downloads the latest release's `sounds.zip`. If the browser blocks
that download, choose a local copy of the file on the password screen instead.
