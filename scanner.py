#!/usr/bin/env python3
"""
Air Traffic Radio Scanner — Textual TUI
VHF AM channelizer + ADS-B traffic display (via dump1090 SBS TCP)
"""

import argparse
import json
import logging
import socket
import subprocess
import sys
import time
import threading
import numpy as np
from scipy.signal import firwin, upfirdn
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.reactive import reactive
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, DataTable, Input, Label, RichLog, TabbedContent, TabPane
from rich.text import Text

# ── Static configuration ──────────────────────────────────────────────────────

GAIN         = 40
AUDIO_RATE   = 48000
CAPTURE_RATE = 2_400_000
DECIMATE     = 50
CHUNK_IQ     = 240_000
N_TAPS       = 101
LPF_CUTOFF   = 15_000
AUDIO_SCALE  = 16000.0 / 127.5
BAND_MARGIN  = 50_000
RTL_FM_RATE  = 200000
SCAN_DWELL   = 1.5
NOISE_FLOOR  = 200
SIGNAL_FULL  = 6000
PEAK_HOLD_S  = 2.0
LOG_FILE      = "transmissions.log"
ADSB_LOG_FILE = "adsb_traffic.log"
SDR_DEVICE    = 0
SCAN_NORMALIZE = True   # normalize rtl_fm RMS against per-channel noise floor

FFT_SIZE     = 2048
DB_MIN       = 20.0
DB_MAX       = 80.0

ADSB_HOST    = "127.0.0.1"
ADSB_PORT    = 30003
ADSB_TIMEOUT = 120.0    # seconds before an aircraft is dropped

# ── Dynamic configuration ─────────────────────────────────────────────────────

FREQUENCIES      = []
CENTER_FREQ      = None

# ── Runtime state ─────────────────────────────────────────────────────────────

running          = True
current_idx      = 0
scan_mode        = True
channelizer_mode = True
lock             = threading.Lock()

rtl_proc         = None
aplay_proc       = None
stop_event       = threading.Event()

_rms             = 0.0
_peak            = 0.0
_peak_time       = 0.0
_meter_lock      = threading.Lock()

_filter_taps       = None
_in_window_idxs    = []
channel_rms        = {}
active_channel_idx = 0
_channel_active    = {}

_FFT_WINDOW      = None
_spectrum_smooth = None
_spectrum_lock   = threading.Lock()

_ui_spectrum_cb  = None
_ui_rms_cb       = None
_ui_log_cb       = None

_aircraft        = {}    # icao -> {callsign, altitude, speed, heading, lat, lon, vrate, last_seen}
_adsb_lock       = threading.Lock()
_adsb_log_lock   = threading.Lock()
_adsb_connected  = False
_adsb_ui_cb      = None


def _set_ui_callbacks(spectrum_cb, rms_cb, log_cb):
    global _ui_spectrum_cb, _ui_rms_cb, _ui_log_cb
    _ui_spectrum_cb, _ui_rms_cb, _ui_log_cb = spectrum_cb, rms_cb, log_cb


# ── Config loading ────────────────────────────────────────────────────────────

def _load_frequencies(path: str) -> tuple[list, int | None]:
    freqs = []
    center_override = None
    try:
        with open(path) as f:
            for lineno, raw in enumerate(f, 1):
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                if line.lower().startswith("center_freq"):
                    try:
                        center_override = int(line.split("=", 1)[1].strip())
                    except (IndexError, ValueError):
                        pass
                    continue
                parts = line.split(None, 1)
                try:
                    freq = float(parts[0])
                    label = parts[1].strip() if len(parts) > 1 else str(freq)
                    freqs.append((freq, label))
                except (ValueError, IndexError):
                    pass
    except FileNotFoundError:
        sys.exit(f"ERROR: frequency file not found: {path}")
    if not freqs:
        sys.exit(f"ERROR: no valid frequencies found in {path}")
    return freqs, center_override


