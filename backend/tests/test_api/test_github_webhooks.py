import asyncio
import hmac
import json
import secrets
from hashlib import sha256
from unittest.mock import Mock
from uuid import UUID

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app.api.routes import github
from app.config import Settings
from app.main import app
from app.services.github.http import GitHubHTTP
from app.services.github.database import DatabaseUnavailable
from app.services.github.job_store import DeliveryConflict, GitHubJobStore, IntakeResult
from app.services.review_workflow import ReviewWorkflowService
from app.services.test_service import TestService as RuntimeTestService


URL = "/api/github/webhooks"
REPO = {"id": 21, "full_name": "example/project", "private": False}
DELIVERY_ID = "35c98919-dc5c-4c24-b1ee-fe7555a0c2d9"


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(scope="module")
def app_key(tmp_path_factory):
    path = tmp_path_factory.mktemp("webhook-key") / "generated.pem"
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return path


@pytest.fixture
def configured(monkeypatch, app_key):
    config = Settings(
        _env_file=None, github_enabled=True, github_app_id=9,
        database_url=None,
        github_app_private_key_file=app_key,
        github_allowed_repository_ids={21},
        github_webhook_secret=secrets.token_hex(32),
    )
    monkeypatch.setattr(github, "settings", config)
    return config


def headers(body, config, event="pull_request"):
    secret = config.github_webhook_secret.get_secret_value().encode()
    return {
        "X-GitHub-Event": event,
        "X-GitHub-Delivery": DELIVERY_ID,
        "X-Hub-Signature-256": "sha256=" + hmac.digest(secret, body, "sha256").hex(),
    }


def pull_payload():
    return {
        "action": "opened", "number": 2, "installation": {"id": 7}, "repository": dict(REPO),
        "pull_request": {
            "number": 2, "state": "open", "draft": False,
            "base": {"sha": "a" * 40, "repo": dict(REPO)},
            "head": {"sha": "b" * 40, "repo": dict(REPO)},
        },
    }


def post_event(client, config, payload, event="pull_request"):
    body = json.dumps(payload).encode()
    return client.post(URL, content=body, headers=headers(body, config, event))


def test_disabled_by_default_preserves_local_api(client, monkeypatch):
    monkeypatch.delenv("GITHUB_ENABLED", raising=False)
    defaults = Settings(_env_file=None)
    monkeypatch.setattr(github, "settings", defaults)
    assert not defaults.github_enabled
    assert client.post(URL).status_code == 404
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/repositories/inspect", params={"repository_path": "missing-repository"}).status_code == 400


def test_incomplete_configuration_is_retryable(client, monkeypatch):
    monkeypatch.setattr(github, "settings", Settings(_env_file=None, github_enabled=True))
    response = client.post(URL)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "github_configuration_unavailable"


def test_eligible_delivery_is_never_acknowledged_or_executed(client, configured, monkeypatch):
    effect = Mock(side_effect=AssertionError("webhook attempted external or execution side effect"))
    monkeypatch.setattr(GitHubHTTP, "request", effect)
    monkeypatch.setattr(ReviewWorkflowService, "run", effect)
    monkeypatch.setattr(RuntimeTestService, "execute_tests", effect)
    for _ in range(2):
        response = post_event(client, configured, pull_payload())
        assert response.status_code == 503
        assert response.headers["Retry-After"] == "60"
        assert response.json() == {"error": {"code": "durable_intake_unavailable", "retryable": True}}
    effect.assert_not_called()


def test_missing_invalid_and_modified_signatures(client, configured):
    body = json.dumps(pull_payload()).encode()
    signed = headers(body, configured)
    assert client.post(URL, content=body).status_code == 401
    assert client.post(URL, content=body, headers={"X-Hub-Signature-256": "sha1=bogus"}).status_code == 401
    assert client.post(URL, content=body + b" ", headers=signed).status_code == 401
    duplicate = list(signed.items()) + [("X-Hub-Signature-256", signed["X-Hub-Signature-256"])]
    assert client.post(URL, content=body, headers=duplicate).status_code == 401


