import pytest

from scripts.paper_image_canary import run_canary

IMAGE = "ghcr.io/excho0/etrader/ib-bridge@sha256:" + "a" * 64
REV = "b" * 40


def test_private_prompt_requires_terminal(monkeypatch, capsys):
    import sys
    from scripts import paper_image_canary

    monkeypatch.setattr(sys, 'argv', ['canary', '--image', IMAGE, '--revision', REV,
        '--network', 'etrader_net', '--client-id', '1', '--observer-id', '2', '--confirm-account'])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: False)
    monkeypatch.setattr(paper_image_canary.getpass, 'getpass', lambda *_: pytest.fail('unexpected prompt'))
    assert paper_image_canary.main() == 1
    assert 'unavailable' in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ("latest", REV, "etrader_net", 1, 2),
    (IMAGE, "short", "etrader_net", 1, 2),
    (IMAGE, REV, "etrader_net", 1, 1),
    (IMAGE, REV, "etrader_net", 0, 2),
])
def test_rejects_invalid_canary_inputs(args):
    with pytest.raises(ValueError):
        run_canary(*args)


def test_canary_cleans_up_on_mismatched_revision(monkeypatch):
    import subprocess
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "exec":
            return subprocess.CompletedProcess(cmd, 0, '{"health":{"connected":true,"connected_mode":"paper","build_revision":"wrong"},"account_count":1}')
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="revision"):
        run_canary(IMAGE, REV, "etrader_net", 1, 2)
    assert calls[-1][1:3] == ["rm", "-f"]
    cmd = calls[0]
    assert "--read-only" in cmd and "-p" not in cmd
    assert "IB_READ_ONLY=true" in cmd and "ALLOW_LIVE_ORDERS=false" in cmd
    assert "ALLOW_PAPER_ORDERS=false" in cmd


def test_requires_valid_independent_account():
    with pytest.raises(ValueError, match="Paper account"):
        run_canary(IMAGE, REV, "etrader_net", 1, 2, expected_account="invalid")


def test_account_mismatch_fails_without_disclosure(monkeypatch):
    import subprocess
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "exec":
            assert kwargs.get("env") is None
            return subprocess.CompletedProcess(cmd, 0, '{"health":{"connected":true,"connected_mode":"paper","build_revision":"' + REV + '"},"account_count":1,"_managed_accounts":["DU999999"]}')
        if cmd[1] == "run":
            assert "EXPECTED_PAPER_ACCOUNT" not in kwargs["env"]
            assert "DU123456" not in str(cmd)
            assert "DU123456" not in str(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="did not match"):
        run_canary(IMAGE, REV, "etrader_net", 1, 2, expected_account="DU123456")
    assert calls[-1][1:3] == ["rm", "-f"]


def test_cleanup_after_docker_start_timeout(monkeypatch):
    import subprocess
    calls = []
    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, 120)
        return subprocess.CompletedProcess(cmd, 0)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        run_canary(IMAGE, REV, "etrader_net", 1, 2)
    name = calls[0][calls[0].index("--name") + 1]
    assert calls[-1] == ["docker", "rm", "-f", name]
