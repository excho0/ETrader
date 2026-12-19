import json
import traceback

import pytest
from pydantic import ValidationError
from pydantic_core import PydanticCustomError

from app.core.config import Settings, _redact_settings_validation_error

AGENT = "DUMMY_AGENT_CANARY_123456789abcdef"
EXECUTE = "DUMMY_EXEC_CANARY_123456789abcdef"


def assert_redacted(error, *secrets):
    representations = [
        str(error),
        repr(error),
        error.json(),
        repr(error.errors()),
        "".join(traceback.format_exception(error)),
    ]
    assert all(secret not in text for secret in secrets for text in representations)
    assert error.__cause__ is None and error.__context__ is None
    for entry in error.errors():
        assert entry.get("input") is None
    rendered = traceback.TracebackException.from_exception(error, capture_locals=True)
    for frame in rendered.stack:
        if frame.filename.endswith("/app/core/config.py"):
            assert all(secret not in repr(frame.locals) for secret in secrets)


@pytest.mark.parametrize("construct", ["init", "model", "json", "strings"])
def test_model_level_validation_error_never_exposes_tokens(construct):
    values = {
        "auth_agent_token": AGENT,
        "auth_execute_token": EXECUTE,
        "env": "prod",
        "auth_enabled": False,
    }
    with pytest.raises(ValidationError) as captured:
        if construct == "init":
            Settings(_env_file=None, **values)
        elif construct == "model":
            Settings.model_validate(values)
        elif construct == "json":
            Settings.model_validate_json(json.dumps(values))
        else:
            Settings.model_validate_strings({**values, "auth_enabled": "false"})
    assert_redacted(captured.value, AGENT, EXECUTE)
    assert "Production requires authentication" in str(captured.value)


@pytest.mark.parametrize(
    "invalid",
    [
        {"api_port": "not-a-number"},
        {"ib_target_mode": "invalid-mode"},
        {"risk_max_trade_notional": -1},
        {"risk_quote_max_age_seconds": float("inf")},
        {"risk_max_symbol_concentration_pct": float("inf")},
        {"auth_agent_token": {"token": AGENT}},
    ],
)
def test_field_validation_errors_remove_input_and_keep_field_location(invalid):
    values = {"auth_agent_token": AGENT, "auth_execute_token": EXECUTE, "env": "test"} | invalid
    with pytest.raises(ValidationError) as captured:
        Settings(_env_file=None, **values)
    assert_redacted(captured.value, AGENT, EXECUTE)
    assert captured.value.errors()[0]["loc"][0] == next(iter(invalid))


def test_build_revision_accepts_only_unknown_or_full_git_sha_without_echoing_invalid_value():
    assert Settings(_env_file=None).build_revision == "unknown"
    revision = "0123456789abcdef0123456789abcdef01234567"
    assert Settings(_env_file=None, build_revision=revision).build_revision == revision

    invalid_value = "private-build-label"
    with pytest.raises(ValidationError) as captured:
        Settings(_env_file=None, build_revision=invalid_value)
    assert_redacted(captured.value, invalid_value)


def test_malformed_json_does_not_expose_raw_body():
    raw = '{"auth_agent_token":"' + AGENT + '","auth_execute_token":"' + EXECUTE + '", BAD'
    with pytest.raises(ValidationError) as captured:
        Settings.model_validate_json(raw)
    assert_redacted(captured.value, AGENT, EXECUTE)
    assert captured.value.errors()[0]["type"] == "json_invalid"


def test_environment_sourced_error_never_exposes_tokens(monkeypatch):
    monkeypatch.setenv("ENV", "prod")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    monkeypatch.setenv("AUTH_AGENT_TOKEN", AGENT)
    monkeypatch.setenv("AUTH_EXECUTE_TOKEN", EXECUTE)
    with pytest.raises(ValidationError) as captured:
        Settings(_env_file=None)
    assert_redacted(captured.value, AGENT, EXECUTE)


def test_valid_settings_repr_hides_tokens_without_affecting_authentication_values():
    config = Settings(
        _env_file=None,
        env="prod",
        auth_enabled=True,
        auth_agent_token=AGENT,
        auth_execute_token=EXECUTE,
        ib_target_mode="paper",
        ib_broker_backend="tws",
    )
    assert AGENT not in repr(config) and EXECUTE not in repr(config)
    assert config.auth_agent_token == AGENT and config.auth_execute_token == EXECUTE
    assert config.model_dump()["auth_agent_token"] == AGENT


