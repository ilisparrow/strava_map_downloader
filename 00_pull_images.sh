#!/usr/bin/env bash
# Pull uploaded tiles from the VPS into ~/strava_archive every 10 minutes.
cd "$(dirname "$0")"
while true; do
  python3 puller/puller.py --archive "${ARCHIVE:-$HOME/strava_archive}"
  sleep 600
done
