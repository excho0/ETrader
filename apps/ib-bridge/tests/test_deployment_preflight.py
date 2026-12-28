import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
import stat
from types import SimpleNamespace

import pytest

from scripts import deployment_preflight
from scripts.deployment_preflight import (_DATA_COPY_CHECK, _active_data_mount, _candidate_findings, _inspect,
                                          _inspect_candidate, assess as _assess)


AGENT_SECRET = "agent-private-token-0123456789abcdef"
EXEC_SECRET = "execute-private-token-0123456789abcd"
EXPECTED_REVISION = "a" * 40


def assess(bridge, broker, expected_revision=EXPECTED_REVISION, expected_backend=None):
    return _assess(bridge, broker, expected_revision, expected_backend=expected_backend)


def container(environment=None, host="127.0.0.1", mode="bridge"):
    env = {
        "AUTH_ENABLED": "true", "MCP_HTTP_LOCALHOST_AUTH_BYPASS": "false", "MCP_STDIO_AUTH_BYPASS": "false",
        "ALLOW_LIVE_ORDERS": "false", "ALLOW_PAPER_ORDERS": "false", "ENABLE_PAPER_MARGIN_PREVIEW": "false", "IB_READ_ONLY": "true", "ENV": "prod",
        "IB_TARGET_MODE": "paper", "IB_BROKER_BACKEND": "tws", "IB_CLIENT_ID": "11",
        "IB_EXECUTION_OBSERVER_CLIENT_ID": "12", "IB_PAPER_ACCOUNT": "DU123456",
        "AUTH_AGENT_TOKEN": AGENT_SECRET, "AUTH_EXECUTE_TOKEN": EXEC_SECRET,
        "RISK_ALLOW_ORDERS_WITHOUT_QUOTE": "false",
        "RISK_BLOCK_DELAYED_MARKET_ORDERS": "true",
        "RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD": "true",
        "RISK_LIVE_REQUIRE_APPROVAL": "true",
        "READ_ONLY_API": "yes",
    }
    env.update(environment or {})
    return {"Config": {"Image": "ghcr.io/gnzsnz/tws-rdesktop:stable",
                        "Env": [f"{key}={value}" for key, value in env.items()]},
            "State": {"Status": "running", "Running": True},
            "RestartCount": 0,
            "HostConfig": {
                "NetworkMode": mode,
                "LogConfig": {
                    "Type": "local",
                    "Config": {"max-size": "10m", "max-file": "5", "compress": "true"},
                },
            },
            "NetworkSettings": {"Ports": {"8040/tcp": [{"HostIp": host, "HostPort": "8040"}]}},
            "_ImageRevision": EXPECTED_REVISION}


def test_safe_explicit_configuration_and_no_credential_leak():
    result = assess(container(), container(host="::1"))
    assert result["blocker_count"] == 0
    serialized = json.dumps(result)
    assert AGENT_SECRET not in serialized and EXEC_SECRET not in serialized
    assert "does not verify" in result["notice"]
    assert "TWS/Gateway UI" in result["notice"]


@pytest.mark.parametrize(
    ("observer_id", "expected_code"),
    [("", "observer_client_id_unknown"), ("0", "observer_client_id_unknown"),
     ("11", "observer_client_id_collision"), ("not-a-number", "observer_client_id_unknown"),
     ("2147483648", "observer_client_id_unknown")],
)
def test_execution_observer_client_id_must_be_positive_and_distinct(observer_id, expected_code):
    result = assess(container({"IB_EXECUTION_OBSERVER_CLIENT_ID": observer_id}), container(host="::1"))
    assert expected_code in {item["code"] for item in result["findings"]}


@pytest.mark.parametrize(
    ("image", "environment", "expected"),
    [
        ("ghcr.io/gnzsnz/tws-rdesktop:stable", {"READ_ONLY_API": "no"}, "broker_api_read_only_unsafe"),
        ("ghcr.io/gnzsnz/tws-rdesktop:stable", {}, "broker_api_read_only_unknown"),
        ("ghcr.io/gnzsnz/tws-rdesktop:stable", {"TWS_READ_ONLY_API": "yes"}, "broker_api_read_only_unknown"),
        ("ghcr.io/gnzsnz/ib-gateway:latest", {"TWS_READ_ONLY_API": "false"}, "broker_api_read_only_unsafe"),
        ("ghcr.io/gnzsnz/ib-gateway:latest", {}, "broker_api_read_only_unknown"),
        ("unknown/broker:latest", {"READ_ONLY_API": "yes"}, "broker_api_read_only_unknown"),
    ],
)
def test_broker_api_read_only_is_selected_by_image_and_fails_closed(image, environment, expected):
    broker = container()
    broker["Config"]["Env"] = [
        item for item in broker["Config"]["Env"]
        if not item.startswith(("READ_ONLY_API=", "TWS_READ_ONLY_API="))
    ]
    broker["Config"]["Env"].extend(f"{key}={value}" for key, value in environment.items())
    broker["Config"]["Image"] = image
    result = assess(container(), broker)
    assert expected in {item["code"] for item in result["findings"]}


def test_broker_read_only_case_shadowing_is_ambiguous():
    broker = container()
    broker["Config"]["Env"].append("read_only_api=no")
    result = assess(container(), broker)
    assert "broker_environment_ambiguous" in {item["code"] for item in result["findings"]}


def test_missing_docker_log_policy_fails_closed_for_both_containers():
    bridge, broker = container(), container()
    del bridge["HostConfig"]["LogConfig"]
    del broker["HostConfig"]["LogConfig"]
    codes = {finding["code"] for finding in assess(bridge, broker)["findings"]}
    assert {"bridge_logging_unknown", "broker_logging_unknown"} <= codes


@pytest.mark.parametrize(
    ("log_config", "expected"),
    [
        ({"Type": "journald", "Config": {}}, "bridge_logging_driver_unsafe"),
        ({"Type": "local", "Config": {"max-file": "5", "compress": "true"}},
         "bridge_logging_bounds_unsafe"),
        ({"Type": "local", "Config": {"max-size": "10m", "max-file": "0", "compress": "true"}},
         "bridge_logging_bounds_unsafe"),
        ({"Type": "local", "Config": {"max-size": "10m", "max-file": "5", "compress": "false"}},
         "bridge_logging_bounds_unsafe"),
        ({"Type": "local", "Config": None}, "bridge_logging_bounds_unknown"),
    ],
)
def test_unbounded_or_unapproved_docker_logging_is_a_blocker(log_config, expected):
    bridge = container()
    bridge["HostConfig"]["LogConfig"] = log_config
    result = assess(bridge, container())
    assert expected in {finding["code"] for finding in result["findings"]}
    assert result["blocker_count"] > 0


