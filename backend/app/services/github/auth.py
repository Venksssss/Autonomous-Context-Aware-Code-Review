import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from threading import Lock

import jwt
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from pydantic import AwareDatetime, BaseModel, Field, SecretStr, ValidationError

from app.config import Settings
from app.services.github.http import GitHubError, GitHubHTTP


class _TokenResponse(BaseModel):
    token: SecretStr
    expires_at: AwareDatetime = Field(strict=True)
    permissions: dict[str, str]


def load_app_private_key(path: Path) -> RSAPrivateKey:
    try:
        if not path.is_file():
            raise ValueError("Expected a regular key file")
        with path.open("rb") as key_file:
            pem = key_file.read(16_385)
        if len(pem) > 16_384:
            raise ValueError("App key exceeds size limit")
        key = load_pem_private_key(pem, password=None)
        if not isinstance(key, RSAPrivateKey) or key.key_size < 2048:
            raise ValueError("Expected an RSA key of at least 2048 bits")
        return key
    except (OSError, ValueError, TypeError, UnsupportedAlgorithm):
        pass
    raise GitHubError("app_signing_failed")


@dataclass(frozen=True, eq=False)
class InstallationToken:
    value: str = field(repr=False)
    expires_at: datetime


class GitHubAppAuth:
    _PERMISSIONS = {"metadata": "read", "contents": "read", "pull_requests": "read"}
    _REFRESH_MARGIN = 60
    _MAX_TOKEN_LIFETIME = 3600 + _REFRESH_MARGIN
    _MAX_CACHED_TOKENS = 64

    def __init__(self, settings: Settings, http: GitHubHTTP):
        self._settings = settings
        self._http = http
        self._tokens: OrderedDict[tuple[int, int], InstallationToken] = OrderedDict()
        self._lock = Lock()

    def create_app_jwt(self) -> str:
        key_file = self._settings.github_app_private_key_file
        app_id = self._settings.github_app_id
        if key_file is None or app_id is None:
            raise GitHubError("app_auth_unconfigured")
        private_key = load_app_private_key(key_file)
        try:
            now = int(time.time())
            return jwt.encode({"iss": str(app_id), "iat": now - 60, "exp": now + 480}, private_key, algorithm="RS256")
        except (OSError, ValueError, TypeError, jwt.PyJWTError):
            pass
        raise GitHubError("app_signing_failed")

    def get_installation_token(
        self, installation_id: int, repository_id: int, *, rejected: InstallationToken | None = None,
    ) -> InstallationToken:
        if not self._settings.github_enabled or not self._settings.github_configured():
            raise GitHubError("app_auth_unconfigured")
        if type(installation_id) is not int or not 0 < installation_id < 2**63:
            raise GitHubError("invalid_installation_id")
        if type(repository_id) is not int or repository_id not in self._settings.github_allowed_repository_ids:
            raise GitHubError("repository_not_allowed")
        key = installation_id, repository_id
        with self._lock:
            cached = self._tokens.get(key)
            if cached and cached is not rejected and cached.expires_at.timestamp() > time.time() + self._REFRESH_MARGIN:
                self._tokens.move_to_end(key)
                return cached
            self._tokens.pop(key, None)
            body, _ = self._http.request(
                "POST", f"/app/installations/{installation_id}/access_tokens", self.create_app_jwt(),
                payload={"repository_ids": [repository_id], "permissions": self._PERMISSIONS},
            )
            try:
                response = _TokenResponse.model_validate_json(body)
            except ValidationError:
                response = None
            if response is None:
                raise GitHubError("invalid_token_response")
            value = response.token.get_secret_value()
            remaining = response.expires_at.timestamp() - time.time()
            if (
                not value or len(value) > 16_384 or any(not 33 <= ord(char) <= 126 for char in value)
                or not self._REFRESH_MARGIN < remaining <= self._MAX_TOKEN_LIFETIME
                or response.permissions != self._PERMISSIONS
            ):
                raise GitHubError("invalid_token_response")
            token = InstallationToken(value, response.expires_at)
            self._tokens[key] = token
            if len(self._tokens) > self._MAX_CACHED_TOKENS:
                self._tokens.popitem(last=False)
            return token
