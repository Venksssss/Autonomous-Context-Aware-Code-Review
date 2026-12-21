import hashlib
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.agents.nodes.security_agent import validate_finding
from app.agents.nodes.test_execution import test_execution_node as execute_runtime
from app.schemas.agent_findings import AgentFindings, Finding
from app.schemas.prepared_review import PreparedChangedFile, PreparedReviewInput, SnapshotFile, SnapshotIdentity
from app.schemas.test_run import TestExecutionRequest as ExecutionRequest
from app.services.code_analyzer import CodeAnalyzerService
from app.services.docker_sandbox import DockerSandboxError, DockerSandboxExecutor
from app.services.prepared_review import PreparedReviewError, parse_patch, prepare_static_state
from app.services.repository_paths import UnsafeRepositoryPath, resolve_repository_path
from app.services.review_agents.synthesizer import _SynthesizerLLMOutput
from app.services.review_workflow import ReviewWorkflowService
from app.services.test_executor import TestExecutionError as ExecutionError, TestExecutorService as LocalExecutor
from tests.test_llm.fake_provider import FakeLLMProvider


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "-c", "core.autocrlf=false", *args],
        cwd=root, capture_output=True, check=True, text=True,
    ).stdout.strip()


OLD = b"def reviewed():\n    return 1\n"
NEW = b"def reviewed():\n    return 2\n"
PATCH = "@@ -1,2 +1,2 @@\n def reviewed():\n-    return 1\n+    return 2"


def entry(path: str, source: bytes) -> SnapshotFile:
    return SnapshotFile(path=path, size=len(source), sha256=hashlib.sha256(source).hexdigest())


@pytest.fixture
def review(tmp_path):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "old.py").write_bytes(OLD)
    caller = b"from app.review import reviewed\n\ndef caller():\n    return reviewed()\n"
    (tmp_path / "caller.py").write_bytes(caller)
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Base")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "mv", "app/old.py", "app/review.py")
    (tmp_path / "app" / "review.py").write_bytes(NEW)
    (tmp_path / "diagram.dat").write_bytes(b"\0v")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Head")
    head = git(tmp_path, "rev-parse", "HEAD")
    return PreparedReviewInput(
        repository_path=tmp_path,
        snapshot=SnapshotIdentity(installation_id=1, repository_id=2, pull_number=3,
                                  base_sha=base, head_sha=head, merge_base_sha=base),
        review_request="Check return value changes",
        manifest=(entry("app/review.py", NEW), entry("caller.py", caller), entry("diagram.dat", b"\0v")),
        changes=(
            PreparedChangedFile(path="app/review.py", old_path="app/old.py", change_type="renamed",
                                additions=1, deletions=1, patch_status="available", patch=PATCH),
            PreparedChangedFile(path="diagram.dat", change_type="added", patch_status="binary"),
        ),
    )


def finding(path="app/review.py", line=2):
    return Finding(id="original", category="security", severity="low", title="Constant result",
                   description="Return value changed", recommendation="Validate expected value",
                   evidence=["invented quote"], file_path=path, start_line=line, end_line=line,
                   source_agent="fixture")


class Provider(FakeLLMProvider):
    def structured_invoke(self, messages, schema):
        if schema is AgentFindings:
            return schema(findings=[finding(), finding("../secret.py"), finding(line=1)])
        if schema is _SynthesizerLLMOutput:
            return schema(summary="Review complete", findings=[finding("../escaped.py")])
        return super().structured_invoke(messages, schema)


