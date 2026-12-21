import re
from hashlib import sha256
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.config import settings
from app.services.github.auth import load_app_private_key
from app.services.github.database import DatabaseUnavailable, GitHubDatabase
from app.services.github.http import GitHubError
from app.services.github.job_store import DeliveryConflict, GitHubJobStore, IntakeResult
from app.services.github.webhook import EventHeaderMismatch, classify_event, has_signature_format, verify_signature


router = APIRouter()


def _error(status: int, code: str, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"error": {"code": code, "retryable": retryable}},
        headers={"Retry-After": "60"} if retryable else None,
    )


@router.post("/webhooks", status_code=204, response_class=Response, responses={
    202: {"description": "Delivery and job durably committed"},
    400: {"description": "Invalid webhook payload"},
    401: {"description": "Missing or invalid signature"},
    404: {"description": "GitHub integration disabled"},
    409: {"description": "Delivery identity or event conflict"},
    413: {"description": "Webhook body exceeds limit"},
    503: {"description": "GitHub configuration or durable intake unavailable"},
})
async def receive_webhook(request: Request) -> Response:
    if not settings.github_enabled:
        return _error(404, "github_disabled")
    secret = settings.github_webhook_secret
    key_file = settings.github_app_private_key_file
    if secret is None or key_file is None or not settings.github_configured():
        return _error(503, "github_configuration_unavailable", retryable=True)
    signatures = request.headers.getlist("x-hub-signature-256")
    if len(signatures) != 1 or not has_signature_format(signatures[0]):
        return _error(401, "invalid_signature")
    limit = settings.github_webhook_max_bytes
    lengths = request.headers.getlist("content-length")
    if lengths:
        length = lengths[0]
        if len(lengths) != 1 or not length.isascii() or not length.isdecimal():
            return _error(400, "invalid_content_length")
        length = length.lstrip("0") or "0"
        if len(length) > len(str(limit)) or int(length) > limit:
            return _error(413, "body_too_large")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                return _error(413, "body_too_large")
            body.extend(chunk)
    except ClientDisconnect:
        return _error(400, "incomplete_body")
    raw = bytes(body)
    if not verify_signature(raw, signatures[0], secret.get_secret_value()):
        return _error(401, "invalid_signature")
    event_types = request.headers.getlist("x-github-event")
    if len(event_types) != 1 or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", event_types[0]):
        return _error(400, "invalid_event_header")
    try:
        event = classify_event(event_types[0], raw, settings)
    except ValidationError:
        return _error(400, "invalid_payload")
    except EventHeaderMismatch:
        return _error(400, "invalid_event_header")
    try:
        await run_in_threadpool(load_app_private_key, key_file)
    except GitHubError:
        return _error(503, "github_configuration_unavailable", retryable=True)
    if event is None:
        return Response(status_code=204)
    dsn = settings.database_url
    if dsn is None or not dsn.get_secret_value().strip():
        return _error(503, "durable_intake_unavailable", retryable=True)
    deliveries = request.headers.getlist("x-github-delivery")
    if len(deliveries) != 1 or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", deliveries[0],
    ):
        return _error(400, "invalid_delivery_id")
    delivery_id = UUID(deliveries[0])
    if not delivery_id.int:
        return _error(400, "invalid_delivery_id")
    store = GitHubJobStore(GitHubDatabase(dsn))
    try:
        result = await run_in_threadpool(
            store.record_delivery, settings.github_app_id, delivery_id, sha256(raw).digest(), event,
            policy_version=settings.github_review_policy_version,
            replay_days=settings.github_delivery_replay_days, max_attempts=settings.github_job_max_attempts,
        )
    except DeliveryConflict:
        return _error(409, "delivery_conflict")
    except DatabaseUnavailable:
        return _error(503, "durable_intake_unavailable", retryable=True)
    return Response(status_code=202 if result is IntakeResult.ACCEPTED else 204)
