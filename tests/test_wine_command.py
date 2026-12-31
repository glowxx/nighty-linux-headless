import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
LAUNCHER = ROOT / "scripts" / "wine_command.sh"


@unittest.skipIf(BASH is None or os.name == "nt", "requires a POSIX bash environment")
class WineCommandTests(unittest.TestCase):
    def make_executable(self, path: Path) -> None:
        path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        path.chmod(0o755)

    def run_configure(
        self, arch: str, include_box64: bool = True, include_binfmt: bool = False,
        adjacent: bool = True, on_path: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            bindir = Path(tmp)
            tools = bindir / "tools"
            tools.mkdir()
            for name in ("grep", "sed", "head"):
                (tools / name).symlink_to(shutil.which(name))
            wine = bindir / "wine64"
            self.make_executable(wine)
            if adjacent:
                self.make_executable(bindir / "wineserver")
            if on_path:
                self.make_executable(tools / "wineserver")
            if include_box64:
                self.make_executable(tools / "box64")
            binfmt = bindir / "binfmt"
            binfmt.mkdir()
            if include_binfmt:
                (binfmt / "box64").write_text(
                    f"enabled\ninterpreter {tools / 'box64'}\n", encoding="utf-8"
                )
            command = (
                f'source "{LAUNCHER}"; '
                f'nighty_configure_wine_command "{wine}" "{arch}" || exit $?; '
                "printf '%s\\n' \"${NIGHTY_WINE_COMMAND[*]}\""
            )
            env = {}
            env["PATH"] = str(tools)
            env["NIGHTY_BINFMT_ROOT"] = str(binfmt)
            return subprocess.run(
                [BASH, "-c", command], capture_output=True, text=True, env=env, check=False
            )

    def test_unsupported_cpu_stops_before_writes_or_installation(self):
        for arch in ("armv7l", "i686", "riscv64", "unknown"):
            for name in ("install.sh", "run.sh"):
                with self.subTest(arch=arch, script=name), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    scripts = root / "scripts"
                    scripts.mkdir()
                    for path in (ROOT / "scripts").glob("*.sh"):
                        shutil.copy2(path, scripts)
                    (root / "dirname").symlink_to(shutil.which("dirname"))
                    uname = root / "uname"
                    uname.write_text(f"#!/bin/sh\necho {arch}\n")
                    uname.chmod(0o755)
                    for tool in ("mkdir", "id", "cp", "apt-get", "curl", "bash", "python3"):
                        trap = root / tool
                        trap.write_text('#!/bin/sh\necho "$0" >> "$HOME/attempt"\nexit 1\n')
                        trap.chmod(0o755)
                    result = subprocess.run(
                        [BASH, str(scripts / name), "once"], cwd=root,
                        env={"PATH": tmp, "HOME": tmp}, timeout=5,
                        capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(f"Unsupported CPU architecture: {arch}", result.stderr)
                    self.assertFalse((root / "attempt").exists())
                    self.assertFalse((root / ".env").exists())

    def test_wineserver_location_does_not_decide_launcher_success(self):
        for arch, binfmt in (("x86_64", False), ("amd64", False),
                             ("arm64", False), ("aarch64", True)):
            for adjacent in (True, False):
                for on_path in (True, False):
                    with self.subTest(cpu=arch, adjacent=adjacent, path=on_path):
                        result = self.run_configure(
                            arch, include_binfmt=binfmt, adjacent=adjacent, on_path=on_path
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertEqual("box64 " in result.stdout, arch == "arm64")

    def test_arm_still_requires_box64(self):
        result = self.run_configure("arm64", include_box64=False, adjacent=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Box64 is required", result.stderr)

    def test_amd64_executes_wine_directly(self) -> None:
        result = self.run_configure("x86_64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("box64", result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith("wine64"))

    def test_arm64_executes_wine_through_box64_without_binfmt(self) -> None:
        result = self.run_configure("aarch64")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout.rstrip(), r"box64 .*/wine64$")

    def test_arm64_uses_direct_wine_with_working_box64_binfmt(self) -> None:
        result = self.run_configure("aarch64", include_binfmt=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("box64 ", result.stdout)
        self.assertTrue(result.stdout.rstrip().endswith("wine64"))


if __name__ == "__main__":
    unittest.main()
