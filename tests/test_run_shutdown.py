from __future__ import annotations

import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
RUN_SH = ROOT / "scripts" / "run.sh"
BASH = shutil.which("bash")

PYTHON_STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TEST_PYTHON_LOG"
case "${1:-}" in
  */scripts/bridge.py)
    printf 'role=bridge pid=%s\n' "$$" >> "$TEST_CHILD_LOG"
    if [ "${STUB_IGNORE_BRIDGE:-0}" = 1 ]; then trap '' TERM; fi
    exec -a "$TEST_TAG-bridge" /usr/bin/sleep 600
    ;;
  */scripts/webui_guard.py)
    printf 'role=guard pid=%s\n' "$$" >> "$TEST_CHILD_LOG"
    if [ "${STUB_IGNORE_GUARD:-0}" = 1 ]; then trap '' TERM; fi
    exec -a "$TEST_TAG-guard" /usr/bin/sleep 600
    ;;
  */scripts/rotate_logs.py)
    if [ "${STUB_HANG_ROTATE:-0}" = 1 ]; then
      printf 'role=rotate pid=%s ppid=%s\n' "$$" "$PPID" >> "$TEST_CHILD_LOG"
      exec -a "$TEST_TAG-rotate" /usr/bin/sleep 600
    fi
    exit 0
    ;;
  */scripts/preflight.py)
    fail="${STUB_PREFLIGHT_FAIL:-}"
    role="${2:-}"
    if [ "$fail" = "all" ]; then exit 5; fi
    if [ "$fail" = "$role" ]; then exit 5; fi
    exit 0
    ;;
esac
exit 0
"""

WINE_STUB = r"""#!/usr/bin/env bash
if [ "${1:-}" = "wineserver" ]; then
  exec "$(dirname "$0")/wineserver" "${@:2}"
fi
printf 'pid=%s ppid=%s mode=%s\n' "$$" "$PPID" "${FAKE_WINE_MODE:-sleep}" >> "$TEST_BACKEND_LOG"
printf '%s\n' "$$" > "$TEST_BACKEND_PID"
case "${FAKE_WINE_MODE:-sleep}" in
  exit) exit 0 ;;
  ignore-term) trap '' TERM; exec -a "$TEST_TAG-backend" /usr/bin/sleep 600 ;;
  *) exec -a "$TEST_TAG-backend" /usr/bin/sleep 600 ;;
esac
"""

WINESERVER_STUB = r"""#!/usr/bin/env bash
printf 'invocation args=%s\n' "$*" >> "$TEST_WINESERVER_LOG"
backend_pid=""
if [ -f "$TEST_BACKEND_PID" ]; then
  backend_pid="$(cat "$TEST_BACKEND_PID" 2>/dev/null || true)"
fi
loop_pid=""
if [ -f "$TEST_BACKEND_LOG" ]; then
  loop_pid="$(awk '{for (i = 1; i <= NF; i++) if ($i ~ /^ppid=/) { sub(/^ppid=/, "", $i); print $i; exit }}' "$TEST_BACKEND_LOG" 2>/dev/null || true)"
fi
loop_state="unknown"
if [ -n "$loop_pid" ] && [ -r "/proc/$loop_pid/stat" ]; then
  proc_state="$(awk '{print $3}' "/proc/$loop_pid/stat" 2>/dev/null || true)"
  if [ "$proc_state" = Z ]; then
    loop_state="zombie"
  else
    loop_state="alive"
  fi
elif [ -n "$loop_pid" ]; then
  loop_state="gone"
fi
printf 'state loop_pid=%s loop_state=%s backend_pid=%s\n' "$loop_pid" "$loop_state" "$backend_pid" >> "$TEST_WINESERVER_LOG"
if [ "${1:-}" = "-k" ] && [ -n "$backend_pid" ]; then
  kill -TERM "$backend_pid" 2>/dev/null || true
fi
if [ "${STUB_WINESERVER_SLEEP:-0}" != 0 ]; then
  /usr/bin/sleep "$STUB_WINESERVER_SLEEP"
