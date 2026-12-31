#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# nighty-linux-headless - orchestrator
#
#  This single script brings up the WHOLE stack and keeps it alive:
#    • a virtual display (Xvfb)
#    • config enforcement (notifications off, Web UI on) - pre-launch + continuous
#    • the LAN Web UI bridge (port 8088)
#    • the Nighty backend (Wine, headless) with auto-relaunch
#
#  Run it with no arguments and it asks whether to start once or to install
#  itself as a service (autostart on every boot) - and does the setup
#  for you. With --run it just starts the stack (this is what the service uses).
# ─────────────────────────────────────────────────────────────────────────────
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
. "$HERE/scripts/wine_command.sh"
. "$HERE/scripts/init_service.sh"
. "$HERE/scripts/backoff.sh"

# ── load .env ────────────────────────────────────────────────────────────────
. "$HERE/scripts/env_file.sh"
nighty_load_env_file "$HERE/.env"

HOST_ARCH="$(uname -m)"
case "$HOST_ARCH" in
  x86_64|amd64|aarch64|arm64) ;;
  *)
    case "${1:-}" in
      -h|--help|help|diag|--diag) ;;
      *) echo "[run] FATAL: Unsupported CPU architecture: ${HOST_ARCH:-unknown}. Expected x86-64 or ARM64." >&2
         exit 1 ;;
    esac ;;
esac

# ── defaults ─────────────────────────────────────────────────────────────────
: "${NIGHTY_HOME:=$HOME/.local/share/nighty}"
: "${WINEPREFIX:=$NIGHTY_HOME/prefix}"
: "${NIGHTY_STUB:=$HERE/Nighty_stub.exe}"
: "${NIGHTY_EXE:=$HERE/Nighty.exe}"
: "${WINE_BIN:=wine64}"
: "${DISPLAY_NUM:=99}"
: "${STUB_PORT:=8765}"
: "${BRIDGE_PORT:=8088}"
: "${WEBUI_PORT:=8090}"
: "${ENFORCE_WEBUI:=1}"
: "${NIGHTY_SINGLE_INSTANCE:=enforce}"
: "${NIGHTY_INSTANCE_LOCK:=$NIGHTY_HOME/run.lock}"
: "${XVFB_TIMEOUT:=10}"
: "${BLOCK_LRCLIB:=1}"
: "${NIGHTY_BOX64_PROFILE:=safe}"
# Max seconds to wait for Nighty's stub control server to answer after
# launching Wine before assuming the boot hung and retrying. Some Wine builds
# can stall during first-prefix init well before Nighty's own code ever runs.
: "${BOOT_TIMEOUT:=300}"
# Once the stub is alive, the native panel still has to authenticate, sync and
# open WEBUI_PORT. A transient Discord/Cloudflare failure can otherwise leave the
# loading screen alive forever even though the first-stage watchdog has exited.
: "${WEBUI_BOOT_TIMEOUT:=180}"
: "${BACKEND_FAST_FAIL_SECONDS:=60}"
: "${BACKEND_MAX_BACKOFF:=300}"
: "${BACKEND_TRIAGE_AFTER:=3}"
: "${CLEAN_STALE_MEI:=1}"
# Total time budget for the EXIT/SIGTERM shutdown path. Container managers
# commonly allow only 10 s before SIGKILL; keep a margin for that ceiling.
: "${NIGHTY_SHUTDOWN_BUDGET:=8}"
: "${NIGHTY_DIAG_DIR:=$HERE/diagnostics}"
mkdir -p "$NIGHTY_HOME" "$NIGHTY_DIAG_DIR"
export NIGHTY_DIAG_DIR

export WINEPREFIX
export WINEARCH=win64
export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}"
export QT_OPENGL="${QT_OPENGL:-software}"
export WINEDEBUG="${WINEDEBUG:--all}"
export DISPLAY=":$DISPLAY_NUM"
export NIGHTY_STUB_PORT="$STUB_PORT"
export NIGHTY_STUB_LOG="${NIGHTY_STUB_LOG:-Z:$NIGHTY_DIAG_DIR/stub_webview.log}"
# Headless DLL overrides. Nighty's GUI is stubbed out and the backend is pure
# Python, so we disable the Windows components that only crash or hang on a
# headless box: .NET (mscoree), Internet Explorer (mshtml - its first-run calls
# the unimplemented advpack.RegInstall and aborts the process), and desktop
# integration (winemenubuilder). Override via WINEDLLOVERRIDES in .env if needed.
export WINEDLLOVERRIDES="${WINEDLLOVERRIDES:-mscoree=d;mshtml=d;winemenubuilder.exe=d}"
# Force UTF-8 for the backend's console/log streams only. Nighty's logger prints
# emoji (🔌 / ❌ / 🌐) in some connect/status messages; under Wine the default
# stdout codec is cp1252, so those lines raise UnicodeEncodeError
# ("--- Logging error ---"), are lost, and flood backend.log with tracebacks (I/O
# that competes with the emulated bot). PYTHONIOENCODING changes ONLY the stdio
# text encoding - NOT the default open() encoding - so Nighty's cp1252 config file
# handling is left exactly as-is.
export PYTHONIOENCODING="${PYTHONIOENCODING:-utf-8}"

# Architecture-aware tuning: Box64 knobs only matter when emulating x86-64.
case "$HOST_ARCH" in
  x86_64|amd64) ARCH_DESC="x86-64 (native Wine)" ;;
  *) ARCH_DESC="$HOST_ARCH (Wine over Box64)"
     export BOX64_NOBANNER="${BOX64_NOBANNER:-1}" BOX64_LOG="${BOX64_LOG:-0}"
     # Existing installations stay conservative by default. The balanced profile
     # removes most global barriers while config/box64-nighty.rc restores strict
     # settings only for the crash-prone bundled Go TLS client.
     case "$NIGHTY_BOX64_PROFILE" in
       safe)        _BB=0; _SM=3; _SF=2; _CR=0 ;;
       balanced)    _BB=1; _SM=1; _SF=1; _CR=0 ;;
       performance) _BB=1; _SM=1; _SF=0; _CR=1 ;;
       *) echo "[run] FATAL: unknown NIGHTY_BOX64_PROFILE '$NIGHTY_BOX64_PROFILE' (use safe, balanced, or performance)" >&2; exit 2 ;;
     esac
     : "${BOX64_DYNAREC_BIGBLOCK:=$_BB}"; : "${BOX64_DYNAREC_STRONGMEM:=$_SM}"
     : "${BOX64_DYNAREC_SAFEFLAGS:=$_SF}"; : "${BOX64_DYNAREC_CALLRET:=$_CR}"
     : "${BOX64_DYNAREC_FASTROUND:=1}"; : "${BOX64_DYNAREC_FASTNAN:=1}"
     : "${BOX64_DYNAREC_WAIT:=1}"
     if [ -f "$HERE/config/box64-nighty.rc" ]; then
       export BOX64_RCFILE="${BOX64_RCFILE:-$HERE/config/box64-nighty.rc}"
     fi
     export BOX64_DYNAREC_BIGBLOCK BOX64_DYNAREC_STRONGMEM \
            BOX64_DYNAREC_SAFEFLAGS BOX64_DYNAREC_CALLRET \
            BOX64_DYNAREC_FASTROUND BOX64_DYNAREC_FASTNAN \
            BOX64_DYNAREC_WAIT BOX64_RCFILE ;;
esac
ulimit -s 8192 2>/dev/null || true

log() { echo "[run] $(date '+%H:%M:%S') $*"; }

