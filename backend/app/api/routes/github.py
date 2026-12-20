import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from app.config import settings
from app.services.github.auth import load_app_private_key
from app.services.github.http import GitHubError
from app.services.github.webhook import EventHeaderMismatch, has_signature_format, is_eligible_event, verify_signature


router = APIRouter()


def _error(status: int, code: str, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status, content={"error": {"code": code, "retryable": retryable}},
        headers={"Retry-After": "60"} if retryable else None,
    )


@router.post("/webhooks", status_code=204, response_class=Response, responses={
    400: {"description": "Invalid webhook payload"},
    401: {"description": "Missing or invalid signature"},
    404: {"description": "GitHub integration disabled"},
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
        eligible = is_eligible_event(event_types[0], raw, settings)
    except ValidationError:
        return _error(400, "invalid_payload")
    except EventHeaderMismatch:
        return _error(400, "invalid_event_header")
    try:
        await run_in_threadpool(load_app_private_key, key_file)
    except GitHubError:
        return _error(503, "github_configuration_unavailable", retryable=True)
    if eligible:
        return _error(503, "durable_intake_unavailable", retryable=True)
    return Response(status_code=204)