def test_prepared_review_uses_pinned_sources_and_preserves_bound_evidence(review, monkeypatch):
    # The checkout can be dirty. The graph sees only the pinned Git blob,
    # never the dirty file, an absolute path, or a test executor.
    (review.repository_path / "app" / "review.py").write_text("DIRTY_UNTRACKED_CONTENT", encoding="utf-8")
    forbidden = Mock(side_effect=AssertionError("prepared review touched a host path or executor"))
    monkeypatch.setattr(CodeAnalyzerService, "analyze_file", forbidden)
    monkeypatch.setattr(LocalExecutor, "execute_tests", forbidden)
    monkeypatch.setattr(DockerSandboxExecutor, "execute_tests", forbidden)
    result = ReviewWorkflowService(Provider()).run_prepared(review)
    forbidden.assert_not_called()
    assert result.status == "completed" and not result.errors
    assert result.runtime_test_result is None
    assert result.prepared_coverage.snapshot == review.snapshot
    assert result.prepared_coverage.files_analyzed == ["app/review.py", "caller.py"]
    assert result.prepared_coverage.source_sha256["app/review.py"] == hashlib.sha256(NEW).hexdigest()
    assert result.prepared_coverage.limitations["binary_patch"] == ["diagram.dat"]
    assert result.findings and all(item.evidence == ["    return 2"] for item in result.findings)
    assert result.final_review.findings == result.findings


def test_normalized_rename_hunks_context_and_missing_patch(review):
    missing = PreparedChangedFile(path="caller.py", change_type="modified", patch_status="missing")
    deleted = PreparedChangedFile(path="app/old.py", change_type="deleted", deletions=2, patch_status="available",
                                  patch="@@ -1,2 +0,0 @@\n-def reviewed():\n-    return 1")
    state, coverage = prepare_static_state(review.model_copy(update={"changes": (*review.changes, missing, deleted)}))
    rename = state["diff"]["files"][0]
    assert (rename["path"], rename["old_path"]) == ("app/review.py", "app/old.py")
    assert rename["hunks"] == [{"old_start": 1, "old_count": 2, "head_start": 1, "head_count": 2}]
    assert rename["changed_head_lines"] == [2]
    assert state["diff"]["total_additions"] == 1 and state["diff"]["total_deletions"] == 3
    assert coverage.limitations["missing_patch"] == ["caller.py"]
    assert coverage.limitations["deleted_files"] == ["app/old.py"]
    from app.agents.nodes.context_agent import context_agent_node

    context = context_agent_node(state)["context"]
    assert context["changed_symbols"] == ["reviewed"]
    assert context["symbols_context"][0]["called_by"][0]["symbol"] == "caller"


def test_wrong_worktree_head_is_rejected_before_model_invocation(review):
    git(review.repository_path, "checkout", "--detach", review.snapshot.base_sha)
    provider = Mock()
    result = ReviewWorkflowService(provider).run_prepared(review)
    assert result.status == "failed"
    assert "pinned head" in result.errors[0]
    provider.structured_invoke.assert_not_called()


def test_wrong_blob_digest_and_forged_patch_fail_closed(review):
    wrong = review.manifest[0].model_copy(update={"sha256": "0" * 64})
    result = ReviewWorkflowService(Provider()).run_prepared(
        review.model_copy(update={"manifest": (wrong, *review.manifest[1:])}),
    )
    assert result.status == "failed" and "committed file bytes" in result.errors[0]
    forged = review.changes[0].model_copy(update={"patch": PATCH.replace("return 2", "return 9")})
    result = ReviewWorkflowService(Provider()).run_prepared(
        review.model_copy(update={"changes": (forged, *review.changes[1:])}),
    )
    assert result.status == "failed" and "committed head text" in result.errors[0]


def test_prepared_runtime_policy_rejects_enablement_and_never_constructs_executor(review, monkeypatch):
    with pytest.raises(ValidationError):
        PreparedReviewInput.model_validate({**review.model_dump(), "runtime_policy": "docker"})
    unchecked = review.model_copy(update={"runtime_policy": "local"})
    assert ReviewWorkflowService(Provider()).run_prepared(unchecked).status == "failed"
    service = Mock(side_effect=AssertionError("disabled runtime constructed a test service"))
    monkeypatch.setattr("app.agents.nodes.test_execution.TestService", service)
    assert execute_runtime({"runtime_policy": "disabled", "repository_path": str(review.repository_path)}) == {}
    service.assert_not_called()