# Single-instance guard.  The bridge/process probes also recognise an older
# release which is already running but does not hold the new advisory lock.
_INSTANCE_OWNER=0
_INSTANCE_LOCK_KIND=""
_INSTANCE_LOCK_DIR="${NIGHTY_INSTANCE_LOCK}.d"
_INSTANCE_META="${NIGHTY_INSTANCE_LOCK}.meta"

panel_url() {
  local ip
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  [ -n "$ip" ] || ip="<this-host-ip>"
  printf 'http://%s:%s/' "$ip" "$BRIDGE_PORT"
}

probe_nighty_bridge() {
  local body="" url="http://127.0.0.1:${BRIDGE_PORT}/ready"
  if command -v curl >/dev/null 2>&1; then
    body="$(curl -fsS --max-time 2 "$url" 2>/dev/null || true)"
  elif command -v wget >/dev/null 2>&1; then
    body="$(wget -qO- -T 2 "$url" 2>/dev/null || true)"
  elif command -v python3 >/dev/null 2>&1; then
    body="$(python3 - "$url" <<'PY' 2>/dev/null || true
import sys, urllib.request
print(urllib.request.urlopen(sys.argv[1], timeout=2).read().decode("utf-8", "replace"))
PY
)"
  fi
  case "$body" in *'"ready"'*) return 0 ;; *) return 1 ;; esac
}

bridge_port_in_use() {
  (exec 8<>"/dev/tcp/127.0.0.1/${BRIDGE_PORT}") >/dev/null 2>&1
}

process_is_runner() {
  local pid="$1" arg=""
  [ -r "/proc/$pid/cmdline" ] || return 1
  while IFS= read -r -d '' arg; do
    case "$arg" in
      scripts/run.sh|*/scripts/run.sh) return 0 ;;
    esac
  done <"/proc/$pid/cmdline" 2>/dev/null
  return 1
}

find_existing_runner() {
  local proc pid
  for proc in /proc/[0-9]*; do
    [ -d "$proc" ] || continue
    pid="${proc##*/}"
    [ "$pid" = "${BASHPID:-$$}" ] && continue
    if is_ancestor_pid "$pid"; then continue; fi
    if process_is_runner "$pid"; then
      printf '%s' "$pid"
      return 0
    fi
  done
  return 1
}

is_ancestor_pid() {
  local wanted="$1" current="${BASHPID:-$$}" parent=""
  while [ "$current" -gt 1 ] 2>/dev/null; do
    parent="$(awk '/^PPid:/ {print $2}' "/proc/$current/status" 2>/dev/null || true)"
    [ -n "$parent" ] || break
    [ "$parent" = "$wanted" ] && return 0
    current="$parent"
  done
  return 1
}

write_instance_meta() {
  local tmp="${_INSTANCE_META}.$$"
  ( umask 077
    {
      printf 'pid=%s\n' "$$"
      printf 'started=%s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
      printf 'repo=%s\n' "$HERE"
      printf 'panel=%s\n' "$(panel_url)"
    } >"$tmp"
  ) && mv -f "$tmp" "$_INSTANCE_META"
}

release_instance_guard() {
  [ "$_INSTANCE_OWNER" = 1 ] || return 0
  if [ -f "$_INSTANCE_META" ] && grep -qx "pid=$$" "$_INSTANCE_META" 2>/dev/null; then
    rm -f "$_INSTANCE_META"
  fi
  if [ "$_INSTANCE_LOCK_KIND" = mkdir ] && [ -d "$_INSTANCE_LOCK_DIR" ] && [ ! -L "$_INSTANCE_LOCK_DIR" ]; then
    rm -f "$_INSTANCE_LOCK_DIR/pid" 2>/dev/null || true
    rmdir "$_INSTANCE_LOCK_DIR" 2>/dev/null || true
  fi
  _INSTANCE_OWNER=0
}

acquire_instance_lock() {
  [ "$NIGHTY_SINGLE_INSTANCE" = off ] && return 0
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$NIGHTY_INSTANCE_LOCK" || { log "cannot open instance lock: $NIGHTY_INSTANCE_LOCK"; return 24; }
    flock -n 9 || return 23
    _INSTANCE_LOCK_KIND=flock
    _INSTANCE_OWNER=1
    write_instance_meta
    return 0
  fi

  # Portable fallback for minimal distributions without util-linux/flock.
  if ! mkdir "$_INSTANCE_LOCK_DIR" 2>/dev/null; then
    local owner=""
    [ -f "$_INSTANCE_LOCK_DIR/pid" ] && owner="$(cat "$_INSTANCE_LOCK_DIR/pid" 2>/dev/null || true)"
    if [ -n "$owner" ] && kill -0 "$owner" 2>/dev/null; then
      process_is_runner "$owner" && return 23
    fi
    if [ -d "$_INSTANCE_LOCK_DIR" ] && [ ! -L "$_INSTANCE_LOCK_DIR" ]; then
      rm -f "$_INSTANCE_LOCK_DIR/pid" 2>/dev/null || true
      rmdir "$_INSTANCE_LOCK_DIR" 2>/dev/null || true
    fi
    mkdir "$_INSTANCE_LOCK_DIR" 2>/dev/null || return 23
  fi
  ( umask 077; printf '%s\n' "$$" >"$_INSTANCE_LOCK_DIR/pid" ) || return 24
  _INSTANCE_LOCK_KIND=mkdir
  _INSTANCE_OWNER=1
  write_instance_meta
  return 0
}

report_existing_instance() {
  local pid="${1:-}"
  echo
  log "Nighty is already running${pid:+ (runner PID $pid)} -- a duplicate was NOT started."
  echo "    panel:    $(panel_url)"
  echo "    status:   systemctl status nighty --no-pager"
  echo "    live log: journalctl -u nighty -f"
}

guard_existing_instance() {
  local rc pid=""
  [ "$NIGHTY_SINGLE_INSTANCE" = off ] && return 0
  acquire_instance_lock; rc=$?
  if [ "$rc" -eq 23 ]; then
    pid="$(find_existing_runner || true)"
    report_existing_instance "$pid"
    return 23
  fi
  [ "$rc" -eq 0 ] || return "$rc"

  if probe_nighty_bridge; then
    pid="$(find_existing_runner || true)"
    report_existing_instance "$pid"
    return 23
  fi
  pid="$(find_existing_runner || true)"
  if [ -n "$pid" ]; then
    report_existing_instance "$pid"
    log "The existing process is still starting or its panel is unhealthy; inspect its logs instead of starting another copy."
    return 23
  fi
  if bridge_port_in_use; then
    log "FATAL: port $BRIDGE_PORT is occupied by something that is not a Nighty bridge."
    log "Refusing to kill an unrelated process or start a conflicting instance."
    return 24
  fi
  return 0
}

# ── autostart (systemd / OpenRC / runit) ─────────────────────────────────────
setup_autostart_systemd() {
  local SUDO="$1" run_user="$2" unit=/etc/systemd/system/nighty.service
  if systemctl is-active --quiet nighty.service 2>/dev/null; then
    report_existing_instance ""
    log "Autostart is already active; no second service was created."
    return 0
  fi
  log "installing systemd service → $unit"
  nighty_systemd_unit_text "$run_user" "$HERE" | $SUDO tee "$unit" >/dev/null || return 1
  $SUDO systemctl daemon-reload || { log "daemon-reload failed"; return 1; }
  $SUDO systemctl enable --now nighty.service || { log "enabling service failed"; return 1; }
  echo
  log "Autostart is ON - Nighty now starts on every boot and is running already."
  echo "    status:   systemctl status nighty"
  echo "    live log: journalctl -u nighty -f"
  echo "    panel:    http://<this-host-ip>:$BRIDGE_PORT/"
  echo "    turn off: sudo systemctl disable --now nighty"
}

