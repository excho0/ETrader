from typing import Literal

from pydantic import BaseModel


class PublicHealthResponse(BaseModel):
    status: str
    connected: bool


class ReadinessResponse(BaseModel):
    status: str
    connected: bool
    build_revision: str = "unknown"
    target_mode: Literal["paper", "live", "auto"]
    connected_mode: Literal["paper", "live"] | None = None
    host: str
    port: int
    client_id: int
    managed_accounts: list[str] = []
    reconnect_state: str | None = None
    reconnect_interval_seconds: float | None = None
    connection_failure_stage: str | None = None
    connection_failure_category: str | None = None
    market_data_observation_healthy: bool | None = None
    market_data_decoder_failure_message_id: int | None = None
    approval_queue_count: int = 0
    recent_policy_blocks: list[str] = []
    notice: str = "Connectivity observation only; this does not establish account reconciliation, order safety or production readiness."
