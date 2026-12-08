from fastapi import APIRouter, Depends

from app.api.deps import get_trading_service
from app.core.security import DIAGNOSTICS_SCOPE, require_http_scopes
from app.models.health import PublicHealthResponse, ReadinessResponse
from app.services.trading import TradingService

router = APIRouter(tags=["health"])


@router.get("/health", response_model=PublicHealthResponse)
async def health(
    trading_service: TradingService = Depends(get_trading_service),
) -> PublicHealthResponse:
    return trading_service.public_health()


@router.get("/health/details", response_model=ReadinessResponse)
async def health_details(
    trading_service: TradingService = Depends(get_trading_service),
    _: object = Depends(require_http_scopes(DIAGNOSTICS_SCOPE)),
) -> ReadinessResponse:
    return await trading_service.readiness()