setup_autostart_openrc() {
  local SUDO="$1" run_user="$2" script=/etc/init.d/nighty
  if ! command -v supervise-daemon >/dev/null 2>&1; then
    log "OpenRC is present but supervise-daemon is missing; Nighty would not be restarted after a crash."
    log "Install a newer OpenRC (>= 0.21) or start it yourself with:  bash scripts/run.sh once"
    return 1
  fi
  log "installing OpenRC service → $script"
  nighty_openrc_script_text "$run_user" "$HERE" | $SUDO tee "$script" >/dev/null || return 1
  $SUDO chmod +x "$script" || return 1
  $SUDO rc-update add nighty default || { log "rc-update add failed"; return 1; }
  $SUDO rc-service nighty start || { log "starting the service failed"; return 1; }
  echo
  log "Autostart is ON - Nighty now starts on every boot and is running already."
  echo "    status:   rc-service nighty status"
  echo "    live log: tail -f $NIGHTY_DIAG_DIR/service.log"
  echo "    panel:    http://<this-host-ip>:$BRIDGE_PORT/"
  echo "    turn off: sudo rc-update del nighty default && sudo rc-service nighty stop"
}

setup_autostart_runit() {
  local SUDO="$1" run_user="$2" svdir=/etc/sv/nighty link_dir="" candidate=""
  for candidate in /var/service /etc/service /etc/runit/runsvdir/default; do
    [ -d "$candidate" ] && { link_dir="$candidate"; break; }
  done
  if [ -z "$link_dir" ]; then
    log "runit is present but no service directory was found (/var/service, /etc/service, /etc/runit/runsvdir/default)."
    return 1
  fi
  log "installing runit service → $svdir"
  $SUDO mkdir -p "$svdir/log" || return 1
  nighty_runit_run_text "$run_user" "$HERE" | $SUDO tee "$svdir/run" >/dev/null || return 1
  nighty_runit_log_run_text "$HERE" | $SUDO tee "$svdir/log/run" >/dev/null || return 1
  $SUDO chmod +x "$svdir/run" "$svdir/log/run" || return 1
  mkdir -p "$NIGHTY_DIAG_DIR/svlog" 2>/dev/null || true
  $SUDO ln -sfn "$svdir" "$link_dir/nighty" || { log "linking the service failed"; return 1; }
  echo
  log "Autostart is ON - runsvdir starts Nighty on every boot (it can take a few seconds to appear)."
  echo "    status:   sv status nighty"
  echo "    live log: tail -f $NIGHTY_DIAG_DIR/svlog/current"
  echo "    panel:    http://<this-host-ip>:$BRIDGE_PORT/"
  echo "    turn off: sudo rm $link_dir/nighty"
}

setup_autostart_manual() {
  log "No supported init system was detected (looked for systemd, OpenRC and runit)."
  log "Force one with NIGHTY_INIT_SYSTEM=systemd|openrc|runit, or start Nighty yourself:"
  echo
  echo "    bash $HERE/scripts/run.sh once"
  echo
  log "To survive a reboot without an init system, add that command to your own supervisor,"
  log "a container restart policy, or an @reboot crontab entry."
  return 1
}

setup_autostart() {
  local init_system SUDO="" run_user
  init_system="$(nighty_detect_init_system)"
  run_user="$(id -un)"
  [ "$(id -u)" -ne 0 ] && SUDO="sudo"

  if probe_nighty_bridge || [ -n "$(find_existing_runner || true)" ]; then
    report_existing_instance "$(find_existing_runner || true)"
    log "Stop the manual instance with Ctrl+C, then run autostart again."
    return 23
  fi

  log "init system: $init_system"
  case "$init_system" in
    systemd) setup_autostart_systemd "$SUDO" "$run_user" ;;
    openrc)  setup_autostart_openrc  "$SUDO" "$run_user" ;;
    runit)   setup_autostart_runit   "$SUDO" "$run_user" ;;
    *)       setup_autostart_manual ;;
  esac
}

# ── the stack ────────────────────────────────────────────────────────────────
_CLEANED=0
_STACK_STARTED=0
XVFB_PID=""
GUARD_PID=""
BRIDGE_LOOP_PID=""
BACKEND_LOOP_PID=""
_XVFB_SOCK_INODE=""
_XVFB_LOCK_INODE=""

# State used inside the background supervisor subshells.
_bridge_loop_stop=0
_bridge_child_pid=""
_backend_loop_stop=0
_backend_pid=""
_backend_watchdog_pid=""
_watchdog_stop=0
_watchdog_sleep_pid=""
_loop_fg_pid=""
_loop_stop_var=""

_pid_is_owned_child() {
  local pid="${1:-}" ppid=""
  [ -n "$pid" ] && [ -r "/proc/$pid/status" ] || return 1
  ppid="$(awk '/^PPid:/ {print $2; exit}' "/proc/$pid/status" 2>/dev/null || true)"
  [ -n "$ppid" ] && [ "$ppid" = "${BASHPID:-$$}" ]
}

# Monotonic-enough wall clock in centiseconds (no extra process per call when
# bash provides EPOCHREALTIME). Used to enforce a shared shutdown deadline.
_nighty_now_cs() {
  local t="${EPOCHREALTIME:-}"
  if [ -n "$t" ]; then
    t="${t/./}"
    case "$t" in ''|*[!0-9]*) ;; *) printf '%s' "$(( 10#$t / 10000 ))"; return 0 ;; esac
  fi
  printf '%s' "$(( $(date +%s) * 100 ))"
}

# State letter from /proc/PID/stat. The comm field may contain spaces and
# parentheses, so always parse after the LAST ')'. A naive awk '{print $3}'
# breaks on names such as "a ) b".
_proc_pid_state() {
  local pid="${1:-}" line="" rest=""
  [ -n "$pid" ] && [ -r "/proc/$pid/stat" ] || return 1
  IFS= read -r -d '' line < "/proc/$pid/stat" 2>/dev/null || true
  [ -n "$line" ] || return 1
  rest="${line##*) }"
  [ "$rest" != "$line" ] || return 1
  printf '%s' "${rest%% *}"
}

# Field 22 (starttime) from /proc/PID/stat, indexed after the closing comm ')'.
_proc_starttime() {
  local pid="${1:-}" line="" rest="" fields
  [ -n "$pid" ] && [ -r "/proc/$pid/stat" ] || return 1
  IFS= read -r -d '' line < "/proc/$pid/stat" 2>/dev/null || true
  [ -n "$line" ] || return 1
  rest="${line##*) }"
  [ "$rest" != "$line" ] || return 1
  read -r -a fields <<< "$rest"
  [ "${#fields[@]}" -ge 20 ] || return 1
  printf '%s' "${fields[19]}"
}

# Verify a PID still refers to the exact process we launched: same parent and
# same starttime (protects against PID reuse and unrelated processes).
_pid_matches_identity() {
  local pid="${1:-}" expected_ppid="${2:-}" expected_start="${3:-}" state="" ppid="" start=""
  [ -n "$pid" ] && [ -n "$expected_ppid" ] && [ -n "$expected_start" ] || return 1
  [ -r "/proc/$pid/stat" ] && [ -r "/proc/$pid/status" ] || return 1
  state="$(_proc_pid_state "$pid" 2>/dev/null || true)"
  [ -n "$state" ] && [ "$state" != Z ] || return 1
  ppid="$(awk '/^PPid:/ {print $2; exit}' "/proc/$pid/status" 2>/dev/null || true)"
  [ "$ppid" = "$expected_ppid" ] || return 1
  start="$(_proc_starttime "$pid" 2>/dev/null || true)"
  [ "$start" = "$expected_start" ]
}

