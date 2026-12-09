import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.token_policy import is_plausible_production_bearer
from scripts.bootstrap_production_env import BootstrapError, bootstrap_production_env


ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = ROOT / ".env.production.example"


def test_bootstrap_generates_distinct_private_tokens_without_overwriting(tmp_path):
    output = bootstrap_production_env(str(TEMPLATE), str(tmp_path / "production.env"))
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    values = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
    agent = values["AUTH_AGENT_TOKEN"]
    execute = values["AUTH_EXECUTE_TOKEN"]
    assert agent != execute
    assert is_plausible_production_bearer(agent)
    assert is_plausible_production_bearer(execute)
    assert "replace-with-" not in output.read_text()
    original = output.read_text()
    with pytest.raises(BootstrapError, match="already exists"):
        bootstrap_production_env(str(TEMPLATE), str(output))
    assert output.read_text() == original


def test_bootstrap_rejects_template_with_existing_credentials(tmp_path):
    template = tmp_path / "template.env"
    template.write_text(TEMPLATE.read_text().replace(
        "AUTH_AGENT_TOKEN=replace-with-a-unique-random-read-token",
        "AUTH_AGENT_TOKEN=existing-secret-that-must-not-be-overwritten",
    ))
    output = tmp_path / "production.env"
    with pytest.raises(BootstrapError, match="untouched token placeholder"):
        bootstrap_production_env(str(template), str(output))
    assert not output.exists()


def test_bootstrap_refuses_symlink_destination(tmp_path):
    target = tmp_path / "existing.env"
    target.write_text("do not replace")
    link = tmp_path / "production.env"
    link.symlink_to(target)
    with pytest.raises(BootstrapError, match="already exists"):
        bootstrap_production_env(str(TEMPLATE), str(link))
    assert target.read_text() == "do not replace"


def test_bootstrap_refuses_group_or_other_writable_output_directory(tmp_path):
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    private.chmod(0o777)
    try:
        with pytest.raises(BootstrapError, match="owned by the current user"):
            bootstrap_production_env(str(TEMPLATE), str(private / "production.env"))
        assert not (private / "production.env").exists()
    finally:
        private.chmod(0o700)


def test_cli_does_not_print_generated_tokens(tmp_path):
    output = tmp_path / "production.env"
    result = subprocess.run(
        [sys.executable, str(ROOT / "apps/ib-bridge/scripts/bootstrap_production_env.py"),
         "--template", str(TEMPLATE), "--output", str(output)],
        check=True, capture_output=True, text=True,
    )
    content = output.read_text()
    for key in ("AUTH_AGENT_TOKEN", "AUTH_EXECUTE_TOKEN"):
        token = content.split(f"{key}=", 1)[1].splitlines()[0]
        assert token not in result.stdout
        assert token not in result.stderr
    assert "Tokens were not printed" in result.stdout