fi
exit 0
"""

XVFB_STUB = r"""#!/usr/bin/env bash
display="${1#:}"
printf 'role=xvfb pid=%s\n' "$$" >> "$TEST_CHILD_LOG"
export FAKE_XVFB_DISPLAY="$display"
case "${STUB_XVFB_MODE:-normal}" in
  fail) exit 1 ;;
  ignore-term)
    exec -a "$TEST_TAG-xvfb" "$TEST_PYTHON_BIN" -c '
import os, signal, socket, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
path = "/tmp/.X11-unix/X" + os.environ["FAKE_XVFB_DISPLAY"]
try:
    os.unlink(path)
except FileNotFoundError:
    pass
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.bind(path)
sock.listen(1)
while True:
    time.sleep(60)
'
    ;;
  *)
    exec -a "$TEST_TAG-xvfb" "$TEST_PYTHON_BIN" -c '
import os, socket, time
path = "/tmp/.X11-unix/X" + os.environ["FAKE_XVFB_DISPLAY"]
try:
    os.unlink(path)
except FileNotFoundError:
    pass
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.bind(path)
sock.listen(1)
while True:
    time.sleep(60)
'
    ;;
esac
"""

FOREIGN_X_HELPER = r"""
import os, socket, sys, time
display = sys.argv[1]
path = "/tmp/.X11-unix/X" + display
try:
    os.unlink(path)
except FileNotFoundError:
    pass
sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.bind(path)
sock.listen(5)
with open("/tmp/.X%s-lock" % display, "w") as handle:
    handle.write("%10d\n" % os.getpid())
print("READY", flush=True)
while True:
    time.sleep(1)
