from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator


GitHubID = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
CommitSHA = Annotated[str, StringConstraints(pattern=r"^[0-9a-fA-F]{40}$")]
Action = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class RepositoryID(BaseModel):
    id: GitHubID


class Repository(RepositoryID):
    full_name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=201)]
    private: bool = Field(strict=True)

    @model_validator(mode="after")
    def validate_name(self) -> Self:
        if any(part in {".", ".."} or len(part) > 100 for part in self.full_name.split("/")):
            raise ValueError("Invalid repository name")
        return self


class Installation(RepositoryID):
    pass


class AppInstallation(Installation):
    app_id: GitHubID


class BaseRef(BaseModel):
    sha: CommitSHA
    repo: Repository


class HeadRef(BaseModel):
    sha: CommitSHA
    repo: Repository | None


class PullRequest(BaseModel):
    number: GitHubID
    state: Literal["open", "closed"]
    draft: bool = Field(strict=True)
    base: BaseRef
    head: HeadRef


class PullRequestDetails(PullRequest):
    changed_files: Annotated[int, Field(strict=True, ge=0)]


class PullRequestEvent(BaseModel):
    action: Action
    installation: Installation
    repository: Repository
    number: GitHubID
    pull_request: PullRequest

    @model_validator(mode="after")
    def validate_identity(self) -> Self:
        if self.number != self.pull_request.number or self.repository != self.pull_request.base.repo:
            raise ValueError("Inconsistent pull request identity")
        return self


class InstallationEvent(BaseModel):
    action: Action
    installation: AppInstallation
    repositories: list[RepositoryID] | None = None


class InstallationRepositoriesEvent(BaseModel):
    action: Action
    installation: AppInstallation
    repositories_added: list[RepositoryID]
    repositories_removed: list[RepositoryID]


class InstallationRepositories(BaseModel):
    total_count: Annotated[int, Field(strict=True, ge=0)]
    repositories: list[RepositoryID]


class PullRequestFile(BaseModel):
    filename: str
    previous_filename: str | None = None
    status: str
    additions: Annotated[int, Field(strict=True, ge=0)]
    deletions: Annotated[int, Field(strict=True, ge=0)]
    patch: str | None = None
