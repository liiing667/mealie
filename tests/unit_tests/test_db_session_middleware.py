"""ASGI-level behavior of the database session middleware."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mealie.db.exceptions import DatabaseUnavailableError
from mealie.middleware.db_session import DatabaseSessionMiddleware, request_disconnected


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.add_middleware(DatabaseSessionMiddleware)

    @app.get("/unavailable/pool")
    def unavailable_pool():
        raise DatabaseUnavailableError(category="pool_timeout")

    @app.get("/unavailable/statement")
    def unavailable_statement():
        raise DatabaseUnavailableError(category="statement_timeout")

    @app.get("/healthy")
    def healthy():
        return {"ok": True, "disconnected": request_disconnected.get()}

    @app.get("/cancels")
    def cancels():
        # The context flag must be reset per request and False during normal handling.
        assert request_disconnected.get() is False
        return {"disconnected": request_disconnected.get()}

    return TestClient(app, raise_server_exceptions=False)


def test_pool_timeout_returns_classified_503(client: TestClient):
    response = client.get("/unavailable/pool")

    assert response.status_code == 503
    body = response.json()
    assert body["error_category"] == "pool_timeout"
    assert body["detail"] == "database unavailable"


def test_statement_timeout_category_is_preserved(client: TestClient):
    response = client.get("/unavailable/statement")

    assert response.status_code == 503
    assert response.json()["error_category"] == "statement_timeout"


def test_normal_request_is_unaffected(client: TestClient):
    response = client.get("/healthy")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "disconnected": False}


def test_disconnect_flag_does_not_leak_between_requests(client: TestClient):
    client.get("/cancels")
    response = client.get("/healthy")
    assert response.json()["disconnected"] is False


def test_exception_handler_path_returns_same_shape():
    from fastapi import Request

    from mealie.middleware.db_session import database_unavailable_response

    app = FastAPI()

    @app.get("/via-handler")
    async def via_handler(request: Request):
        return database_unavailable_response(
            request,
            DatabaseUnavailableError(category="connection_timeout"),
        )

    handler_client = TestClient(app)
    response = handler_client.get("/via-handler")
    assert response.status_code == 503
    assert response.json()["error_category"] == "connection_timeout"
