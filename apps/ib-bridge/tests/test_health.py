from fastapi.testclient import TestClient

from app.app import create_app
from app.core.config import Settings, get_settings

def test_health(tmp_path) -> None:
    settings = get_settings().model_copy(update={"env": "test", "auto_connect_on_startup": False,
                                                 "data_dir": str(tmp_path), "log_dir": str(tmp_path)})
    app = create_app(settings)

    with TestClient(app) as client:
        response = client.get("/api/v1/health")

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] in {"ready", "degraded"}
        assert "connected" in payload
        assert set(payload) == {"status", "connected"}


def test_sensitive_health_details_require_diagnostics_scope():
    from fastapi import FastAPI
    from app.api.deps import get_trading_service
    from app.api.routes.health import router
    from app.core.config import get_settings
    from app.models.health import PublicHealthResponse, ReadinessResponse

    class Service:
        readiness_calls = 0

        def public_health(self):
            return PublicHealthResponse(status='ready', connected=True)

        async def readiness(self):
            self.readiness_calls += 1
            return ReadinessResponse(status='ready', connected=True, target_mode='paper',
                connected_mode='paper', host='private-host', port=7497, client_id=9,
                managed_accounts=['DU-SENSITIVE'], recent_policy_blocks=['SENSITIVE'],
                connection_failure_stage='broker_api_connect_or_startup_sync',
                connection_failure_category='Connection timed out')

    app = FastAPI()
    app.include_router(router, prefix='/api/v1')
    service = Service()
    app.dependency_overrides[get_trading_service] = lambda: service
    app.dependency_overrides[get_settings] = lambda: Settings(env='test', auth_enabled=True,
        auth_agent_token='agent-token', auth_execute_token='execute-token')
    with TestClient(app) as client:
        public = client.get('/api/v1/health')
        assert public.json() == {'status': 'ready', 'connected': True}
        assert service.readiness_calls == 0
        assert 'SENSITIVE' not in public.text and 'private-host' not in public.text
        assert client.get('/api/v1/health/details').status_code == 401
        assert client.get('/api/v1/health/details', headers={'Authorization': 'Bearer invalid'}).status_code == 401
        details = client.get('/api/v1/health/details', headers={'Authorization': 'Bearer agent-token'})
        assert details.status_code == 200 and details.json()['managed_accounts'] == ['DU-SENSITIVE']
        assert details.json()['connection_failure_stage'] == 'broker_api_connect_or_startup_sync'
        assert details.json()['connection_failure_category'] == 'Connection timed out'
