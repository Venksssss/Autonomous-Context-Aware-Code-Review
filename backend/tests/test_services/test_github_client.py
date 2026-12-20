import asyncio
import json
import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx
import jwt
import pytest
from pydantic import ValidationError
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.config import Settings
from app.services.github import auth, http
from app.services.github.auth import GitHubAppAuth
from app.services.github.client import GitHubClient
from app.services.github.http import GitHubError, GitHubHTTP


REPO = {"id": 21, "full_name": "example/project", "private": False}


@pytest.fixture(scope="module")
def test_key(tmp_path_factory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path_factory.mktemp("github-test") / "generated.pem"
    path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return path, key.public_key()


@pytest.fixture
def config(test_key):
    return Settings(
        _env_file=None, github_enabled=True, github_app_id=9,
        github_app_private_key_file=test_key[0], github_allowed_repository_ids={21},
        github_webhook_secret=secrets.token_hex(32),
    )


@pytest.fixture
def make_http(config):
    def make(handler):
        return GitHubHTTP(config.github_api_version, transport=httpx.MockTransport(handler))
    return make


def token_response(*, expires_in=3600):
    return httpx.Response(201, json={
        "token": secrets.token_urlsafe(32),
        "expires_at": datetime.fromtimestamp(time.time() + expires_in, timezone.utc).isoformat(),
        "permissions": {"metadata": "read", "contents": "read", "pull_requests": "read"},
    })


def assert_error(code, call):
    with pytest.raises(GitHubError) as raised:
        call()
    assert raised.value.code == code
    return raised.value


def test_signed_jwt_and_least_privilege_exchange(config, make_http, test_key):
    def handle(request):
        assert request.method == "POST"
        assert str(request.url) == "https://api.github.com/app/installations/7/access_tokens"
        assert request.headers["x-github-api-version"] == config.github_api_version
        claims = jwt.decode(request.headers["Authorization"][7:], test_key[1], algorithms=["RS256"])
        assert claims["iss"] == "9"
        now = time.time()
        assert now - 65 < claims["iat"] < now
        assert now < claims["exp"] < now + 600
        assert claims["exp"] - claims["iat"] == 540
        assert json.loads(request.content) == {
            "repository_ids": [21],
            "permissions": {"metadata": "read", "contents": "read", "pull_requests": "read"},
        }
        return token_response()

    service = GitHubAppAuth(config, make_http(handle))
    token = service.get_installation_token(7, 21)
    assert token.value not in repr(token)
    assert_error("repository_not_allowed", lambda: service.get_installation_token(7, 22))


def test_token_cache_expires_and_is_scoped_by_installation(config, make_http, monkeypatch):
    requests = []
    clock = [time.time()]
    monkeypatch.setattr(auth, "time", type("TestClock", (), {"time": staticmethod(lambda: clock[0])}))

    def handle(request):
        requests.append(request.url.path)
        return httpx.Response(201, json={
            "token": secrets.token_hex(),
            "expires_at": datetime.fromtimestamp(clock[0] + 120, timezone.utc).isoformat(),
            "permissions": {"metadata": "read", "contents": "read", "pull_requests": "read"},
        })

    service = GitHubAppAuth(config, make_http(handle))
    first = service.get_installation_token(7, 21)
    assert service.get_installation_token(7, 21) is first
    assert service.get_installation_token(8, 21) is not first
    clock[0] += 61
    assert service.get_installation_token(7, 21) is not first
    assert requests == [
        "/app/installations/7/access_tokens", "/app/installations/8/access_tokens",
        "/app/installations/7/access_tokens",
    ]


def test_concurrent_refresh_coalesces_even_for_rejected_token(config, make_http):
    calls = []

    def handle(request):
        calls.append(request)
        time.sleep(0.01)
        return token_response()

    service = GitHubAppAuth(config, make_http(handle))
    first = service.get_installation_token(7, 21)
    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: service.get_installation_token(7, 21, rejected=first), range(16)))
    assert len(calls) == 2
    assert all(token is results[0] and token is not first for token in results)


def test_invalid_key_and_token_response_are_sanitized(config, make_http, tmp_path):
    marker = secrets.token_urlsafe(32)
    transport = make_http(lambda _: httpx.Response(201, json={"token": marker, "expires_at": marker}))
    service = GitHubAppAuth(config, transport)
    error = assert_error("invalid_token_response", lambda: service.get_installation_token(7, 21))
    assert marker not in str(error)
    assert error.__context__ is None
    config.github_app_private_key_file = tmp_path / "missing.pem"
    assert_error("app_signing_failed", service.create_app_jwt)


def test_expired_exchange_response_fails_closed(config, make_http):
    service = GitHubAppAuth(config, make_http(lambda _: token_response(expires_in=-1)))
    assert_error("invalid_token_response", lambda: service.get_installation_token(7, 21))