_signal_verified_pid() {
  local pid="${1:-}" expected_ppid="${2:-}" expected_start="${3:-}" sig="${4:-TERM}"
  _pid_matches_identity "$pid" "$expected_ppid" "$expected_start" || return 1
  kill -"$sig" "$pid" 2>/dev/null || true
  return 0
}

# True while PID is still our unreaped child and not a zombie. Zombies are
# reaped immediately via wait (non-blocking once state is Z).
_pid_still_present() {
  local pid="${1:-}" state=""
  [ -n "$pid" ] || return 1
  _pid_is_owned_child "$pid" || return 1
  state="$(_proc_pid_state "$pid" 2>/dev/null || true)"
  if [ -z "$state" ] || [ "$state" = Z ]; then
    wait "$pid" 2>/dev/null || true
    return 1
  fi
  return 0
}

_wait_owned_short() {
  local pid="${1:-}" cs="${2:-10}" now end
  now=$(_nighty_now_cs)
  end=$(( now + cs ))
  [ "$end" -lt "$now" ] && end="$now"
  while _pid_still_present "$pid"; do
    now=$(_nighty_now_cs)
    [ "$now" -ge "$end" ] && return 1
    sleep 0.02
  done
  return 0
}

terminate_pid() {
  local pid="${1:-}" sig="${2:-TERM}"
  [ -n "$pid" ] || return 0
  # Signal only a process that is still our own direct child. A stale PID that
  # was reused by an unrelated process is deliberately left alone.
  _pid_is_owned_child "$pid" || return 0
  kill -"$sig" "$pid" 2>/dev/null || true
}

wait_for_pid_exit() {
  local pid="${1:-}" timeout="${2:-5}" waited=0 state iterations
  [ -n "$pid" ] || return 0
  iterations=$(( timeout * 10 ))
  [ "$iterations" -lt 1 ] && iterations=1
  while [ "$waited" -lt "$iterations" ]; do
    state="$(_proc_pid_state "$pid" 2>/dev/null || true)"
    if [ -z "$state" ]; then
      wait "$pid" 2>/dev/null || true
      return 0
    fi
    if [ "$state" = Z ]; then
      wait "$pid" 2>/dev/null || true
      return 0
    fi
    sleep 0.1
    waited=$((waited + 1))
  done
  return 1
}

stop_owned_pid() {
  local pid="${1:-}" timeout="${2:-5}"
  [ -n "$pid" ] || return 0
  _pid_is_owned_child "$pid" || return 0
  terminate_pid "$pid" TERM
  wait_for_pid_exit "$pid" "$timeout" && return 0
  if _pid_is_owned_child "$pid"; then
    terminate_pid "$pid" KILL
    _wait_owned_short "$pid" 100
  fi
  return 0
}

# Stop several owned child PIDs together, sharing one hard deadline (cs).
# TERM is sent to all first; survivors are KILLed when the grace ends or the
# total deadline is reached. Never blocks on an unbounded wait.
stop_owned_pids_until() {
  local total="${1:-0}" grace="${2:-50}"
  shift 2
  local pids=() remaining=() pid now term_deadline kill_deadline
  [ "$#" -gt 0 ] || return 0
  for pid in "$@"; do
    [ -n "$pid" ] || continue
    if _pid_is_owned_child "$pid"; then
      kill -TERM "$pid" 2>/dev/null || true
      pids+=("$pid")
    fi
  done
  [ "${#pids[@]}" -gt 0 ] || return 0
  now=$(_nighty_now_cs)
  term_deadline=$(( now + grace ))
  [ "$term_deadline" -gt "$total" ] && term_deadline="$total"
  while :; do
    remaining=()
    for pid in "${pids[@]}"; do
      _pid_still_present "$pid" && remaining+=("$pid")
    done
    [ "${#remaining[@]}" -eq 0 ] && return 0
    now=$(_nighty_now_cs)
    [ "$now" -ge "$term_deadline" ] && break
    sleep 0.02
  done
  for pid in "${pids[@]}"; do
    if _pid_is_owned_child "$pid"; then
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
  now=$(_nighty_now_cs)
  kill_deadline=$(( now + 60 ))
  [ "$kill_deadline" -gt "$total" ] && kill_deadline="$total"
  while :; do
    remaining=()
    for pid in "${pids[@]}"; do
      _pid_still_present "$pid" && remaining+=("$pid")
    done
    [ "${#remaining[@]}" -eq 0 ] && return 0
    now=$(_nighty_now_cs)
    [ "$now" -ge "$kill_deadline" ] && break
    sleep 0.02
  done
  return 0
}

# Run one command as a tracked direct child with a hard deadline (cs). The
# child is TERM/KILLed before the deadline, so helper commands that ignore
# signals (or sleep for minutes) cannot hold the loop or the shutdown hostage.
# If stop_var names a shell variable that becomes non-zero, escalate at once.
_run_child_with_budget() {
  local timeout_cs="$1" stop_var="$2"
  shift 2
  [ "$#" -gt 0 ] || return 0
  "$@" &
  local pid=$! state now deadline soft stop_value rc prev_fg
  prev_fg="${_loop_fg_pid:-}"
  _loop_fg_pid="$pid"
  now=$(_nighty_now_cs)
  deadline=$(( now + timeout_cs ))
  soft=$(( deadline - 30 ))
  [ "$soft" -lt "$now" ] && soft="$now"
  while :; do
    state="$(_proc_pid_state "$pid" 2>/dev/null || true)"
    if [ -z "$state" ] || [ "$state" = Z ]; then
      # Propagate the child's real status. `wait ... || true; rc=$?` always
      # returned 0 and hid failed install/preflight helpers; the `|| rc=$?`
      # form is also safe when a caller runs with `set -e`.
      rc=0
      wait "$pid" 2>/dev/null || rc=$?
      break
    fi
    stop_value=0
    if [ -n "$stop_var" ]; then
      stop_value="${!stop_var:-0}"
    fi
    now=$(_nighty_now_cs)
    if [ "$stop_value" != 0 ]; then
      terminate_pid "$pid" TERM
      _wait_owned_short "$pid" 15
      terminate_pid "$pid" KILL
      _wait_owned_short "$pid" 15
      rc=143
      break
    fi
    if [ "$now" -ge "$soft" ]; then
      terminate_pid "$pid" TERM
      _wait_owned_short "$pid" 15
      terminate_pid "$pid" KILL
      _wait_owned_short "$pid" 15
      rc=124
      break
    fi
    sleep 0.05
  done
  _loop_fg_pid="$prev_fg"
  return "$rc"
}

run_fg_bounded() {
  local seconds="$1"
  shift
  local cs=$(( seconds * 100 ))
  [ "$cs" -gt 0 ] || cs=100
  _run_child_with_budget "$cs" "${_loop_stop_var:-}" "$@"
}

run_bounded_command() {
  local deadline_cs="$1"
  shift
  local now cs
  now=$(_nighty_now_cs)
  cs=$(( deadline_cs - now ))
  [ "$cs" -lt 10 ] && cs=10
  _run_child_with_budget "$cs" "${_loop_stop_var:-}" "$@"
}

run_wineserver_stop_bounded() {
  local deadline_cs="$1"
  if [ "${#NIGHTY_WINESERVER_COMMAND[@]}" -gt 0 ]; then
    run_bounded_command "$deadline_cs" "${NIGHTY_WINESERVER_COMMAND[@]}" -k >/dev/null 2>&1
  elif command -v wineserver >/dev/null 2>&1; then
    run_bounded_command "$deadline_cs" wineserver -k >/dev/null 2>&1
  else
    return 0
  fi
}

