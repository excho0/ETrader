from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.token_policy import is_plausible_production_bearer


_SAFE_POLICY_ERRORS = frozenset({
    "Agent and execute tokens must be distinct",
    "Production requires authentication",
    "Production does not permit MCP authentication bypasses",
    "Production requires separate agent and execute tokens of at least 24 characters",
    "Production requires an explicit paper or live broker target",
    "Production tokens must be bearer-compatible and not trivially repetitive",
})
_SAFE_NO_CONTEXT_TYPES = frozenset({
    "missing", "string_type", "int_type", "int_parsing", "float_type", "float_parsing",
    "bool_type", "bool_parsing", "finite_number", "none_required",
})
_SAFE_CONSTRAINT_MESSAGES = {
    "greater_than": "Value is below the configured minimum",
    "greater_than_equal": "Value is below the configured minimum",
    "less_than": "Value exceeds the configured maximum",
    "less_than_equal": "Value exceeds the configured maximum",
    "multiple_of": "Value does not satisfy the configured constraint",
    "too_short": "Value is shorter than permitted",
    "too_long": "Value is longer than permitted",
    "string_pattern_mismatch": "Value has an invalid format",
}


def _redact_settings_validation_error(error: ValidationError, field_names: frozenset[str]) -> ValidationError:
    """Rebuild errors without input values or untrusted custom error context."""
    try:
        return _build_redacted_settings_error(error, field_names)
    except Exception:
        # A future validator may use an unrecognized or unrenderable schema.
        return ValidationError.from_exception_data("Settings", [{"type": "value_error", "loc": (), "input": None,
            "ctx": {"error": ValueError("Invalid configuration")}}], hide_input=True)


def _build_redacted_settings_error(error: ValidationError, field_names: frozenset[str]) -> ValidationError:
    sanitized = []
    for detail in error.errors(include_url=False, include_input=False):
        location = detail.get("loc", ())
        field = location[0] if location and isinstance(location[0], str) and location[0] in field_names else None
        error_type = detail["type"]
        item = {"loc": (field,) if field else (), "input": None}
        if error_type in _SAFE_NO_CONTEXT_TYPES:
            item["type"] = error_type
        elif error_type == "literal_error":
            item.update(type="literal_error", ctx={"expected": "one of the configured values"})
        elif error_type == "json_invalid":
            item.update(type="json_invalid", ctx={"error": "Malformed JSON"})
        else:
            message = _SAFE_CONSTRAINT_MESSAGES.get(error_type, "Invalid configuration")
            if error_type == "value_error":
                candidate = (detail.get("ctx") or {}).get("error")
                if (type(candidate) is ValueError and len(candidate.args) == 1
                        and type(candidate.args[0]) is str and candidate.args[0] in _SAFE_POLICY_ERRORS):
                    message = candidate.args[0]
            item.update(type="value_error", ctx={"error": ValueError(message)})
        sanitized.append(item)
    return ValidationError.from_exception_data("Settings", sanitized, hide_input=True)


_SAFE_POLICY_ERRORS = frozenset({
    "Production requires authentication",
    "Production does not permit MCP authentication bypasses",
    "Production requires separate agent and execute tokens of at least 24 characters",
    "Production requires an explicit paper or live broker target",
})
_SAFE_NO_CONTEXT_TYPES = frozenset({
    "missing", "string_type", "int_type", "int_parsing", "float_type", "float_parsing",
    "bool_type", "bool_parsing", "finite_number", "none_required",
})
_SAFE_CONSTRAINT_MESSAGES = {
    "greater_than": "Value is below the configured minimum",
    "greater_than_equal": "Value is below the configured minimum",
    "less_than": "Value exceeds the configured maximum",
    "less_than_equal": "Value exceeds the configured maximum",
    "multiple_of": "Value does not satisfy the configured constraint",
    "too_short": "Value is shorter than permitted",
    "too_long": "Value is longer than permitted",
    "string_pattern_mismatch": "Value has an invalid format",
}


def _redact_settings_validation_error(error: ValidationError, field_names: frozenset[str]) -> ValidationError:
    """Rebuild errors without input values or untrusted custom error context."""
    try:
        return _build_redacted_settings_error(error, field_names)
    except Exception:
        # A future validator may use an unrecognized or unrenderable schema.
        return ValidationError.from_exception_data("Settings", [{"type": "value_error", "loc": (), "input": None,
            "ctx": {"error": ValueError("Invalid configuration")}}], hide_input=True)


