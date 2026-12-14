"""Validate the checked-in systemd unit on the Linux CI runner."""

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_etrader_compose_systemd_unit_is_valid() -> None:
    analyzer = shutil.which("systemd-analyze")
    assert analyzer is not None, "systemd-analyze must be available on the Linux CI runner"
    unit = ROOT / "infra" / "systemd" / "etrader-compose.service"
    result = subprocess.run(
        [analyzer, "verify", str(unit)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