cleanup_pyinstaller_temp() {
  [ "$CLEAN_STALE_MEI" = 1 ] || return 0
  local hard_deadline="${1:-}"
  if [ -z "$hard_deadline" ]; then
    hard_deadline=$(( $(_nighty_now_cs) + 1000 ))
  fi
  # PyInstaller normally removes _MEI* on a clean Windows exit. Watchdog
  # SIGKILLs and Wine shutdowns cannot run that cleanup, so remove leftovers
  # externally while no Nighty backend is using this dedicated prefix.
  if run_bounded_command "$hard_deadline" env WINEPREFIX="$WINEPREFIX" bash "$HERE/scripts/cleanup_mei.sh"; then
    return 0
  fi
  log "WARNING: stale PyInstaller temp cleanup did not complete."
  return 1
}

_file_inode() {
  [ -n "${1:-}" ] || return 1
  [ -e "$1" ] || [ -L "$1" ] || return 1
  stat -c '%d:%i' -- "$1" 2>/dev/null || return 1
}

_unix_socket_live() {
  local path="${1:-}"
  [ -n "$path" ] || return 1
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$path" <<'PY' >/dev/null 2>&1
import socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(0.3)
try:
    s.connect(sys.argv[1])
except OSError:
    sys.exit(1)
finally:
    s.close()
PY
    return $?
  fi
  # Cannot verify without a connector; treat it as occupied (fail safe).
  return 0
}

# Scan /proc for any X server process already serving our display. This does
# not depend on pgrep (absent in minimal images, exit 127) and recognises Xorg,
# Xwayland, Xephyr and Xvfb, not only a literal "Xvfb :N" command line.
display_claimed_by_process() {
  local proc pid arg first label pat
  pat="(^|[[:space:]]):${DISPLAY_NUM}([^0-9]|$)"
  for proc in /proc/[0-9]*; do
    [ -d "$proc" ] || continue
    pid="${proc##*/}"
    [ "$pid" = "${BASHPID:-$$}" ] && continue
    [ -r "$proc/cmdline" ] || continue
    first=1
    while IFS= read -r -d '' arg; do
      if [ "$first" -eq 1 ]; then
        first=0
        label="${arg##*/}"
        label="${label%% *}"
        case "$label" in
          X|Xorg|Xvfb|Xwayland|Xephyr|Xnest|Xvnc|Xtigervnc|Xdummy) ;;
          *) break ;;
        esac
        if [[ "$arg" =~ $pat ]]; then return 0; fi
      else
        if [[ "$arg" =~ $pat ]]; then return 0; fi
      fi
    done < "$proc/cmdline"
  done
  return 1
}

# Refuse to touch a socket/lock that is live or cannot be proven stale. Only
# clearly stale files (dead lock owner and a socket nobody accepts on) are
# removed before Xvfb starts.
prepare_display_paths() {
  local sock="/tmp/.X11-unix/X${DISPLAY_NUM}" lock="/tmp/.X${DISPLAY_NUM}-lock"
  local sock_exists=0 lock_exists=0 lock_owner="" owner_state=""
  if [ -e "$sock" ] || [ -L "$sock" ]; then sock_exists=1; fi
  if [ -e "$lock" ] || [ -L "$lock" ]; then lock_exists=1; fi
  if [ "$lock_exists" -eq 1 ]; then
    lock_owner="$(<"$lock")" 2>/dev/null || lock_owner=""
    lock_owner="${lock_owner//[[:space:]]/}"
    case "$lock_owner" in
      ''|*[!0-9]*)
        log "FATAL: Xvfb is already using display :${DISPLAY_NUM} or lock $lock cannot be verified; refusing to remove it."
        return 1
        ;;
    esac
    owner_state="$(_proc_pid_state "$lock_owner" 2>/dev/null || true)"
    if [ -n "$owner_state" ] && [ "$owner_state" != Z ]; then
      log "FATAL: Xvfb is already using display :${DISPLAY_NUM} (lock $lock owned by live PID $lock_owner); refusing to signal or remove it."
      return 1
    fi
  fi
  if [ "$sock_exists" -eq 1 ] && _unix_socket_live "$sock"; then
    log "FATAL: Xvfb is already using display :${DISPLAY_NUM} (socket $sock is accepting connections); refusing to remove it."
    return 1
  fi
  if [ "$sock_exists" -eq 1 ]; then rm -f -- "$sock" 2>/dev/null || true; fi
  if [ "$lock_exists" -eq 1 ]; then rm -f -- "$lock" 2>/dev/null || true; fi
  return 0
}

cleanup() {
  [ "$_CLEANED" = 1 ] && return 0
  _CLEANED=1
  trap '' INT TERM HUP
  local now budget deadline supervisor_deadline step_deadline
  now=$(_nighty_now_cs)
  budget="${NIGHTY_SHUTDOWN_BUDGET:-8}"
  case "$budget" in ''|*[!0-9]*) budget=8 ;; esac
  [ "$budget" -lt 1 ] && budget=8
  deadline=$(( now + budget * 100 ))
  if [ "$_STACK_STARTED" != 1 ]; then
    if [ -n "${_loop_fg_pid:-}" ]; then
      step_deadline=$(( now + 150 ))
      [ "$step_deadline" -gt "$deadline" ] && step_deadline="$deadline"
      stop_owned_pids_until "$step_deadline" 30 "$_loop_fg_pid"
      _loop_fg_pid=""
    fi
    release_instance_guard
    return 0
  fi
  log "shutting down..."
  # One shared deadline covers every phase, leaving a ~2s margin under a 10s
  # container stop timeout for the supervisor, wineserver, MEI cleanup and X.
  supervisor_deadline=$(( now + 290 ))
  [ "$supervisor_deadline" -gt "$(( deadline - 380 ))" ] && supervisor_deadline=$(( deadline - 380 ))
  [ "$supervisor_deadline" -lt "$now" ] && supervisor_deadline=$now
  # Stop supervisors before Wine. The backend loop must be gone first so a
  # backend exit cannot schedule a relaunch after the rest of the stack stops.
  stop_owned_pids_until "$supervisor_deadline" 250 "$BACKEND_LOOP_PID" "$BRIDGE_LOOP_PID" "$GUARD_PID"
  BACKEND_LOOP_PID=""
  BRIDGE_LOOP_PID=""
  GUARD_PID=""
  now=$(_nighty_now_cs)
  step_deadline=$(( now + 120 ))
  [ "$step_deadline" -gt "$(( deadline - 260 ))" ] && step_deadline=$(( deadline - 260 ))
  [ "$step_deadline" -lt "$now" ] && step_deadline=$now
  run_wineserver_stop_bounded "$step_deadline" || log "WARNING: wineserver shutdown did not complete within budget."
  now=$(_nighty_now_cs)
  step_deadline=$(( now + 120 ))
  [ "$step_deadline" -gt "$(( deadline - 140 ))" ] && step_deadline=$(( deadline - 140 ))
  [ "$step_deadline" -lt "$now" ] && step_deadline=$now
  cleanup_pyinstaller_temp "$step_deadline" || true
  now=$(_nighty_now_cs)
  step_deadline=$(( deadline - 10 ))
  [ "$step_deadline" -le "$now" ] && step_deadline=$(( now + 10 ))
  stop_owned_pids_until "$step_deadline" 130 "$XVFB_PID"
  XVFB_PID=""
  local sock="/tmp/.X11-unix/X${DISPLAY_NUM}" lock="/tmp/.X${DISPLAY_NUM}-lock" cur_inode=""
  if [ -n "${_XVFB_SOCK_INODE:-}" ]; then
    cur_inode="$(_file_inode "$sock" 2>/dev/null || true)"
    if [ -n "$cur_inode" ] && [ "$cur_inode" = "$_XVFB_SOCK_INODE" ]; then
      rm -f -- "$sock" 2>/dev/null || true
    fi
  fi
  if [ -n "${_XVFB_LOCK_INODE:-}" ]; then
    cur_inode="$(_file_inode "$lock" 2>/dev/null || true)"
    if [ -n "$cur_inode" ] && [ "$cur_inode" = "$_XVFB_LOCK_INODE" ]; then
      rm -f -- "$lock" 2>/dev/null || true
    fi
  fi
  _XVFB_SOCK_INODE=""
  _XVFB_LOCK_INODE=""
  release_instance_guard
  log "Shutdown complete."
}

