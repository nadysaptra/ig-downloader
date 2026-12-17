#!/bin/bash
set -u
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNNER_SCRIPT="$SCRIPT_DIR/download-stories-gdl.sh"
TARGETS_FILE="$SCRIPT_DIR/targets.txt"
STAMP_FILE="$SCRIPT_DIR/.last_stories_23h_run"
LOG_FILE="$SCRIPT_DIR/stories-23h.log"
INTERVAL_SEC=82800

NOW=$(date +%s)
if [ "${FORCE_RUN:-0}" != "1" ] && [ -f "$STAMP_FILE" ]; then
  LAST=$(cat "$STAMP_FILE" 2>/dev/null || echo 0)
  ELAPSED=$((NOW - LAST))
  if [ "$ELAPSED" -lt "$INTERVAL_SEC" ]; then
    echo "[$(date)] Skip: ${ELAPSED}s elapsed (< ${INTERVAL_SEC}s / 23h)" >> "$LOG_FILE"
    exit 0
  fi
fi
echo "$NOW" > "$STAMP_FILE"

if [ ! -f "$TARGETS_FILE" ]; then
  echo "[$(date)] Error: targets file missing at $TARGETS_FILE" >> "$LOG_FILE"
  exit 1
fi

echo "[$(date)] Starting 23h run across $TARGETS_FILE" >> "$LOG_FILE"
while IFS= read -r RAW_LINE || [[ -n "$RAW_LINE" ]]; do
  TARGET=$(echo "$RAW_LINE" | sed -e "s/#.*//" -e "s/^[[:space:]]*//" -e "s/[[:space:]]*$\//")
  [ -z "$TARGET" ] && continue
  CLEAN="${TARGET#https://}"; CLEAN="${CLEAN#http://}"; CLEAN="${CLEAN#www.}"; CLEAN="${CLEAN%%\?*}"; CLEAN="${CLEAN#/}"
  if [[ "$CLEAN" == instagram.com/stories/* ]]; then
    USERNAME="${CLEAN#instagram.com/stories/}"; USERNAME="${USERNAME%%/*}"
  else
    USERNAME="${CLEAN#@}"; USERNAME="${USERNAME%%/*}"
  fi
  echo "[$(date)] Running download-stories-gdl.sh for @$USERNAME" >> "$LOG_FILE"
  "$RUNNER_SCRIPT" "$USERNAME" >> "$LOG_FILE" 2>&1
  DELAY=$((10 + RANDOM % 6))
  echo "[$(date)] Sleeping ${DELAY}s after @$USERNAME" >> "$LOG_FILE"
  sleep "$DELAY"
done < "$TARGETS_FILE"
echo "[$(date)] Finished 23h run" >> "$LOG_FILE"
