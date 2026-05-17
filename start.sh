#!/usr/bin/env bash
# Start both SDR tasks:
#   device 0 → VHF airband scanner (scanner.py)
#   device 1 → ADS-B decoder (dump1090-mutability, SBS on TCP 30003)

set -euo pipefail

ADSB_DEVICE=${ADSB_DEVICE:-1}
AIRBAND_DEVICE=${AIRBAND_DEVICE:-0}

# Kill any leftover dump1090 processes from a previous run
pkill -x dump1090-mutability 2>/dev/null || true

echo "Starting dump1090-mutability on device $ADSB_DEVICE (ADS-B 1090 MHz)..."
dump1090-mutability \
    --device-index "$ADSB_DEVICE" \
    --net \
    --quiet \
    --gain -10 &
DUMP1090_PID=$!

# Give dump1090 a moment to open the device before scanner.py does
sleep 1

echo "Starting airband scanner on device $AIRBAND_DEVICE (VHF AM 118–137 MHz)..."
python3 "$(dirname "$0")/scanner.py" \
    --airband-device "$AIRBAND_DEVICE" \
    "$@"

# Clean up dump1090 when scanner exits
kill "$DUMP1090_PID" 2>/dev/null || true
wait "$DUMP1090_PID" 2>/dev/null || true
