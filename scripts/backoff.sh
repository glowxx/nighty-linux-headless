#!/usr/bin/env bash

NIGHTY_BACKOFF_MAX_SHIFT=10
NIGHTY_STOP_POLL_SECONDS=1
_nighty_sleep_pid=""

nighty_relaunch_delay() {
  local fast_failures="$1" cap="$2" base="${3:-3}" shift_by delay
  if [ "$fast_failures" -lt 2 ]; then
    printf '%s' "$base"
    return 0
  fi
  shift_by=$((fast_failures - 1))
  [ "$shift_by" -gt "$NIGHTY_BACKOFF_MAX_SHIFT" ] && shift_by="$NIGHTY_BACKOFF_MAX_SHIFT"
  delay=$((base * (1 << shift_by)))
  [ "$delay" -gt "$cap" ] && delay="$cap"
  printf '%s' "$delay"
}

# Sleep for the requested number of seconds in short chunks, checking a stop
# flag between chunks. The caller's signal trap kills $_nighty_sleep_pid so a
# 300 s backoff does not delay shutdown. The total delay is unchanged.
nighty_sleep_bounded() {
  local seconds="${1:-0}" stop_var="${2:-}" remaining chunk poll="${NIGHTY_STOP_POLL_SECONDS:-1}" stop_value
  case "$seconds" in ''|*[!0-9]*) return 1 ;; esac
  case "$poll" in ''|*[!0-9]*|0) poll=1 ;; esac
  remaining="$seconds"
  while [ "$remaining" -gt 0 ]; do
    if [ -n "$stop_var" ]; then
      case "$stop_var" in ''|*[!A-Za-z0-9_]*) return 1 ;; esac
      stop_value="${!stop_var:-0}"
      [ "$stop_value" = 0 ] || break
    fi
    chunk="$remaining"
    [ "$chunk" -gt "$poll" ] && chunk="$poll"
    sleep "$chunk" &
    _nighty_sleep_pid=$!
    wait "$_nighty_sleep_pid" 2>/dev/null || true
    _nighty_sleep_pid=""
    remaining=$((remaining - chunk))
  done
  return 0
}