def test_body_limit_with_and_without_content_length(client, configured):
    configured.github_webhook_max_bytes = 16
    body = b" " * 32
    signed = headers(body, configured)
    assert client.post(URL, content=body, headers=signed).status_code == 413
    request = client.build_request("POST", URL, content=iter([body[:12], body[12:]]), headers=signed)
    assert "content-length" not in request.headers
    assert client.send(request).status_code == 413


def test_webhook_stops_reading_when_asgi_stream_crosses_limit(configured):
    configured.github_webhook_max_bytes = 16
    body = b" " * 32
    frames = iter([body[:12], body[12:24], body[24:]])
    reads = []
    sent = []

    async def receive():
        chunk = next(frames)
        reads.append(chunk)
        assert len(reads) < 3, "Endpoint read past the size limit"
        return {"type": "http.request", "body": chunk, "more_body": True}

    async def send(message):
        sent.append(message)

    asyncio.run(app({
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "http", "path": URL,
        "root_path": "", "query_string": b"",
        "headers": [(key.lower().encode(), value.encode()) for key, value in headers(body, configured).items()],
    }, receive, send))
    assert [message["status"] for message in sent if message["type"] == "http.response.start"] == [413]
    assert len(reads) == 2


def test_signature_precedes_json_parsing_and_errors_are_sanitized(client, configured):
    body = b"{invalid JSON"
    response = client.post(URL, content=body, headers=headers(body, configured))
    assert response.status_code == 400
    assert response.json() == {"error": {"code": "invalid_payload", "retryable": False}}
    assert client.post(URL, content=body, headers=headers(b"{}", configured)).status_code == 401


@pytest.mark.parametrize("mutation", ["sha", "installation_id", "number", "repository", "action"])
def test_malformed_signed_pull_request(client, configured, mutation):
    payload = pull_payload()
    if mutation == "sha":
        payload["pull_request"]["head"]["sha"] = "main"
    elif mutation == "installation_id":
        payload["installation"]["id"] = True
    elif mutation == "number":
        payload["pull_request"]["number"] = 3
    elif mutation == "repository":
        payload["pull_request"]["base"]["repo"]["id"] = 22
    else:
        payload["action"] = "$unsupported"
    assert post_event(client, configured, payload).status_code == 400


def test_ignored_events(client, configured):
    payload = pull_payload()
    assert post_event(client, configured, {"ref": "refs/heads/main"}, "push").status_code == 204
    payload["action"] = "labeled"
    assert post_event(client, configured, payload).status_code == 204
    payload["action"] = "opened"
    configured.github_allowed_repository_ids = frozenset({22})
    assert post_event(client, configured, payload).status_code == 204
    configured.github_allowed_repository_ids = frozenset({21})
    payload["repository"]["private"] = True
    payload["pull_request"]["base"]["repo"]["private"] = True
    assert post_event(client, configured, payload).status_code == 204


def test_lifecycle_events_enforce_app_and_repository_scope(client, configured):
    payload = {"action": "deleted", "installation": {"id": 7, "app_id": 9}}
    assert post_event(client, configured, payload, "installation").status_code == 503
    payload["repositories"] = [{"id": 22}]
    assert post_event(client, configured, payload, "installation").status_code == 204
    payload.update(action="removed", repositories_added=[], repositories_removed=[{"id": 21}])
    assert post_event(client, configured, payload, "installation_repositories").status_code == 503
    payload["installation"]["app_id"] = 10
    assert post_event(client, configured, payload, "installation_repositories").status_code == 204


@pytest.mark.parametrize("event_header", ["push", "pull request", "pull_request,push"])
def test_signed_review_body_cannot_be_ignored_under_mismatched_header(client, configured, event_header):
    response = post_event(client, configured, pull_payload(), event_header)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_event_header"


def test_invalid_app_key_fails_closed_without_disclosing_contents(client, configured, tmp_path):
    marker = secrets.token_urlsafe(32)
    configured.github_app_private_key_file = tmp_path / "invalid.pem"
    configured.github_app_private_key_file.write_text(marker, encoding="utf-8")
    response = post_event(client, configured, pull_payload())
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "github_configuration_unavailable"
    assert marker not in response.text
    assert configured.github_webhook_secret.get_secret_value() not in repr(configured)


