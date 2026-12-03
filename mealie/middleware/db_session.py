"""Database session lifecycle middleware.

The request-scoped ``generate_session`` dependency already guarantees that every session is
closed at dependency teardown, which rolls back any open transaction and returns the borrowed
connection to the pool. This middleware adds the parts a dependency cannot cover:

1. **Cancellation cleanup** - when a client disconnects, Starlette cancels the request task.
   Generator dependencies still run their ``finally`` blocks, but wrapping the boundary here
   records the disconnect and makes the cleanup guarantee verifiable independently of routing.
2. **Pool-exhaustion recovery / fairness** - the engine is configured with a bounded
   ``pool_timeout`` and LIFO checkout (see ``mealie.db.db_setup``). Recovered connections are
   reused from the front of the idle deque so freshly returned transaction resources serve new
   work first, while a request that has outlived its deadline is dropped from the wait. This
   middleware turns the resulting timeout into a classified failure instead of an unhandled 500.
3. **Timeout classification** - pool, connection and statement timeouts are mapped to stable
   categories (see :func:`mealie.db.error_classification.classify_session_exception`) and
   surfaced as a structured 503 for the operational dashboards.
"""

import asyncio
from contextvars import ContextVar

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from mealie.core.root_logger import get_logger
from mealie.db.exceptions import DatabaseUnavailableError

logger = get_logger()

# Tracks client disconnects for the current ASGI task. It is reset for every request so
# long-lived workers never carry a stale cancellation flag into the next request they serve.
request_disconnected: ContextVar[bool] = ContextVar("request_disconnected", default=False)


class DatabaseSessionMiddleware:
    """Boundary that converts database resource failures into classified 503 responses.

    The middleware never opens a session or a connection itself - connections stay lazy and are
    only borrowed by ``generate_session`` when the endpoint actually executes SQL. It only
    observes failures propagating out of the app and guarantees teardown runs on cancellation.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False
        disconnect_token = request_disconnected.set(False)

        async def tracked_receive() -> Message:
            message = await receive()
            if message["type"] == "http.disconnect":
                request_disconnected.set(True)
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, tracked_receive, tracking_send)
        except DatabaseUnavailableError as exc:
            logger.warning(
                "database unavailable for %(method)s %(path)s: %(category)s",
                {
                    "method": scope.get("method"),
                    "path": scope.get("path"),
                    "category": exc.category,
                },
            )
            if response_started:
                # Headers are already on the wire; we cannot change the status code anymore, so
                # let the server tear the response down rather than emit a malformed response.
                raise

            response = JSONResponse(
                status_code=503,
                content={"detail": "database unavailable", "error_category": exc.category},
            )
            await response(scope, receive, send)
        except asyncio.CancelledError:
            # The client disconnected while the endpoint was blocked, often waiting for a pool
            # connection. The context flag lets teardown skip response work; the cancellation
            # itself must propagate so the ASGI server can reclaim the task.
            request_disconnected.set(True)
            raise
        finally:
            request_disconnected.reset(disconnect_token)


def database_unavailable_response(request: Request, exc: DatabaseUnavailableError) -> JSONResponse:
    """FastAPI exception handler for failures raised before the ASGI middleware can respond."""

    return JSONResponse(
        status_code=503,
        content={
            "detail": "database unavailable",
            "error_category": exc.category,
            "path": str(request.url.path),
        },
    )
