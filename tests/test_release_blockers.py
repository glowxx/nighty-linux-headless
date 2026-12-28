from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
UPDATE_SH = ROOT / "scripts" / "update.sh"
INSTALL_SH = ROOT / "scripts" / "install.sh"
INIT_SERVICE_SH = ROOT / "scripts" / "init_service.sh"
WINE_COMMAND_SH = ROOT / "scripts" / "wine_command.sh"
SYSTEMD_TEMPLATE = ROOT / "systemd" / "nighty.service"
BASH = shutil.which("bash")


def _write_exec(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _make_wine_tree(root: Path, launcher: str | None = "wine", icuuc: bool = True) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if launcher:
        _write_exec(root / "bin" / launcher, "#!/bin/sh\nexit 0\n")
    if icuuc:
        dll = root / "lib" / "wine" / "x86_64-windows" / "icuuc.dll"
        dll.parent.mkdir(parents=True, exist_ok=True)
        dll.write_bytes(b"MZ")
    return root


@unittest.skipUnless(BASH, "bash is required to exercise the scripts")
class SystemdGeneratorParityTests(unittest.TestCase):
    RUN_USER = "nightyuser"
    WORKDIR = "/opt/nighty headless"

    def emit(self) -> str:
        script = (
            f'. "{INIT_SERVICE_SH.as_posix()}"\n'
            f'nighty_systemd_unit_text "{self.RUN_USER}" "{self.WORKDIR}"\n'
        )
        result = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    @staticmethod
    def directives(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines()
                if line.strip() and not line.lstrip().startswith("#")]

    def test_generator_matches_the_shipped_unit(self) -> None:
        template = SYSTEMD_TEMPLATE.read_text(encoding="utf-8")
        template = template.replace("<USER>", self.RUN_USER).replace("<REPO_DIR>", self.WORKDIR)
        self.assertEqual(self.directives(self.emit()), self.directives(template))

    def test_generated_unit_keeps_only_startup_safe_hardening(self) -> None:
        generated = self.emit()
        template = SYSTEMD_TEMPLATE.read_text(encoding="utf-8")
        forbidden = (
            "LockPersonality=true",
            "ProtectKernelTunables=true",
            "ProtectKernelModules=true",
            "ProtectControlGroups=true",
            "RestrictSUIDSGID=true",
        )
        for label, text in (("generated", generated), ("template", template)):
            for line in self.directives(text):
                for item in forbidden:
                    self.assertNotEqual(line, item, f"{label} still has {item}")
            self.assertIn("NoNewPrivileges=true", text)
            self.assertIn("UMask=0077", text)


@unittest.skipUnless(BASH, "bash is required to exercise the updater")
class UpdateScriptTests(unittest.TestCase):
    def run_update(
        self,
        *,
        names: str = "",
        ps_rc: int = 0,
        build_rc: int = 0,
        up_rc: int = 0,
        install_rc: int = 0,
        compose_file: bool = True,
        restart_rc: int = 0,
    ):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = tmp / "repo"
        (root / "scripts").mkdir(parents=True)
        shutil.copy2(UPDATE_SH, root / "scripts" / "update.sh")
        if compose_file:
            (root / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        bin_dir = tmp / "bin"
        calls = tmp / "calls.log"
        _write_exec(bin_dir / "git", """#!/usr/bin/env bash
if [ "${1:-}" = "rev-parse" ] && [ "${2:-}" = "--is-inside-work-tree" ]; then
  echo true; exit 0
fi
if [ "${1:-}" = "rev-parse" ]; then exit 1; fi
exit 0
""")
        _write_exec(bin_dir / "docker", """#!/usr/bin/env bash
printf 'docker %s\\n' "$*" >> "$CALLS_FILE"
if [ "${1:-}" = "ps" ] && [ "${2:-}" = "-a" ]; then
  if [ "${PS_RC:-0}" -ne 0 ]; then
    echo "Cannot connect to the Docker daemon" >&2
    exit "$PS_RC"
  fi
  printf '%s\\n' "${PS_NAMES:-}"
  exit 0
fi
if [ "${1:-}" = "compose" ] && [ "${2:-}" = "build" ]; then exit "${BUILD_RC:-0}"; fi
if [ "${1:-}" = "compose" ] && [ "${2:-}" = "up" ]; then exit "${UP_RC:-0}"; fi
if [ "${1:-}" = "compose" ] && [ "${2:-}" = "restart" ]; then exit "${RESTART_RC:-0}"; fi
exit 0
""")
        _write_exec(root / "scripts" / "install.sh", """#!/usr/bin/env bash
printf 'host-install\\n' >> "$CALLS_FILE"
exit "${INSTALL_RC:-0}"
""")
        _write_exec(bin_dir / "systemctl", """#!/usr/bin/env bash
printf 'systemctl %s\\n' "$*" >> "$CALLS_FILE"
if [ "${1:-}" = "is-active" ]; then exit 3; fi
exit "${RESTART_RC:-0}"
""")
        env = dict(os.environ)
        env.update({
            "PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "CALLS_FILE": str(calls),
            "PS_NAMES": names,
            "PS_RC": str(ps_rc),
            "BUILD_RC": str(build_rc),
            "UP_RC": str(up_rc),
            "INSTALL_RC": str(install_rc),
            "RESTART_RC": str(restart_rc),
        })
        proc = subprocess.run(
            [BASH, str(root / "scripts" / "update.sh")],
            cwd=tmp, env=env, capture_output=True, text=True, timeout=30,
        )
        logged = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
        return proc, logged

    def test_unavailable_docker_refuses_host_install(self) -> None:
        proc, calls = self.run_update(ps_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(any(line.startswith("docker ps -a") for line in calls), calls)
        self.assertNotIn("host-install", calls)
        self.assertFalse(any("compose build" in line or "compose up" in line for line in calls), calls)
        self.assertIn("unavailable", (proc.stdout + proc.stderr).lower())

    def test_reachable_docker_without_nighty_container_uses_host_install(self) -> None:
        proc, calls = self.run_update(names="other-container")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("host-install", calls)
        self.assertFalse(any("compose build" in line or "compose up" in line for line in calls), calls)

    def test_similar_container_name_is_not_a_match(self) -> None:
        proc, calls = self.run_update(names="nightyx")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("host-install", calls)

    def test_build_failure_exits_nonzero_and_leaves_container_untouched(self) -> None:
        proc, calls = self.run_update(names="nighty", build_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("docker compose build", calls)
        self.assertFalse(any("compose up" in line or "compose restart" in line for line in calls), calls)
        self.assertNotIn("host-install", calls)
        self.assertIn("left untouched", proc.stdout + proc.stderr)

    def test_success_rebuilds_image_before_recreating_container(self) -> None:
        proc, calls = self.run_update(names="nighty")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        build_at = calls.index("docker compose build")
        up_at = next(i for i, line in enumerate(calls) if line.startswith("docker compose up"))
        self.assertLess(build_at, up_at, calls)
        self.assertIn("--force-recreate", calls[up_at])
        self.assertFalse(any("compose restart" in line for line in calls), calls)
        self.assertNotIn("host-install", calls)

    def test_up_failure_exits_nonzero_without_host_install(self) -> None:
        proc, calls = self.run_update(names="nighty", up_rc=1)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("docker compose build", calls)
        self.assertTrue(any(line.startswith("docker compose up") for line in calls), calls)
        self.assertNotIn("host-install", calls)

    def test_existing_container_without_compose_file_does_not_run_host_install(self) -> None:
        proc, calls = self.run_update(names="nighty", compose_file=False)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("host-install", calls)
        self.assertIn("docker-compose.yml", proc.stdout + proc.stderr)


@unittest.skipUnless(BASH, "bash is required to exercise Wine selection")
class ContainerWineHelperTests(unittest.TestCase):
    def run_helper(self, function: str, *args: str):
        quoted = " ".join(f'"{a}"' for a in args)
        script = f'. "{WINE_COMMAND_SH.as_posix()}"\n{function} {quoted}\n'
        return subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)

    def test_static_tree_requires_icu_and_executable_launcher(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            both = _make_wine_tree(base / "both", launcher="wine")
            _write_exec(both / "bin" / "wine64", "#!/bin/sh\nexit 0\n")
            result = self.run_helper("nighty_static_wine_launcher", str(both))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, f"{both}/bin/wine64")

            only_wine = _make_wine_tree(base / "only-wine", launcher="wine")
            result = self.run_helper("nighty_static_wine_launcher", str(only_wine))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, f"{only_wine}/bin/wine")

            no_icu = _make_wine_tree(base / "no-icu", launcher="wine", icuuc=False)
            result = self.run_helper("nighty_static_wine_launcher", str(no_icu))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

            no_launcher = _make_wine_tree(base / "no-launcher", launcher=None)
            result = self.run_helper("nighty_static_wine_launcher", str(no_launcher))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

            not_exec = _make_wine_tree(base / "not-exec", launcher="wine")
            (not_exec / "bin" / "wine").chmod(0o644)
            result = self.run_helper("nighty_static_wine_launcher", str(not_exec))
            self.assertNotEqual(result.returncode, 0)

    def test_container_prefers_baked_wine_over_legacy_volume_and_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = base / ".dockerenv"
            marker.write_text("", encoding="utf-8")
            baked = _make_wine_tree(base / "opt-wine", launcher="wine")
            legacy = _make_wine_tree(base / "data-wine", launcher="wine64")
            script = (
                f'. "{WINE_COMMAND_SH.as_posix()}"\n'
                f'export WINE_BIN="{legacy}/bin/wine64"\n'
                f'nighty_container_wine_launcher "{marker}" "{baked}"\n'
            )
            result = subprocess.run([BASH, "-c", script], capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, f"{baked}/bin/wine")

    def test_bare_metal_and_incomplete_baked_tree_do_not_select_image_wine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            marker = base / ".dockerenv"
            marker.write_text("", encoding="utf-8")
            baked = _make_wine_tree(base / "opt-wine", launcher="wine")
            result = self.run_helper("nighty_container_wine_launcher", str(base / "missing"), str(baked))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")

            incomplete = _make_wine_tree(base / "incomplete", launcher="wine", icuuc=False)
            result = self.run_helper("nighty_container_wine_launcher", str(marker), str(incomplete))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")


@unittest.skipUnless(BASH, "bash is required to exercise the installer")
class InstallerWineSelectionTests(unittest.TestCase):
    def _run_installer(self, *, arch: str, container_marker: Path | None,
                       baked: Path | None, legacy_wine: bool, stale_wine_bin: bool = True):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        repo = tmp / "repo"
        scripts = repo / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(ROOT / "scripts" / "preflight.py", scripts / "preflight.py")
        shutil.copy2(ROOT / "scripts" / "env_file.sh", scripts / "env_file.sh")
        shutil.copy2(ROOT / "scripts" / "wine_command.sh", scripts / "wine_command.sh")
        install_text = INSTALL_SH.read_text(encoding="utf-8")
        install_text = install_text.replace("/.dockerenv", str(container_marker or tmp / "no-dockerenv"))
        install_text = install_text.replace("/opt/wine", str(baked or tmp / "no-opt-wine"))
        (scripts / "install.sh").write_text(install_text, encoding="utf-8", newline="\n")

        fakebin = tmp / "bin"
        fakebin.mkdir()
        curl_log = tmp / "curl.log"
        _write_exec(fakebin / "uname", f"""#!/usr/bin/env bash
if [ "${{1:-}}" = "-m" ]; then echo "{arch}"; exit 0; fi
exec /usr/bin/uname "$@"
""")
        _write_exec(fakebin / "curl", f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{curl_log}"
exit 7
""")
        _write_exec(fakebin / "wget", f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{curl_log}"
exit 7
""")
        _write_exec(fakebin / "Xvfb", "#!/usr/bin/env bash\nexit 0\n")
        _write_exec(fakebin / "uv", "#!/usr/bin/env bash\nexit 0\n")
        _write_exec(fakebin / "box64", "#!/usr/bin/env bash\nexit 0\n")
        _write_exec(fakebin / "wine64", """#!/usr/bin/env bash
if [ "${1:-}" = "--version" ]; then echo "wine-11.5"; fi
exit 0
""")

        legacy_home = tmp / "data" / "nighty"
        legacy_home.mkdir(parents=True)
        if legacy_wine:
            _make_wine_tree(legacy_home / "wine", launcher="wine64")
        if stale_wine_bin:
            wine_bin_value = f"{legacy_home}/wine/bin/wine64"
        else:
            wine_bin_value = "wine64"
        env_file = repo / ".env"
        env_file.write_text(
            f"NIGHTY_HOME={legacy_home}\n"
            f"WINEPREFIX={legacy_home}/prefix\n"
            f"WINE_BIN={wine_bin_value}\n"
            "NIGHTY_EXE=./Nighty.exe\n"
            "NIGHTY_STUB=./Nighty_stub.exe\n",
            encoding="utf-8", newline="\n",
        )
        env = dict(os.environ)
        env["PATH"] = f"{fakebin}:{os.environ.get('PATH', '/usr/bin:/bin')}"
        proc = subprocess.run(
            [BASH, str(scripts / "install.sh")],
            cwd=repo, env=env, capture_output=True, text=True, timeout=60,
        )
        values = {}
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key] = value
        curls = curl_log.read_text(encoding="utf-8").splitlines() if curl_log.exists() else []
        return proc, values, curls, legacy_home

    def test_container_arm64_uses_complete_baked_wine_without_download(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        marker = base / ".dockerenv"
        marker.write_text("", encoding="utf-8")
        baked = _make_wine_tree(base / "image-wine", launcher="wine")
        proc, values, curls, legacy_home = self._run_installer(
            arch="aarch64", container_marker=marker, baked=baked, legacy_wine=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Nighty.exe not found", proc.stderr)
        self.assertEqual(values["WINE_BIN"], f"{baked}/bin/wine")
        self.assertEqual(values["NIGHTY_HOME"], str(legacy_home))
        self.assertEqual(values["WINEPREFIX"], f"{legacy_home}/prefix")
        self.assertEqual(curls, [], "installer must not download Wine in the image")
        self.assertIn("baked into the container image", proc.stdout)
        self.assertIn("Ignoring WINE_BIN", proc.stdout)
        self.assertIn("Legacy volume Wine", proc.stdout)
        self.assertTrue((legacy_home / "wine" / "bin" / "wine64").is_file())

    def test_container_arm64_incomplete_baked_wine_falls_back_to_existing_volume(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        marker = base / ".dockerenv"
        marker.write_text("", encoding="utf-8")
        baked = _make_wine_tree(base / "image-wine", launcher="wine", icuuc=False)
        proc, values, curls, legacy_home = self._run_installer(
            arch="aarch64", container_marker=marker, baked=baked, legacy_wine=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Nighty.exe not found", proc.stderr)
        self.assertEqual(values["WINE_BIN"], f"{legacy_home}/wine/bin/wine64")
        self.assertEqual(curls, [], "complete legacy Wine should not be re-downloaded")

    def test_bare_metal_arm64_ignores_baked_tree_and_keeps_existing_resolution(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        baked = _make_wine_tree(base / "image-wine", launcher="wine")
        proc, values, curls, legacy_home = self._run_installer(
            arch="aarch64", container_marker=None, baked=baked, legacy_wine=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Nighty.exe not found", proc.stderr)
        self.assertEqual(values["WINE_BIN"], f"{legacy_home}/wine/bin/wine64")
        self.assertEqual(curls, [])
        self.assertNotIn("baked into the container image", proc.stdout)

    def test_bare_metal_x86_uses_distro_wine_not_baked_image_tree(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        baked = _make_wine_tree(base / "image-wine", launcher="wine")
        proc, values, curls, _legacy_home = self._run_installer(
            arch="x86_64", container_marker=None, baked=baked, legacy_wine=False)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Nighty.exe not found", proc.stderr)
        self.assertTrue(values["WINE_BIN"].endswith("/wine64"), values["WINE_BIN"])
        self.assertNotIn(str(baked), values["WINE_BIN"])
        self.assertEqual(curls, [])
        self.assertNotIn("baked into the container image", proc.stdout)


if __name__ == "__main__":
    unittest.main()
