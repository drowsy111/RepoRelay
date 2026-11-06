from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, NoReturn
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from reporelay.config import Settings
from reporelay.db import create_database_engine, database_ready
from reporelay.ingest import ingest_event
from reporelay.management import Action, manage_ticket, retry_event_authorization
from reporelay.queries import event_details, ticket_audit, ticket_details
from reporelay.security import verify_operator, verify_webhook_signature

logger = logging.getLogger(__name__)


class ManagementInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=0, strict=True)


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant: {value}")


def _database_unavailable() -> HTTPException:
    logger.error("database operation failed")
    return HTTPException(status_code=503, detail="database unavailable")


def create_app(
    settings: Settings | None = None, engine: Engine | None = None
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configured = settings if settings is not None else Settings.from_env()
        database_engine = (
            engine
            if engine is not None
            else create_database_engine(configured.database)
        )
        app.state.settings = configured
        app.state.engine = database_engine
        try:
            yield
        finally:
            if engine is None:
                database_engine.dispose()

    app = FastAPI(title="RepoRelay shadow service", lifespan=lifespan)

    def authenticate(
        request: Request, authorization: str | None = Header(default=None)
    ) -> None:
        if not verify_operator(
            authorization, request.app.state.settings.operator_token
        ):
            raise HTTPException(
                status_code=401, detail="operator authentication required"
            )

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def ready(request: Request) -> dict[str, str]:
        try:
            if not database_ready(request.app.state.engine):
                raise HTTPException(
                    status_code=503, detail="database migration not ready"
                )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        return {"status": "ready"}

    @app.post("/webhooks/github", status_code=202)
    async def webhook(request: Request) -> JSONResponse:
        configured: Settings = request.app.state.settings
        length = request.headers.get("content-length")
        if length is not None:
            try:
                content_length = int(length)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail="invalid content length"
                ) from exc
            if content_length < 0:
                raise HTTPException(status_code=400, detail="invalid content length")
            if content_length > configured.max_body_bytes:
                raise HTTPException(status_code=413, detail="request body too large")
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > configured.max_body_bytes:
                raise HTTPException(status_code=413, detail="request body too large")
            body.extend(chunk)
        raw_body = bytes(body)
        if not verify_webhook_signature(
            raw_body,
            request.headers.get("x-hub-signature-256"),
            configured.webhook_secret,
        ):
            raise HTTPException(status_code=401, detail="invalid webhook signature")

        delivery_id = request.headers.get("x-github-delivery", "")
        event_type = request.headers.get("x-github-event", "")
        if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", delivery_id):
            raise HTTPException(status_code=400, detail="invalid delivery ID")
        if not re.fullmatch(r"[a-z0-9_]{1,64}", event_type):
            raise HTTPException(status_code=400, detail="invalid event type")
        try:
            payload = json.loads(
                raw_body.decode("utf-8"), parse_constant=_invalid_constant
            )
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            raise HTTPException(status_code=400, detail="invalid JSON") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON object required")
        try:
            result = await run_in_threadpool(
                ingest_event,
                request.app.state.engine,
                configured,
                delivery_id,
                event_type,
                payload,
                raw_body,
            )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        if result.status == "conflict":
            raise HTTPException(
                status_code=409, detail="delivery ID conflicts with existing body"
            )
        return JSONResponse(
            status_code=202,
            content={"status": result.status, "event_id": str(result.event_id)},
        )

    @app.get("/events", dependencies=[Depends(authenticate)])
    def get_event(
        request: Request,
        source_id: str = Query(min_length=1, max_length=64),
        delivery_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, Any]:
        if source_id != request.app.state.settings.source_id:
            raise HTTPException(status_code=404, detail="event not found")
        try:
            result = event_details(
                request.app.state.engine,
                source_id,
                delivery_id,
                request.app.state.settings.execution_profile,
            )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        if result is None:
            raise HTTPException(status_code=404, detail="event not found")
        return result

    @app.get("/tickets/{ticket_id}", dependencies=[Depends(authenticate)])
    def get_ticket(ticket_id: UUID, request: Request) -> dict[str, Any]:
        try:
            result = ticket_details(
                request.app.state.engine,
                ticket_id,
                request.app.state.settings.execution_profile,
                request.app.state.settings.source_id,
            )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        if result is None:
            raise HTTPException(status_code=404, detail="ticket not found")
        return result

    @app.get("/tickets/{ticket_id}/audit", dependencies=[Depends(authenticate)])
    def get_audit(ticket_id: UUID, request: Request) -> list[dict[str, Any]]:
        try:
            result = ticket_audit(
                request.app.state.engine,
                ticket_id,
                request.app.state.settings.execution_profile,
                request.app.state.settings.source_id,
            )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        if result is None:
            raise HTTPException(status_code=404, detail="ticket not found")
        return result

    def apply_management(
        action: Action,
        ticket_id: UUID,
        payload: ManagementInput,
        request: Request,
        idempotency_key: str | None,
    ) -> JSONResponse:
        if idempotency_key is None or not re.fullmatch(
            r"[A-Za-z0-9._:-]{1,128}", idempotency_key
        ):
            raise HTTPException(status_code=400, detail="invalid idempotency key")
        try:
            result = manage_ticket(
                request.app.state.engine,
                request.app.state.settings,
                ticket_id,
                action,
                idempotency_key,
                payload.expected_version,
            )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        return JSONResponse(status_code=result.status_code, content=result.body)

    @app.post("/tickets/{ticket_id}/cancel", dependencies=[Depends(authenticate)])
    def cancel_ticket(
        ticket_id: UUID,
        payload: ManagementInput,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return apply_management("cancel", ticket_id, payload, request, idempotency_key)

    @app.post("/tickets/{ticket_id}/retry", dependencies=[Depends(authenticate)])
    def retry_ticket(
        ticket_id: UUID,
        payload: ManagementInput,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        return apply_management("retry", ticket_id, payload, request, idempotency_key)

    @app.post(
        "/events/{event_id}/retry-authorization", dependencies=[Depends(authenticate)]
    )
    def retry_authorization(
        event_id: UUID,
        payload: ManagementInput,
        request: Request,
        idempotency_key: str | None = Header(default=None),
    ) -> JSONResponse:
        if idempotency_key is None or not re.fullmatch(
            r"[A-Za-z0-9._:-]{1,128}", idempotency_key
        ):
            raise HTTPException(status_code=400, detail="invalid idempotency key")
        try:
            result = retry_event_authorization(
                request.app.state.engine,
                request.app.state.settings,
                event_id,
                idempotency_key,
                payload.expected_version,
            )
        except SQLAlchemyError as exc:
            raise _database_unavailable() from exc
        return JSONResponse(status_code=result.status_code, content=result.body)

    return app


app = create_app()