@pytest.mark.parametrize(
    ("image_revision", "expected_revision", "code"),
    [(None, EXPECTED_REVISION, "bridge_image_revision_unknown"),
     ("b" * 40, EXPECTED_REVISION, "bridge_image_revision_mismatch"),
     (EXPECTED_REVISION, "not-a-commit", "expected_revision_invalid")],
)
def test_image_revision_must_match_approved_source(image_revision, expected_revision, code):
    bridge = container()
    bridge["_ImageRevision"] = image_revision
    result = _assess(bridge, container(), expected_revision)
    assert code in {item["code"] for item in result["findings"]}
    assert result["blocker_count"] > 0


def test_wildcard_ipv4_ipv6_and_auth_bypasses_are_blockers():
    bridge = container({"AUTH_ENABLED": "false", "MCP_HTTP_LOCALHOST_AUTH_BYPASS": "true",
                        "MCP_STDIO_AUTH_BYPASS": "true", "ALLOW_LIVE_ORDERS": "true", "ENABLE_PAPER_MARGIN_PREVIEW": "true",
                        "RISK_ALLOW_ORDERS_WITHOUT_QUOTE": "true"}, host="0.0.0.0")
    result = assess(bridge, container(host="::"))
    codes = {item["code"] for item in result["findings"]}
    assert {"bridge_port_exposed", "broker_port_exposed", "auth_unsafe", "mcp_http_bypass_unsafe",
            "mcp_stdio_bypass_unsafe", "live_orders_unsafe", "paper_margin_preview_unsafe",
            "orders_without_quote_unsafe"} <= codes
    assert AGENT_SECRET not in json.dumps(result)


def test_missing_explicit_settings_and_missing_broker_are_not_reported_safe():
    bridge = container()
    bridge["Config"]["Env"] = []
    result = assess(bridge, None)
    codes = {item["code"] for item in result["findings"]}
    assert {"auth_unknown", "mcp_http_bypass_unknown", "mcp_stdio_bypass_unknown", "live_orders_unknown",
            "tokens_invalid", "environment_not_prod", "target_not_explicit", "broker_not_inspected",
            "paper_margin_preview_unknown", "orders_without_quote_unknown", "client_id_unknown"} <= codes
    assert result["blocker_count"] > 0


def test_host_network_and_stopped_or_unhealthy_containers_are_blocked():
    bridge = container(mode="host")
    bridge["State"] = {"Running": False, "Health": {"Status": "unhealthy"}}
    codes = {item["code"] for item in assess(bridge, container())["findings"]}
    assert {"bridge_host_network", "bridge_not_running", "bridge_unhealthy"} <= codes


def test_restart_loop_is_reported_even_when_running_flag_is_false():
    bridge = container()
    bridge["State"].update({"Status": "restarting", "Running": False})
    codes = {item["code"] for item in assess(bridge, container())["findings"]}
    assert "bridge_restarting" in codes
    assert "bridge_not_running" not in codes


def test_recently_restarted_running_container_is_not_treated_as_stable():
    bridge = container()
    bridge["RestartCount"] = 2
    bridge["State"]["StartedAt"] = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    codes = {item["code"] for item in assess(bridge, container())["findings"]}
    assert "bridge_restarting" in codes


def test_container_that_stayed_up_after_prior_restart_is_stable():
    bridge = container()
    bridge["RestartCount"] = 2
    bridge["State"]["StartedAt"] = (datetime.now(timezone.utc) - timedelta(seconds=180)).isoformat()
    codes = {item["code"] for item in assess(bridge, container())["findings"]}
    assert "bridge_restarting" not in codes


def test_running_container_without_restart_metadata_is_not_reported_safe():
    bridge = container()
    del bridge["RestartCount"]
    codes = {item["code"] for item in assess(bridge, container())["findings"]}
    assert "bridge_restart_state_unknown" in codes


@pytest.mark.parametrize("mounts", [None, [],
    [{"Type": "volume", "Source": "bridge-data", "Destination": "/data/ib-bridge"}],
    [{"Type": "bind", "Source": "/srv/a", "Destination": "/data/ib-bridge"},
     {"Type": "bind", "Source": "/srv/b", "Destination": "/data/ib-bridge"}],
])
def test_active_data_mount_must_be_a_unique_bind(mounts):
    assert _active_data_mount({"Mounts": mounts}) is None


def test_active_data_mount_resolves_without_exposing_it_in_findings():
    mount = "/srv/private-bridge-data"
    assert _active_data_mount({"Mounts": [
        {"Type": "bind", "Source": mount, "Destination": "/data/ib-bridge"}
    ]}) == mount


def test_candidate_identity_is_checked_against_active_mount_too(monkeypatch):
    calls = []
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))

    def run(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0 if len(calls) == 1 else 1)

    monkeypatch.setattr(subprocess, "run", run)
    findings = _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, "/srv/staged-data", EXPECTED_REVISION,
        active_data_dir="/srv/active-data")
    codes = {item["code"] for item in findings}
    assert "active_data_mount_access_unsafe" in codes
    assert len(calls) == 2
    assert "type=bind,source=/srv/staged-data,target=/candidate" in calls[0]
    assert "type=bind,source=/srv/active-data,target=/candidate" in calls[1]
    assert "/srv/active-data" not in json.dumps(findings)


