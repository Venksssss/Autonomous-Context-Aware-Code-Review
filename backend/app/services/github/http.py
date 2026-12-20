import asyncio
import math
import re
import time
from email.utils import parsedate_to_datetime

import httpx


class GitHubError(Exception):
    """Safe error category with optional retry timing."""

    def __init__(self, code: str, retry_after: float | None = None):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


class GitHubHTTP:
    ORIGIN = "https://api.github.com"
    MAX_RESPONSE_BYTES = 2 * 1024 * 1024
    MAX_RETRY_WAIT = 2.0
    REQUEST_DEADLINE = 20.0
    TIMEOUT = httpx.Timeout(5.0, connect=3.0)

    def __init__(self, api_version: str, *, transport: httpx.AsyncBaseTransport | None = None):
        self._transport = transport
        self._api_version = api_version

    @staticmethod
    def _rate_limit_delay(headers: httpx.Headers) -> float | None:
        retry_after = headers.get("Retry-After")
        if retry_after is not None:
            try:
                delay = float(retry_after)
                if math.isfinite(delay) and delay >= 0:
                    return delay
            except ValueError:
                try:
                    return max(0, parsedate_to_datetime(retry_after).timestamp() - time.time())
                except (TypeError, ValueError, OverflowError, OSError):
                    pass
        if headers.get("X-RateLimit-Remaining") == "0":
            try:
                reset = float(headers["X-RateLimit-Reset"])
                if math.isfinite(reset):
                    return max(0, reset - time.time())
            except (KeyError, ValueError):
                pass
        return None

    def request(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: dict[str, int] | None = None,
        payload: dict | None = None,
    ) -> tuple[bytes, bool]:
        if not re.fullmatch(r"/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", path) or any(
            part in {".", ".."} for part in path.split("/")
        ):
            raise GitHubError("invalid_api_path")
        if method != "GET" and not (
            method == "POST" and re.fullmatch(r"/app/installations/[1-9][0-9]*/access_tokens", path)
        ):
            raise GitHubError("unsupported_api_operation")
        # The synchronous client is for worker threads. The async transport
        # lets the deadline cover header reads, body reads, and retry waits.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise GitHubError("sync_client_on_event_loop")
        try:
            return asyncio.run(self._request(method, path, token, params, payload))
        except TimeoutError:
            pass
        raise GitHubError("timeout")

    async def _request(self, method, path, token, params, payload) -> tuple[bytes, bool]:
        async with asyncio.timeout(self.REQUEST_DEADLINE):
            async with httpx.AsyncClient(
                transport=self._transport, trust_env=False, follow_redirects=False,
            ) as client:
                return await self._retry(client, method, path, token, params, payload)

    async def _retry(self, client, method, path, token, params, payload) -> tuple[bytes, bool]:
        # Do not retry an ambiguous non-idempotent token exchange.
        attempts = 3 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                return await self._request_once(client, method, path, token, params, payload)
            except GitHubError as error:
                if error.code not in {"timeout", "network_error", "upstream_unavailable", "rate_limited"}:
                    raise
                delay = error.retry_after if error.retry_after is not None else 0.25 * 2**attempt
                if attempt == attempts - 1 or delay > self.MAX_RETRY_WAIT:
                    raise
                await asyncio.sleep(delay)
        raise AssertionError("GitHub request attempt loop exhausted")

    async def _request_once(self, client, method, path, token, params, payload) -> tuple[bytes, bool]:
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Accept-Encoding": "identity",
            "X-GitHub-Api-Version": self._api_version,
        }
        try:
            async with client.stream(
                method, self.ORIGIN + path, headers=headers, params=params, json=payload,
                timeout=self.TIMEOUT, follow_redirects=False,
            ) as response:
                status = response.status_code
                retry_after = self._rate_limit_delay(response.headers)
                if 300 <= status < 400:
                    raise GitHubError("unexpected_redirect")
                if status == 401:
                    raise GitHubError("unauthenticated")
                if status == 429 or (
                    status == 403 and (
                        retry_after is not None
                        or response.headers.get("X-RateLimit-Remaining") == "0"
                    )
                ):
                    raise GitHubError("rate_limited", retry_after if retry_after is not None else 60)
                # Some secondary-limit 403s have neither retry header nor an exhausted quota.
                if status in {200, 201, 403}:
                    body = await self._read_body(response)
                    if status == 403:
                        if b"secondary rate limit" in body.lower():
                            raise GitHubError("rate_limited", 60)
                        raise GitHubError("forbidden")
                    return body, "next" in response.links
                if status == 404:
                    raise GitHubError("not_found")
                if status in {408, 500, 502, 503, 504}:
                    raise GitHubError("upstream_unavailable", retry_after)
                raise GitHubError("request_rejected")
        except httpx.TimeoutException:
            code = "timeout"
        except httpx.HTTPError:
            code = "network_error"
        # Keep the HTTPX exception, including its request object, out of the error chain.
        raise GitHubError(code)

    async def _read_body(self, response: httpx.Response) -> bytes:
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise GitHubError("unexpected_content_encoding")
        body = bytearray()
        chunks = response.aiter_bytes() if response.is_stream_consumed else response.aiter_raw()
        async for chunk in chunks:
            if len(body) + len(chunk) > self.MAX_RESPONSE_BYTES:
                raise GitHubError("response_too_large")
            body.extend(chunk)
        return bytes(body)
