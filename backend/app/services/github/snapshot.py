from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import BaseModel, ConfigDict

from app.schemas.github import CommitSHA, GitHubID, PullRequestDetails, PullRequestFile
from app.schemas.prepared_review import (
    MAX_PATCH_BYTES, MAX_SNAPSHOT_FILES, MAX_SOURCE_BYTES, PreparedChangedFile,
    PreparedReviewInput, SnapshotFile, SnapshotIdentity,
)
from app.schemas.repository import ChangeType
from app.services.github.client import GitHubClient
from app.services.github.http import GitHubError
from app.services.github.snapshot_git import SnapshotError, SnapshotGit
from app.services.prepared_review import MAX_SNAPSHOT_BYTES, PreparedReviewError, _read_blobs, parse_patch
from app.services.repository_paths import UnsafeRepositoryPath, repository_relative_path


class SnapshotRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    installation_id: GitHubID
    repository_id: GitHubID
    pull_number: GitHubID
    base_sha: CommitSHA
    head_sha: CommitSHA

    @property
    def pull_key(self) -> tuple[int, int, int]:
        return self.installation_id, self.repository_id, self.pull_number


@dataclass(frozen=True)
class _Delta:
    change_type: ChangeType
    path: str
    old_path: str | None = None


_STATUSES = dict(zip("AMDRC", (
    ChangeType.ADDED, ChangeType.MODIFIED, ChangeType.DELETED, ChangeType.RENAMED, ChangeType.COPIED,
)))
_PARTIAL_FILE_LIST = {"pagination_limit", "response_too_large", "incomplete_file_list"}


def _validate_pull(request: SnapshotRequest, pull: PullRequestDetails) -> None:
    if pull.number != request.pull_number or pull.base.repo.id != request.repository_id or pull.base.repo.private:
        raise SnapshotError("snapshot_repository_mismatch")
    if pull.head.repo is None or pull.head.repo.private or pull.head.repo.id != request.repository_id:
        raise SnapshotError("fork_or_private_snapshot_unsupported")
    if pull.state != "open" or pull.draft:
        raise SnapshotError("snapshot_pr_not_reviewable")
    if (pull.base.sha.lower(), pull.head.sha.lower()) != (request.base_sha.lower(), request.head_sha.lower()):
        raise SnapshotError("snapshot_pr_changed")


def _delta_list(raw: bytes) -> list[_Delta]:
    if raw and not raw.endswith(b"\0"):
        raise SnapshotError("invalid_snapshot_diff")
    fields = iter(raw[:-1].split(b"\0") if raw else [])
    output = []
    for status in fields:
        kind = _STATUSES.get(status[:1].decode("ascii"), ChangeType.UNKNOWN)
        path = repository_relative_path(next(fields).decode("utf-8"))
        if kind in (ChangeType.RENAMED, ChangeType.COPIED):
            output.append(_Delta(kind, repository_relative_path(next(fields).decode("utf-8")), path))
        else:
            output.append(_Delta(kind, path))
        if len(output) > MAX_SNAPSHOT_FILES or len(output[-1].path) > 240 or len(output[-1].old_path or "") > 240:
            raise SnapshotError("snapshot_changed_file_limit")
    return output


def _regular_tree(git: SnapshotGit, revision: str) -> tuple[dict[str, tuple[bytes, int]], bool]:
    raw = git.run("ls-tree", "-r", "-z", "-l", revision)
    regular: dict[str, tuple[bytes, int]] = {}
    limited = False
    for entry in raw.split(b"\0"):
        if not entry:
            continue
        metadata, path_bytes = entry.split(b"\t", 1)
        mode, kind, oid, size = metadata.split()
        try:
            path = repository_relative_path(path_bytes.decode("utf-8"))
        except (UnicodeError, UnsafeRepositoryPath):
            limited = True
            continue
        if mode not in {b"100644", b"100755"} or kind != b"blob" or len(path) > 240:
            limited |= path.lower().endswith(".py")
            continue
        regular[path] = (oid, int(size))
    return regular, limited