def test_migration_copy_is_verified_read_only_and_skips_candidate_access_to_source(tmp_path, monkeypatch):
    source = tmp_path / "active"
    target = tmp_path / "candidate"
    (source / "state").mkdir(parents=True)
    (target / "state").mkdir(parents=True)
    (source / "state" / "ledger.sqlite3").write_bytes(b"consistent database copy")
    (target / "state" / "ledger.sqlite3").write_bytes(b"consistent database copy")
    calls = []
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    findings = _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, str(target), EXPECTED_REVISION,
        active_data_dir=str(source), migration_source_dir=str(source), bridge_stopped=True)
    codes = {item["code"] for item in findings}
    assert "data_migration_copy_verified" in codes
    assert "active_data_mount_access_unsafe" not in codes
    assert len(calls) == 2
    copy_args = calls[1][0]
    assert "--read-only" in copy_args and "--network" in copy_args and "none" in copy_args
    assert "--user" in copy_args and copy_args[copy_args.index("--user") + 1] == "0:0"
    assert any("source=" + str(source) + ",target=/source,readonly" in item for item in copy_args)
    assert any("source=" + str(target) + ",target=/candidate,readonly" in item for item in copy_args)
    assert str(source) not in json.dumps(findings) and str(target) not in json.dumps(findings)


def test_migration_copy_requires_a_stopped_bridge_and_active_source(tmp_path, monkeypatch):
    source = tmp_path / "active"
    target = tmp_path / "candidate"
    source.mkdir()
    target.mkdir()
    calls = []
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0))

    findings = _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, str(target), EXPECTED_REVISION,
        active_data_dir=str(source), migration_source_dir=str(source), bridge_stopped=False)
    assert "data_migration_source_running" in {item["code"] for item in findings}
    assert len(calls) == 2

    findings = _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, str(target), EXPECTED_REVISION,
        active_data_dir=str(source), migration_source_dir=str(tmp_path / "other"), bridge_stopped=True)
    assert "data_migration_source_not_active" in {item["code"] for item in findings}


@pytest.mark.parametrize("different", [False, True])
def test_data_copy_comparator_checks_full_tree_without_printing_contents(tmp_path, different):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "private.sqlite3").write_bytes(b"sensitive source bytes")
    (target / "private.sqlite3").write_bytes(b"changed bytes" if different else b"sensitive source bytes")
    env = os.environ | {"ETRADER_SOURCE_DIR": str(source), "ETRADER_CANDIDATE_DIR": str(target)}
    result = subprocess.run([sys.executable, "-c", _DATA_COPY_CHECK], capture_output=True, text=True, env=env)
    assert (result.returncode != 0) is different
    assert "sensitive source bytes" not in result.stdout + result.stderr


def test_docker_errors_never_include_raw_output(monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "docker", output=AGENT_SECRET, stderr=EXEC_SECRET)
    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(RuntimeError) as result:
        _inspect("bridge")
    assert AGENT_SECRET not in str(result.value) and EXEC_SECRET not in str(result.value)


def test_inspect_reads_only_the_bridge_image_revision_label(monkeypatch):
    calls = []

    def inspect(args, **kwargs):
        calls.append(args)
        if args[1] == "inspect":
            return SimpleNamespace(stdout=json.dumps([{"Image": "sha256:" + "1" * 64}]))
        return SimpleNamespace(stdout=json.dumps({"org.opencontainers.image.revision": EXPECTED_REVISION}))

    monkeypatch.setattr(subprocess, "run", inspect)
    result = _inspect("bridge")
    assert result["_ImageRevision"] == EXPECTED_REVISION
    assert len(calls) == 2 and calls[1][2] == "inspect"


def test_candidate_image_inspection_reads_only_user_and_revision(monkeypatch):
    calls = []

    def inspect(args, **kwargs):
        calls.append(args)
        value = '"10001:10001"' if "Config.User" in args[4] else f'"{EXPECTED_REVISION}"'
        return SimpleNamespace(stdout=value)

    monkeypatch.setattr(subprocess, "run", inspect)
    user, revision = _inspect_candidate("example/bridge@sha256:" + "1" * 64)
    assert (user, revision) == ("10001:10001", EXPECTED_REVISION)
    assert len(calls) == 2
    assert all("Config.Env" not in " ".join(args) for args in calls)


@pytest.mark.parametrize(
    ("image_user", "expected_code"),
    [(None, "candidate_image_user_unsafe"), ("root", "candidate_image_user_unsafe"),
     ("0:0", "candidate_image_user_unsafe"), ("10001:10001", None)],
)
def test_candidate_user_must_be_explicit_numeric_non_root(image_user, expected_code, monkeypatch):
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: (image_user, EXPECTED_REVISION))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    codes = {item["code"] for item in _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, "/srv/etrader/ib-bridge", EXPECTED_REVISION)}
    if expected_code:
        assert expected_code in codes
    else:
        assert not codes


@pytest.mark.parametrize(
    ("returncode", "expected_code"),
    [(0, None), (1, "candidate_data_dir_access_unsafe")],
)
def test_candidate_data_directory_is_checked_without_writing(returncode, expected_code, monkeypatch):
    calls = []
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))

    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(returncode=returncode)

    monkeypatch.setattr(subprocess, "run", run)
    codes = {item["code"] for item in _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, "/srv/etrader/ib-bridge", EXPECTED_REVISION)}
    if expected_code:
        assert expected_code in codes
    else:
        assert not codes
    args, kwargs = calls[0]
    assert args[0:4] == ["docker", "run", "--rm", "--network"]
    assert args[4] == "none" and "--read-only" in args and "--user" in args
    assert "--mount" in args and args[-1].startswith("import os, stat, sys")
    assert "os.scandir(path)" in args[-1] and "os.access(path" in args[-1]
    assert "open(" not in args[-1]
    assert kwargs["timeout"] == 30


@pytest.mark.parametrize(
    ("probe_output", "expected_message"),
    [
        ("ETRADER_DATA_ACCESS:root_access",
         "Candidate UID/GID cannot access the data-directory root; make the mount root traversable by the service identity."),
        ("ETRADER_DATA_ACCESS:entry_access",
         "Candidate UID/GID cannot read and write every regular file and directory under the data mount."),
    ],
)
def test_candidate_access_diagnostic_identifies_root_or_contents_without_paths(probe_output, expected_message, monkeypatch):
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))
    monkeypatch.setattr(subprocess, "run",
                        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout=probe_output))

    findings = _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, "/srv/private-data", EXPECTED_REVISION)

    assert findings == [{
        "severity": "blocker",
        "code": "candidate_data_dir_access_unsafe",
        "message": expected_message,
    }]
    assert "/srv/private-data" not in str(findings)


