from typing import TypeVar

from pydantic import BaseModel, TypeAdapter, ValidationError

from app.config import Settings
from app.schemas.github import InstallationRepositories, PullRequestDetails, PullRequestFile, Repository
from app.services.github.auth import GitHubAppAuth, InstallationToken
from app.services.github.http import GitHubError, GitHubHTTP


_Model = TypeVar("_Model", bound=BaseModel)
_FILES_PAGE = TypeAdapter(list[PullRequestFile])


class GitHubClient:
    MAX_PAGES = 30
    PAGE_SIZE = 100
    MAX_FILE_LIST_BYTES = 16 * 1024 * 1024

    def __init__(self, settings: Settings, *, http: GitHubHTTP | None = None):
        self._http = http if http is not None else GitHubHTTP(settings.github_api_version)
        self._auth = GitHubAppAuth(settings, self._http)

    @staticmethod
    def _parse(model: type[_Model], body: bytes) -> _Model:
        try:
            return model.model_validate_json(body)
        except ValidationError:
            raise GitHubError("invalid_api_response") from None

    def _get(self, installation_id, repository_id, path, *, params=None) -> tuple[bytes, bool]:
        token = self._auth.get_installation_token(installation_id, repository_id)
        try:
            return self._http.request("GET", path, token.value, params=params)
        except GitHubError as error:
            if error.code != "unauthenticated":
                raise
        token = self._auth.get_installation_token(installation_id, repository_id, rejected=token)
        return self._http.request("GET", path, token.value, params=params)

    def authorize_repository(self, installation_id: int, repository_id: int) -> None:
        if type(repository_id) is not int or repository_id <= 0:
            raise GitHubError("repository_not_allowed")
        body, has_next = self._get(
            installation_id, repository_id, "/installation/repositories", params={"per_page": 2},
        )
        allowed = self._parse(InstallationRepositories, body)
        if has_next or allowed.total_count != 1 or [repo.id for repo in allowed.repositories] != [repository_id]:
            raise GitHubError("repository_not_authorized")

    def snapshot_token(self, installation_id: int, repository_id: int) -> InstallationToken:
        self.authorize_repository(installation_id, repository_id)
        return self._auth.get_installation_token(installation_id, repository_id)

    def get_repository(self, installation_id: int, repository_id: int) -> Repository:
        self.authorize_repository(installation_id, repository_id)
        body, _ = self._get(installation_id, repository_id, f"/repositories/{repository_id}")
        repository = self._parse(Repository, body)
        if repository.id != repository_id:
            raise GitHubError("repository_not_authorized")
        if repository.private:
            raise GitHubError("private_repository_unsupported")
        return repository

    def _pull_request_route(self, installation_id, repository_id, number) -> str:
        if type(number) is not int or not 0 < number < 2**63:
            raise GitHubError("invalid_pull_request_number")
        repository = self.get_repository(installation_id, repository_id)
        return f"/repos/{repository.full_name}/pulls/{number}"

    def _pull_request(self, installation_id, repository_id, number, route) -> PullRequestDetails:
        body, _ = self._get(installation_id, repository_id, route)
        pull = self._parse(PullRequestDetails, body)
        if pull.base.repo.id != repository_id or pull.number != number or pull.base.repo.private:
            raise GitHubError("pull_request_identity_mismatch")
        return pull

    def get_pull_request(self, installation_id: int, repository_id: int, number: int) -> PullRequestDetails:
        route = self._pull_request_route(installation_id, repository_id, number)
        return self._pull_request(installation_id, repository_id, number, route)

    def list_pull_request_files(self, installation_id: int, repository_id: int, number: int) -> list[PullRequestFile]:
        route = self._pull_request_route(installation_id, repository_id, number)
        before = self._pull_request(installation_id, repository_id, number, route)
        if before.changed_files > self.PAGE_SIZE * self.MAX_PAGES:
            raise GitHubError("pagination_limit")
        files: list[PullRequestFile] = []
        total_bytes = 0
        for page in range(1, self.MAX_PAGES + 1):
            body, has_next = self._get(
                installation_id, repository_id, f"{route}/files",
                params={"page": page, "per_page": self.PAGE_SIZE},
            )
            total_bytes += len(body)
            if total_bytes > self.MAX_FILE_LIST_BYTES:
                raise GitHubError("response_too_large")
            try:
                page_files = _FILES_PAGE.validate_json(body)
            except ValidationError:
                raise GitHubError("invalid_api_response") from None
            if len(page_files) > self.PAGE_SIZE:
                raise GitHubError("invalid_api_response")
            files.extend(page_files)
            if not has_next:
                break
        else:
            raise GitHubError("pagination_limit")
        after = self._pull_request(installation_id, repository_id, number, route)
        if (before.base.sha, before.head.sha, before.changed_files) != (
            after.base.sha, after.head.sha, after.changed_files,
        ):
            raise GitHubError("pull_request_changed")
        if len(files) != after.changed_files or len({file.filename for file in files}) != len(files):
            raise GitHubError("incomplete_file_list")
        return files
