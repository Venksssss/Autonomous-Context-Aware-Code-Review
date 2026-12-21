from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.github import CommitSHA, GitHubID
from app.schemas.repository import ChangeType
from app.services.repository_paths import repository_relative_path


MAX_SNAPSHOT_FILES = 128
MAX_SOURCE_BYTES = 256 * 1024
MAX_PATCH_BYTES = 64 * 1024
SnapshotLimitation = Literal["context_manifest_truncated", "github_file_list_unavailable"]


class SnapshotIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    installation_id: GitHubID
    repository_id: GitHubID
    pull_number: GitHubID
    base_sha: CommitSHA
    head_sha: CommitSHA
    merge_base_sha: CommitSHA


class SnapshotFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: Annotated[str, StringConstraints(max_length=240)]
    size: Annotated[int, Field(ge=0, le=MAX_SOURCE_BYTES)]
    sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def validate_path(self) -> Self:
        repository_relative_path(self.path)
        return self


class PreparedChangedFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    path: Annotated[str, StringConstraints(max_length=240)]
    old_path: Annotated[str, StringConstraints(max_length=240)] | None = None
    change_type: ChangeType
    additions: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0
    deletions: Annotated[int, Field(ge=0, le=2**31 - 1)] = 0
    patch_status: Literal["available", "missing", "binary"]
    github_patch_status: Literal["matched", "missing", "mismatch", "unavailable"] | None = None
    patch: Annotated[str, StringConstraints(min_length=1, max_length=MAX_PATCH_BYTES)] | None = None

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        repository_relative_path(self.path)
        if self.old_path is not None:
            repository_relative_path(self.old_path)
        has_old_path = self.change_type in {ChangeType.RENAMED, ChangeType.COPIED}
        if has_old_path != (self.old_path is not None) or self.old_path == self.path:
            raise ValueError("Invalid old path for change type")
        if (self.patch_status == "available") != (self.patch is not None):
            raise ValueError("Patch availability does not match the patch")
        if self.patch and len(self.patch.encode("utf-8")) > MAX_PATCH_BYTES:
            raise ValueError("Patch exceeds size limit")
        return self


class PreparedReviewInput(BaseModel):
    """Internal input for a managed Git worktree and its reviewable blob manifest."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    review_request: Annotated[str, StringConstraints(min_length=1, max_length=4000)]
    repository_path: Path
    snapshot: SnapshotIdentity
    manifest: Annotated[tuple[SnapshotFile, ...], Field(max_length=MAX_SNAPSHOT_FILES)]
    changes: Annotated[tuple[PreparedChangedFile, ...], Field(max_length=MAX_SNAPSHOT_FILES)]
    runtime_policy: Literal["disabled"] = "disabled"
    snapshot_limitations: tuple[SnapshotLimitation, ...] = ()

    @model_validator(mode="after")
    def validate_paths(self) -> Self:
        for files in (self.manifest, self.changes):
            aliases = [file.path.casefold() for file in files]
            if len(set(aliases)) != len(aliases):
                raise ValueError("Ambiguous snapshot paths")
        if not self.repository_path.is_absolute():
            raise ValueError("Managed repository path must be absolute")
        return self


class PreparedCoverage(BaseModel):
    snapshot: SnapshotIdentity
    files_analyzed: list[str]
    source_sha256: dict[str, str]
    limitations: dict[str, list[str]]
    snapshot_limitations: tuple[SnapshotLimitation, ...] = ()
