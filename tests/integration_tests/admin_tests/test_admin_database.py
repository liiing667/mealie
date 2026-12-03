import pytest
from fastapi.testclient import TestClient

from tests.utils import api_routes
from tests.utils.fixture_schemas import TestUser


def test_database_health_requires_admin(api_client: TestClient, unique_user: TestUser):
    response = api_client.get(api_routes.admin_database_health, headers=unique_user.token)
    assert response.status_code == 403


def test_database_health_requires_authentication(api_client: TestClient):
    response = api_client.get(api_routes.admin_database_health)
    assert response.status_code == 401


def test_database_health_reports_healthy(api_client: TestClient, admin_user: TestUser):
    response = api_client.get(api_routes.admin_database_health, headers=admin_user.token)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["errorCategory"] is None
    assert isinstance(body["latencyMs"], (int, float))
    assert body["latencyMs"] >= 0


def test_database_pool_status_shape(api_client: TestClient, admin_user: TestUser):
    response = api_client.get(api_routes.admin_database_pool, headers=admin_user.token)

    assert response.status_code == 200
    body = response.json()
    # The endpoint must not borrow a connection to report occupancy.
    for field in (
        "database",
        "poolSize",
        "maxOverflow",
        "checkedIn",
        "checkedOut",
        "overflow",
        "invalid",
        "timeout",
    ):
        assert field in body

    assert body["checkedOut"] >= 0
    assert body["checkedIn"] >= 0
    assert body["timeout"] > 0


@pytest.mark.parametrize("route", [api_routes.admin_database_health, api_routes.admin_database_pool])
def test_database_routes_reject_anonymous(api_client: TestClient, route: str):
    assert api_client.get(route).status_code == 401
