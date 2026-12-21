import hashlib
import os
import re
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from app.agents.state import ReviewWorkflowState
from app.schemas.prepared_review import MAX_SOURCE_BYTES, PreparedCoverage, PreparedReviewInput
from app.schemas.repository import ChangeType
from app.services.code_analyzer import CodeAnalyzerService
from app.services.git_environment import isolated_git_environment
from app.services.repository_analyzer import RepositoryAnalyzerService


MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_GRAPH_FACTS = 4096
_HUNK = re.compile(r"@@ -([0-9]{1,10})(?:,([0-9]{1,10}))? \+([0-9]{1,10})(?:,([0-9]{1,10}))? @@(?: .*)?")


class PreparedReviewError(ValueError):
    """Safe failure message for an invalid or unavailable snapshot."""


@dataclass(frozen=True)
class PatchHunk:
    old_start: int
    old_count: int
    head_start: int
    head_count: int


def parse_patch(
    patch: str, head_lines: list[str] | None = None, old_lines: list[str] | None = None,
) -> tuple[list[PatchHunk], dict[int, str], str]:
    """Validate unified hunks against the pinned blobs when text is available."""
    hunks: list[PatchHunk] = []
    added: dict[int, str] = {}
    visible: list[str] = []
    old_end = head_end = 0
    old_left = head_left = 0
    old_line = head_line = 0
    last_was_row = False
    for row in patch.rstrip("\n").split("\n"):
        header = _HUNK.fullmatch(row)
        if header:
            if old_left or head_left:
                raise PreparedReviewError("Truncated diff hunk")
            old, old_count, new, new_count = header.groups()
            hunk = PatchHunk(int(old), int(old_count or 1), int(new), int(new_count or 1))
            old_offset = hunk.old_start - bool(hunk.old_count)
            head_offset = hunk.head_start - bool(hunk.head_count)
            if (
                (hunk.old_count and not hunk.old_start) or (hunk.head_count and not hunk.head_start)
                or (not hunk.old_count and not hunk.head_count)
                or old_offset < old_end or head_offset < head_end
            ):
                raise PreparedReviewError("Invalid diff hunk range")
            if old_lines is not None and head_lines is not None and (
                old_offset > len(old_lines) or head_offset > len(head_lines)
                or old_lines[old_end:old_offset] != head_lines[head_end:head_offset]
            ):
                raise PreparedReviewError("Diff omits a committed change between hunks")
            old_end = old_offset + hunk.old_count
            head_end = head_offset + hunk.head_count
            old_line = hunk.old_start
            old_left, head_left, head_line = hunk.old_count, hunk.head_count, hunk.head_start
            hunks.append(hunk)
            visible.append(row)
            last_was_row = False
            continue
        if not hunks:
            if not row.startswith(("diff --git ", "index ", "--- ", "+++ ", "new file mode ", "deleted file mode ",
                                   "old mode ", "new mode ", "similarity index ", "rename ", "copy ")):
                raise PreparedReviewError("Invalid diff header")
            continue
        if row == "\\ No newline at end of file" and last_was_row:
            visible.append(row)
            last_was_row = False
            continue
        if not row or row[0] not in " +-":
            raise PreparedReviewError("Invalid diff row")
        if row[0] in " -":
            if old_lines is not None and (
                not 1 <= old_line <= len(old_lines) or old_lines[old_line - 1] != row[1:]
            ):
                raise PreparedReviewError("Diff does not match committed merge-base text")
            old_line += 1
            old_left -= 1
        if row[0] in " +":
            if head_lines is not None and (
                not 1 <= head_line <= len(head_lines) or head_lines[head_line - 1] != row[1:]
            ):
                raise PreparedReviewError("Diff does not match committed head text")
            if row[0] == "+":
                added[head_line] = row[1:]
            head_line += 1
            head_left -= 1
        if old_left < 0 or head_left < 0:
            raise PreparedReviewError("Diff hunk exceeds its range")
        visible.append(row)
        last_was_row = True
    if old_left or head_left:
        raise PreparedReviewError("Truncated diff hunk")
    if old_lines is not None and head_lines is not None and old_lines[old_end:] != head_lines[head_end:]:
        raise PreparedReviewError("Diff omits a committed change after the final hunk")
    return hunks, added, "\n".join(visible)


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    try:
        process = subprocess.run(
            ["git", "--no-replace-objects", "--no-optional-locks", "--literal-pathspecs", *args],
            cwd=root, env=isolated_git_environment(), input=data, capture_output=True, timeout=10, check=True,
        )
        return process.stdout
    except (OSError, subprocess.SubprocessError):
        raise PreparedReviewError("Managed Git snapshot could not be verified") from None