def test_missing_candidate_data_directory_is_identified_without_echoing_path(monkeypatch):
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))
    missing_path = "/srv/private-data/bridge"
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=125, stdout="", stderr=f"invalid mount config: bind source path does not exist: {missing_path}"))

    findings = _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, missing_path, EXPECTED_REVISION)

    assert findings == [{
        "severity": "blocker",
        "code": "candidate_data_dir_access_missing",
        "message": "Configured data directory does not exist on the Docker host.",
    }]
    assert missing_path not in str(findings)


def test_candidate_image_must_be_digest_pinned_and_data_path_absolute(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("candidate image should not be inspected")

    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate", unexpected)
    codes = {item["code"] for item in _candidate_findings("example/bridge:latest", "/srv/data", EXPECTED_REVISION)}
    assert codes == {"candidate_image_not_pinned"}

    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", EXPECTED_REVISION))
    codes = {item["code"] for item in _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, "relative/data", EXPECTED_REVISION)}
    assert "candidate_data_dir_unknown" in codes


@pytest.mark.parametrize(
    ("revision", "expected_code"),
    [(None, "candidate_image_revision_unknown"),
     ("b" * 40, "candidate_image_revision_mismatch")],
)
def test_unapproved_candidate_is_never_started(revision, expected_code, monkeypatch):
    monkeypatch.setattr("scripts.deployment_preflight._inspect_candidate",
                        lambda _image: ("10001:10001", revision))

    def unexpected(*_args, **_kwargs):
        raise AssertionError("unapproved candidate must not be run")

    monkeypatch.setattr(subprocess, "run", unexpected)
    codes = {item["code"] for item in _candidate_findings(
        "example/bridge@sha256:" + "1" * 64, "/srv/etrader/ib-bridge", EXPECTED_REVISION)}
    assert expected_code in codes


@pytest.mark.parametrize("target", ["bridge", "broker"])
def test_shared_container_network_is_not_mistaken_for_unpublished_ports(target):
    bridge, broker = container(), container()
    shared = bridge if target == "bridge" else broker
    shared["HostConfig"]["NetworkMode"] = "container:another-container"
    shared["NetworkSettings"]["Ports"] = {}
    result = assess(bridge, broker)
    assert f"{target}_shared_network" in {item["code"] for item in result["findings"]}
    assert "another-container" not in json.dumps(result)


def test_invalid_network_mode_is_unknown():
    bridge = container()
    bridge["HostConfig"]["NetworkMode"] = 1
    assert "bridge_network_unknown" in {item["code"] for item in assess(bridge, container())["findings"]}


@pytest.mark.parametrize(('value', 'expected'), [('true', 'paper_margin_preview_unsafe'), ('invalid', 'paper_margin_preview_unknown')])
def test_preview_must_be_explicitly_disabled(value, expected):
    result = assess(container({'ENABLE_PAPER_MARGIN_PREVIEW': value}), container())
    assert expected in {item['code'] for item in result['findings']}
    assert result['blocker_count'] > 0

def test_case_insensitive_shadowing_cannot_pass_preflight(monkeypatch):
    from app.core.config import Settings

    bridge = container()
    bridge["Config"]["Env"] += ["env=dev", "auth_enabled=false"]
    # Reproduce the effective settings resolution rather than assuming how case variants are handled.
    for entry in bridge["Config"]["Env"]:
        key, _, value = entry.partition("=")
        monkeypatch.setenv(key, value)
    runtime = Settings(_env_file=None)
    assert runtime.env == "dev" and not runtime.auth_enabled
    result = assess(bridge, container())
    assert result["blocker_count"] > 0
    assert "environment_ambiguous" in {item["code"] for item in result["findings"]}
    assert AGENT_SECRET not in json.dumps(result) and EXEC_SECRET not in json.dumps(result)


@pytest.mark.parametrize(
    "extra",
    [
        ["AUTH_ENABLED=true"],
        ["auth_enabled=true"],
        ["ENV=prod"],
        ["env=prod"],
        ["AUTH_AGENT_TOKEN=" + AGENT_SECRET],
        ["auth_agent_token=" + AGENT_SECRET],
        [None],
        ["NO_EQUALS"],
        ["=missing_key"],
        ["INVALID=bad\x00value"],
    ],
)
def test_duplicate_case_variant_or_malformed_environment_fails_closed_without_values(extra):
    bridge = container()
    bridge["Config"]["Env"] += extra
    result = assess(bridge, container())
    assert "environment_ambiguous" in {item["code"] for item in result["findings"]}
    assert result["blocker_count"] > 0
    assert AGENT_SECRET not in json.dumps(result) and EXEC_SECRET not in json.dumps(result)


def test_unrelated_case_variant_does_not_make_security_configuration_ambiguous():
    bridge = container()
    bridge["Config"]["Env"] += ["EXAMPLE=one", "example=two"]
    assert "environment_ambiguous" not in {
        item["code"] for item in assess(bridge, container())["findings"]
    }


@pytest.mark.parametrize("env", [None, {}, "not-a-list"])
def test_invalid_container_environment_is_blocked(env):
    bridge = container()
    bridge["Config"]["Env"] = env
    result = assess(bridge, container())
    assert "environment_ambiguous" in {item["code"] for item in result["findings"]}
    assert result["blocker_count"] > 0


@pytest.mark.parametrize(
    ("key", "value", "code"),
    [
        ("ENV", "PROD", "environment_not_prod"),
        ("IB_TARGET_MODE", "PAPER", "target_not_explicit"),
        ("IB_TARGET_MODE", "LIVE", "target_not_explicit"),
        ("IB_BROKER_BACKEND", "auto", "broker_backend_unknown"),
        ("IB_BROKER_BACKEND", "invalid", "broker_backend_unknown"),
        ("IB_CLIENT_ID", "0", "client_id_unknown"),
        ("IB_CLIENT_ID", "not-numeric", "client_id_unknown"),
        ("IB_EXECUTION_OBSERVER_CLIENT_ID", "0", "observer_client_id_unknown"),
        ("IB_EXECUTION_OBSERVER_CLIENT_ID", "not-numeric", "observer_client_id_unknown"),
        ("IB_PAPER_ACCOUNT", "", "paper_account_unknown"),
        ("IB_PAPER_ACCOUNT", "replace-with-your-paper-account-id", "paper_account_unknown"),
        ("IB_PAPER_ACCOUNT", "DU 123456", "paper_account_unknown"),
    ],
)
def test_preflight_rejects_values_runtime_literals_do_not_accept(key, value, code):
    result = assess(container({key: value}), container())
    assert code in {item["code"] for item in result["findings"]}
    assert result["blocker_count"] > 0