def _build_redacted_settings_error(error: ValidationError, field_names: frozenset[str]) -> ValidationError:
    sanitized = []
    for detail in error.errors(include_url=False, include_input=False):
        location = detail.get("loc", ())
        field = location[0] if location and isinstance(location[0], str) and location[0] in field_names else None
        error_type = detail["type"]
        item = {"loc": (field,) if field else (), "input": None}
        if error_type in _SAFE_NO_CONTEXT_TYPES:
            item["type"] = error_type
        elif error_type == "literal_error":
            item.update(type="literal_error", ctx={"expected": "one of the configured values"})
        elif error_type == "json_invalid":
            item.update(type="json_invalid", ctx={"error": "Malformed JSON"})
        else:
            message = _SAFE_CONSTRAINT_MESSAGES.get(error_type, "Invalid configuration")
            if error_type == "value_error":
                candidate = (detail.get("ctx") or {}).get("error")
                if (type(candidate) is ValueError and len(candidate.args) == 1
                        and type(candidate.args[0]) is str and candidate.args[0] in _SAFE_POLICY_ERRORS):
                    message = candidate.args[0]
            item.update(type="value_error", ctx={"error": ValueError(message)})
        sanitized.append(item)
    return ValidationError.from_exception_data("Settings", sanitized, hide_input=True)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_name: str = "ETrader IB Bridge"
    app_version: str = "0.1.0"
    env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"
    api_port: int = 8040
    auth_enabled: bool = True
    auth_agent_token: str | None = Field(default=None, repr=False)
    auth_execute_token: str | None = Field(default=None, repr=False)
    mcp_http_localhost_auth_bypass: bool = False
    mcp_http_localhost_bypass_scope: Literal["agent", "execute"] = "agent"
    mcp_stdio_auth_bypass: bool = False
    mcp_http_host: str = "127.0.0.1"
    mcp_http_port: int = 8041
    mcp_http_issuer_url: str = "http://127.0.0.1:8041"
    mcp_http_resource_server_url: str = "http://127.0.0.1:8041"

    ib_target_mode: Literal["paper", "live", "auto"] = "paper"
    ib_preferred_mode: Literal["paper", "live"] = "paper"
    ib_gateway_host: str = "127.0.0.1"
    ib_gateway_paper_port: int = 4002
    ib_gateway_live_port: int = 4001
    ib_tws_host: str = "127.0.0.1"
    ib_tws_paper_port: int = 7497
    ib_tws_live_port: int = 7496
    ib_client_id: int = 11
    ib_paper_account: str | None = None
    ib_read_only: bool = True
    ib_connect_timeout_seconds: float = 10.0
    ib_request_timeout_seconds: float = Field(default=30.0, gt=0, le=300, allow_inf_nan=False)
    ib_market_data_timeout_seconds: float = Field(default=4.0, gt=0, allow_inf_nan=False)
    pnl_max_active_subscriptions: int = Field(default=50, ge=1, le=500)
    ib_auto_reconnect: bool = True
    ib_reconnect_interval_seconds: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    ib_reconnect_backoff_max_seconds: float = Field(default=60.0, gt=0, allow_inf_nan=False)

    auto_connect_on_startup: bool = True
    allow_paper_orders: bool = False
    allow_live_orders: bool = False
    enable_paper_margin_preview: bool = False
    max_order_quantity: float = Field(default=1000.0, gt=0, allow_inf_nan=False)
    risk_max_trade_notional: float = Field(default=25000.0, gt=0, allow_inf_nan=False)
    risk_max_position_notional: float = Field(default=50000.0, gt=0, allow_inf_nan=False)
    risk_max_symbol_concentration_pct: float = Field(default=5.0, gt=0, allow_inf_nan=False, le=100)
    risk_max_daily_new_exposure: float = Field(default=100000.0, gt=0, allow_inf_nan=False)
    risk_max_open_orders_per_symbol: int = Field(default=4, ge=0)
    risk_block_delayed_market_orders: bool = True
    risk_quote_max_age_seconds: float = Field(default=5.0, gt=0, le=60, allow_inf_nan=False)
    risk_account_observation_max_age_seconds: float = Field(default=30.0, gt=0, le=300, allow_inf_nan=False)
    risk_allow_orders_without_quote: bool = False
    risk_max_market_spread_bps: float = Field(default=50.0, gt=0, allow_inf_nan=False)
    risk_require_limit_for_wide_spread: bool = True
    risk_wide_spread_bps: float = Field(default=10.0, gt=0, allow_inf_nan=False)
    risk_live_trade_notional: float = Field(default=10000.0, gt=0, allow_inf_nan=False)
    risk_live_position_notional: float = Field(default=25000.0, gt=0, allow_inf_nan=False)
    risk_live_symbol_concentration_pct: float = Field(default=2.5, gt=0, allow_inf_nan=False, le=100)
    risk_live_daily_new_exposure: float = Field(default=25000.0, gt=0, allow_inf_nan=False)
    risk_live_max_open_orders_per_symbol: int = Field(default=2, ge=0)
    risk_live_require_approval: bool = True
    risk_paper_approval_trade_notional: float = Field(default=15000.0, gt=0, allow_inf_nan=False)
    risk_live_approval_trade_notional: float = Field(default=5000.0, gt=0, allow_inf_nan=False)
    approval_ttl_seconds: int = Field(default=900, gt=0)
    data_dir: str = str((Path(__file__).resolve().parents[2] / "data/ib-bridge"))
    log_dir: str | None = None
    log_file_name: str = "ib-bridge.log"
    log_max_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    log_backup_count: int = Field(default=5, ge=1)
    database_path_paper: str | None = None
    database_path_live: str | None = None

    def __init__(self, **values: object) -> None:
        # Model-level Pydantic errors otherwise retain the entire input mapping,
        # including both authentication tokens, in errors() and JSON output.
        sanitized = None
        try:
            super().__init__(**values)
        except ValidationError as exc:
            sanitized = _redact_settings_validation_error(exc, frozenset(type(self).model_fields))
        if sanitized is not None:
            values.clear()
            raise sanitized

    @classmethod
    def model_validate(cls, obj: object, **kwargs: object) -> "Settings":
        sanitized = None
        try:
            return super().model_validate(obj, **kwargs)
        except ValidationError as exc:
            sanitized = _redact_settings_validation_error(exc, frozenset(cls.model_fields))
        obj = None
        kwargs.clear()
        raise sanitized

    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs: object) -> "Settings":
        sanitized = None
        try:
            return super().model_validate_json(json_data, **kwargs)
        except ValidationError as exc:
            sanitized = _redact_settings_validation_error(exc, frozenset(cls.model_fields))
        json_data = b""
        kwargs.clear()
        raise sanitized

    @classmethod
    def model_validate_strings(cls, obj: object, **kwargs: object) -> "Settings":
        sanitized = None
        try:
            return super().model_validate_strings(obj, **kwargs)
        except ValidationError as exc:
            sanitized = _redact_settings_validation_error(exc, frozenset(cls.model_fields))
        obj = None
        kwargs.clear()
        raise sanitized

    @model_validator(mode="after")
    def validate_security_configuration(self) -> "Settings":
        if self.auth_agent_token and self.auth_execute_token and self.auth_agent_token == self.auth_execute_token:
            raise ValueError("Agent and execute tokens must be distinct")
        if self.env != "prod":
            return self
        if not self.auth_enabled:
            raise ValueError("Production requires authentication")
        if self.mcp_http_localhost_auth_bypass or self.mcp_stdio_auth_bypass:
            raise ValueError("Production does not permit MCP authentication bypasses")
        if (not self.auth_agent_token or len(self.auth_agent_token) < 24
                or not self.auth_execute_token or len(self.auth_execute_token) < 24
                or self.auth_agent_token == self.auth_execute_token):
            raise ValueError("Production requires separate agent and execute tokens of at least 24 characters")
        if (not is_plausible_production_bearer(self.auth_agent_token)
                or not is_plausible_production_bearer(self.auth_execute_token)):
            raise ValueError("Production tokens must be bearer-compatible and not trivially repetitive")
        if self.ib_target_mode == "auto":
            raise ValueError("Production requires an explicit paper or live broker target")
        return self

    @field_validator(
        "database_path_paper",
        "database_path_live",
        mode="before",
    )
    @classmethod
    def normalize_optional_values(cls, value: object) -> object:
        if value in ("", None):
            return None
        return value

    def resolved_database_mode(self) -> Literal["paper", "live"]:
        if self.ib_target_mode == "paper":
            return "paper"
        if self.ib_target_mode == "live":
            return "live"
        return self.ib_preferred_mode

    def resolved_database_path(self, mode: Literal["paper", "live"] | None = None) -> str:
        resolved_mode = mode or self.resolved_database_mode()
        explicit = self.database_path_paper if resolved_mode == "paper" else self.database_path_live
        if explicit:
            return explicit
        return str(Path(self.data_dir) / f"trading-{resolved_mode}.sqlite3")

    def resolved_log_dir(self) -> str:
        if self.log_dir:
            return self.log_dir
        return str(Path(self.data_dir) / "logs")

    def resolved_log_path(self) -> str:
        return str(Path(self.resolved_log_dir()) / self.log_file_name)


@lru_cache
def get_settings() -> Settings:
    return Settings()