def _verify_worktree(review: PreparedReviewInput) -> Path:
    root = review.repository_path.resolve(strict=True)
    actual_root = Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").rstrip(b"\r\n"))).resolve()
    snapshot = review.snapshot
    if actual_root != root or _git(root, "rev-parse", "--verify", "HEAD^{commit}").strip() != snapshot.head_sha.lower().encode():
        raise PreparedReviewError("Managed worktree does not match pinned head")
    if _git(root, "merge-base", snapshot.base_sha, snapshot.head_sha).strip() != snapshot.merge_base_sha.lower().encode():
        raise PreparedReviewError("Pinned merge base is invalid")
    return root


def _tree_blobs(root: Path, revision: str, paths: list[str]) -> dict[str, bytes]:
    object_ids: dict[str, bytes] = {}
    # Keep Windows command lines bounded. Literal pathspecs prevent wildcard expansion.
    for start in range(0, len(paths), 16):
        batch = paths[start:start + 16]
        tree = _git(root, "ls-tree", "-z", revision, "--", *batch)
        for entry in tree.split(b"\0"):
            if not entry:
                continue
            meta, raw_path = entry.split(b"\t", 1)
            mode, kind, object_id = meta.split()
            path = raw_path.decode("utf-8", errors="strict")
            if path not in batch or mode not in {b"100644", b"100755"} or kind != b"blob":
                raise PreparedReviewError("Manifest or diff contains an unsupported Git entry")
            object_ids[path] = object_id
    return object_ids


def _read_blobs(root: Path, object_ids: dict[str, bytes]) -> dict[str, bytes]:
    """Read bounded committed blobs without opening checkout files."""
    if not object_ids:
        return {}

    ids = b"".join(oid + b"\n" for oid in object_ids.values())
    # Check every stored size before requesting contents. Neither Git filters
    # nor worktree links participate in object reads.
    headers = _git(root, "cat-file", "--batch-check", data=ids).splitlines()
    expected = []
    remaining = MAX_SNAPSHOT_BYTES
    if len(headers) != len(object_ids):
        raise PreparedReviewError("Unexpected Git blob metadata")
    for (path, oid), header in zip(object_ids.items(), headers):
        fields = header.split()
        if (
            len(fields) != 3 or fields[:2] != [oid, b"blob"]
            or not fields[2].isdigit() or len(fields[2]) > 10
        ):
            raise PreparedReviewError("Unexpected Git blob metadata")
        size = int(fields[2])
        remaining -= size
        if size > MAX_SOURCE_BYTES or remaining < 0:
            raise PreparedReviewError("Snapshot exceeds the source byte limit")
        expected.append((path, header, size))
    raw = _git(root, "cat-file", "--batch", data=ids)
    offset = 0
    sources: dict[str, bytes] = {}
    for path, header, size in expected:
        prefix = header + b"\n"
        if raw[offset:offset + len(prefix)] != prefix:
            raise PreparedReviewError("Unexpected Git blob response")
        start = offset + len(prefix)
        end = start + size
        if raw[end:end + 1] != b"\n":
            raise PreparedReviewError("Unexpected Git blob response")
        sources[path] = raw[start:end]
        offset = end + 1
    if offset != len(raw):
        raise PreparedReviewError("Unexpected trailing Git blob data")
    return sources