def test_preflight_rejects_observer_client_id_collision():
    result = assess(container({"IB_EXECUTION_OBSERVER_CLIENT_ID": "11"}), container())
    assert "observer_client_id_collision" in {item["code"] for item in result["findings"]}


def test_live_readonly_preflight_does_not_require_a_paper_account():
    result = assess(container({"IB_TARGET_MODE": "live", "IB_PAPER_ACCOUNT": ""}), container())
    assert "paper_account_unknown" not in {item["code"] for item in result["findings"]}


def test_uppercase_literal_values_do_not_match_runtime_settings():
    from pydantic import ValidationError
    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, env="PROD")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, env="test", ib_target_mode="PAPER")


@pytest.mark.parametrize(
    ("key", "value", "code"),
    [
        ("AUTH_ENABLED", " true ", "auth_unknown"),
        ("MCP_STDIO_AUTH_BYPASS", " false ", "mcp_stdio_bypass_unknown"),
        ("ALLOW_LIVE_ORDERS", " false ", "live_orders_unknown"),
    ],
)
def test_whitespace_padded_booleans_are_not_mistaken_for_effective_values(key, value, code):
    result = assess(container({key: value}), container())
    assert code in {item["code"] for item in result["findings"]}
    assert result["blocker_count"] > 0


@pytest.mark.parametrize(('key', 'value', 'expected'), [
    ('IB_READ_ONLY', 'false', 'broker_read_only_unsafe'),
    ('IB_READ_ONLY', 'invalid', 'broker_read_only_unknown'),
    ('IB_READ_ONLY', ' true ', 'broker_read_only_unknown'),
    ('ALLOW_PAPER_ORDERS', 'true', 'broker_read_only_unsafe'),
    ('ALLOW_PAPER_ORDERS', 'invalid', 'paper_orders_unknown'),
    ('ALLOW_PAPER_ORDERS', ' false ', 'paper_orders_unknown'),
])
def test_preflight_requires_explicit_safe_paper_settings(key, value, expected):
    result = assess(container({key: value}), container())
    assert expected in {finding['code'] for finding in result['findings'] if finding['severity'] == 'blocker'}
    assert result['blocker_count'] > 0
    assert AGENT_SECRET not in json.dumps(result) and EXEC_SECRET not in json.dumps(result)


def test_preflight_accepts_coherent_paper_execution_and_rejects_live_target():
    bridge = container({'IB_READ_ONLY': 'false', 'ALLOW_PAPER_ORDERS': 'true'})
    broker = container({'READ_ONLY_API': 'no'}, mode='bridge')
    assert 'broker_api_read_only_unsafe' not in {item['code'] for item in assess(bridge, broker)['findings']}
    bridge['Config']['Env'] = [
        item.replace('IB_TARGET_MODE=paper', 'IB_TARGET_MODE=live')
        for item in bridge['Config']['Env']
    ]
    assert 'paper_orders_target_unsafe' in {
        item['code'] for item in assess(bridge, broker)['findings']
    }


@pytest.mark.parametrize(('key', 'expected'), [
    ('IB_READ_ONLY', 'broker_read_only_unknown'),
    ('ALLOW_PAPER_ORDERS', 'paper_orders_unknown'),
    ('IB_BROKER_BACKEND', 'broker_backend_unknown'),
])
def test_missing_paper_safety_setting_is_a_blocker(key, expected):
    bridge = container()
    bridge['Config']['Env'] = [item for item in bridge['Config']['Env'] if not item.startswith(key + '=')]
    result = assess(bridge, container())
    assert expected in {finding['code'] for finding in result['findings'] if finding['severity'] == 'blocker'}
    assert result['blocker_count'] > 0


@pytest.mark.parametrize(('key', 'value', 'expected'), [
    ('RISK_BLOCK_DELAYED_MARKET_ORDERS', 'false', 'delayed_market_orders_unsafe'),
    ('RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD', 'false', 'wide_spread_limit_unsafe'),
    ('RISK_LIVE_REQUIRE_APPROVAL', 'false', 'live_approval_unsafe'),
    ('RISK_BLOCK_DELAYED_MARKET_ORDERS', 'invalid', 'delayed_market_orders_unknown'),
    ('RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD', 'invalid', 'wide_spread_limit_unknown'),
    ('RISK_LIVE_REQUIRE_APPROVAL', 'invalid', 'live_approval_unknown'),
])
def test_preflight_requires_explicit_market_and_live_risk_controls(key, value, expected):
    result = assess(container({key: value}), container())
    assert expected in {finding['code'] for finding in result['findings'] if finding['severity'] == 'blocker'}
    assert result['blocker_count'] > 0


@pytest.mark.parametrize(('key', 'expected'), [
    ('RISK_BLOCK_DELAYED_MARKET_ORDERS', 'delayed_market_orders_unknown'),
    ('RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD', 'wide_spread_limit_unknown'),
    ('RISK_LIVE_REQUIRE_APPROVAL', 'live_approval_unknown'),
])
def test_preflight_blocks_missing_market_and_live_risk_controls(key, expected):
    bridge = container()
    bridge['Config']['Env'] = [item for item in bridge['Config']['Env'] if not item.startswith(key + '=')]
    result = assess(bridge, container())
    assert expected in {finding['code'] for finding in result['findings'] if finding['severity'] == 'blocker'}
    assert result['blocker_count'] > 0


