#!/usr/bin/env bash
set -u
readarray -t pids < <(pgrep -f "[r]un-23h\.sh" | sort -n || true)
count=${#pids[@]}
if (( count <= 1 )); then
  echo "No duplicate run-23h.sh loops found (count: $count)."
  exit 0
fi
keep_pid=${pids[0]}
dup_pids=("${pids[@]:1}")
echo "Keeping oldest run-23h.sh PID: $keep_pid"
echo "Removing duplicate run-23h.sh PIDs: ${dup_pids[*]}"
for pid in "${dup_pids[@]}"; do
  pkill -TERM -P "$pid" 2>/dev/null || true
  kill -TERM "$pid" 2>/dev/null || true
done
sleep 1
for pid in "${dup_pids[@]}"; do
  pkill -KILL -P "$pid" 2>/dev/null || true
  kill -KILL "$pid" 2>/dev/null || true
done
echo "Remaining run-23h.sh instances: $(pgrep -c -f "[r]un-23h\.sh" || echo 0)"