bridge_loop_on_signal() {
  _bridge_loop_stop=1
  terminate_pid "${_nighty_sleep_pid:-}" TERM
  terminate_pid "$_bridge_child_pid" TERM
}

bridge_loop_cleanup() {
  trap '' INT TERM HUP
  local deadline=$(( $(_nighty_now_cs) + 140 ))
  stop_owned_pids_until "$deadline" 50 "${_nighty_sleep_pid:-}" "${_bridge_child_pid:-}" "${_loop_fg_pid:-}"
  _nighty_sleep_pid=""
  _bridge_child_pid=""
  _loop_fg_pid=""
}

run_bridge_loop() {
  trap - EXIT INT TERM HUP
  _bridge_loop_stop=0
  _bridge_child_pid=""
  _nighty_sleep_pid=""
  _loop_fg_pid=""
  _loop_stop_var="_bridge_loop_stop"
  trap 'bridge_loop_on_signal' TERM INT HUP
  trap 'bridge_loop_cleanup' EXIT

  while [ "$_bridge_loop_stop" -eq 0 ]; do
    python3 "$HERE/scripts/bridge.py" >>"$NIGHTY_DIAG_DIR/bridge.log" 2>&1 &
    _bridge_child_pid=$!
    wait "$_bridge_child_pid" 2>/dev/null || true
    [ "$_bridge_loop_stop" -eq 0 ] || break
    _bridge_child_pid=""
    echo "[bridge] $(date '+%H:%M:%S') exited - restarting in 3s" >>"$NIGHTY_DIAG_DIR/bridge.log"
    nighty_sleep_bounded 3 _bridge_loop_stop
  done
}

watchdog_on_signal() {
  _watchdog_stop=1
  terminate_pid "${_watchdog_sleep_pid:-}" TERM
  terminate_pid "${_loop_fg_pid:-}" TERM
}

watchdog_cleanup() {
  trap '' INT TERM HUP
  local deadline=$(( $(_nighty_now_cs) + 100 ))
  stop_owned_pids_until "$deadline" 40 "${_watchdog_sleep_pid:-}" "${_loop_fg_pid:-}"
  _watchdog_sleep_pid=""
  _loop_fg_pid=""
}

# Interruptible 5s-scale wait inside the watchdog. A trap on TERM kills the
# background sleep so shutdown is immediate; the loop bounds the last chunk by
# the remaining timeout budget.
_watchdog_sleep() {
  local secs="${1:-5}"
  sleep "$secs" &
  _watchdog_sleep_pid=$!
  wait "$_watchdog_sleep_pid" 2>/dev/null || true
  _watchdog_sleep_pid=""
}

run_backend_watchdog() {
  local backend_pid="$1" backend_ppid="$2" backend_start="$3"
  local waited=0 stub_ready=0 web_waited=0 chunk
  trap - EXIT INT TERM HUP
  _watchdog_stop=0
  _watchdog_sleep_pid=""
  _loop_fg_pid=""
  _loop_stop_var="_watchdog_stop"
  trap 'watchdog_on_signal' TERM INT HUP
  trap 'watchdog_cleanup' EXIT

  # Verify identity (parent + starttime) before treating the PID as alive or
  # signalling it. This prevents a recycled PID owned by an unrelated process
  # from being probed or SIGKILLed.
  _watchdog_backend_alive() {
    _pid_matches_identity "$backend_pid" "$backend_ppid" "$backend_start"
  }

  while [ "$waited" -lt "$BOOT_TIMEOUT" ] && [ "$_watchdog_stop" -eq 0 ]; do
    _watchdog_backend_alive || exit 0
    # Bash builtin TCP probe (no curl/wget dependency): the stub is up
    # once something accepts a connection on STUB_PORT.
    if (exec 3<>"/dev/tcp/127.0.0.1/${STUB_PORT}") 2>/dev/null; then
      exec 3<&- 3>&-
      stub_ready=1
      break
    fi
    chunk=$(( BOOT_TIMEOUT - waited ))
    [ "$chunk" -gt 5 ] && chunk=5
    [ "$chunk" -lt 1 ] && chunk=1
    _watchdog_sleep "$chunk"
    [ "$_watchdog_stop" -eq 0 ] || exit 0
    waited=$((waited + chunk))
  done
  [ "$_watchdog_stop" -eq 0 ] || exit 0
  if [ "$stub_ready" -ne 1 ] && _watchdog_backend_alive; then
    log "backend boot timed out after ${BOOT_TIMEOUT}s (stub never answered on :${STUB_PORT}). Dumping backend log tail..."
    echo "[run] === BACKEND LOG TAIL (LAST 25 LINES) ===" >&2
    tail -n 25 "$NIGHTY_DIAG_DIR/backend.log" 2>/dev/null >&2 || true
    echo "[run] ==========================================" >&2
    run_fg_bounded 15 python3 "$HERE/scripts/preflight.py" report --diag-dir "$NIGHTY_DIAG_DIR" --quiet >/dev/null 2>&1 || true
    [ "$_watchdog_stop" -eq 0 ] || exit 0
    if _watchdog_backend_alive; then
      log "killing unresponsive backend and retrying."
      _signal_verified_pid "$backend_pid" "$backend_ppid" "$backend_start" KILL || true
    fi
    exit 0
  fi

  while [ "$web_waited" -lt "$WEBUI_BOOT_TIMEOUT" ] && [ "$_watchdog_stop" -eq 0 ]; do
    _watchdog_backend_alive || exit 0
    if (exec 4<>"/dev/tcp/127.0.0.1/${WEBUI_PORT}") 2>/dev/null; then
      exec 4<&- 4>&-
      exit 0
    fi
    chunk=$(( WEBUI_BOOT_TIMEOUT - web_waited ))
    [ "$chunk" -gt 5 ] && chunk=5
    [ "$chunk" -lt 1 ] && chunk=1
    _watchdog_sleep "$chunk"
    [ "$_watchdog_stop" -eq 0 ] || exit 0
    web_waited=$((web_waited + chunk))
  done
  [ "$_watchdog_stop" -eq 0 ] || exit 0
  if _watchdog_backend_alive; then
    log "backend panel timed out after ${WEBUI_BOOT_TIMEOUT}s (stub is up but Web UI never answered on :${WEBUI_PORT}). Running network diagnostics..."
    run_fg_bounded 15 python3 "$HERE/scripts/preflight.py" diag >>"$NIGHTY_DIAG_DIR/backend.log" 2>&1 || true
    run_fg_bounded 15 python3 "$HERE/scripts/preflight.py" report --diag-dir "$NIGHTY_DIAG_DIR" --quiet >/dev/null 2>&1 || true
    [ "$_watchdog_stop" -eq 0 ] || exit 0
    echo "[run] === BACKEND LOG TAIL (LAST 25 LINES) ===" >&2
    tail -n 25 "$NIGHTY_DIAG_DIR/backend.log" 2>/dev/null >&2 || true
    echo "[run] ==========================================" >&2
    if _watchdog_backend_alive; then
      log "killing unresponsive backend and retrying."
      _signal_verified_pid "$backend_pid" "$backend_ppid" "$backend_start" KILL || true
    fi
  fi
}