def test_cli_report_separates_current_runtime_from_candidate_findings(monkeypatch, capsys):
    bridge = container()
    bridge['State'] = {'Status': 'restarting', 'Running': False}
    bridge['_ImageRevision'] = None
    broker = container()
    candidate_finding = {
        'severity': 'blocker',
        'code': 'candidate_data_dir_access_missing',
        'message': 'Configured data directory does not exist on the Docker host.',
    }
    monkeypatch.setattr(deployment_preflight, '_inspect',
                        lambda name: bridge if name == 'active-bridge' else broker)
    monkeypatch.setattr(deployment_preflight, '_active_data_mount', lambda _container: '/active-data')
    monkeypatch.setattr(deployment_preflight, '_candidate_findings',
                        lambda *_args, **_kwargs: [candidate_finding])
    monkeypatch.setattr(deployment_preflight, '_deployment_config_findings',
                        lambda *_args, **_kwargs: [])
    systemd_finding = {
        'severity': 'blocker',
        'code': 'systemd_production_overlay_missing',
        'message': 'Systemd must launch both the base Compose file and the Production overlay.',
    }
    monkeypatch.setattr(deployment_preflight, '_systemd_launch_findings',
                        lambda *_args, **_kwargs: [systemd_finding])
    monkeypatch.setattr(sys, 'argv', [
        'deployment_preflight.py',
        '--bridge', 'active-bridge',
        '--broker', 'active-broker',
        '--expected-revision', EXPECTED_REVISION,
        '--candidate-image', 'ghcr.io/example/bridge@sha256:' + ('b' * 64),
        '--candidate-data-dir', '/candidate-data',
        '--deployment-env-file', '/private/production.env',
        '--broker-profile', 'tws',
        '--systemd-unit', 'etrader-compose.service',
    ])

    assert deployment_preflight.main() == 1
    report = json.loads(capsys.readouterr().out)
    runtime_codes = {item['code'] for item in report['current_runtime']['findings']}
    candidate_codes = {item['code'] for item in report['candidate']['findings']}
    assert {'bridge_restarting', 'bridge_image_revision_unknown'} <= runtime_codes
    assert 'candidate_data_dir_access_missing' not in runtime_codes
    assert candidate_codes == {'candidate_data_dir_access_missing'}
    assert report['candidate']['image'].endswith('@sha256:' + ('b' * 64))
    assert report['candidate']['started'] is False
    assert report['deployment_candidate']['compose_model_resolved'] is True
    assert report['deployment_candidate']['broker_profile'] == 'tws'
    assert report['systemd_launch']['checked'] is True
    assert report['systemd_launch']['unit'] == 'etrader-compose.service'
    assert {item['code'] for item in report['systemd_launch']['findings']} == {
        'systemd_production_overlay_missing'}
    assert report['blocker_count'] == (
        report['current_runtime']['blocker_count'] + report['candidate']['blocker_count']
        + report['deployment_candidate']['blocker_count']
        + report['systemd_launch']['blocker_count'])
    assert 'proposed production Compose configuration' in report['notice']


def test_cli_reports_unresolved_compose_alongside_runtime_and_candidate_findings(monkeypatch, capsys):
    bridge = container()
    bridge['State'] = {'Status': 'restarting', 'Running': False}
    broker = container()
    monkeypatch.setattr(deployment_preflight, '_inspect',
                        lambda name: bridge if name == 'active-bridge' else broker)
    monkeypatch.setattr(deployment_preflight, '_active_data_mount', lambda _container: '/active-data')
    monkeypatch.setattr(deployment_preflight, '_candidate_findings',
                        lambda *_args, **_kwargs: [{'severity': 'blocker',
                                                    'code': 'candidate_data_dir_access_missing',
                                                    'message': 'Configured candidate data directory is unavailable.'}])
    monkeypatch.setattr(deployment_preflight, '_deployment_config_findings',
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(
                            RuntimeError('Production Compose configuration could not be resolved.')))
    monkeypatch.setattr(sys, 'argv', [
        'deployment_preflight.py',
        '--bridge', 'active-bridge',
        '--broker', 'active-broker',
        '--expected-revision', EXPECTED_REVISION,
        '--candidate-image', 'ghcr.io/example/bridge@sha256:' + ('b' * 64),
        '--candidate-data-dir', '/candidate-data',
        '--deployment-env-file', '/private/production.env',
        '--broker-profile', 'tws',
    ])

    assert deployment_preflight.main() == 1
    output = capsys.readouterr()
    report = json.loads(output.out)
    assert output.err == ''
    assert {item['code'] for item in report['current_runtime']['findings']} >= {'bridge_restarting'}
    assert {item['code'] for item in report['candidate']['findings']} == {
        'candidate_data_dir_access_missing'}
    deployment_findings = report['deployment_candidate']['findings']
    assert {item['code'] for item in deployment_findings} == {'deployment_compose_unresolved'}
    assert report['deployment_candidate']['compose_model_resolved'] is False
    assert report['blocker_count'] == 3
    assert 'protected interpolation file' in json.dumps(report)


def _production_compose_model():
    bridge_env = {
        'ENV': 'prod', 'AUTH_ENABLED': 'true',
        'MCP_HTTP_LOCALHOST_AUTH_BYPASS': 'false', 'MCP_STDIO_AUTH_BYPASS': 'false',
        'IB_TARGET_MODE': 'paper', 'IB_BROKER_BACKEND': 'tws', 'IB_READ_ONLY': 'true',
        'ALLOW_PAPER_ORDERS': 'false', 'ALLOW_LIVE_ORDERS': 'false',
        'ENABLE_PAPER_MARGIN_PREVIEW': 'false', 'RISK_ALLOW_ORDERS_WITHOUT_QUOTE': 'false',
        'RISK_BLOCK_DELAYED_MARKET_ORDERS': 'true',
        'RISK_REQUIRE_LIMIT_FOR_WIDE_SPREAD': 'true', 'RISK_LIVE_REQUIRE_APPROVAL': 'true',
        'AUTH_AGENT_TOKEN': AGENT_SECRET, 'AUTH_EXECUTE_TOKEN': EXEC_SECRET,
        'IB_PAPER_ACCOUNT': 'DU123456', 'IB_CLIENT_ID': '11', 'IB_EXECUTION_OBSERVER_CLIENT_ID': '12',
    }
    logs = {'driver': 'local', 'options': {'max-size': '10m', 'max-file': '5', 'compress': 'true'}}
    ports = [{'host_ip': '127.0.0.1', 'published': '8040'}]
    return {'services': {
        'ib-bridge': {
            'image': 'ghcr.io/example/bridge@sha256:' + 'b' * 64,
            'environment': bridge_env,
            'logging': logs,
            'ports': ports,
        },
        'ib-tws': {
            'environment': {'READ_ONLY_API': 'yes'},
            'logging': logs,
            'ports': ports,
        },
        'ib-gateway': {
            'environment': {'TWS_READ_ONLY_API': 'yes'},
            'logging': logs,
            'ports': ports,
        },
    }}