def prepare_static_state(review: PreparedReviewInput) -> tuple[ReviewWorkflowState, PreparedCoverage]:
    # Internal callers may use Pydantic's unchecked copy/construct helpers.
    review = PreparedReviewInput.model_validate(review.model_dump())
    root = _verify_worktree(review)
    paths = [item.path for item in review.manifest]
    head_ids = _tree_blobs(root, review.snapshot.head_sha, paths)
    if set(paths) != head_ids.keys():
        raise PreparedReviewError("Manifest file is absent from pinned head")
    sources = _read_blobs(root, head_ids)
    for item in review.manifest:
        if len(sources[item.path]) != item.size or hashlib.sha256(sources[item.path]).hexdigest() != item.sha256:
            raise PreparedReviewError("Manifest does not match committed file bytes")
    limitations: dict[str, list[str]] = defaultdict(list)
    analyses = {}
    text_by_path: dict[str, list[str]] = {}
    facts = 0
    for path, payload in sorted(sources.items()):
        if not path.lower().endswith(".py"):
            continue
        try:
            text = payload.decode("utf-8")
            if "\0" in text:
                raise ValueError("Binary Python source")
            analysis = CodeAnalyzerService.analyze_python_source(path, payload)
        except (UnicodeError, ValueError, RecursionError):
            limitations["unparseable_python"].append(path)
            continue
        facts += len(analysis.symbols) + len(analysis.calls) + len(analysis.imports)
        if facts > MAX_GRAPH_FACTS:
            raise PreparedReviewError("Snapshot exceeds the graph fact limit")
        if analysis.has_errors:
            limitations["python_parse_errors"].append(path)
        analyses[path] = analysis
        text_by_path[path] = text.removesuffix("\n").split("\n") if text else []

    # Verify old-side rows and unchanged gaps for any patch whose new text
    # can drive a finding. Unsupported and unavailable patches remain coverage notes.
    relevant = [
        change for change in review.changes if change.patch is not None and (
            change.path in text_by_path or change.change_type == ChangeType.DELETED
        )
    ]
    old_paths = sorted({change.old_path or change.path for change in relevant})
    old_sources = _read_blobs(root, _tree_blobs(root, review.snapshot.merge_base_sha, old_paths))
    deleted = [change.path for change in relevant if change.change_type == ChangeType.DELETED]
    if _tree_blobs(root, review.snapshot.head_sha, deleted):
        raise PreparedReviewError("Deleted file still exists in pinned head")
    diff_files = []
    anchors = {}
    for change in review.changes:
        row = change.model_dump(mode="json")
        row["hunks"] = []
        row["changed_head_lines"] = []
        row["patch"] = None
        path = change.path
        if change.patch_status != "available":
            limitations[change.patch_status + "_patch"].append(path)
        if change.github_patch_status not in {None, "matched"}:
            limitations["github_patch_" + change.github_patch_status].append(path)
        if change.change_type == ChangeType.DELETED:
            limitations["deleted_files"].append(path)
        elif path not in sources:
            limitations["not_in_manifest"].append(path)
        if not path.lower().endswith(".py"):
            limitations["unsupported_language"].append(path)
        if change.patch is not None:
            verified_text = text_by_path.get(path)
            if change.change_type == ChangeType.DELETED:
                verified_text = []
            old_text = None
            if verified_text is not None:
                old_bytes = old_sources.get(change.old_path or path)
                if (old_bytes is None) != (change.change_type == ChangeType.ADDED):
                    raise PreparedReviewError("Diff change type does not match pinned merge base")
                try:
                    previous = (old_bytes or b"").decode("utf-8")
                    if "\0" in previous:
                        raise ValueError("Binary merge-base source")
                except ValueError:
                    limitations["unparseable_merge_base"].append(path)
                    verified_text = None
                else:
                    old_text = previous.removesuffix("\n").split("\n") if previous else []
            hunks, added, visible = parse_patch(change.patch, verified_text, old_text)
            removed = len(added) + sum(hunk.old_count - hunk.head_count for hunk in hunks)
            if removed != change.deletions or len(added) != change.additions:
                raise PreparedReviewError("Diff line totals do not match hunks")
            row["hunks"] = [asdict(hunk) for hunk in hunks]
            if verified_text is not None and path in text_by_path and change.change_type != ChangeType.DELETED:
                row["changed_head_lines"] = sorted(added)
                row["patch"] = visible
                if added:
                    anchors[path] = {"changed": sorted(added), "lines": text_by_path[path]}
        diff_files.append(row)

    graph = RepositoryAnalyzerService._build_graph(".", analyses)
    coverage = PreparedCoverage(
        snapshot=review.snapshot, files_analyzed=sorted(analyses),
        source_sha256={item.path: item.sha256 for item in review.manifest if item.path in analyses},
        limitations=dict(limitations),
        snapshot_limitations=review.snapshot_limitations,
    )
    return {
        "review_request": review.review_request,
        "base_revision": review.snapshot.base_sha,
        "head_revision": review.snapshot.head_sha,
        "runtime_policy": review.runtime_policy,
        "prepared_anchors": anchors,
        "prepared_graph": graph.model_dump(mode="json"),
        "diff": {
            "files": diff_files,
            "files_changed": len(diff_files),
            "total_additions": sum(change.additions for change in review.changes),
            "total_deletions": sum(change.deletions for change in review.changes),
            "limitations": dict(limitations),
            "snapshot_limitations": list(review.snapshot_limitations),
        },
    }, coverage
