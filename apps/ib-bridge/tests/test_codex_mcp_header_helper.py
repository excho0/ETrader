import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HELPER = Path(__file__).resolve().parents[1] / 'scripts' / 'codex_mcp_header_helper.py'
TOKEN = 'read-token-' + 'x' * 40


def run(path):
    return subprocess.run([sys.executable, str(HELPER), str(path)], capture_output=True, text=True, check=False, timeout=2)


def test_private_token_returns_only_authorization_header(tmp_path):
    token = tmp_path / 'token'
    token.write_text(TOKEN + '\n')
    token.chmod(0o600)
    result = run(token)
    assert result.returncode == 0 and not result.stderr
    assert json.loads(result.stdout) == {'Authorization': 'Bearer ' + TOKEN}


@pytest.mark.parametrize('contents', ['', 'short', 'x' * 513, 'x' * 32 + '\nINJECT', 'x' * 32 + ' ', 'é' * 40])
def test_invalid_tokens_fail_without_output(tmp_path, contents):
    token = tmp_path / 'token'
    token.write_text(contents)
    token.chmod(0o600)
    result = run(token)
    assert result.returncode == 2 and not result.stdout
    if contents:
        assert contents not in result.stderr


def test_insecure_file_directory_and_links_are_rejected(tmp_path):
    token = tmp_path / 'token'
    token.write_text(TOKEN)
    token.chmod(0o644)
    assert run(token).returncode == 2
    token.chmod(0o600)
    tmp_path.chmod(0o755)
    assert run(token).returncode == 2
    tmp_path.chmod(0o700)
    link = tmp_path / 'link'
    link.symlink_to(token)
    assert run(link).returncode == 2
    link.unlink()
    os.link(token, link)
    assert run(token).returncode == 2
    fifo = tmp_path / 'fifo'
    os.mkfifo(fifo, 0o600)
    assert run(fifo).returncode == 2


def test_missing_relative_or_directory_paths_fail_closed(tmp_path):
    for path in ('relative', tmp_path, tmp_path / 'missing'):
        result = run(path)
        assert result.returncode == 2 and not result.stdout and TOKEN not in result.stderr


def test_private_directory_symlink_is_rejected(tmp_path):
    target = tmp_path / 'private'
    target.mkdir(mode=0o700)
    token = target / 'token'
    token.write_text(TOKEN)
    token.chmod(0o600)
    alias = tmp_path / 'alias'
    alias.symlink_to(target, target_is_directory=True)
    assert run(alias / 'token').returncode == 2


def test_intermediate_directory_symlink_is_rejected(tmp_path):
    parent = tmp_path / 'parent'
    parent.mkdir(mode=0o700)
    target = parent / 'private'
    target.mkdir(mode=0o700)
    token = target / 'token'
    token.write_text(TOKEN)
    token.chmod(0o600)
    alias = tmp_path / 'alias'
    alias.symlink_to(parent, target_is_directory=True)

    result = run(alias / 'private' / 'token')

    assert result.returncode == 2 and not result.stdout and TOKEN not in result.stderr