backend_loop_on_signal() {
  _backend_loop_stop=1
  terminate_pid "${_nighty_sleep_pid:-}" TERM
  terminate_pid "${_loop_fg_pid:-}" TERM
  terminate_pid "$_backend_watchdog_pid" TERM
  terminate_pid "$_backend_pid" TERM
}

backend_loop_cleanup() {
  trap '' INT TERM HUP
  local deadline=$(( $(_nighty_now_cs) + 180 ))
  stop_owned_pids_until "$deadline" 70 "${_nighty_sleep_pid:-}" "${_backend_watchdog_pid:-}" "$_backend_pid" "${_loop_fg_pid:-}"
  _nighty_sleep_pid=""
  _backend_watchdog_pid=""
  _backend_pid=""
  _loop_fg_pid=""
}

run_backend_loop() {
  local fast_failures=0 backend_started backend_ended backend_ran relaunch_delay backend_start deadline loop_pid
  loop_pid="${BASHPID:-$$}"
  trap - EXIT INT TERM HUP
  _backend_loop_stop=0
  _backend_pid=""
  _backend_watchdog_pid=""
  _nighty_sleep_pid=""
  _loop_fg_pid=""
  _loop_stop_var="_backend_loop_stop"
  trap 'backend_loop_on_signal' TERM INT HUP
  trap 'backend_loop_cleanup' EXIT

  while [ "$_backend_loop_stop" -eq 0 ]; do
    if [ ! -s "$NIGHTY_STUB" ]; then
      if [ -f "$NIGHTY_EXE" ]; then
        log "$NIGHTY_STUB was removed or emptied - regenerating from $NIGHTY_EXE..."
        if ! run_fg_bounded 300 bash "$HERE/scripts/install.sh"; then
          [ "$_backend_loop_stop" -eq 0 ] || break
          log "ERROR: Failed to regenerate $NIGHTY_STUB - retrying in 5s..."
          nighty_sleep_bounded 5 _backend_loop_stop
          continue
        fi
      fi
    fi
    [ "$_backend_loop_stop" -eq 0 ] || break
    run_fg_bounded 30 python3 "$HERE/scripts/rotate_logs.py" >/dev/null 2>&1 || true
    [ "$_backend_loop_stop" -eq 0 ] || break
    run_fg_bounded 30 python3 "$HERE/scripts/enforce_config.py" >/dev/null 2>&1 || true
    [ "$_backend_loop_stop" -eq 0 ] || break
    run_fg_bounded 30 python3 "$HERE/scripts/preflight.py" report --diag-dir "$NIGHTY_DIAG_DIR" --quiet >/dev/null 2>&1 || true
    [ "$_backend_loop_stop" -eq 0 ] || break
    mkdir -p "$HERE/dist/ws_extensions" "$NIGHTY_HOME/dist/ws_extensions" 2>/dev/null || true
    [ "$_backend_loop_stop" -eq 0 ] || break
    log "launching backend ($NIGHTY_STUB)..."
    backend_started=$(date +%s)
    "${NIGHTY_WINE_COMMAND[@]}" "$NIGHTY_STUB" >>"$NIGHTY_DIAG_DIR/backend.log" 2>&1 &
    _backend_pid=$!
    backend_start="$(_proc_starttime "$_backend_pid" 2>/dev/null || true)"
    run_backend_watchdog "$_backend_pid" "$loop_pid" "$backend_start" &
    _backend_watchdog_pid=$!

    wait "$_backend_pid" 2>/dev/null || true
    [ "$_backend_loop_stop" -eq 0 ] || break
    _backend_pid=""
    stop_owned_pid "$_backend_watchdog_pid" 2
    _backend_watchdog_pid=""
    [ "$_backend_loop_stop" -eq 0 ] || break
    backend_ended=$(date +%s)
    backend_ran=$((backend_ended - backend_started))
    if [ "$backend_ran" -lt "$BACKEND_FAST_FAIL_SECONDS" ]; then
      fast_failures=$((fast_failures + 1))
    else
      fast_failures=0
    fi
    relaunch_delay="$(nighty_relaunch_delay "$fast_failures" "$BACKEND_MAX_BACKOFF")"
    if [ "$fast_failures" -eq "$BACKEND_TRIAGE_AFTER" ]; then
      log "backend exited after ${backend_ran}s on ${fast_failures} consecutive attempts - it is not starting."
      echo "[run] === BACKEND LOG TAIL (LAST 25 LINES) ===" >&2
      tail -n 25 "$NIGHTY_DIAG_DIR/backend.log" 2>/dev/null >&2 || true
      echo "[run] ==========================================" >&2
      run_fg_bounded 60 python3 "$HERE/scripts/preflight.py" triage >&2 2>/dev/null || true
      [ "$_backend_loop_stop" -eq 0 ] || break
      log "backing off up to ${BACKEND_MAX_BACKOFF}s between attempts; fix the cause above, then restart."
    fi
    deadline=$(( $(_nighty_now_cs) + 300 ))
    run_wineserver_stop_bounded "$deadline" || log "WARNING: wineserver stop did not complete within budget."
    [ "$_backend_loop_stop" -eq 0 ] || break
    deadline=$(( $(_nighty_now_cs) + 600 ))
    cleanup_pyinstaller_temp "$deadline" || true
    [ "$_backend_loop_stop" -eq 0 ] || break
    if [ "$fast_failures" -gt 0 ]; then
      log "backend exited after ${backend_ran}s - relaunching in ${relaunch_delay}s (attempt $((fast_failures + 1)))."
    else
      log "backend exited - relaunching in ${relaunch_delay}s (persistence)."
    fi
    nighty_sleep_bounded "$relaunch_delay" _backend_loop_stop
  done
}

