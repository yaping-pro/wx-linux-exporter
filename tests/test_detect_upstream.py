#!/usr/bin/env python3
"""Unit tests for .github/scripts/detect-upstream.sh."""
from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / ".github" / "scripts" / "detect-upstream.sh"


def _write_fake_dpkg_deb(bin_dir: Path) -> None:
    dpkg = bin_dir / "dpkg-deb"
    dpkg.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "if [[ \"$1\" == \"--info\" ]]; then\n"
        "  grep -q '^Version=' \"$2\"\n"
        "elif [[ \"$1\" == \"-f\" && \"$3\" == \"Version\" ]]; then\n"
        "  awk -F= '/^Version=/{print $2}' \"$2\"\n"
        "else\n"
        "  exit 2\n"
        "fi\n",
        encoding="utf-8",
    )
    dpkg.chmod(dpkg.stat().st_mode | stat.S_IXUSR)


class DetectUpstreamTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        _write_fake_dpkg_deb(self.bin_dir)

        self.amd64_deb = self.tmp / "amd64.deb"
        self.arm64_deb = self.tmp / "arm64.deb"
        self.amd64_deb.write_text("Version=4.1.14.1\n", encoding="utf-8")
        self.arm64_deb.write_text("Version=4.1.14.1\n", encoding="utf-8")

        self.state_file = self.tmp / "upstream.env"
        self.github_output = self.tmp / "github_output"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_detect(self) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env['PATH']}"
        env["STATE_FILE"] = str(self.state_file)
        env["WECHAT_AMD64_URL"] = str(self.amd64_deb)
        env["WECHAT_ARM64_URL"] = str(self.arm64_deb)
        env["GITHUB_OUTPUT"] = str(self.github_output)
        return subprocess.run(
            ["bash", str(SCRIPT)],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )

    def test_detects_change_and_no_change(self) -> None:
        # First run initializes state file and reports changed=true
        self._run_detect()
        state = self.state_file.read_text(encoding="utf-8")
        amd64_sha = hashlib.sha256(self.amd64_deb.read_bytes()).hexdigest()
        self.assertIn('WECHAT_AMD64_VERSION="4.1.14.1"', state)
        self.assertIn('WECHAT_ARM64_VERSION="4.1.14.1"', state)
        self.assertIn(f'WECHAT_AMD64_SHA256="{amd64_sha}"', state)
        self.assertIn("changed=true", self.github_output.read_text(encoding="utf-8"))

        # Second run with identical packages reports changed=false
        self.github_output.write_text("", encoding="utf-8")
        self._run_detect()
        self.assertIn("changed=false", self.github_output.read_text(encoding="utf-8"))

        # Third run after version bump reports changed=true
        self.amd64_deb.write_text("Version=4.1.15.0\n", encoding="utf-8")
        self.github_output.write_text("", encoding="utf-8")
        self._run_detect()
        self.assertIn("changed=true", self.github_output.read_text(encoding="utf-8"))
        self.assertIn(
            'WECHAT_AMD64_VERSION="4.1.15.0"',
            self.state_file.read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
