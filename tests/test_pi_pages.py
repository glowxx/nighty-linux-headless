from pathlib import Path
import subprocess
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


class PiPageTests(unittest.TestCase):
    def test_installer_warning_is_advisory_and_pi5_only(self):
        pi = "Raspberry Pi 5 Model B Rev 1.0"
        for name, stop in (("install.sh", 'SUDO=""'), ("docker-install.sh", "install_git()")):
            # Run only the initial checks, before any installation or prompts.
            prefix, marker, _ = (SCRIPTS / name).read_text(encoding="utf-8").partition(stop)
            self.assertTrue(marker)
            for model, size, expected in (
                (pi, "16384", True),
                (pi, "4096", False),
                (pi, "65536", False),
                (pi, None, False),
                ("Raspberry Pi 4 Model B", "16384", False),
                (None, "16384", False),
            ):
                with self.subTest(script=name, model=model, size=size), tempfile.TemporaryDirectory() as tmp:
                    device = Path(tmp) / "model"
                    if model:
                        device.write_bytes(model.encode() + b"\0")
                    probe = '[[ $1 == PAGE_SIZE ]] && echo ' + size if size else "return 127"
                    script = Path(tmp) / name
                    body = prefix.replace("/proc/device-tree/model", str(device))
                    script.write_text(
                        f"uname() {{ echo aarch64; }}\ngetconf() {{ {probe}; }}\n"
                        + body + "\necho continued", encoding="utf-8",
                    )
                    result = subprocess.run(
                        ["bash", str(script)],
                        capture_output=True, text=True, check=True,
                    )
                    self.assertIn("continued", result.stdout)
                    self.assertEqual(result.stderr, "")
                    self.assertEqual(result.stdout.count("kernel8.img"), int(expected))