@pytest.mark.parametrize("path", ["../outside.py", "/tmp/file.py", "C:secret.py", "C:/secret.py",
                                  r"\\server\share\x.py", r"app\x.py", "app//x.py", "app/./x.py",
                                  "app/x.py:secret", "app/COM1.py", "app/x.py ", ".git/config"])
def test_unsafe_path_spelling_is_rejected_by_manifest_findings_and_test_executors(tmp_path, path):
    with pytest.raises(ValidationError):
        entry(path, b"data")
    assert not validate_finding(finding(path), {"repository_path": str(tmp_path)})
    request = ExecutionRequest(repository_path=str(tmp_path), test_path=path)
    with pytest.raises(ExecutionError, match="TEST_TARGET_OUTSIDE_REPOSITORY"):
        LocalExecutor().execute_tests(request)
    with pytest.raises(DockerSandboxError, match="TEST_TARGET_OUTSIDE_REPOSITORY"):
        DockerSandboxExecutor().execute_tests(request)


def test_symlink_is_rejected_without_following_target(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    secret = tmp_path / "private.py"
    secret.write_bytes(b"private")
    try:
        (root / "alias.py").symlink_to(secret)
    except OSError:
        # Git stores a symlink entry independently of Windows symlink privileges.
        git(root, "init", "-q")
        blob = subprocess.run(
            ["git", "hash-object", "-w", "--stdin"], cwd=root, input=b"../private.py", check=True, capture_output=True,
        ).stdout.decode().strip()
        git(root, "update-index", "--add", "--cacheinfo", f"120000,{blob},alias.py")
        git(root, "commit", "-m", "Link")
        head = git(root, "rev-parse", "HEAD")
        review = PreparedReviewInput(
            repository_path=root, snapshot=SnapshotIdentity(installation_id=1, repository_id=2, pull_number=3,
            base_sha=head, head_sha=head, merge_base_sha=head), review_request="Review fixture",
            manifest=(entry("alias.py", b"../private.py"),), changes=(),
        )
        with pytest.raises(PreparedReviewError, match="unsupported Git entry"):
            prepare_static_state(review)
        return
    with pytest.raises(UnsafeRepositoryPath):
        resolve_repository_path(root, "alias.py")
    assert not validate_finding(finding("alias.py"), {"repository_path": str(root)})


def test_hard_link_and_directory_are_not_finding_sources(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    original = tmp_path / "private.py"
    original.write_bytes(b"private")
    os.link(original, root / "alias.py")
    (root / "folder.py").mkdir()
    assert not validate_finding(finding("alias.py"), {"repository_path": str(root)})
    assert not validate_finding(finding("folder.py"), {"repository_path": str(root)})


def test_hunk_parser_distinguishes_plus_content_from_headers():
    hunks, added, _ = parse_patch("@@ -0,0 +1 @@\n+++actual\n\\ No newline at end of file", ["++actual"])
    assert len(hunks) == 1 and added == {1: "++actual"}
    with pytest.raises(PreparedReviewError, match="Truncated"):
        parse_patch("@@ -0,0 +1,2 @@\n+one", ["one", "two"])


def test_patch_must_cover_changed_gaps_and_match_merge_base():
    with pytest.raises(PreparedReviewError, match="merge-base"):
        parse_patch("@@ -1 +1 @@\n-forged\n+new", ["new"], ["old"])
    with pytest.raises(PreparedReviewError, match="after the final hunk"):
        parse_patch("@@ -1 +1 @@\n-old\n+new", ["new", "unreported"], ["old", "previous"])
    assert parse_patch("@@ -1,0 +2 @@\n+insert", ["old", "insert"], ["old"])[1] == {2: "insert"}
