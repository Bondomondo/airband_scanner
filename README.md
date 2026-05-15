# Air Traffic Radio Scanner

A terminal TUI for monitoring VHF AM air traffic radio and ADS-B aircraft
positions using a cheap RTL-SDR USB dongle.

```
┌─ ATC Scanner │ LIVE/AUTO │ Gain: 40 dB │ Center: 119.100 MHz │ Live: 6 ch │ ADS-B: ● 14 ac ─┐
│ ░░▁▂▂▃▄▅▆▆▅▃▂▁░░░░░░░░░░░▁▂▃▄▅▆▇▇▆▅▄▃▂░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░░ │
│ (spectrum analyzer — 2.4 MHz wide, bar chart)                                                │
├── VHF Channels ──┬── ADS-B Traffic ──────────────────────────────────────────────────────────┤
│ ►  118.500 LIVE ▁ │ ICAO   Callsign  Alt ft  Spd kt  Hdg°  Lat      Lon      V/S   Seen     │
│    119.000 LIVE   │ 4CA8F1  SAS123   37000   460     275   59.8901  17.2340  -64   12s      │
│    121.500 LIVE ▂ │ 4B1D02  RYR456   28500   430     095   60.1234  18.5678   0    45s      │
└──────────────────┴───────────────────────────────────────────────────────────────────────────┘
```

## Features

- **VHF AM channelizer** — captures a 2.4 MHz-wide slice of spectrum with one
  RTL-SDR and simultaneously decodes all channels that fall within the window.
  No switching between frequencies; all monitored channels are live at once.
- **Spectrum analyzer** — real-time bar chart of the full 2.4 MHz capture
  window, with channel positions marked.
- **Signal meter** — RMS level bar with peak hold for the currently active
  channel.
- **Full-scan mode** — uses `rtl_fm` to step through all configured
  frequencies with squelch-and-hold (useful when frequencies span more than
  2.4 MHz).
- **ADS-B traffic tab** — connects to a running `dump1090` instance and
  displays a live aircraft table: ICAO hex, callsign, altitude, speed,
  heading, position, vertical speed, and age.
- **In-TUI frequency management** — add, edit, and delete frequencies without
  leaving the app; changes are saved to the config file immediately.
- **Transmission log** — every detected transmission is written to
  `transmissions.log` with timestamp, frequency, and label.


## Hardware requirements

- **RTL-SDR dongle** — any RTL2832U-based dongle works. Tested with
  Nooelec NESDR SMArt v5 (RTL2832U + R820T2).
- **Antenna** — a simple telescopic or whip antenna tuned to the VHF AM
  airband (118–137 MHz) is sufficient. For ADS-B (1090 MHz) a separate
  dedicated antenna and a second dongle gives best results.


## Software requirements

| Package | Notes |
|---------|-------|
| `rtl-sdr` | Provides `rtl_sdr` and `rtl_fm` binaries |
| `alsa-utils` | Provides `aplay` for audio playback |
| Python ≥ 3.11 | |
| `numpy` | IQ processing and FFT |
| `scipy` | FIR filter design (`firwin`, `upfirdn`) |
| `textual` ≥ 0.80 | Terminal UI framework |

### Install on Debian / Ubuntu

```bash
sudo apt install rtl-sdr alsa-utils python3-pip
pip install numpy scipy textual
```

### ADS-B (optional second dongle)

```bash
sudo apt install dump1090-mutability
# or build dump1090-fa from source
```


## Quick start

```bash
# Clone / copy the files so scanner.py and frequencies.conf are in the same directory
cd radio_scanner

# Run with the default frequency file
python3 scanner.py

# Run with a custom frequency file
python3 scanner.py my_freqs.conf

# Run with ADS-B data from a remote dump1090 host
python3 scanner.py --adsb-host 192.168.1.10
```

The TUI starts immediately. Press **Tab** (or click) to switch between the
*VHF Channels* and *ADS-B Traffic* tabs.


## Keyboard controls

| Key | Action |
|-----|--------|
| `c` | Toggle **LIVE** (channelizer, simultaneous) / **SCAN** (all freqs, squelch-and-hold) mode |
| `s` | Toggle **AUTO** (scanner picks loudest) / **HOLD** (stay on selected channel) |
| `Enter` | Select highlighted channel and switch to HOLD |
| `↑` / `↓` | Move cursor in the channel table |
| `a` | **Add** a new frequency (opens dialog) |
| `e` | **Edit** the highlighted frequency (opens dialog) |
| `d` | **Delete** — press once to arm, press again within 3 s to confirm |
| `+` / `-` | Raise / lower RF gain by 3 dB (restarts capture) |
| `q` | Quit |

In the **Add / Edit** dialogs:

| Key | Action |
|-----|--------|
| `Tab` | Move between fields |
| `Enter` | Submit (same as clicking the button) |
| `Escape` | Cancel |


## Operating modes

### LIVE mode (channelizer)

The scanner captures a 2.4 MHz-wide IQ stream from the dongle and applies a
software channelizer in Python. Every frequency that falls within the current
capture window is monitored simultaneously — you will hear all active
transmissions without missing any.

The header shows which channels are **LIVE** (inside the window) and which are
**OUT** (outside the window and silent in this mode). The optimal capture
center is chosen automatically to fit the most channels in the window.

In **AUTO** the scanner outputs audio from whichever channel has the highest
RMS signal above the noise floor. In **HOLD** audio comes from the channel
selected with `Enter`.

### SCAN mode

The scanner uses `rtl_fm` to tune to one channel at a time. When the channel
goes silent for 1.5 seconds the scanner advances to the next frequency. Use
this mode when your frequencies are spread further than 2.4 MHz apart (e.g.
mixing 118 MHz and 133 MHz channels).

Gain changes (`+`/`-`) restart the audio capture in both modes.


## ADS-B traffic

The *ADS-B Traffic* tab shows aircraft decoded by a separately running
`dump1090` instance. The scanner connects to `dump1090`'s SBS output (TCP
port 30003) and parses position, identification, and velocity messages.

### Running dump1090 alongside the scanner

With **two RTL-SDR dongles** (recommended):

```bash
# Dongle 0: scanner uses it automatically for VHF
# Dongle 1: dump1090 for ADS-B at 1090 MHz
dump1090 --net -d 1 --quiet
```

With a **single dongle** you must choose one function at a time:

```bash
# Run dump1090 alone (no VHF scanning)
dump1090 --net --quiet

# Then in another terminal, connect the scanner's ADS-B display to it:
python3 scanner.py        # VHF is inactive if the device is busy
```

### ADS-B table columns

| Column | Description |
|--------|-------------|
| ICAO | 24-bit ICAO Mode S hex address (unique per aircraft) |
| Callsign | Flight callsign / tail number (from identification message) |
| Alt ft | Barometric altitude in feet |
| Spd kt | Ground speed in knots |
| Hdg° | Track / heading in degrees |
| Lat / Lon | Last known position (decimal degrees) |
| V/S | Vertical speed in feet per minute (positive = climbing) |
| Seen | Seconds since the last message from this aircraft |

Aircraft are removed from the table after **120 seconds** of silence.

The header shows connection status:
- `● 14 ac` — connected to dump1090, 14 aircraft tracked
- `○ 0 ac` — not connected (dump1090 not running or wrong host/port)

### Custom dump1090 host or port

```bash
python3 scanner.py --adsb-host 192.168.1.20 --adsb-port 30003
```


## Frequency configuration file

Frequencies are stored in a plain-text file (default: `frequencies.conf`).

```
# Lines starting with # are comments

# Optional: fix the channelizer center frequency
# center_freq = 119100000

# Format: MHz  Label
118.500  Arlanda Tower 01L/19R
119.000  Arlanda ATIS arr
121.500  Guard/Emergency
```

- **MHz** — decimal frequency in megahertz (e.g. `118.500`)
- **Label** — free-text name, used in the table and the transmission log
- **center_freq** — optional; if omitted the scanner picks the center that fits
  the most channels in the 2.4 MHz capture window

Changes made in the TUI (add / edit / delete) are written back to this file
immediately. The file is rewritten with frequencies sorted by MHz; comments
and the `center_freq` directive are preserved.


## Transmission log

Every rising edge of activity on any channel is appended to `transmissions.log`:

```
2024-05-11 14:32:07  118.500 MHz  Arlanda Tower 01L/19R  Transmission detected
2024-05-11 14:32:51  121.500 MHz  Guard/Emergency        Transmission detected
```

The file is created in the working directory. It grows indefinitely; rotate or
archive it manually as needed.


## Tuning tips

| Symptom | Try |
|---------|-----|
| No audio, static only | Increase gain (`+`); move antenna closer to a window |
| Overloaded / distorted audio | Decrease gain (`-`) |
| Some channels show OUT | Those frequencies are outside the 2.4 MHz window; either add a `center_freq` directive or switch to SCAN mode |
| RTL-SDR device busy error | Another process (e.g. `dump1090`) is using the same device; use `--device` flags to assign different dongle indices |
| ADS-B tab always empty | Start `dump1090 --net`; verify with `nc localhost 30003` that SBS messages are flowing |
| Callsign column blank | dump1090 only sends identification messages when the aircraft transmits them; altitude / position arrive first |


## File layout

```
radio_scanner/
├── scanner.py          Main program
├── frequencies.conf    Frequency configuration (editable in TUI)
└── transmissions.log   Transmission log (created on first run)
```