"""


def _socket_live(path: Path) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            sock.connect(str(path))
        return True
    except OSError:
        return False


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)


def _pid_alive(pid: int) -> bool:
    stat = Path(f"/proc/{pid}/stat")
    if not stat.exists():
        return False
    try:
        state = stat.read_text(encoding="utf-8", errors="replace").rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


def _pids_containing(needle: str) -> list[int]:
    matches: list[int] = []
    proc = Path("/proc")
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", "replace")
        if needle in cmdline:
            matches.append(int(entry.name))
    return matches


@unittest.skipIf(BASH is None or os.name == "nt", "requires a POSIX bash environment")
class RunShutdownIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="nighty-p2-")
        self.base = Path(self.tmp.name)
        self.root = self.base / "nighty test"
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir(parents=True)
        shutil.copytree(ROOT / "scripts", self.root / "scripts")
        _write_executable(self.bin_dir / "python3", PYTHON_STUB)
        _write_executable(self.bin_dir / "wine64", WINE_STUB)
        _write_executable(self.bin_dir / "wineserver", WINESERVER_STUB)
        _write_executable(self.bin_dir / "Xvfb", XVFB_STUB)
        _write_executable(self.bin_dir / "curl", "#!/usr/bin/env bash\nexit 1\n")

        self.tag = f"nighty-p2-{os.getpid()}-{id(self)}"
        self.child_log = self.base / "children.log"
        self.backend_log = self.base / "backend-launches.log"
        self.wineserver_log = self.base / "wineserver.log"
        self.backend_pid_file = self.base / "backend.pid"
        self.python_log = self.base / "python.log"
        self.run_log = self.base / "run.log"
        self.display_num = random.SystemRandom().randint(1000, 60000)
        self.proc: subprocess.Popen[bytes] | None = None
        self.foreign: list[subprocess.Popen[bytes]] = []
        self.created_x_paths: list[Path] = []
        self._log_handle = None

    def tearDown(self) -> None:
        if self.proc is not None:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        for proc in self.foreign:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        for path in self.created_x_paths:
            try:
                if path.is_socket() or path.is_file():
                    path.unlink()
            except OSError:
                pass
        if self._log_handle is not None:
            self._log_handle.close()
        self.tmp.cleanup()

    def _read(self, path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _start_stack(
        self,
        mode: str,
        *,
        boot_timeout: str = "300",
        webui_timeout: str = "180",
        xvfb_mode: str = "normal",
        hang_rotate: bool = False,
        ignore_bridge: bool = False,
        ignore_guard: bool = False,
        pgrep_exit_127: bool = False,
        extra_env: dict[str, str] | None = None,
        stub_present: bool = True,
        arch: str | None = None,
        preflight_fail: str = "",
    ) -> None:
        if pgrep_exit_127:
            _write_executable(self.bin_dir / "pgrep", "#!/usr/bin/env bash\nexit 127\n")
        if arch is not None:
            _write_executable(
                self.bin_dir / "uname",
                "#!/usr/bin/env bash\n"
                'if [ "${1:-}" = "-m" ]; then echo ' + arch + '; '
                'else exec /usr/bin/uname "$@"; fi\n',
            )
            _write_executable(self.bin_dir / "box64", "#!/usr/bin/env bash\nexit 0\n")
        stub = self.root / "Nighty_stub.exe"
        if stub_present:
            stub.write_bytes(b"local test stub, never executed")
        else:
            (self.root / "Nighty.exe").write_bytes(b"local test exe, never executed")
        env = os.environ.copy()
        env.update(
            {
                "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                "NIGHTY_HOME": str(self.base / "home"),
                "WINEPREFIX": str(self.base / "home" / "prefix"),
                "NIGHTY_STUB": str(stub),
                "NIGHTY_EXE": str(self.root / "Nighty.exe"),
                "WINE_BIN": str(self.bin_dir / "wine64"),
                "NIGHTY_DIAG_DIR": str(self.root / "diagnostics"),
                "DISPLAY_NUM": str(self.display_num),
                "STUB_PORT": str(_free_port()),
                "BRIDGE_PORT": str(_free_port()),
                "WEBUI_PORT": str(_free_port()),
                "ENFORCE_WEBUI": "1",
                "NIGHTY_SINGLE_INSTANCE": "enforce",
                "NIGHTY_INSTANCE_LOCK": str(self.base / "run.lock"),
                "XVFB_TIMEOUT": "5",
                "BOOT_TIMEOUT": str(boot_timeout),
                "WEBUI_BOOT_TIMEOUT": str(webui_timeout),
                "BACKEND_FAST_FAIL_SECONDS": "60",
                "BACKEND_MAX_BACKOFF": "300",
                "BACKEND_TRIAGE_AFTER": "3",
                "CLEAN_STALE_MEI": "0",
                "FAKE_WINE_MODE": mode,
                "STUB_XVFB_MODE": xvfb_mode,
                "STUB_HANG_ROTATE": "1" if hang_rotate else "0",
                "STUB_IGNORE_BRIDGE": "1" if ignore_bridge else "0",
                "STUB_IGNORE_GUARD": "1" if ignore_guard else "0",
                "STUB_PREFLIGHT_FAIL": preflight_fail,
                "TEST_TAG": self.tag,
                "TEST_CHILD_LOG": str(self.child_log),
                "TEST_BACKEND_LOG": str(self.backend_log),
                "TEST_WINESERVER_LOG": str(self.wineserver_log),
                "TEST_BACKEND_PID": str(self.backend_pid_file),
                "TEST_PYTHON_LOG": str(self.python_log),
                "TEST_PYTHON_BIN": sys.executable,
            }
        )
        if extra_env:
            env.update({key: str(value) for key, value in extra_env.items()})
        self._log_handle = self.run_log.open("wb")
        self.proc = subprocess.Popen(
            [BASH, str(self.root / "scripts" / "run.sh"), "--run"],
            stdin=subprocess.DEVNULL,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )

    def _spawn_foreign_display(self, argv0: str) -> subprocess.Popen[bytes]:
        helper = self.base / "foreign_x.py"
        helper.write_text(FOREIGN_X_HELPER, encoding="utf-8")
        sock_path = Path(f"/tmp/.X11-unix/X{self.display_num}")
        lock_path = Path(f"/tmp/.X{self.display_num}-lock")
        try:
            sock_path.unlink()
        except FileNotFoundError:
            pass
        proc = subprocess.Popen(
            [
                BASH,
                "-c",
                f"exec -a {argv0!r} {sys.executable!r} {str(helper)!r} {self.display_num}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        self.foreign.append(proc)
        self.created_x_paths.extend([sock_path, lock_path])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                output = proc.stdout.read() if proc.stdout else ""
                self.fail(f"foreign display helper exited early: {output}")
            if sock_path.exists():
                break
            time.sleep(0.03)
        if not sock_path.exists():
            self.fail("foreign display helper did not create its Unix socket")
        return proc

    def _wait_for(self, predicate, timeout: float = 10.0, description: str = "") -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            if self.proc is not None and self.proc.poll() is not None:
                raise AssertionError(
                    f"runner exited early ({self.proc.returncode}) while waiting for {description}\n"
                    + self._read(self.run_log)
                )
            time.sleep(0.05)
        raise AssertionError(
            f"timed out waiting for {description}\nrun log:\n{self._read(self.run_log)}\n"
            f"child log:\n{self._read(self.child_log)}"
        )

    def _roles(self) -> dict[str, list[int]]:
        roles: dict[str, list[int]] = {}
        for line in self._read(self.child_log).splitlines():
            match = re.match(r"role=(\S+) pid=(\d+)", line)
            if match:
                roles.setdefault(match.group(1), []).append(int(match.group(2)))
        return roles

    def _backend_launches(self) -> list[dict[str, str]]:
        launches = []
        for line in self._read(self.backend_log).splitlines():
            fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
            if "pid" in fields and "ppid" in fields and "mode" in fields:
                launches.append(fields)
        return launches

    def _wait_ready(self, mode: str) -> None:
        def ready() -> bool:
            roles = self._roles()
            if not all(roles.get(role) for role in ("bridge", "guard", "xvfb")):
                return False
            if not self._backend_launches():
                return False
            if mode == "exit":
                return "relaunching in 3s" in self._read(self.run_log)
            return "launching backend" in self._read(self.run_log)

        self._wait_for(ready, description="bridge, guard, Xvfb and backend launch")
        time.sleep(0.2)

    def _stop_runner(self) -> float:
        assert self.proc is not None
        started = time.monotonic()
        self.proc.send_signal(signal.SIGTERM)
        try:
            rc = self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.fail("run.sh did not exit within 10s after SIGTERM\n" + self._read(self.run_log))
        elapsed = time.monotonic() - started
        self.assertEqual(rc, 0, self._read(self.run_log))
        return elapsed

    def _owned_child_pids(self) -> list[int]:
        pids = [pid for values in self._roles().values() for pid in values]
        pids.extend(int(item["pid"]) for item in self._backend_launches())
        return pids

    def _assert_no_test_processes(self) -> None:
        survivors = sorted(set(_pids_containing(str(self.root)) + _pids_containing(self.tag)))
        self.assertEqual(survivors, [], f"orphan processes survived shutdown: {survivors}")

    def test_sigterm_during_backoff_stops_loop_before_wineserver_and_does_not_relaunch(self) -> None:
        self._start_stack("exit")
        self._wait_ready("exit")

        elapsed = self._stop_runner()
        self.assertLess(elapsed, 2.5, "stopping during the 3s backoff should not wait out the delay")

        time.sleep(3.5)
        launches = self._backend_launches()
        self.assertEqual(len(launches), 1, f"backend was relaunched after shutdown: {launches}")
        lines = [line for line in self._read(self.wineserver_log).splitlines() if line.startswith("state ")]
        self.assertTrue(lines, "wineserver -k was never invoked")
        self.assertIn("loop_state=gone", lines[-1], f"wineserver ran before backend loop stopped: {lines}")
        self._assert_no_test_processes()
        for pid in self._owned_child_pids():
            self.assertFalse(_pid_alive(pid), f"child {pid} survived shutdown")

    def test_sigterm_while_backend_runs_stops_loop_before_wineserver_and_kills_children(self) -> None:
        self._start_stack("sleep")
        self._wait_ready("sleep")

        self._stop_runner()
        time.sleep(3.5)

        launches = self._backend_launches()
        self.assertEqual(len(launches), 1, f"backend was relaunched after shutdown: {launches}")
        lines = [line for line in self._read(self.wineserver_log).splitlines() if line.startswith("state ")]
        self.assertTrue(lines, "wineserver -k was never invoked")
        self.assertIn("loop_state=gone", lines[-1], f"wineserver ran before backend loop stopped: {lines}")
        self._assert_no_test_processes()
        for pid in self._owned_child_pids():
            self.assertFalse(_pid_alive(pid), f"child {pid} survived shutdown")
        self.assertFalse(Path(f"/tmp/.X11-unix/X{self.display_num}").exists())

    def test_shutdown_kills_owned_child_that_ignores_sigterm(self) -> None:
        self._start_stack("ignore-term")
        self._wait_ready("ignore-term")

        elapsed = self._stop_runner()
        self.assertLess(elapsed, 8, "shutdown must escalate to SIGKILL for owned children")
        time.sleep(1.5)

        launches = self._backend_launches()
        self.assertEqual(len(launches), 1, f"backend was relaunched after shutdown: {launches}")
        lines = [line for line in self._read(self.wineserver_log).splitlines() if line.startswith("state ")]
        self.assertTrue(lines, "wineserver -k was never invoked")
        self.assertIn("loop_state=gone", lines[-1], f"wineserver ran before backend loop stopped: {lines}")
        self._assert_no_test_processes()
        for pid in self._owned_child_pids():
            self.assertFalse(_pid_alive(pid), f"child {pid} survived shutdown")

    def test_cleanup_does_not_signal_foreign_bridge_or_guard_processes(self) -> None:
        for foreign_name in ("bridge.py", "webui_guard.py"):
            self.foreign.append(
                subprocess.Popen(
                    [BASH, "-c", f'exec -a {foreign_name} /usr/bin/sleep 60'],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            )
        time.sleep(0.1)
        for proc in self.foreign:
            self.assertIsNone(proc.poll())

        self._start_stack("sleep")
        self._wait_ready("sleep")
        self._stop_runner()
        time.sleep(0.3)

        for proc in self.foreign:
            self.assertIsNone(
                proc.poll(),
                f"cleanup signalled an unrelated process that merely had {proc.args!r}",
            )

    def test_shutdown_does_not_orphan_hanging_rotate_helper(self) -> None:
        self._start_stack("sleep", hang_rotate=True)
        self._wait_for(
            lambda: bool(self._roles().get("rotate")),
            timeout=10,
            description="hanging rotate_logs helper",
        )
        rotate_pid = self._roles()["rotate"][0]

        elapsed = self._stop_runner()
        self.assertLess(elapsed, 2.5, "shutdown must interrupt the loop's bounded helper promptly")
        time.sleep(0.3)

        self.assertFalse(_pid_alive(rotate_pid), "rotate helper was orphaned after run.sh exited")
        self._assert_no_test_processes()

    def test_shutdown_budget_contains_slow_wineserver_mei_and_stubborn_children(self) -> None:
        counter = self.base / "mei-counter"
        _write_executable(
            self.root / "scripts" / "cleanup_mei.sh",
            "#!/usr/bin/env bash\n"
            f'counter="{counter}"\n'
            'n=0; [ -f "$counter" ] && n="$(cat "$counter" 2>/dev/null || echo 0)"\n'
            "n=$((n + 1)); printf '%s' \"$n\" > \"$counter\"\n"
            '[ "$n" -ge 2 ] && exec /usr/bin/sleep 600\n'
            "exit 0\n",
        )
        self._start_stack(
            "sleep",
            hang_rotate=True,
            xvfb_mode="ignore-term",
            ignore_bridge=True,
            ignore_guard=True,
            extra_env={
                "CLEAN_STALE_MEI": "1",
                "STUB_WINESERVER_SLEEP": "30",
            },
        )

        def ready() -> bool:
            roles = self._roles()
            return all(roles.get(role) for role in ("rotate", "guard", "bridge"))

        self._wait_for(ready, timeout=10, description="stubborn stack children")
        time.sleep(0.2)

        elapsed = self._stop_runner()
        self.assertLess(elapsed, 8.0, "total shutdown exceeded the internal 8s budget")
        time.sleep(0.3)

        for pid in self._owned_child_pids():
            self.assertFalse(_pid_alive(pid), f"child {pid} survived the bounded shutdown")
        self._assert_no_test_processes()

    def test_failed_stub_regeneration_is_fatal_before_any_backend_launch(self) -> None:
        _write_executable(
            self.root / "scripts" / "install.sh",
            "#!/usr/bin/env bash\nexit 1\n",
        )
        self._start_stack("sleep", stub_present=False)
        assert self.proc is not None
        rc = self.proc.wait(timeout=15)
        log = self._read(self.run_log)
        self.assertEqual(rc, 1, log)
        self.assertIn("Failed to auto-generate", log)
        self.assertNotIn("launching backend", log)
        self.assertEqual(self._backend_launches(), [])

    def test_missing_wine_preflight_is_fatal_before_any_backend_launch(self) -> None:
        self._start_stack("sleep", preflight_fail="wine")
        assert self.proc is not None
        rc = self.proc.wait(timeout=15)
        log = self._read(self.run_log)
        self.assertEqual(rc, 1, log)
        self.assertIn("Wine launcher is unavailable", log)
        self.assertNotIn("launching backend", log)
        self.assertEqual(self._backend_launches(), [])

    def test_arm_missing_libs_preflight_is_fatal_before_any_backend_launch(self) -> None:
        self._start_stack("sleep", arch="aarch64", preflight_fail="libs")
        assert self.proc is not None
        rc = self.proc.wait(timeout=15)
        log = self._read(self.run_log)
        self.assertEqual(rc, 1, log)
        self.assertIn("native Wine/X11 libraries are missing", log)
        self.assertNotIn("launching backend", log)
        self.assertEqual(self._backend_launches(), [])

    def test_watchdog_boot_timeout_kills_verified_backend_and_relaunches(self) -> None:
        self._start_stack("sleep", boot_timeout="1", webui_timeout="180")
        started = time.monotonic()
        self._wait_for(
            lambda: "relaunching in 3s" in self._read(self.run_log),
            timeout=20,
            description="boot timeout relaunch",
        )
        elapsed = time.monotonic() - started
        log = self._read(self.run_log)
        self.assertIn("backend boot timed out", log)
        self.assertIn("killing unresponsive backend", log)
        launches = self._backend_launches()
        self.assertTrue(launches)
        first_pid = int(launches[0]["pid"])
        self.assertFalse(_pid_alive(first_pid), "unresponsive backend was not killed")
        self.assertLess(elapsed, 10.0)

        self._stop_runner()
        time.sleep(0.3)
        self._assert_no_test_processes()

    def test_watchdog_webui_timeout_kills_verified_backend_and_relaunches(self) -> None:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(16)
        try:
            self._start_stack(
                "sleep",
                boot_timeout="2",
                webui_timeout="1",
                extra_env={"STUB_PORT": str(listener.getsockname()[1])},
            )
            self._wait_for(
                lambda: "relaunching in 3s" in self._read(self.run_log),
                timeout=20,
                description="Web UI timeout relaunch",
            )
            log = self._read(self.run_log)
            self.assertIn("backend panel timed out", log)
            self.assertIn("killing unresponsive backend", log)
            launches = self._backend_launches()
            self.assertTrue(launches)
            first_pid = int(launches[0]["pid"])
            self.assertFalse(_pid_alive(first_pid), "backend with an unresponsive Web UI was not killed")

            self._stop_runner()
            time.sleep(0.3)
            self._assert_no_test_processes()
        finally:
            listener.close()

    def test_foreign_named_xvfb_is_refused_and_left_untouched(self) -> None:
        self.display_num = random.SystemRandom().randint(20000, 60000)
        foreign = subprocess.Popen(
            [BASH, "-c", f'exec -a "Xvfb :{self.display_num}" /usr/bin/sleep 600'],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.foreign.append(foreign)
        time.sleep(0.15)

        self._start_stack("sleep", xvfb_mode="fail")
        assert self.proc is not None
        rc = self.proc.wait(timeout=10)
        log = self._read(self.run_log)
        self.assertEqual(rc, 1, log)
        self.assertIn("FATAL: Xvfb is already using display", log)
        self.assertIsNone(foreign.poll(), "foreign X server was signalled")
        self.assertEqual(self._read(self.child_log).strip(), "", "stack started children despite occupied display")

    def test_foreign_xorg_socket_and_lock_are_not_removed(self) -> None:
        self.display_num = random.SystemRandom().randint(20000, 60000)
        helper = self._spawn_foreign_display(f"Xorg :{self.display_num}")
        sock = Path(f"/tmp/.X11-unix/X{self.display_num}")
        lock = Path(f"/tmp/.X{self.display_num}-lock")
        inode = sock.stat().st_ino
        self.assertTrue(_socket_live(sock))

        self._start_stack("sleep", xvfb_mode="fail")
        assert self.proc is not None
        rc = self.proc.wait(timeout=10)
        log = self._read(self.run_log)
        self.assertEqual(rc, 1, log)
        self.assertIn("already using display", log)
        self.assertIsNone(helper.poll(), "foreign X socket owner was signalled")
        self.assertTrue(sock.exists(), "foreign socket was removed")
        self.assertEqual(sock.stat().st_ino, inode, "foreign socket was replaced")
        self.assertTrue(lock.exists(), "foreign lock file was removed")
        self.assertTrue(_socket_live(sock), "foreign socket stopped accepting connections")
        self.assertEqual(self._read(self.child_log).strip(), "")

    def test_missing_pgrep_does_not_fail_open_on_foreign_xvfb(self) -> None:
        self.display_num = random.SystemRandom().randint(20000, 60000)
        helper = self._spawn_foreign_display(f"Xvfb :{self.display_num}")
        sock = Path(f"/tmp/.X11-unix/X{self.display_num}")
        lock = Path(f"/tmp/.X{self.display_num}-lock")
        inode = sock.stat().st_ino
        self.assertTrue(_socket_live(sock))

        self._start_stack("sleep", xvfb_mode="fail", pgrep_exit_127=True)
        assert self.proc is not None
        rc = self.proc.wait(timeout=10)
        log = self._read(self.run_log)
        self.assertEqual(rc, 1, log)
        self.assertIn("already using display", log)
        self.assertIsNone(helper.poll(), "foreign Xvfb owner was signalled")
        self.assertTrue(sock.exists(), "foreign socket was removed when pgrep was missing")
        self.assertEqual(sock.stat().st_ino, inode, "foreign socket was replaced")
        self.assertTrue(lock.exists(), "foreign lock file was removed when pgrep was missing")
        self.assertTrue(_socket_live(sock))
        self.assertEqual(self._read(self.child_log).strip(), "")


@unittest.skipIf(BASH is None or os.name == "nt", "requires a POSIX bash environment")
class RunFgBoundedTests(unittest.TestCase):
    """Exercise the real _run_child_with_budget/run_fg_bounded from run.sh."""

    @classmethod
    def setUpClass(cls) -> None:
        source = RUN_SH.read_text(encoding="utf-8")
        start = source.index("_pid_is_owned_child() {")
        end = source.index("run_wineserver_stop_bounded() {", start)
        cls.functions = source[start:end]

    def _run(self, scenario: str, timeout: float = 10.0):
        script = (
            "set -euo pipefail\n"
            + self.functions
            + '\n_loop_fg_pid=""\n_loop_stop_var=""\n'
            + scenario
        )
        started = time.monotonic()
        result = subprocess.run(
            [BASH, "-c", script], capture_output=True, text=True, timeout=timeout
        )
        return result, time.monotonic() - started

    def test_propagates_the_child_exit_status_even_under_set_e(self) -> None:
        for code in (0, 1, 3):
            with self.subTest(code=code):
                scenario = (
                    "rc=0\n"
                    f"if run_fg_bounded 5 bash -c 'exit {code}'; then rc=0; else rc=$?; fi\n"
                    "printf 'rc=%s\\n' \"$rc\"\n"
                )
                result, _ = self._run(scenario)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"rc={code}", result.stdout)

    def test_timeout_is_reported_as_124_and_is_bounded(self) -> None:
        scenario = (
            "rc=0\n"
            "if run_fg_bounded 1 bash -c 'sleep 30'; then rc=0; else rc=$?; fi\n"
            "printf 'rc=%s\\n' \"$rc\"\n"
        )
        result, elapsed = self._run(scenario)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc=124", result.stdout)
        self.assertLess(elapsed, 4.0, "timeout did not use the bounded kill path")

    def test_stop_is_distinct_from_timeout_and_reaps_the_child(self) -> None:
        scenario = (
            "_loop_stop_var=_stop\n"
            "_stop=1\n"
            "rc=0\n"
            "if run_fg_bounded 5 bash -c 'sleep 30'; then rc=0; else rc=$?; fi\n"
            "printf 'rc=%s\\n' \"$rc\"\n"
        )
        result, elapsed = self._run(scenario)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rc=143", result.stdout)
        self.assertNotIn("rc=124", result.stdout)
        self.assertLess(elapsed, 3.0, "stop path did not return promptly")


@unittest.skipIf(BASH is None or os.name == "nt", "requires a POSIX bash environment")
class ShellSyntaxTests(unittest.TestCase):
    def test_all_shell_scripts_are_syntactically_valid(self) -> None:
        scripts = sorted((ROOT / "scripts").glob("*.sh"))
        self.assertTrue(scripts)
        for script in scripts:
            with self.subTest(script=script.name):
                result = subprocess.run([BASH, "-n", str(script)], capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)


class RunShutdownWiringTests(unittest.TestCase):
    def test_run_sh_defines_cleanup_only_once(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertEqual(text.count("\ncleanup() {"), 1, "a nested cleanup() must not override the real one")

    def test_run_sh_does_not_signal_processes_by_broad_command_line_match(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertNotIn("kill_process_with_arg", text)
        self.assertNotIn('pkill -f "bridge.py"', text)
        self.assertNotIn('pkill -f "webui_guard.py"', text)
        self.assertNotIn('pkill -15 -f "bridge.py"', text)
        self.assertNotIn('pkill -15 -f "webui_guard.py"', text)
        self.assertNotIn("pkill -", text)

    def test_wait_status_is_never_masked_before_reading_rc(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertNotIn('wait "$pid" 2>/dev/null || true\n      rc=$?', text)
        self.assertIn('wait "$pid" 2>/dev/null || rc=$?', text)

    def test_backend_loop_uses_interruptible_bounded_backoff_sleep(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertIn("nighty_sleep_bounded", text)
        self.assertNotIn('sleep "$relaunch_delay"', text)
        self.assertIn("BACKEND_MAX_BACKOFF:=300", text)

    def test_display_ownership_no_longer_depends_on_pgrep_or_unconditional_rm(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertNotIn('pgrep -f "[X]vfb', text)
        self.assertIn("display_claimed_by_process", text)
        self.assertIn("prepare_display_paths", text)
        self.assertIn("_XVFB_SOCK_INODE", text)
        self.assertIn("_XVFB_LOCK_INODE", text)

    def test_shutdown_budget_and_verified_watchdog_signals_are_wired(self) -> None:
        text = RUN_SH.read_text(encoding="utf-8")
        self.assertIn("NIGHTY_SHUTDOWN_BUDGET:=8", text)
        self.assertIn("_signal_verified_pid", text)
        self.assertIn("_watchdog_backend_alive", text)
        self.assertNotIn('kill -9 "$backend_pid"', text)
        self.assertIn("run_wineserver_stop_bounded", text)
        self.assertIn("stop_owned_pids_until", text)

    @unittest.skipIf(BASH is None or os.name == "nt", "requires POSIX /proc and bash")
    def test_wait_for_pid_exit_parses_stat_after_last_closing_parenthesis(self) -> None:
        source = RUN_SH.read_text(encoding="utf-8")
        start = source.index("_pid_is_owned_child() {")
        end = source.index("cleanup() {", start)
        funcs = source[start:end]
        with tempfile.TemporaryDirectory(prefix="nighty-p2-comm-") as tmp:
            helper = Path(tmp) / "rename_comm.py"
            helper.write_text(
                "import ctypes, time\n"
                "libc = ctypes.CDLL(None)\n"
                "libc.prctl.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]\n"
                "libc.prctl(15, b'a ) b', 0, 0, 0)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            script = (
                "set -uo pipefail\n"
                + funcs
                + "\n"
                + f'"{sys.executable}" "{helper}" >/dev/null 2>&1 &\n'
                + "p=$!\n"
                + "sleep 0.4\n"
                + 'comm="$(cat "/proc/$p/comm" 2>/dev/null || true)"\n'
                + 'st="$(_proc_pid_state "$p" 2>/dev/null || true)"\n'
                + 'kill -TERM "$p" 2>/dev/null || true\n'
                + 'wait_for_pid_exit "$p" 2; rc=$?\n'
                + 'printf \'comm=%s state=%s wait_rc=%s\\n\' "$comm" "$st" "$rc"\n'
            )
            started = time.monotonic()
            result = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=10)
            elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("comm=a ) b", result.stdout)
        self.assertIn("state=S", result.stdout)
        self.assertIn("wait_rc=0", result.stdout)
        self.assertLess(elapsed, 1.5, f"wait_for_pid_exit stalled on a comm with parentheses: {result.stdout}")


if __name__ == "__main__":
    unittest.main()