def _verified_edited_renames(
    git: SnapshotGit, merge_base: str, head: str, deltas: list[_Delta],
    github_files: list[PullRequestFile] | None,
    base_tree: dict[str, tuple[bytes, int]], head_tree: dict[str, tuple[bytes, int]],
) -> list[_Delta]:
    """Limit similarity detection to individually bounded GitHub rename candidates."""
    by_path = {item.path: item for item in deltas}
    for candidate in github_files or []:
        old, new = candidate.previous_filename, candidate.filename
        if candidate.status != "renamed" or old is None:
            continue
        if by_path.get(old) != _Delta(ChangeType.DELETED, old) or by_path.get(new) != _Delta(ChangeType.ADDED, new):
            continue
        if old not in base_tree or new not in head_tree:
            continue
        if max(base_tree[old][1], head_tree[new][1]) > MAX_SOURCE_BYTES:
            continue
        raw = git.run("diff", "--name-status", "-z", "--find-renames", "--no-ext-diff", "--no-textconv",
                      merge_base, head, "--", old, new)
        confirmed = _Delta(ChangeType.RENAMED, new, old)
        if _delta_list(raw) == [confirmed]:
            del by_path[old]
            by_path[new] = confirmed
    return list(by_path.values())


def _manifest(
    git: SnapshotGit, tree: dict[str, tuple[bytes, int]], changed: set[str],
) -> tuple[tuple[SnapshotFile, ...], bool]:
    limited = False
    selected: dict[str, bytes] = {}
    total_size = 0
    for path in sorted(tree, key=lambda name: (name not in changed, name)):
        if not path.lower().endswith(".py"):
            continue
        oid, size = tree[path]
        if size > MAX_SOURCE_BYTES or len(selected) == MAX_SNAPSHOT_FILES or total_size + size > MAX_SNAPSHOT_BYTES:
            limited = True
            continue
        selected[path] = oid
        total_size += size
    sources = _read_blobs(git.workspace, selected)
    return tuple(
        SnapshotFile(path=path, size=len(content), sha256=sha256(content).hexdigest())
        for path, content in sorted(sources.items())
    ), limited


def _github_comparison(local: PreparedChangedFile, remote: PullRequestFile | None, *, unavailable: bool) -> str:
    if unavailable:
        return "unavailable"
    if remote is None or remote.patch is None:
        return "missing"
    if (
        remote.previous_filename != local.old_path or remote.additions != local.additions
        or remote.deletions != local.deletions
        or remote.status != ("removed" if local.change_type == ChangeType.DELETED else local.change_type.value)
        or local.patch is None
    ):
        return "mismatch"
    if len(remote.patch.encode("utf-8")) > MAX_PATCH_BYTES:
        return "mismatch"
    try:
        return "matched" if parse_patch(remote.patch) == parse_patch(local.patch) else "mismatch"
    except PreparedReviewError:
        return "mismatch"


def _changes(
    git: SnapshotGit, deltas: list[_Delta], merge_base: str, head: str,
    base_tree: dict[str, tuple[bytes, int]], head_tree: dict[str, tuple[bytes, int]],
    github_files: list[PullRequestFile] | None,
) -> tuple[PreparedChangedFile, ...]:
    github_by_path = {item.filename: item for item in github_files or []}
    output = []
    for delta in deltas:
        patch = None
        status = "missing"
        additions = deletions = 0
        old = base_tree.get(delta.old_path or delta.path)
        new = head_tree.get(delta.path)
        missing_side = (old is None and delta.change_type != ChangeType.ADDED) or (
            new is None and delta.change_type != ChangeType.DELETED
        )
        if (not missing_side and delta.change_type != ChangeType.UNKNOWN
                and all(blob is None or blob[1] <= MAX_SOURCE_BYTES for blob in (old, new))):
            paths = [delta.old_path, delta.path] if delta.old_path else [delta.path]
            try:
                raw_patch = git.run(
                    "diff", "--no-color", "--no-ext-diff", "--no-textconv", "--find-renames",
                    "--unified=3", merge_base, head, "--", *paths, output_limit=MAX_PATCH_BYTES,
                )
                if raw_patch and any(row.startswith(b"Binary files ") and row.endswith(b" differ")
                                     for row in raw_patch.split(b"\n")):
                    status = "binary"
                elif raw_patch:
                    text = raw_patch.decode("utf-8")
                    hunks, new_lines, normalized = parse_patch(text)
                    if hunks:
                        patch = normalized
                        status = "available"
                        additions = len(new_lines)
                        deletions = additions + sum(hunk.old_count - hunk.head_count for hunk in hunks)
            except SnapshotError as error:
                if str(error) != "snapshot_output_limit":
                    raise
            except (PreparedReviewError, UnicodeError):
                pass
        remote = github_by_path.get(delta.path)
        change = PreparedChangedFile(
            path=delta.path, old_path=delta.old_path, change_type=delta.change_type,
            patch_status=status, patch=patch, additions=additions, deletions=deletions,
        )
        output.append(change.model_copy(update={
            "github_patch_status": _github_comparison(change, remote, unavailable=github_files is None),
        }))
    return tuple(output)