def test_timeout_retries_are_bounded_and_errors_redacted(make_http, monkeypatch):
    async def skip_wait(_):
        pass

    monkeypatch.setattr(http.asyncio, "sleep", skip_wait)
    secret = secrets.token_urlsafe(32)
    requests = []

    def handle(request):
        requests.append(request)
        raise httpx.ReadTimeout(secret, request=request)

    transport = make_http(handle)
    error = assert_error("timeout", lambda: transport.request("GET", "/installation/repositories", secret))
    assert secret not in str(error)
    assert error.__context__ is None
    assert len(requests) == 3
    assert requests[0].extensions["timeout"] == {"connect": 3.0, "read": 5.0, "write": 5.0, "pool": 5.0}


@pytest.mark.parametrize(("status", "headers", "body", "delay"), [
    (429, {"Retry-After": "30"}, "", 30),
    (403, {"X-RateLimit-Remaining": "0"}, "", 60),
    (403, {}, "You have exceeded a secondary rate limit.", 60),
])
def test_rate_limit_is_reported_without_hammering(make_http, status, headers, body, delay):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(status, headers=headers, text=body)

    transport = make_http(handle)
    error = assert_error("rate_limited", lambda: transport.request("GET", "/installation/repositories", secrets.token_hex()))
    assert error.retry_after == delay
    assert len(requests) == 1


def test_short_retry_after_is_honored(make_http, monkeypatch):
    sleeps = []

    async def record_wait(delay):
        sleeps.append(delay)

    monkeypatch.setattr(http.asyncio, "sleep", record_wait)
    responses = iter([httpx.Response(429, headers={"Retry-After": "1"}), httpx.Response(200, json={})])
    transport = make_http(lambda _: next(responses))
    assert transport.request("GET", "/installation/repositories", secrets.token_hex()) == (b"{}", False)
    assert sleeps == [1.0]


def test_untrusted_redirect_and_write_operations_are_blocked(make_http):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(307, headers={"Location": "https://example.invalid/collect"})

    transport = make_http(handle)
    token = secrets.token_hex()
    assert_error("unexpected_redirect", lambda: transport.request("GET", "/installation/repositories", token))
    assert_error("unsupported_api_operation", lambda: transport.request("POST", "/repos/a/b/pulls/1/reviews", token))
    assert len(requests) == 1
    assert requests[0].url.host == "api.github.com"


def test_api_response_size_limit(make_http, monkeypatch):
    monkeypatch.setattr(GitHubHTTP, "MAX_RESPONSE_BYTES", 8)
    transport = make_http(lambda _: httpx.Response(200, content=b"123456789"))
    assert_error("response_too_large", lambda: transport.request("GET", "/installation/repositories", secrets.token_hex()))


def github_handler(request):
    path = request.url.path
    if path == "/app/installations/7/access_tokens":
        return token_response()
    if path == "/installation/repositories":
        return httpx.Response(200, json={"total_count": 1, "repositories": [REPO]})
    if path == "/repositories/21":
        return httpx.Response(200, json=REPO)
    if path == "/repos/example/project/pulls/2":
        return httpx.Response(200, json={
            "number": 2, "draft": False, "state": "open", "changed_files": 2,
            "base": {"sha": "a" * 40, "repo": REPO},
            "head": {"sha": "b" * 40, "repo": REPO},
        })
    if path == "/repos/example/project/pulls/2/files":
        page = request.url.params["page"]
        headers = {"Link": '<https://example.invalid/intercept>; rel="next"'} if page == "1" else {}
        return httpx.Response(200, headers=headers, json=[
            {"filename": f"page{page}.py", "status": "modified", "additions": 2, "deletions": 1},
        ])
    raise AssertionError("Unexpected GitHub API path")


def test_typed_reads_and_safe_pagination(config, make_http):
    requests = []

    def handle(request):
        requests.append(request)
        return github_handler(request)

    client = GitHubClient(config, http=make_http(handle))
    assert client.get_repository(7, 21).full_name == "example/project"
    assert client.get_pull_request(7, 21, 2).head.sha == "b" * 40
    assert [entry.filename for entry in client.list_pull_request_files(7, 21, 2)] == ["page1.py", "page2.py"]
    assert all(req.url.host == "api.github.com" for req in requests)
    assert [req.url.path for req in requests if req.method != "GET"] == ["/app/installations/7/access_tokens"]


def test_rejects_installation_repository_mismatch(config, make_http):
    def handle(request):
        if request.url.path == "/installation/repositories":
            return httpx.Response(200, json={"total_count": 1, "repositories": [{"id": 22}]})
        return github_handler(request)

    client = GitHubClient(config, http=make_http(handle))
    assert_error("repository_not_authorized", lambda: client.get_repository(7, 21))


def test_api_401_refreshes_once(config, make_http):
    seen = []

    def handle(request):
        if request.url.path == "/installation/repositories":
            seen.append(request.headers["Authorization"])
            return httpx.Response(401)
        return github_handler(request)

    client = GitHubClient(config, http=make_http(handle))
    assert_error("unauthenticated", lambda: client.get_repository(7, 21))
    assert len(seen) == len(set(seen)) == 2