run_stack() {
  trap cleanup EXIT
  trap 'exit 0' INT TERM HUP

  local guard_rc
  guard_existing_instance; guard_rc=$?
  if [ "$guard_rc" -eq 23 ]; then
    case "${1:-}" in --run|--service) return 23 ;; *) return 0 ;; esac
  fi
  [ "$guard_rc" -eq 0 ] || return "$guard_rc"

  if [ ! -s "$NIGHTY_STUB" ]; then
    if [ -f "$NIGHTY_EXE" ]; then
      log "$NIGHTY_STUB not found or empty - auto-generating from $NIGHTY_EXE..."
      if ! run_fg_bounded 300 bash "$HERE/scripts/install.sh"; then
        log "FATAL: Failed to auto-generate $NIGHTY_STUB from $NIGHTY_EXE."
        return 1
      fi
    else
      echo "[run] FATAL: $NIGHTY_STUB not found and $NIGHTY_EXE is missing. Provide Nighty.exe or run scripts/install.sh." >&2
      return 1
    fi
  fi
  if ! run_fg_bounded 30 python3 "$HERE/scripts/preflight.py" wine "$WINE_BIN"; then
    for wine_candidate in "$NIGHTY_HOME/wine/bin/wine64" "$NIGHTY_HOME/wine/bin/wine"; do
      if [ -x "$wine_candidate" ]; then
        WINE_BIN="$wine_candidate"
        export WINE_BIN
        log "Recovered the bundled Wine launcher: $WINE_BIN"
        break
      fi
    done
    if ! run_fg_bounded 30 python3 "$HERE/scripts/preflight.py" wine "$WINE_BIN"; then
      log "FATAL: Wine launcher is unavailable. Re-run: bash scripts/install.sh"
      return 1
    fi
  fi
  nighty_configure_wine_command "$WINE_BIN" "$HOST_ARCH" || return 1
  # The instance guard is held and Wine has not been launched yet, so all
  # matching PyInstaller extraction directories in this prefix are stale.
  cleanup_pyinstaller_temp "$(( $(_nighty_now_cs) + 1000 ))"
  case "$HOST_ARCH" in
    x86_64|amd64) : ;;
    *) if ! run_fg_bounded 30 python3 "$HERE/scripts/preflight.py" libs --quiet; then
         run_fg_bounded 30 python3 "$HERE/scripts/preflight.py" libs || true
         log "FATAL: native Wine/X11 libraries are missing. Re-run: bash scripts/install.sh"
         return 1
       fi ;;
  esac

  log "host architecture: $ARCH_DESC"
  case "$HOST_ARCH" in
    x86_64|amd64) : ;;
    *)
      log "Box64 profile: $NIGHTY_BOX64_PROFILE (BIGBLOCK=$BOX64_DYNAREC_BIGBLOCK STRONGMEM=$BOX64_DYNAREC_STRONGMEM SAFEFLAGS=$BOX64_DYNAREC_SAFEFLAGS CALLRET=$BOX64_DYNAREC_CALLRET)"
      if [ "$BLOCK_LRCLIB" = 1 ] && ! grep -Eq '^[[:space:]]*192\.0\.2\.1[[:space:]]+(api\.)?lrclib\.net([[:space:]]|$)' /etc/hosts 2>/dev/null; then
        log "WARNING: lrclib.net is not blocked; its synchronous lyrics fetch can freeze Discord commands for 10-60s."
        log "Re-run bash scripts/install.sh or add the documented /etc/hosts entries."
      elif [ "$BLOCK_LRCLIB" = 1 ] && command -v ip >/dev/null 2>&1 \
           && ! ip route show 192.0.2.1 2>/dev/null | grep -q unreachable; then
        log "WARNING: the RP-fetch blackhole route is missing; blackholed requests will leave the host and hang until timeout."
        log "Restore it with:  sudo ip route replace unreachable 192.0.2.1"
      fi
      ;;
  esac
  DIAG_DIR="${NIGHTY_DIAG_DIR:-$HERE/diagnostics}"
  mkdir -p "$DIAG_DIR" 2>/dev/null || true

  # Pre-launch config enforcement (notifications off, Web UI creds + web:true).
  run_fg_bounded 30 python3 "$HERE/scripts/enforce_config.py" || true

  # Virtual display. Xvfb refuses to auto-create /tmp/.X11-unix unless running
  # as root, so on a non-root install (or any host where /tmp is freshly
  # mounted/cleared) it silently fails to bind its socket. create the socket dir
  # ourselves rather than relying on Xvfb to do it.
  mkdir -p /tmp/.X11-unix
  chmod 1777 /tmp/.X11-unix 2>/dev/null || true
  # Find any X server (Xvfb, Xorg, Xwayland, Xephyr, ...) already serving our
  # display by scanning /proc. This does not rely on pgrep (absent in minimal
  # images, where exit 127 would otherwise fail open).
  if display_claimed_by_process; then
    log "FATAL: Xvfb is already using display :$DISPLAY_NUM; refusing to signal a process this stack does not own."
    return 1
  fi
  # Remove only proven-stale socket/lock files; refuse and leave untouched
  # anything that is live or cannot be verified (foreign X server or other
  # process using the same display number).
  if ! prepare_display_paths; then
    return 1
  fi
  _STACK_STARTED=1
  Xvfb ":$DISPLAY_NUM" -screen 0 1366x768x24 -nolisten tcp >>"$DIAG_DIR/xvfb.log" 2>&1 9>&- &
  XVFB_PID=$!
  xvfb_waited=0
  while [ "$xvfb_waited" -lt "$XVFB_TIMEOUT" ]; do
    if kill -0 "$XVFB_PID" 2>/dev/null && [ -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; then
      break
    fi
    kill -0 "$XVFB_PID" 2>/dev/null || break
    sleep 1
    xvfb_waited=$((xvfb_waited + 1))
  done
  # Record the inodes of the files our Xvfb created. Shutdown only removes
  # files that still match these inodes, never a replacement owned by someone
  # else.
  _XVFB_SOCK_INODE="$(_file_inode "/tmp/.X11-unix/X${DISPLAY_NUM}" 2>/dev/null || true)"
  _XVFB_LOCK_INODE="$(_file_inode "/tmp/.X${DISPLAY_NUM}-lock" 2>/dev/null || true)"
  if ! kill -0 "$XVFB_PID" 2>/dev/null || [ ! -S "/tmp/.X11-unix/X${DISPLAY_NUM}" ]; then
    log "FATAL: Xvfb failed to become ready on :$DISPLAY_NUM within ${XVFB_TIMEOUT}s."
    tail -n 20 "$DIAG_DIR/xvfb.log" 2>/dev/null || true
    return 1
  fi

  # Continuous Web UI hard-enforcement (FD 9 closed).
  if [ "$ENFORCE_WEBUI" = "1" ]; then
    python3 "$HERE/scripts/webui_guard.py" >>"$NIGHTY_DIAG_DIR/guard.log" 2>&1 9>&- &
    GUARD_PID=$!
  fi

  # Web UI bridge - kept alive in its own loop (FD 9 closed).
  run_bridge_loop 9>&- &
  BRIDGE_LOOP_PID=$!
  log "Web UI bridge up - open  http://<this-host-ip>:$BRIDGE_PORT/"

  # Backend - relaunch forever (covers a UI-triggered restart/close, FD 9 closed).
  run_backend_loop 9>&- &
  BACKEND_LOOP_PID=$!

  wait
}

# ── entry point ──────────────────────────────────────────────────────────────
usage() {
  cat <<EOF
Usage: bash scripts/run.sh [COMMAND]

Commands:
  once        Start the whole stack now, in this terminal (Ctrl+C to stop).
  autostart   Install + enable a service so it starts on every boot
              (systemd, OpenRC or runit - detected automatically).
  diag        Show environment and network diagnostics.
  --run       Same as 'once' (this is what the installed service uses).
  help        Show this help.

With no command it shows an interactive menu. Tip: when using the menu, do NOT
background it with '&' - a backgrounded prompt can't read the terminal. Use a
command instead, e.g.  bash scripts/run.sh autostart
EOF
}

case "${1:-}" in
  once|--run|run|--service) run_stack "${1:-}"; exit $? ;;
  autostart|--autostart)    setup_autostart; exit $? ;;
  diag|--diag)              python3 "$HERE/scripts/preflight.py" report --diag-dir "${NIGHTY_DIAG_DIR:-$HERE/diagnostics}"; exit $? ;;
  -h|--help|help)           usage; exit 0 ;;
  "")                       : ;;   # no command → interactive menu below
  *) echo "Unknown command: $1" >&2; usage >&2; exit 1 ;;
esac

# No command: if there's no real terminal (piped, or launched as a service),
# just run - never block on a prompt we can't show.
if [ ! -t 0 ] || [ ! -t 1 ]; then
  run_stack; exit $?
fi

# Interactive menu. Ignore SIGTTIN so that, if this was backgrounded with '&',
# the read fails cleanly (and we default to "run once") instead of suspending.
trap '' TTIN
echo
echo "  Nighty headless - how do you want to run it?"
echo "    1) Run now (one-off, in this terminal - Ctrl+C stops it)"
echo "    2) Set up autostart (systemd/OpenRC/runit) - starts automatically on every boot"
echo
printf "  Choice [1/2] (Enter = 1): "
if ! read -r choice; then
  echo; echo "  (no terminal input - starting once. For autostart run:  bash scripts/run.sh autostart)"
  choice=1
fi
trap - TTIN

case "${choice:-1}" in
  2)      setup_autostart; exit $? ;;
  1|"")   run_stack ;;
  *)      echo "  Unrecognised choice '$choice' - starting once."; run_stack ;;
esac