class GitHubSnapshotService:
    def __init__(self, client: GitHubClient, workspace_root: Path):
        self._client = client
        self._workspace_root = workspace_root

    @contextmanager
    def acquire(self, request: SnapshotRequest, review_request: str) -> Iterator[PreparedReviewInput]:
        request = SnapshotRequest.model_validate(request.model_dump())
        anchor = self._workspace_root.resolve(strict=True)
        if not anchor.is_dir():
            raise SnapshotError("invalid_snapshot_workspace")
        initial = self._client.get_pull_request(*request.pull_key)
        _validate_pull(request, initial)
        github_files = None
        try:
            github_files = self._client.list_pull_request_files(*request.pull_key)
        except GitHubError as error:
            if error.code not in _PARTIAL_FILE_LIST:
                raise
        with TemporaryDirectory(prefix="review-snapshot-", dir=anchor) as name:
            workspace = Path(name).resolve(strict=True)
            if workspace.parent != anchor:
                raise SnapshotError("invalid_snapshot_workspace")
            git = SnapshotGit(workspace)
            git.run("init", "--quiet", "--template=", "--object-format=sha1")
            base, head = request.base_sha.lower(), request.head_sha.lower()
            git.fetch(initial.base.repo, self._client.snapshot_token(request.installation_id, request.repository_id),
                      base, head)
            for ref, expected in (("base", base), ("head", head)):
                actual = git.run("rev-parse", "--verify", f"refs/review/{ref}^{{commit}}").decode("ascii").strip()
                if actual != expected:
                    raise SnapshotError("snapshot_commit_mismatch")
            merge_base = git.run("merge-base", base, head).decode("ascii").strip()
            git.run("update-ref", "--no-deref", "HEAD", head)
            if git.run("rev-parse", "--verify", "HEAD^{commit}").strip() != head.encode():
                raise SnapshotError("snapshot_commit_mismatch")
            try:
                raw_diff = git.run("diff", "--name-status", "-z", "--no-ext-diff", "--no-textconv",
                                   "--find-renames=100%", merge_base, head)
                deltas = _delta_list(raw_diff)
            except (UnicodeError, UnsafeRepositoryPath, StopIteration):
                raise SnapshotError("invalid_snapshot_diff") from None
            head_tree, unsafe_context = _regular_tree(git, head)
            base_tree, _ = _regular_tree(git, merge_base)
            deltas = _verified_edited_renames(git, merge_base, head, deltas, github_files, base_tree, head_tree)
            manifest, limited = _manifest(git, head_tree, {item.path for item in deltas})
            changes = _changes(git, deltas, merge_base, head, base_tree, head_tree, github_files)
            current = self._client.get_pull_request(*request.pull_key)
            _validate_pull(request, current)
            if current.base.repo != initial.base.repo or current.changed_files != initial.changed_files:
                raise SnapshotError("snapshot_pr_changed")
            notes = []
            if limited or unsafe_context:
                notes.append("context_manifest_truncated")
            if github_files is None or {item.filename for item in github_files} != {item.path for item in deltas}:
                notes.append("github_file_list_unavailable")
            yield PreparedReviewInput(
                repository_path=workspace, review_request=review_request,
                snapshot=SnapshotIdentity(installation_id=request.installation_id, repository_id=request.repository_id,
                    pull_number=request.pull_number, base_sha=base, head_sha=head, merge_base_sha=merge_base),
                manifest=manifest, changes=changes, snapshot_limitations=tuple(notes),
            )