@pytest.mark.parametrize(
    ("file_mode", "file_owner", "is_regular", "expected"),
    [
        (0o600, 0, True, True),
        (0o640, 0, True, False),
        (0o600, 1000, True, False),
        (0o600, 0, False, False),
    ],
)
def test_protected_runtime_env_file_requires_root_owned_private_regular_file(
        monkeypatch, file_mode, file_owner, is_regular, expected):
    mode = (stat.S_IFREG if is_regular else stat.S_IFLNK) | file_mode
    metadata = SimpleNamespace(st_mode=mode, st_uid=file_owner)
    monkeypatch.setattr(deployment_preflight.Path, 'lstat', lambda _path: metadata)

    assert deployment_preflight._protected_runtime_env_file('/etc/etrader/ib-tws.env') is expected
    assert not deployment_preflight._protected_runtime_env_file('/srv/etrader/ib-tws.env')


def test_deployment_compose_model_checks_proposed_settings_without_leaking_credentials(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_TWS_ENV_FILE=/etc/etrader/ib-tws.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    assert findings == []
    serialized = json.dumps(findings)
    assert AGENT_SECRET not in serialized and EXEC_SECRET not in serialized


@pytest.mark.parametrize(
    ("observer_id", "expected_code"),
    [("", "deployment_observer_client_id_unknown"), ("0", "deployment_observer_client_id_unknown"),
     ("11", "deployment_observer_client_id_collision"),
     ("not-a-number", "deployment_observer_client_id_unknown"),
     ("2147483648", "deployment_observer_client_id_unknown")],
)
def test_deployment_compose_model_requires_distinct_observer_client_id(
        monkeypatch, tmp_path, observer_id, expected_code):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_TWS_ENV_FILE=/etc/etrader/ib-tws.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    config['services']['ib-bridge']['environment']['IB_EXECUTION_OBSERVER_CLIENT_ID'] = observer_id
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    assert expected_code in {item['code'] for item in findings}


def test_deployment_compose_model_requires_protected_runtime_env_paths(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(_production_compose_model()), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    assert {'deployment_bridge_env_file_unsafe', 'deployment_broker_env_file_unsafe'} <= {
        item['code'] for item in findings
    }


def test_deployment_compose_model_uses_protected_tws_path_default(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n',
        encoding='utf-8',
    )
    inspected = []
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file',
                        lambda path: inspected.append(path) or True)
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(_production_compose_model()), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    assert findings == []
    assert '/etc/etrader/ib-tws.env' in inspected


def _systemd_properties(monkeypatch, properties):
    def fake_run(command, **_kwargs):
        name = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--property="))
        return SimpleNamespace(returncode=0, stdout=properties.get(name, ""), stderr="")

    monkeypatch.setattr(deployment_preflight.subprocess, "run", fake_run)


def _systemd_exec_start(argv, path=None):
    path = path or argv.split()[0]
    return f"{{ path={path} ; argv[]={argv} ; ignore_errors=no }}"


def test_systemd_preflight_accepts_generated_nixos_compose_wrapper(monkeypatch, tmp_path):
    root = Path(deployment_preflight.__file__).resolve().parents[3]
    wrapper = tmp_path / "etrader-compose-up"
    wrapper.write_text(
        "#!/bin/sh\ncd " + str(root) + "\nexec /usr/bin/docker compose "
        f"-f {root}/docker-compose.yml -f {root}/docker-compose.production.yml "
        "--project-name etrader --profile tws --profile mcp up -d --pull always\n",
        encoding="utf-8",
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root),
        "EnvironmentFiles": "/etc/etrader/production.env (ignore_errors=no)",
        "ExecStart": _systemd_exec_start(str(wrapper)),
    })

    assert deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws") == []


def test_systemd_preflight_accepts_checked_in_direct_compose_unit(monkeypatch):
    root = Path(deployment_preflight.__file__).resolve().parents[3]
    argv = (
        f"/usr/bin/docker compose --project-directory {root} "
        "--env-file /etc/etrader/production.env "
        f"-f {root}/docker-compose.yml -f {root}/docker-compose.production.yml "
        "--profile mcp --profile tws up -d --pull always --no-build"
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root),
        "EnvironmentFiles": "",
        "ExecStart": _systemd_exec_start(argv, "/usr/bin/docker"),
    })

    assert deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws") == []


