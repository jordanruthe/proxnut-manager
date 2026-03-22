#!/bin/bash
set -e

mkdir -p /run/nut

echo "[entrypoint] Fixing USB device permissions for NUT..."
chmod -f 666 /dev/bus/usb/*/*  2>/dev/null || true

echo "[entrypoint] Starting NUT driver..."
upsdrvctl start || echo "[entrypoint] Warning: upsdrvctl failed — UPS may not be connected"

echo "[entrypoint] Starting NUT server..."
upsd

# Give upsd a moment to bind
sleep 1

echo "[entrypoint] Starting proxnut-manager..."
exec uvicorn src.main:app --host 0.0.0.0 --port 8080 --no-access-log
