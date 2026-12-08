from fastapi import APIRouter, Depends

from app.core.config import Settings, get_settings
from app.models.meta import ServiceInfoResponse

router = APIRouter(tags=["meta"])


@router.get("/", response_model=ServiceInfoResponse)
async def service_info(settings: Settings = Depends(get_settings)) -> ServiceInfoResponse:
    return ServiceInfoResponse(
        name=settings.app_name,
        version=settings.app_version,
        environment=settings.env,
    )
