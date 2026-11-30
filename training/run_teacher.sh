#!/bin/sh
# Rerun the teacher until every row is labelled; stops for the day when the daily quota is reached.
cd "$(dirname "$0")"
while :; do
  python -I teacher.py "$1" "$2" --rpm 26 --concurrency 6 >> "$1/teacher.log" 2>&1
  tail -3 "$1/teacher.log" | grep -q "daily quota reached\|remaining=0 " && break
  sleep 30
done
