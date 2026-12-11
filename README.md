# gudrundeck

A Raspberry Pi sound player (stings, timeout songs, full songs) driven by an
Elgato Stream Deck, with an optional status LED and physical shutdown button.

- `src/deck.py` – the program that runs on the Pi (service `deck`).
- `src/collect.py` – runs on your computer: validates and sorts WAV files by
  length, applies fades, names them for the deck and rsyncs them to the Pi.
- `src/deck.service` – systemd unit (installed under `/opt/deck`).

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
 pin 13  GPIO27 ● ○  GND     pin 14   ← shutdown button (optional)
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

## Wiring the shutdown button (optional)

A momentary push button between **GPIO27 (pin 13)** and **GND** (pin 14).
The internal pull-up is used, so no resistor is needed. Hold it for 3 seconds
to shut the Pi down.

```
Pi pin 13 (GPIO27) ──[ button ]── Pi pin 14 (GND)
```

Set `USE_GPIO_SHUTDOWN = False` in `src/deck.py` to disable it; the on-deck
shutdown key works either way.

### LED that stays lit until the Pi halts (recommended)

A pin held by `gpiozero` is released when the service stops, which happens
early in shutdown, so the LED goes out before the green onboard LED. Let the
kernel own the pin instead, and `deck.py` will use it automatically:

1. Add to `/boot/config.txt` (`/boot/firmware/config.txt` on some images) and
   reboot:

   ```
   dtoverlay=gpio-led,gpio=17,label=deck-status
   ```

2. Let the `gpio` group control it:

   ```
   sudo cp src/99-deck-led.rules /etc/udev/rules.d/
   sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=leds
   ```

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
song), faded, written to `output/` and, if you confirm, rsynced to
`/opt/deck/sounds` and the deck restarted. Options: `--source`, `--output`,
`--keys` (default 15), `--pi`, `--no-fade`.

Names on the Pi follow `<group>_<number>_<title>.wav`, e.g.
`sting01_01_title.wav`, `song1_01_title.wav`, `timeout_01_title.wav`.

## Logs

```
journalctl -u deck -f
```
