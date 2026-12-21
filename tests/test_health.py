from fastapi.testclient import TestClient

from broker_gateway import __version__
from broker_gateway.main import app


client = TestClient(app)


def test_health_without_lifecycle_is_degraded_with_unknown_session() -> None:
    # TestClient without "with" skips the lifespan, so no lifecycle is
    # wired: the endpoint must still answer 200 and must not claim "ok".
    response = client.get("/v1/health")

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "status": "degraded",
        "version": __version__,
        "connected": None,
        "auth_status": None,
    }
