#!/usr/bin/env bash
set -u
matches=$(pgrep -af "[r]un-23h\.sh|[d]ownload-stories-gdl\.sh|[g]allery-dl" || true)
run_pids=($(pgrep -f "[r]un-23h\.sh" || true))
count=${#run_pids[@]}
if [[ -n "$matches" ]]; then
  echo "$matches"
else
  echo "No matching background processes running."
fi
echo "run-23h.sh instances: $count"
if (( count > 1 )); then
  echo "DUPLICATE run-23h.sh DETECTED"
  exit 1
fi
exit 0