def test_systemd_preflight_blocks_base_compose_wrong_env_and_local_build(monkeypatch):
    root = Path(deployment_preflight.__file__).resolve().parents[3]
    argv = (
        f"/usr/bin/docker compose --project-directory {root} "
        "--env-file /home/user/etrader.env "
        f"-f {root}/docker-compose.yml --profile mcp --profile tws up -d --build"
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root),
        "EnvironmentFiles": "",
        "ExecStart": _systemd_exec_start(argv, "/usr/bin/docker"),
    })

    codes = {item["code"] for item in deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws")}
    assert {"systemd_production_overlay_missing", "systemd_interpolation_file_mismatch",
            "systemd_local_build_enabled"} <= codes


def test_systemd_preflight_requires_pull_always_for_candidate_image(monkeypatch):
    root = Path(deployment_preflight.__file__).resolve().parents[3]
    argv = (
        f"/usr/bin/docker compose --project-directory {root} "
        "--env-file /etc/etrader/production.env "
        f"-f {root}/docker-compose.yml -f {root}/docker-compose.production.yml "
        "--profile mcp --profile tws up -d --no-build"
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root),
        "EnvironmentFiles": "",
        "ExecStart": _systemd_exec_start(argv, "/usr/bin/docker"),
    })

    codes = {item["code"] for item in deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws")}
    assert codes == {"systemd_image_pull_policy_unsafe"}


def test_systemd_preflight_fails_closed_without_leaking_raw_systemctl_output(monkeypatch):
    def failed_run(_command, **_kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr=AGENT_SECRET)

    monkeypatch.setattr(deployment_preflight.subprocess, "run", failed_run)
    findings = deployment_preflight._systemd_launch_findings(
        "missing.service", "/etc/etrader/production.env", "tws")

    assert {item["code"] for item in findings} == {"systemd_unit_unknown"}
    assert AGENT_SECRET not in json.dumps(findings)


def test_deployment_compose_model_allows_explicit_paper_execution_only(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_TWS_ENV_FILE=/etc/etrader/ib-tws.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    config['services']['ib-bridge']['environment'].update({
        'IB_READ_ONLY': 'false', 'ALLOW_PAPER_ORDERS': 'true',
    })
    config['services']['ib-tws']['environment']['READ_ONLY_API'] = 'no'
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    assert deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image) == []


def test_deployment_compose_model_checks_gateway_read_only_setting(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_GATEWAY_ENV_FILE=/etc/etrader/ib-gateway.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    config['services']['ib-bridge']['environment']['IB_BROKER_BACKEND'] = 'gateway'
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'gw', EXPECTED_REVISION, candidate_image)

    assert findings == []


def test_deployment_compose_model_fails_closed_and_never_echoes_secrets(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_TWS_ENV_FILE=/etc/etrader/ib-tws.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    config['services']['ib-bridge']['environment']['ALLOW_LIVE_ORDERS'] = 'true'
    config['services']['ib-bridge']['environment']['AUTH_EXECUTE_TOKEN'] = AGENT_SECRET
    config['services']['ib-tws']['environment']['READ_ONLY_API'] = 'no'
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    codes = {item['code'] for item in findings}
    assert {'deployment_live_orders_unsafe', 'deployment_tokens_invalid',
            'deployment_broker_read_only_unsafe'} <= codes
    serialized = json.dumps(findings)
    assert AGENT_SECRET not in serialized and EXEC_SECRET not in serialized


def test_deployment_compose_model_requires_backend_to_match_selected_profile(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_TWS_ENV_FILE=/etc/etrader/ib-tws.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    config['services']['ib-bridge']['environment']['IB_BROKER_BACKEND'] = 'gateway'
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    assert 'deployment_broker_backend_mismatch' in {item['code'] for item in findings}


def test_runtime_preflight_requires_backend_to_match_selected_profile():
    result = assess(container({'IB_BROKER_BACKEND': 'gateway'}), container(),
                    expected_backend='tws')
    assert 'broker_backend_mismatch' in {item['code'] for item in result['findings']}


def test_deployment_compose_model_rejects_example_token_placeholders(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    candidate_image = 'ghcr.io/example/bridge@sha256:' + 'b' * 64
    env_file.write_text(
        f'APPROVED_BRIDGE_REVISION={EXPECTED_REVISION}\nIB_BRIDGE_IMAGE={candidate_image}\n'
        'IB_BRIDGE_ENV_FILE=/etc/etrader/ib-bridge.env\n'
        'IB_TWS_ENV_FILE=/etc/etrader/ib-tws.env\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(deployment_preflight, '_protected_runtime_env_file', lambda _path: True)
    config = _production_compose_model()
    config['services']['ib-bridge']['environment']['AUTH_AGENT_TOKEN'] = (
        'replace-with-a-unique-random-read-token')
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=0, stdout=json.dumps(config), stderr=''))

    findings = deployment_preflight._deployment_config_findings(
        str(env_file), 'tws', EXPECTED_REVISION, candidate_image)

    assert 'deployment_tokens_invalid' in {item['code'] for item in findings}
    assert 'replace-with-' not in json.dumps(findings)


def test_deployment_compose_failure_does_not_print_command_output(monkeypatch, tmp_path):
    env_file = tmp_path / 'production.env'
    env_file.write_text('', encoding='utf-8')
    monkeypatch.setattr(deployment_preflight.subprocess, 'run', lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=1, stdout=AGENT_SECRET, stderr=EXEC_SECRET))

    with pytest.raises(RuntimeError) as exc_info:
        deployment_preflight._deployment_config_findings(
            str(env_file), 'tws', EXPECTED_REVISION, 'image@sha256:' + 'b' * 64)

    assert AGENT_SECRET not in str(exc_info.value)
    assert EXEC_SECRET not in str(exc_info.value)


def test_systemd_uses_explicit_deployment_checkout(monkeypatch, tmp_path):
    root = tmp_path.resolve()
    argv = (
        f"/usr/bin/docker compose --project-directory {root} "
        "--env-file /etc/etrader/production.env "
        f"-f {root}/docker-compose.yml -f {root}/docker-compose.production.yml "
        "--profile mcp --profile tws up -d --pull always --no-build"
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root),
        "EnvironmentFiles": "",
        "ExecStart": _systemd_exec_start(argv, "/usr/bin/docker"),
    })
    assert deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws", deployment_root=root) == []
    assert deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws")


def test_systemd_wrapper_cannot_hide_different_compose_directory(monkeypatch, tmp_path):
    root = Path(deployment_preflight.__file__).resolve().parents[3]
    wrapper = tmp_path / "etrader-compose-up"
    wrapper.write_text(
        f"#!/bin/sh\ncd {tmp_path}\nexec /usr/bin/docker compose "
        "--env-file /etc/etrader/production.env -f docker-compose.yml "
        "-f docker-compose.production.yml --profile tws --profile mcp up -d --pull always\n",
        encoding="utf-8",
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root),
        "EnvironmentFiles": "",
        "ExecStart": _systemd_exec_start(str(wrapper)),
    })
    codes = {item["code"] for item in deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws")}
    assert {"systemd_project_directory_mismatch", "systemd_production_overlay_missing"} <= codes


def test_systemd_wrapper_cannot_change_directory_even_with_absolute_compose_paths(monkeypatch, tmp_path):
    root = Path(deployment_preflight.__file__).resolve().parents[3]
    wrapper = tmp_path / "etrader-compose-up"
    wrapper.write_text(
        f"#!/bin/sh\ncd {tmp_path}\nexec /usr/bin/docker compose --project-directory {root} "
        f"--env-file /etc/etrader/production.env -f {root}/docker-compose.yml "
        f"-f {root}/docker-compose.production.yml --profile tws --profile mcp up -d --pull always\n",
        encoding="utf-8",
    )
    _systemd_properties(monkeypatch, {
        "WorkingDirectory": str(root), "EnvironmentFiles": "",
        "ExecStart": _systemd_exec_start(str(wrapper)),
    })
    codes = {item["code"] for item in deployment_preflight._systemd_launch_findings(
        "etrader-compose.service", "/etc/etrader/production.env", "tws")}
    assert "systemd_wrapper_directory_mismatch" in codes