@pytest.fixture
def persisted(configured, monkeypatch):
    from pydantic import SecretStr

    configured.database_url = SecretStr(secrets.token_hex(32))
    persist = Mock(spec=GitHubJobStore.record_delivery, return_value=IntakeResult.ACCEPTED)
    monkeypatch.setattr(GitHubJobStore, "record_delivery", persist)
    return persist


def test_authenticated_intake_persists_only_normalized_metadata(client, configured, persisted, monkeypatch):
    forbidden = Mock(side_effect=AssertionError("Unexpected execution during intake"))
    monkeypatch.setattr(GitHubHTTP, "request", forbidden)
    monkeypatch.setattr(ReviewWorkflowService, "run", forbidden)
    monkeypatch.setattr(RuntimeTestService, "execute_tests", forbidden)
    payload = pull_payload()
    payload["pull_request"]["body"] = secrets.token_hex(32)
    payload["pull_request"]["head"]["sha"] = "B" * 40
    assert post_event(client, configured, payload).status_code == 202
    args, options = persisted.call_args
    assert args[:3] == (9, UUID(DELIVERY_ID), sha256(json.dumps(payload).encode()).digest())
    event = args[3]
    assert (event.kind, event.installation_id, event.repository_id, event.pull_number) == ("review", 7, 21, 2)
    assert (event.base_sha, event.head_sha) == ("a" * 40, "b" * 40)
    assert payload["pull_request"]["body"] not in repr(persisted.call_args)
    assert options == {"policy_version": 1, "replay_days": 30, "max_attempts": 5}
    forbidden.assert_not_called()


@pytest.mark.parametrize(("outcome", "status"), [
    (IntakeResult.DUPLICATE, 204),
    (DeliveryConflict("untrusted database detail"), 409),
    (DatabaseUnavailable("untrusted database detail"), 503),
])
def test_intake_storage_outcomes(client, configured, persisted, outcome, status):
    if isinstance(outcome, Exception):
        persisted.side_effect = outcome
    else:
        persisted.return_value = outcome
    response = post_event(client, configured, pull_payload())
    assert response.status_code == status
    assert "untrusted database detail" not in response.text
    assert ("Retry-After" in response.headers) == (status == 503)


@pytest.mark.parametrize("values", [[], ["bad"], [str(UUID(int=0))], [DELIVERY_ID, DELIVERY_ID]])
def test_malformed_delivery_identity_never_reaches_database(client, configured, persisted, values):
    body = json.dumps(pull_payload()).encode()
    signed = headers(body, configured)
    del signed["X-GitHub-Delivery"]
    request_headers = [*signed.items(), *(("X-GitHub-Delivery", value) for value in values)]
    response = client.post(URL, content=body, headers=request_headers)
    assert response.status_code == 400
    persisted.assert_not_called()


def test_ignored_and_unauthenticated_requests_do_not_use_storage(client, configured, persisted):
    assert post_event(client, configured, {"ref": "refs/heads/main"}, "push").status_code == 204
    assert client.post(URL, json=pull_payload()).status_code == 401
    persisted.assert_not_called()


def test_lifecycle_deliveries_queue_reconciliation(client, configured, persisted):
    payload = pull_payload()
    payload["action"] = "closed"
    payload["pull_request"]["state"] = "closed"
    assert post_event(client, configured, payload).status_code == 202
    event = persisted.call_args.args[3]
    assert (event.kind, event.repository_id, event.pull_number) == ("reconcile", 21, 2)

    removed = {"action": "removed", "installation": {"id": 7, "app_id": 9},
               "repositories_added": [], "repositories_removed": [{"id": 21}, {"id": 22}]}
    assert post_event(client, configured, removed, "installation_repositories").status_code == 202
    assert persisted.call_args.args[3].repository_ids == (21,)

    suspended = {"action": "suspend", "installation": {"id": 7, "app_id": 9}}
    assert post_event(client, configured, suspended, "installation").status_code == 202
    event = persisted.call_args.args[3]
    assert event.kind == "reconcile" and event.repository_id is None and event.repository_ids == ()