def _best_center(frequencies: list) -> int:
    usable   = CAPTURE_RATE / 2 - BAND_MARGIN
    freqs_hz = sorted(f * 1e6 for f, _ in frequencies)
    candidates = list(freqs_hz)
    for i in range(len(freqs_hz) - 1):
        candidates.append((freqs_hz[i] + freqs_hz[i + 1]) / 2)
    best_center = freqs_hz[len(freqs_hz) // 2]
    best_count  = 0
    for c in candidates:
        count = sum(1 for f in freqs_hz if abs(f - c) < usable)
        if count > best_count:
            best_count  = count
            best_center = c
    return round(best_center / 25_000) * 25_000


def _save_frequencies(path: str, frequencies: list):
    center_directive = None
    try:
        with open(path) as f:
            for line in f:
                if line.strip().lower().startswith("center_freq"):
                    center_directive = line.strip()
                    break
    except FileNotFoundError:
        pass
    with open(path, "w") as f:
        f.write("# Air Traffic Frequencies\n")
        f.write("# Format: MHz  Label\n")
        if center_directive:
            f.write(f"{center_directive}\n")
        f.write("\n")
        for mhz, label in sorted(frequencies, key=lambda x: x[0]):
            f.write(f"{mhz:.3f}  {label}\n")


# ── Logging ───────────────────────────────────────────────────────────────────

def _setup_logger():
    logging.basicConfig(
        filename=LOG_FILE,
        level=logging.INFO,
        format="%(asctime)s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def _log_transmission(freq_mhz: float, label: str):
    logging.info(f"{freq_mhz:.3f} MHz  {label:<22}  Transmission detected")
    if _ui_log_cb:
        _ui_log_cb(freq_mhz, label)


def _log_adsb_update(icao: str, fields: dict):
    record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "icao": icao}
    record.update(fields)
    with _adsb_log_lock:
        with open(ADSB_LOG_FILE, "a") as f:
            f.write(json.dumps(record) + "\n")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _in_window(freq_mhz: float) -> bool:
    if CENTER_FREQ is None:
        return False
    return abs(freq_mhz * 1e6 - CENTER_FREQ) < (CAPTURE_RATE / 2 - BAND_MARGIN)


def _mini_rms_bar(rms: float, width: int = 8) -> str:
    blocks = " ▁▂▃▄▅▆▇█"
    level = min(max((rms - NOISE_FLOOR) / (SIGNAL_FULL - NOISE_FLOOR), 0.0), 1.0)
    filled = int(level * width)
    frac   = (level * width - filled) * (len(blocks) - 1)
    bar = blocks[-1] * filled
    if filled < width:
        bar += blocks[int(frac)]
        bar += " " * (width - filled - 1)
    return bar


# ── ADS-B decoder (dump1090 SBS port 30003) ───────────────────────────────────

def _parse_sbs_line(line: str) -> tuple[str, dict] | None:
    """
    Parse one SBS BaseStation line from dump1090.
    Returns (icao_hex, fields_dict) or None if nothing useful.
    """
    parts = line.strip().split(",")
    if len(parts) < 10 or parts[0] != "MSG":
        return None
    try:
        msg_type = int(parts[1])
        icao = parts[4].upper().strip()
        if not icao:
            return None
        fields: dict = {}
        if msg_type == 1:
            cs = parts[10].strip()
            if cs:
                fields["callsign"] = cs
        elif msg_type == 3:
            alt = parts[11].strip()
            lat = parts[14].strip()
            lon = parts[15].strip()
            if alt:
                try:
                    fields["altitude"] = int(float(alt))
                except ValueError:
                    pass
            if lat and lon:
                fields["lat"] = float(lat)
                fields["lon"] = float(lon)
        elif msg_type == 4:
            spd = parts[12].strip()
            hdg = parts[13].strip()
            vrt = parts[16].strip()
            if spd:
                try:
                    fields["speed"] = int(float(spd))
                except ValueError:
                    pass
            if hdg:
                try:
                    fields["heading"] = int(float(hdg))
                except ValueError:
                    pass
            if vrt:
                try:
                    fields["vrate"] = int(float(vrt))
                except ValueError:
                    pass
        elif msg_type == 5:
            alt = parts[11].strip()
            if alt:
                try:
                    fields["altitude"] = int(float(alt))
                except ValueError:
                    pass
        elif msg_type == 6:
            squawk = parts[17].strip()
            if squawk:
                fields["squawk"] = squawk
        return (icao, fields) if fields else None
    except (ValueError, IndexError):
        return None


def _adsb_reader():
    global _adsb_connected
    while running:
        try:
            with socket.create_connection((ADSB_HOST, ADSB_PORT), timeout=5) as sock:
                _adsb_connected = True
                sock.settimeout(2.0)
                buf = ""
                while running:
                    try:
                        chunk = sock.recv(4096).decode("ascii", errors="ignore")
                        if not chunk:
                            break
                        buf += chunk
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            result = _parse_sbs_line(line)
                            if result:
                                icao, fields = result
                                now = time.monotonic()
                                with _adsb_lock:
                                    entry = _aircraft.setdefault(icao, {})
                                    entry.update(fields)
                                    entry["last_seen"] = now
                                _log_adsb_update(icao, fields)
                                if _adsb_ui_cb:
                                    _adsb_ui_cb()
                    except socket.timeout:
                        pass
        except (ConnectionRefusedError, OSError):
            pass
        _adsb_connected = False
        # wait 5 s before retrying, checking running every 100 ms
        for _ in range(50):
            if not running:
                return
            time.sleep(0.1)


# ── Audio pipeline ────────────────────────────────────────────────────────────

def _sdr_cmd() -> list[str]:
    cmd = ["rtl_sdr", "-d", str(SDR_DEVICE), "-f", str(CENTER_FREQ), "-s", str(CAPTURE_RATE)]
    if GAIN > 0:
        cmd += ["-g", str(GAIN)]
    return cmd + ["-"]


def _rtl_cmd(freq_mhz: float) -> list[str]:
    cmd = [
        "rtl_fm", "-d", str(SDR_DEVICE), "-f", str(int(freq_mhz * 1e6)),
        "-M", "am", "-s", str(RTL_FM_RATE), "-r", str(AUDIO_RATE), "-l", "0",
    ]
    if GAIN >= 0:
        cmd += ["-g", str(GAIN)]
    return cmd


def _aplay_cmd() -> list[str]:
    return ["aplay", "-r", str(AUDIO_RATE), "-f", "S16_LE", "-t", "raw", "--quiet"]


def _ddc(iq, freq_hz, sample_offset, prev_tail_r, prev_tail_q):
    OVERLAP = N_TAPS - 1
    SKIP    = OVERLAP // DECIMATE
    offset  = freq_hz - CENTER_FREQ
    n   = np.arange(sample_offset, sample_offset + len(iq), dtype=np.float64)
    lo  = np.exp((-2j * np.pi * offset / CAPTURE_RATE) * n).astype(np.complex64)
    mixed   = iq * lo
    ext_r   = np.concatenate([prev_tail_r, mixed.real])
    ext_q   = np.concatenate([prev_tail_q, mixed.imag])
    audio_n = len(iq) // DECIMATE
    ai = upfirdn(_filter_taps, ext_r, up=1, down=DECIMATE)[SKIP:SKIP + audio_n]
    aq = upfirdn(_filter_taps, ext_q, up=1, down=DECIMATE)[SKIP:SKIP + audio_n]
    audio = np.sqrt(ai ** 2 + aq ** 2).astype(np.float32)
    return audio, mixed.real[-(OVERLAP):].copy(), mixed.imag[-(OVERLAP):].copy()


def _audio_reader_channelizer(rtl, aplay, ev: threading.Event,
                               in_window_idxs: list, freqs_snap: list):
    global _rms, _peak, _peak_time, channel_rms, active_channel_idx, current_idx

    OVERLAP   = N_TAPS - 1
    RAW_BYTES = CHUNK_IQ * 2
    AUDIO_N   = CHUNK_IQ // DECIMATE
    SILENT    = np.zeros(AUDIO_N, dtype=np.int16).tobytes()
    alpha     = 0.4

    tails_r = {i: np.zeros(OVERLAP, dtype=np.float32) for i in in_window_idxs}
    tails_q = {i: np.zeros(OVERLAP, dtype=np.float32) for i in in_window_idxs}
    sample_offset = 0
    buf = b""

    while not ev.is_set():
        try:
            while len(buf) < RAW_BYTES and not ev.is_set():
                chunk = rtl.stdout.read(RAW_BYTES - len(buf))
                if not chunk:
                    return
                buf += chunk
            if ev.is_set():
                return
            raw_bytes, buf = buf[:RAW_BYTES], buf[RAW_BYTES:]
        except (OSError, ValueError):
            return

        raw = np.frombuffer(raw_bytes, dtype=np.uint8).astype(np.float32) - 127.5
        iq  = (raw[0::2] + 1j * raw[1::2]).astype(np.complex64)

        snap_spectrum = None
        if _ui_spectrum_cb is not None and _FFT_WINDOW is not None:
            fft_in  = iq[:FFT_SIZE] * _FFT_WINDOW
            raw_mag = np.abs(np.fft.fftshift(np.fft.fft(fft_in, FFT_SIZE))).astype(np.float32)
            raw_db  = 20.0 * np.log10(raw_mag + 1e-10)
            with _spectrum_lock:
                _spectrum_smooth[:] = 0.3 * raw_db + 0.7 * _spectrum_smooth
                snap_spectrum = _spectrum_smooth.copy()

        with lock:
            snap_mode = scan_mode
            snap_idx  = current_idx

        audio_by_idx = {}
        rms_by_idx   = {}
        for i in in_window_idxs:
            freq_hz = freqs_snap[i][0] * 1e6
            audio, tails_r[i], tails_q[i] = _ddc(
                iq, freq_hz, sample_offset, tails_r[i], tails_q[i]
            )
            rms_by_idx[i]   = float(np.sqrt(np.mean(audio ** 2)))
            audio_by_idx[i] = audio

            was_active = _channel_active.get(i, False)
            is_active  = rms_by_idx[i] > NOISE_FLOOR * 1.5
            if is_active and not was_active:
                freq, label = freqs_snap[i]
                _log_transmission(freq, label)
            _channel_active[i] = is_active

        sample_offset += CHUNK_IQ

        if not snap_mode and snap_idx in in_window_idxs:
            chosen_idx = snap_idx
        elif not snap_mode:
            chosen_idx = None
        else:
            chosen_idx = max(in_window_idxs, key=lambda i: rms_by_idx[i])
            if rms_by_idx[chosen_idx] > NOISE_FLOOR:
                with lock:
                    if scan_mode:
                        current_idx = chosen_idx

        if chosen_idx is not None:
            audio     = audio_by_idx[chosen_idx] - audio_by_idx[chosen_idx].mean()
            pcm       = (audio * AUDIO_SCALE).clip(-32767, 32767).astype(np.int16)
            pcm_bytes = pcm.tobytes()
            rms_out   = float(np.sqrt(np.mean(pcm.astype(np.float32) ** 2)))
        else:
            pcm_bytes = SILENT
            rms_out   = 0.0

        with _meter_lock:
            now  = time.monotonic()
            _rms = alpha * rms_out + (1 - alpha) * _rms
            if _rms > _peak or now - _peak_time > PEAK_HOLD_S:
                _peak      = _rms
                _peak_time = now
            for i in in_window_idxs:
                prev = channel_rms.get(i, 0.0)
                channel_rms[i] = alpha * rms_by_idx[i] + (1 - alpha) * prev
            if chosen_idx is not None:
                active_channel_idx = chosen_idx

        if snap_spectrum is not None and _ui_spectrum_cb:
            with _meter_lock:
                ch_rms_snap = dict(channel_rms)
            _ui_spectrum_cb(snap_spectrum, ch_rms_snap)

        if _ui_rms_cb:
            with _meter_lock:
                _ui_rms_cb(_rms, active_channel_idx, _peak)

        try:
            aplay.stdin.write(pcm_bytes)
            aplay.stdin.flush()
        except (OSError, BrokenPipeError):
            return


def _audio_reader_rtlpm(rtl, aplay, ev: threading.Event, freqs_snap: list):
    global _rms, _peak, _peak_time
    chunk      = 4096
    alpha      = 0.4
    alpha_slow = 0.05   # slow EMA tracks the per-channel noise floor
    noise_ema  = None   # reset on every _start() call (new thread)

    while not ev.is_set():
        try:
            data = rtl.stdout.read(chunk)
        except (OSError, ValueError):
            break
        if not data:
            break

        samples  = np.frombuffer(data, dtype=np.int16).astype(np.float32)
        rms_raw  = float(np.sqrt(np.mean(samples ** 2)))

        if SCAN_NORMALIZE:
            # Normalize against the per-channel noise floor so the existing
            # NOISE_FLOOR threshold works regardless of gain or hardware noise level.
            # On a quiet channel rms ≈ NOISE_FLOOR; a real transmission pushes it
            # well above NOISE_FLOOR * 1.5.
            if noise_ema is None:
                noise_ema = max(rms_raw, 1.0)
            else:
                noise_ema = alpha_slow * rms_raw + (1 - alpha_slow) * noise_ema
            rms = (rms_raw / noise_ema) * NOISE_FLOOR
        else:
            rms = rms_raw

        with lock:
            idx = current_idx
        was_active = _channel_active.get(idx, False)
        is_active  = rms > NOISE_FLOOR * 1.5
        if is_active and not was_active:
            freq, label = freqs_snap[idx]
            _log_transmission(freq, label)
        _channel_active[idx] = is_active

        with _meter_lock:
            _rms = alpha * rms + (1 - alpha) * _rms
            now  = time.monotonic()
            if _rms > _peak or now - _peak_time > PEAK_HOLD_S:
                _peak      = _rms
                _peak_time = now

        if _ui_rms_cb:
            with _meter_lock:
                _ui_rms_cb(_rms, idx, _peak)

        try:
            aplay.stdin.write(data)
        except (OSError, BrokenPipeError):
            break


def _stop():
    global rtl_proc, aplay_proc
    stop_event.set()
    for p in (rtl_proc, aplay_proc):
        if p and p.poll() is None:
            try:
                if p.stdin:
                    p.stdin.close()
            except OSError:
                pass
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()


def _start():
    global rtl_proc, aplay_proc, _rms, _peak, _peak_time
    _stop()
    stop_event.clear()

    with _meter_lock:
        _rms = _peak = 0.0
        _peak_time = 0.0
        channel_rms.clear()

    time.sleep(0.15)

    aplay_proc = subprocess.Popen(
        _aplay_cmd(), stdin=subprocess.PIPE, stderr=subprocess.DEVNULL
    )

    with lock:
        freqs_snap = list(FREQUENCIES)
        c_mode     = channelizer_mode
        c_idx      = current_idx

    if c_mode:
        rtl_proc = subprocess.Popen(
            _sdr_cmd(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0
        )
        time.sleep(0.05)
        if rtl_proc.poll() is not None:
            rtl_proc = aplay_proc = None
            return
        t = threading.Thread(
            target=_audio_reader_channelizer,
            args=(rtl_proc, aplay_proc, stop_event, _in_window_idxs, freqs_snap),
            daemon=True,
        )
    else:
        freq_mhz = freqs_snap[c_idx][0]
        rtl_proc = subprocess.Popen(
            _rtl_cmd(freq_mhz), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        t = threading.Thread(
            target=_audio_reader_rtlpm,
            args=(rtl_proc, aplay_proc, stop_event, freqs_snap),
            daemon=True,
        )
    t.start()


def _scanner_loop():
    silence_since = time.monotonic()
    while running:
        if channelizer_mode:
            time.sleep(0.1)
            continue
        with _meter_lock:
            rms = _rms
        with lock:
            s_mode = scan_mode
        if rms > NOISE_FLOOR * 1.5:
            silence_since = time.monotonic()
        elif s_mode and time.monotonic() - silence_since >= SCAN_DWELL:
            with lock:
                current_idx = (current_idx + 1) % len(FREQUENCIES)
            _start()
            silence_since = time.monotonic()
        time.sleep(0.1)


# ── Textual messages ──────────────────────────────────────────────────────────

class SpectrumUpdate(Message):
    def __init__(self, spectrum_db: np.ndarray, ch_rms: dict):
        super().__init__()
        self.spectrum_db = spectrum_db
        self.ch_rms      = ch_rms


class RmsUpdate(Message):
    def __init__(self, rms: float, active_idx: int, peak: float):
        super().__init__()
        self.rms        = rms
        self.active_idx = active_idx
        self.peak       = peak


class LogEntry(Message):
    def __init__(self, freq_mhz: float, label: str):
        super().__init__()
        self.freq_mhz = freq_mhz
        self.label    = label


class AircraftUpdate(Message):
    pass


# ── Spectrum widget ───────────────────────────────────────────────────────────

class SpectrumWidget(Widget):
    spectrum_data     = reactive(lambda: np.zeros(FFT_SIZE), repaint=True, always_update=True)
    channel_positions = reactive(list, repaint=True, always_update=True)

    def render(self) -> Text:
        w = self.size.width or 80
        h = self.size.height or 12
        chart_rows = max(h - 2, 1)

        data      = self.spectrum_data
        positions = self.channel_positions

        bins = len(data)
        cols = []
        for c in range(w):
            lo = int(c * bins / w)
            hi = max(int((c + 1) * bins / w), lo + 1)
            cols.append(float(np.max(data[lo:hi])))

        def db_to_frac(db):
            return min(max((db - DB_MIN) / (DB_MAX - DB_MIN), 0.0), 1.0)

        bar_chars  = " ▁▂▃▄▅▆▇█"
        ch_col_set = {cp[0] for cp in positions}

        lines = Text()
        for row in range(chart_rows):
            threshold = 1.0 - row / chart_rows
            for c, db in enumerate(cols):
                frac  = db_to_frac(db)
                is_ch = c in ch_col_set
                if frac >= threshold:
                    cell_frac = min((frac - threshold) * chart_rows, 1.0)
                    bi = min(int(cell_frac * (len(bar_chars) - 1)) + 1, len(bar_chars) - 1)
                    if frac >= 0.75:
                        style = "bright_red"
                    elif frac >= 0.45:
                        style = "yellow"
                    else:
                        style = "green"
                    if is_ch:
                        style += " on #1a1a3a"
                    lines.append(bar_chars[bi], style=style)
                else:
                    lines.append(" ", style="on #1a1a3a" if is_ch else "")
            lines.append("\n")

        marker_row = Text()
        for c in range(w):
            if c in ch_col_set:
                marker_row.append("▼", style="bright_cyan")
            else:
                marker_row.append("─", style="dim")
        lines.append_text(marker_row)
        lines.append("\n")

        label_positions = {cp[0]: f"{cp[1]:.1f}" for cp in positions}
        label_row = Text()
        c = 0
        while c < w:
            if c in label_positions:
                lbl = label_positions[c]
                label_row.append(lbl[:w - c], style="bright_cyan")
                c += len(lbl)
            else:
                label_row.append(" ")
                c += 1
        lines.append_text(label_row)
        return lines


# ── Meter widget ──────────────────────────────────────────────────────────────

class MeterWidget(Widget):
    rms        = reactive(0.0, repaint=True)
    peak       = reactive(0.0, repaint=True)
    freq_label = reactive("", repaint=True)
    mode_tag   = reactive("", repaint=True)
    active     = reactive(False, repaint=True)

    def render(self) -> Text:
        w      = max(self.size.width or 40, 10)
        bar_w  = w - 2
        level  = min(max((self.rms - NOISE_FLOOR) / (SIGNAL_FULL - NOISE_FLOOR), 0.0), 1.0)
        filled = int(level * bar_w)
        bar    = "█" * filled + "░" * (bar_w - filled)

        peak_pos = int(
            min(max((self.peak - NOISE_FLOOR) / (SIGNAL_FULL - NOISE_FLOOR), 0.0), 1.0)
            * bar_w
        )
        if 0 < peak_pos < bar_w:
            bar = bar[:peak_pos] + "▌" + bar[peak_pos + 1:]

        sig_style = "bright_green" if self.active else "white"
        t = Text()
        t.append(f" {self.freq_label}\n", style="bold " + sig_style)
        t.append(f" [{bar}]\n", style=sig_style)
        t.append(f" RMS:{int(self.rms):5d}  PEAK:{int(self.peak):5d}  [{self.mode_tag}]",
                 style="dim")
        return t


# ── Modal screens ─────────────────────────────────────────────────────────────

class AddFrequencyScreen(ModalScreen):
    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Add Frequency", id="dialog-title")
            yield Label("MHz (100–200):")
            yield Input(placeholder="e.g. 118.500", restrict=r"[\d.]", id="inp-mhz")
            yield Label("Label:")
            yield Input(placeholder="e.g. Tower", id="inp-label")
            with Horizontal(id="dialog-buttons"):
                yield Button("Add", variant="primary", id="btn-ok")
                yield Button("Cancel", id="btn-cancel")

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "btn-cancel":
            self.dismiss(None)
            return
        mhz_str   = self.query_one("#inp-mhz", Input).value.strip()
        label_str = self.query_one("#inp-label", Input).value.strip()
        try:
            mhz = float(mhz_str)
            assert 100.0 <= mhz <= 200.0
        except (ValueError, AssertionError):
            self.query_one("#inp-mhz", Input).border_title = "Must be 100–200"
            return
        self.dismiss((mhz, label_str or f"{mhz:.3f}"))


class EditFrequencyScreen(ModalScreen):
    def __init__(self, freq_mhz: float, label: str):
        super().__init__()
        self._freq_mhz = freq_mhz
        self._label    = label

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Edit Frequency", id="dialog-title")
            yield Label("MHz (100–200):")
            yield Input(value=f"{self._freq_mhz:.3f}", restrict=r"[\d.]", id="inp-mhz")
            yield Label("Label:")
            yield Input(value=self._label, id="inp-label")
            with Horizontal(id="dialog-buttons"):
                yield Button("Save", variant="primary", id="btn-ok")
                yield Button("Cancel", id="btn-cancel")

    def on_button_pressed(self, event: Button.Pressed):
        if event.button.id == "btn-cancel":
            self.dismiss(None)
            return
        mhz_str   = self.query_one("#inp-mhz", Input).value.strip()
        label_str = self.query_one("#inp-label", Input).value.strip()
        try:
            mhz = float(mhz_str)
            assert 100.0 <= mhz <= 200.0
        except (ValueError, AssertionError):
            self.query_one("#inp-mhz", Input).border_title = "Must be 100–200"
            return
        self.dismiss((mhz, label_str or f"{mhz:.3f}"))


# ── Help screen ──────────────────────────────────────────────────────────────

class HelpScreen(ModalScreen):
    SHORTCUTS = [
        ("c",       "Toggle LIVE (channelizer) / SCAN mode"),
        ("s",       "Toggle AUTO (follow loudest) / HOLD mode"),
        ("n",       "Toggle scan noise normalization ON / OFF"),
        ("Enter",   "Select highlighted channel, switch to HOLD"),
        ("↑ / ↓",   "Navigate channel list"),
        ("a",       "Add a new frequency"),
        ("e",       "Edit selected frequency"),
        ("d",       "Delete (press twice to confirm)"),
        ("+ / -",   "Raise / lower RF gain by 3 dB"),
        ("Tab",     "Switch between VHF Channels / ADS-B tabs"),
        ("?",       "Show this help"),
        ("q",       "Quit"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-dialog"):
            yield Label("Keyboard Shortcuts", id="help-title")
            for key, desc in self.SHORTCUTS:
                with Horizontal(classes="help-row"):
                    yield Label(key,  classes="help-key")
                    yield Label(desc, classes="help-desc")
            yield Label("Press any key to close", id="help-close")

    def on_key(self, _event) -> None:
        self.dismiss()


# ── Main app ──────────────────────────────────────────────────────────────────

APP_CSS = """
Screen {
    layout: vertical;
}
#header-bar {
    dock: top;
    height: 1;
    background: #1a1a4a;
    color: ansi_bright_white;
    padding: 0 1;
}
SpectrumWidget {
    height: 12;
    background: #0d0d1a;
    border: solid #333366;
}
TabbedContent {
    height: 1fr;
}
TabPane {
    padding: 0;
    height: 1fr;
}
#main-cols {
    height: 1fr;
}
#left {
    width: 55%;
    border: solid #333366;
}
#right {
    width: 45%;
}
DataTable {
    height: 1fr;
}
MeterWidget {
    height: 6;
    border: solid #333366;
    background: #0d0d1a;
}
RichLog {
    height: 1fr;
    border: solid #333366;
    background: #0d0d0d;
}
#aircraft-table {
    height: 1fr;
    border: solid #333366;
}
#status-bar {
    dock: bottom;
    height: 1;
    background: #1a1a4a;
    color: #aaaacc;
    padding: 0 1;
}
#dialog {
    background: #1a1a3a;
    border: solid #5555aa;
    padding: 1 2;
    width: 50;
    height: auto;
    margin: 4 15;
}
#dialog-title {
    text-style: bold;
    color: ansi_bright_white;
    margin-bottom: 1;
}
#dialog-buttons {
    margin-top: 1;
    height: auto;
}
Button {
    margin-right: 1;
}
HelpScreen {
    align: center middle;
}
#help-dialog {
    background: #1a1a3a;
    border: solid #5555aa;
    padding: 1 2;
    width: 60;
    height: auto;
}
#help-title {
    text-style: bold;
    color: ansi_bright_white;
    content-align: center middle;
    width: 100%;
    margin-bottom: 1;
}
.help-row {
    height: 1;
}
.help-key {
    width: 12;
    color: ansi_bright_cyan;
    text-style: bold;
}
.help-desc {
    color: white;
}
#help-close {
    color: #888888;
    content-align: center middle;
    width: 100%;
    margin-top: 1;
}
"""


class ScannerApp(App):
    CSS = APP_CSS

    BINDINGS = [
        Binding("c",             "toggle_mode",      "Mode"),
        Binding("s",             "toggle_scan",      "Auto/Hold"),
        Binding("n",             "toggle_normalize", "Normalize"),
        Binding("a",             "add_freq",         "Add"),
        Binding("e",             "edit_freq",        "Edit"),
        Binding("d",             "delete_freq",      "Delete"),
        Binding("plus",          "gain_up",          "Gain+"),
        Binding("minus",         "gain_down",        "Gain-"),
        Binding("question_mark", "show_help",        "Help"),
        Binding("q",             "quit",             "Quit"),
    ]

    def __init__(self, freq_file: str = "frequencies.conf"):
        super().__init__()
        self._freq_file           = freq_file
        self._delete_pending_row: int | None = None
        self._delete_timer        = None
        self._adsb_dirty          = False   # True when aircraft data changed since last render

    def compose(self) -> ComposeResult:
        yield Label("", id="header-bar")
        yield SpectrumWidget(id="spectrum")
        with TabbedContent(id="main-tabs"):
            with TabPane("VHF Channels", id="tab-vhf"):
                with Horizontal(id="main-cols"):
                    with Vertical(id="left"):
                        yield DataTable(id="channel-table", zebra_stripes=True)
                    with Vertical(id="right"):
                        yield MeterWidget(id="meter")
                        yield RichLog(id="log-widget", highlight=False,
                                      markup=False, max_lines=500)
            with TabPane("ADS-B Traffic", id="tab-adsb"):
                yield DataTable(id="aircraft-table", zebra_stripes=True)
        yield Label("", id="status-bar")

    def on_mount(self):
        global _adsb_ui_cb

        ch_table = self.query_one("#channel-table", DataTable)
        ch_table.add_columns("", "MHz", "Label", "Mode", "Level")
        ch_table.cursor_type = "row"

        ac_table = self.query_one("#aircraft-table", DataTable)
        ac_table.add_columns("ICAO", "Callsign", "Alt ft", "Spd kt",
                              "Hdg°", "Lat", "Lon", "V/S", "Seen")
        ac_table.cursor_type = "row"

        log = self.query_one("#log-widget", RichLog)
        log.border_title = "Transmission Log"

        _set_ui_callbacks(
            lambda spec, ch: self.post_message(SpectrumUpdate(spec, ch)),
            lambda rms, idx, pk: self.post_message(RmsUpdate(rms, idx, pk)),
            lambda f, l: self.post_message(LogEntry(f, l)),
        )
        _adsb_ui_cb = lambda: self.post_message(AircraftUpdate())

        self._populate_table()
        self._update_spectrum_positions()
        self._update_header()
        self._update_status()

        global running
        running = True
        _start()
        threading.Thread(target=_scanner_loop, daemon=True).start()
        threading.Thread(target=_adsb_reader, daemon=True).start()
        self.set_interval(1.0, self._tick_clock)
        ch_table.focus()

    # ── Periodic tick ─────────────────────────────────────────────────────────

    def _tick_clock(self):
        self._update_header()
        self._update_spectrum_positions()
        if self._adsb_dirty:
            self._adsb_dirty = False
            self._expire_aircraft()
            self._update_aircraft_table()

    # ── Channel table helpers ─────────────────────────────────────────────────

    def _populate_table(self):
        table = self.query_one("#channel-table", DataTable)
        table.clear()
        with lock:
            freqs   = list(FREQUENCIES)
            c_idx   = current_idx
            s_mode  = scan_mode
            ch_mode = channelizer_mode
        for i, (mhz, label) in enumerate(freqs):
            marker = "►" if i == c_idx else " "
            tag    = ("LIVE" if _in_window(mhz) else "OUT ") if ch_mode else ("SCAN" if s_mode else "HOLD")
            bar    = _mini_rms_bar(channel_rms.get(i, 0.0))
            table.add_row(marker, f"{mhz:.3f}", label, tag, bar, key=str(i))

    def _update_table_meters(self, ch_rms: dict):
        table = self.query_one("#channel-table", DataTable)
        with lock:
            freqs   = list(FREQUENCIES)
            c_idx   = current_idx
            s_mode  = scan_mode
            ch_mode = channelizer_mode
        for i, (mhz, _) in enumerate(freqs):
            marker = "►" if i == c_idx else " "
            tag    = ("LIVE" if _in_window(mhz) else "OUT ") if ch_mode else ("SCAN" if s_mode else "HOLD")
            bar    = _mini_rms_bar(ch_rms.get(i, 0.0))
            try:
                table.update_cell(str(i), "", marker)
                table.update_cell(str(i), "Mode", tag)
                table.update_cell(str(i), "Level", bar)
            except Exception:
                pass

    # ── Spectrum helpers ──────────────────────────────────────────────────────

    def _update_spectrum_positions(self):
        sw = self.query_one("#spectrum", SpectrumWidget)
        w  = sw.size.width or 80
        positions = []
        with lock:
            freqs = list(FREQUENCIES)
        cf = CENTER_FREQ or 0
        bw = CAPTURE_RATE
        for mhz, label in freqs:
            if not _in_window(mhz):
                continue
            frac = (mhz * 1e6 - cf + bw / 2) / bw
            col  = int(frac * w)
            if 0 <= col < w:
                positions.append((col, mhz, label))
        sw.channel_positions = positions

    # ── ADS-B table helpers ───────────────────────────────────────────────────

    def _expire_aircraft(self):
        now = time.monotonic()
        with _adsb_lock:
            expired = [k for k, v in _aircraft.items()
                       if now - v.get("last_seen", 0) > ADSB_TIMEOUT]
            for k in expired:
                del _aircraft[k]

    def _update_aircraft_table(self):
        table = self.query_one("#aircraft-table", DataTable)
        now   = time.monotonic()
        with _adsb_lock:
            snapshot = list(_aircraft.items())

        # sort: most recently seen first
        snapshot.sort(key=lambda x: -x[1].get("last_seen", 0))

        existing_keys = {row.key.value for row in table.rows.values()} if hasattr(table, "rows") else set()

        # Rebuild — simpler than trying to diff; aircraft count is usually <100
        table.clear()
        for icao, data in snapshot:
            seen    = int(now - data.get("last_seen", now))
            cs      = data.get("callsign", "")
            alt     = str(data.get("altitude", ""))
            spd     = str(data.get("speed", ""))
            hdg     = str(data.get("heading", ""))
            lat     = f"{data['lat']:.4f}"   if "lat"   in data else ""
            lon     = f"{data['lon']:.4f}"   if "lon"   in data else ""
            vrate   = str(data.get("vrate", ""))
            table.add_row(icao, cs, alt, spd, hdg, lat, lon, vrate,
                          f"{seen}s", key=icao)

    # ── Header / status ───────────────────────────────────────────────────────

    def _update_header(self):
        with lock:
            ch_mode = channelizer_mode
            s_mode  = scan_mode
        mode_str = "LIVE" if ch_mode else "SCAN"
        scan_str = "AUTO" if s_mode else "HOLD"
        cf_str   = f"{CENTER_FREQ/1e6:.3f} MHz" if CENTER_FREQ else "—"

        with _adsb_lock:
            ac_count = len(_aircraft)
        adsb_str  = f"ADS-B: {'●' if _adsb_connected else '○'} {ac_count} ac"
        norm_str  = "Norm:ON" if SCAN_NORMALIZE else "Norm:OFF"

        self.query_one("#header-bar", Label).update(
            f"  ATC Scanner  │  {mode_str}/{scan_str}  │  "
            f"Gain: {GAIN} dB  │  Center: {cf_str}  │  "
            f"Live: {len(_in_window_idxs)} ch  │  {norm_str}  │  {adsb_str}"
        )

    def _update_status(self, msg: str = ""):
        sb = self.query_one("#status-bar", Label)
        if msg:
            sb.update(msg)
        else:
            k = "bold bright_cyan"
            sb.update(
                f"  [{k}]c[/] Mode  [{k}]s[/] Auto/Hold  [{k}]n[/] Normalize  "
                f"[{k}]a[/] Add  [{k}]e[/] Edit  [{k}]d[/] Delete  "
                f"[{k}]+/-[/] Gain  [{k}]?[/] Help  [{k}]q[/] Quit"
            )

    # ── Message handlers ──────────────────────────────────────────────────────

    def on_spectrum_update(self, msg: SpectrumUpdate):
        self.query_one("#spectrum", SpectrumWidget).spectrum_data = msg.spectrum_db
        self._update_table_meters(msg.ch_rms)

    def on_rms_update(self, msg: RmsUpdate):
        meter = self.query_one("#meter", MeterWidget)
        with lock:
            freqs   = list(FREQUENCIES)
            s_mode  = scan_mode
            ch_mode = channelizer_mode
        idx = msg.active_idx
        if 0 <= idx < len(freqs):
            mhz, label = freqs[idx]
            meter.freq_label = f"{mhz:.3f}  {label}"
        else:
            meter.freq_label = "—"
        meter.mode_tag = ("AUTO" if s_mode else "HOLD") if ch_mode else ("SCAN" if s_mode else "HOLD")
        meter.rms    = msg.rms
        meter.peak   = msg.peak
        meter.active = msg.rms > NOISE_FLOOR * 1.5

    def on_log_entry(self, msg: LogEntry):
        log = self.query_one("#log-widget", RichLog)
        t = Text()
        t.append(time.strftime("%Y-%m-%d"), style="dim")
        t.append("  ")
        t.append(time.strftime("%H:%M:%S"), style="bright_white")
        t.append(f"  {msg.freq_mhz:.3f} MHz  ", style="bright_cyan")
        t.append(msg.label, style="white")
        log.write(t)

    def on_aircraft_update(self, _msg: AircraftUpdate):
        # Coalesce rapid-fire updates; actual table rebuild happens in _tick_clock
        self._adsb_dirty = True

    # ── Actions ───────────────────────────────────────────────────────────────

    def action_toggle_mode(self):
        global channelizer_mode
        with lock:
            channelizer_mode = not channelizer_mode
        self._update_header()
        _start()
        self._populate_table()
        self.notify("Mode: " + ("LIVE (channelizer)" if channelizer_mode else "SCAN (all freqs)"))

    def action_toggle_scan(self):
        global scan_mode
        with lock:
            scan_mode = not scan_mode
        self._update_header()
        self._populate_table()

    def action_gain_up(self):
        global GAIN
        GAIN = min(GAIN + 3, 49)
        self._update_header()
        _start()
        self.notify(f"Gain → {GAIN} dB")

    def action_gain_down(self):
        global GAIN
        GAIN = max(GAIN - 3, 0)
        self._update_header()
        _start()
        self.notify(f"Gain → {GAIN} dB")

    def action_toggle_normalize(self):
        global SCAN_NORMALIZE
        SCAN_NORMALIZE = not SCAN_NORMALIZE
        self._update_header()
        self.notify(f"Scan normalize: {'ON' if SCAN_NORMALIZE else 'OFF'}")

    def on_data_table_row_selected(self, event: DataTable.RowSelected):
        if event.data_table.id == "channel-table":
            self._select_channel(event.cursor_row)

    def action_select_channel(self):
        table = self.query_one("#channel-table", DataTable)
        self._select_channel(table.cursor_row)

    def _select_channel(self, row: int):
        global current_idx, scan_mode
        with lock:
            if not (0 <= row < len(FREQUENCIES)):
                return
            current_idx = row
            scan_mode   = False
            ch_mode     = channelizer_mode
        self._populate_table()
        self._update_header()
        if not ch_mode:
            _start()

    def action_show_help(self):
        self.push_screen(HelpScreen())

    def action_add_freq(self):
        self._cancel_delete()

        def _cb(result):
            if result is None:
                return
            mhz, label = result
            self._apply_freq_changes(list(FREQUENCIES) + [(mhz, label)])

        self.push_screen(AddFrequencyScreen(), _cb)

    def action_edit_freq(self):
        self._cancel_delete()
        table = self.query_one("#channel-table", DataTable)
        row   = table.cursor_row
        with lock:
            freqs = list(FREQUENCIES)
        if not (0 <= row < len(freqs)):
            return
        mhz, label = freqs[row]

        def _cb(result):
            if result is None:
                return
            new_mhz, new_label = result
            new_freqs = list(freqs)
            new_freqs[row] = (new_mhz, new_label)
            self._apply_freq_changes(new_freqs)

        self.push_screen(EditFrequencyScreen(mhz, label), _cb)

    def action_delete_freq(self):
        table = self.query_one("#channel-table", DataTable)
        row   = table.cursor_row
        with lock:
            n = len(FREQUENCIES)
        if not (0 <= row < n):
            return
        if n <= 1:
            self.notify("Cannot delete the last frequency.", severity="error")
            return
        if self._delete_pending_row == row:
            self._cancel_delete()
            with lock:
                new_freqs = [f for i, f in enumerate(FREQUENCIES) if i != row]
            self._apply_freq_changes(new_freqs)
        else:
            self._delete_pending_row = row
            self._update_status(
                f"  Press [bold bright_cyan]d[/] again to confirm delete of row {row + 1}  │  any other key to cancel"
            )
            if self._delete_timer:
                self._delete_timer.stop()
            self._delete_timer = self.set_timer(3.0, self._cancel_delete)

    def on_key(self, event: events.Key):
        if self._delete_pending_row is not None and event.key != "d":
            self._cancel_delete()

    def _cancel_delete(self):
        self._delete_pending_row = None
        if self._delete_timer:
            self._delete_timer.stop()
            self._delete_timer = None
        self._update_status()

    def _apply_freq_changes(self, new_freqs: list):
        global FREQUENCIES, CENTER_FREQ, _filter_taps, _in_window_idxs
        global active_channel_idx, channelizer_mode

        with lock:
            FREQUENCIES = sorted(new_freqs, key=lambda x: x[0])
            CENTER_FREQ = _best_center(FREQUENCIES)

        _filter_taps    = firwin(N_TAPS, LPF_CUTOFF, fs=CAPTURE_RATE).astype(np.float32)
        _in_window_idxs = [i for i, (f, _) in enumerate(FREQUENCIES) if _in_window(f)]

        if not _in_window_idxs:
            channelizer_mode = False

        active_channel_idx = _in_window_idxs[0] if _in_window_idxs else 0

        try:
            _save_frequencies(self._freq_file, FREQUENCIES)
        except OSError as e:
            self.notify(f"Save failed: {e}", severity="error")

        self._populate_table()
        self._update_spectrum_positions()
        self._update_header()
        _start()
        self.notify(f"Frequencies updated ({len(FREQUENCIES)} total)")

    def action_quit(self):
        global running
        running = False
        _stop()
        self.exit()


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    global FREQUENCIES, CENTER_FREQ, _filter_taps, _in_window_idxs
    global active_channel_idx, _FFT_WINDOW, _spectrum_smooth
    global ADSB_HOST, ADSB_PORT, SDR_DEVICE, SCAN_NORMALIZE

    ap = argparse.ArgumentParser(
        description="Air Traffic Radio Scanner  (VHF AM + ADS-B)"
    )
    ap.add_argument(
        "frequencies", nargs="?", default="frequencies.conf", metavar="FILE",
        help="frequency config file (default: frequencies.conf)",
    )
    ap.add_argument(
        "--adsb-host", default=ADSB_HOST, metavar="HOST",
        help=f"dump1090 SBS host (default: {ADSB_HOST})",
    )
    ap.add_argument(
        "--adsb-port", type=int, default=ADSB_PORT, metavar="PORT",
        help=f"dump1090 SBS port (default: {ADSB_PORT})",
    )
    ap.add_argument(
        "--airband-device", type=int, default=SDR_DEVICE, metavar="INDEX",
        help=f"RTL-SDR device index for VHF airband (default: {SDR_DEVICE})",
    )
    ap.add_argument(
        "--no-normalize", action="store_true", default=False,
        help="Disable rtl_fm noise-floor normalization in SCAN mode",
    )
    args = ap.parse_args()

    ADSB_HOST      = args.adsb_host
    ADSB_PORT      = args.adsb_port
    SDR_DEVICE     = args.airband_device
    SCAN_NORMALIZE = not args.no_normalize

    _setup_logger()

    FREQUENCIES, center_override = _load_frequencies(args.frequencies)
    CENTER_FREQ = center_override if center_override else _best_center(FREQUENCIES)

    _filter_taps    = firwin(N_TAPS, LPF_CUTOFF, fs=CAPTURE_RATE).astype(np.float32)
    _in_window_idxs = [i for i, (f, _) in enumerate(FREQUENCIES) if _in_window(f)]

    if not _in_window_idxs:
        global channelizer_mode
        channelizer_mode = False

    active_channel_idx = _in_window_idxs[0] if _in_window_idxs else 0

    _FFT_WINDOW      = np.blackman(FFT_SIZE).astype(np.float32)
    _spectrum_smooth = np.zeros(FFT_SIZE, dtype=np.float32)

    app = ScannerApp(freq_file=args.frequencies)
    app.run()
    _stop()


if __name__ == "__main__":
    main()