def test_pagination_limit(config, make_http, monkeypatch):
    monkeypatch.setattr(GitHubClient, "MAX_PAGES", 1)
    client = GitHubClient(config, http=make_http(github_handler))
    assert_error("pagination_limit", lambda: client.list_pull_request_files(7, 21, 2))


def test_pagination_rejects_snapshot_change(config, make_http):
    reads = 0

    def handle(request):
        nonlocal reads
        response = github_handler(request)
        if request.url.path.endswith("/pulls/2"):
            reads += 1
            if reads == 2:
                payload = response.json()
                payload["head"]["sha"] = "c" * 40
                return httpx.Response(200, json=payload)
        return response

    client = GitHubClient(config, http=make_http(handle))
    assert_error("pull_request_changed", lambda: client.list_pull_request_files(7, 21, 2))


def test_repository_cache_isolation(config, make_http):
    config.github_allowed_repository_ids = frozenset({21, 22})
    scoped = []

    def handle(request):
        scoped.append(json.loads(request.content)["repository_ids"])
        return token_response()

    service = GitHubAppAuth(config, make_http(handle))
    first = service.get_installation_token(7, 21)
    second = service.get_installation_token(7, 22)
    assert first.value != second.value
    assert service.get_installation_token(7, 21) is first
    assert service.get_installation_token(7, 22) is second
    assert scoped == [[21], [22]]


def test_concurrent_failed_refresh_recovers(config, make_http):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(503) if len(calls) == 2 else token_response()

    service = GitHubAppAuth(config, make_http(handle))
    rejected = service.get_installation_token(7, 21)

    def refresh(_):
        try:
            return service.get_installation_token(7, 21, rejected=rejected)
        except GitHubError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=8) as executor:
        outcomes = list(executor.map(refresh, range(12)))
    tokens = [outcome for outcome in outcomes if outcome != "upstream_unavailable"]
    assert len(calls) == 3 and len(tokens) == 11
    assert all(token is tokens[0] and token is not rejected for token in tokens)


def test_rejects_out_of_scope_permissions(config, make_http):
    def handle(_):
        data = token_response().json()
        data["permissions"]["pull_requests"] = "write"
        return httpx.Response(201, json=data)

    service = GitHubAppAuth(config, make_http(handle))
    assert_error("invalid_token_response", lambda: service.get_installation_token(7, 21))


@pytest.mark.parametrize("installation_id", [True, "7", 7.5, 0, 2**63])
def test_invalid_installation_id_never_reaches_transport(config, make_http, installation_id):
    def unexpected_request(_):
        pytest.fail("Invalid identifier reached GitHub transport")

    service = GitHubAppAuth(config, make_http(unexpected_request))
    assert_error("invalid_installation_id", lambda: service.get_installation_token(installation_id, 21))


def test_deadline_covers_wait_for_response_headers(make_http, monkeypatch):
    requests = []

    async def wait_for_headers(request):
        requests.append(request)
        await asyncio.Event().wait()

    monkeypatch.setattr(GitHubHTTP, "REQUEST_DEADLINE", 0.05)
    transport = make_http(wait_for_headers)
    assert_error("timeout", lambda: transport.request("GET", "/installation/repositories", secrets.token_hex()))
    assert len(requests) == 1


def test_excessive_rate_limit_reset_cannot_sleep(make_http, monkeypatch):
    async def unexpected_wait(_):
        pytest.fail("Excessive rate-limit wait")

    monkeypatch.setattr(http.asyncio, "sleep", unexpected_wait)
    transport = make_http(lambda _: httpx.Response(403, headers={
        "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(int(time.time()) + 8_640_000),
    }))
    error = assert_error("rate_limited", lambda: transport.request("GET", "/installation/repositories", secrets.token_hex()))
    assert error.retry_after > 8_639_900


def test_transport_error_does_not_render_credentials(make_http, monkeypatch):
    import traceback

    async def skip_wait(_):
        pass

    monkeypatch.setattr(http.asyncio, "sleep", skip_wait)
    secret = secrets.token_urlsafe(32)

    def fail(request):
        raise httpx.ReadError(secret, request=request)

    transport = make_http(fail)
    error = assert_error("network_error", lambda: transport.request("GET", "/installation/repositories", secret))
    assert error.__context__ is None
    assert secret not in "".join(traceback.format_exception(error))


@pytest.mark.parametrize("app_id", [True, 9.0, "9.0"])
def test_invalid_app_id_configuration(app_id):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, github_app_id=app_id)


def test_incomplete_pr_file_list_fails_closed(config, make_http):
    def handle(request):
        if request.url.path.endswith("/files"):
            return httpx.Response(200, json=[])
        return github_handler(request)

    client = GitHubClient(config, http=make_http(handle))
    assert_error("incomplete_file_list", lambda: client.list_pull_request_files(7, 21, 2))