def test_untrusted_custom_error_context_is_not_reproduced():
    raw = ValidationError.from_exception_data(
        "Settings",
        [
            {
                "type": "value_error",
                "loc": ("auth_agent_token",),
                "input": AGENT,
                "ctx": {"error": ValueError("private " + AGENT)},
            }
        ],
    )
    safe = _redact_settings_validation_error(raw, frozenset(Settings.model_fields))
    assert AGENT not in str(safe) and AGENT not in safe.json() and AGENT not in repr(safe.errors())
    assert "Invalid configuration" in str(safe)


def test_unknown_custom_error_schema_falls_back_without_secrets():
    raw = ValidationError.from_exception_data(
        "Settings",
        [
            {
                "type": PydanticCustomError("custom_secret", "private {value}", {"value": AGENT}),
                "loc": ("auth_agent_token",),
                "input": AGENT,
            }
        ],
    )
    safe = _redact_settings_validation_error(raw, frozenset(Settings.model_fields))
    assert AGENT not in str(safe) and AGENT not in safe.json() and AGENT not in repr(safe.errors())
    assert "Invalid configuration" in str(safe)


@pytest.mark.parametrize(
    "error_type,context_key",
    [("literal_error", "expected"), ("greater_than", "gt"), ("string_pattern_mismatch", "pattern")],
)
def test_custom_error_cannot_smuggle_secret_through_builtin_context(error_type, context_key):
    raw = ValidationError.from_exception_data(
        "Settings",
        [
            {
                "type": PydanticCustomError(
                    error_type, "{" + context_key + "}", {context_key: AGENT}
                ),
                "loc": ("env",),
                "input": AGENT,
            }
        ],
    )
    safe = _redact_settings_validation_error(raw, frozenset(Settings.model_fields))
    assert AGENT not in str(safe) and AGENT not in safe.json() and AGENT not in repr(safe.errors())


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"auth_enabled": False}, "Production requires authentication"),
        ({"mcp_stdio_auth_bypass": True}, "Production does not permit MCP authentication bypasses"),
        ({"auth_execute_token": "short"}, "Production requires separate agent and execute tokens"),
        ({"ib_target_mode": "auto"}, "Production requires an explicit paper or live broker target"),
        ({"ib_broker_backend": "auto"}, "Production requires an explicit TWS or Gateway backend"),
    ],
)
def test_production_policy_reason_remains_actionable_without_values(override, message):
    values = (
        dict(
            env="prod",
            auth_enabled=True,
            auth_agent_token=AGENT,
            auth_execute_token=EXECUTE,
            ib_target_mode="paper",
            ib_broker_backend="tws",
        )
        | override
    )
    with pytest.raises(ValidationError) as captured:
        Settings(_env_file=None, **values)
    assert message in str(captured.value)
    assert_redacted(captured.value, AGENT, EXECUTE)


def test_startup_traceback_does_not_expose_environment_tokens():
    import os
    import subprocess
    import sys

    environment = os.environ | {
        "ENV": "prod",
        "AUTH_ENABLED": "false",
        "AUTH_AGENT_TOKEN": AGENT,
        "AUTH_EXECUTE_TOKEN": EXECUTE,
        "IB_TARGET_MODE": "paper",
    }
    process = subprocess.run(
        [sys.executable, "-c", "from app.core.config import Settings; Settings(_env_file=None)"],
        env=environment,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert process.returncode != 0 and "Production requires authentication" in process.stderr
    assert all(
        secret not in text
        for secret in (AGENT, EXECUTE)
        for text in (process.stdout, process.stderr)
    )


def test_unrenderable_custom_error_is_replaced_with_generic_error():
    class Unrenderable:
        def errors(self, **kwargs):
            raise RuntimeError(AGENT)

    safe = _redact_settings_validation_error(Unrenderable(), frozenset(Settings.model_fields))
    assert AGENT not in str(safe) and AGENT not in safe.json() and AGENT not in repr(safe.errors())
    assert "Invalid configuration" in str(safe)
