#!/usr/bin/env bash
set -u
pids=($(pgrep -f "[r]un-23h\.sh" || true))
count=${#pids[@]}
echo "run-23h.sh instances: $count"
if (( count > 1 )); then
  echo "DUPLICATE run-23h.sh DETECTED:"
  ps -fp "$(IFS=,; echo "${pids[*]}")"
  exit 1
fi
exit 0
