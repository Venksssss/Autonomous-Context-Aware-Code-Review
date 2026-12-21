import base64
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import httpx

from app.schemas.github import PullRequestDetails, PullRequestFile, Repository
from app.services.github.auth import InstallationToken
from app.services.github.client import GitHubClient
from app.services.github.http import GitHubError
from app.services.github.http import GitHubHTTP
from app.services.github.snapshot import GitHubSnapshotService, SnapshotRequest
from app.services.github.snapshot_git import SnapshotError, SnapshotGit
from app.services.prepared_review import prepare_static_state
from app.config import Settings
from tests.test_services.test_prepared_review import git


@pytest.fixture
def setup(tmp_path, monkeypatch):
    repository = tmp_path / "origin"
    repository.mkdir()
    workspace = tmp_path / "workspaces"
    workspace.mkdir()
    header = b"# shared header\n" * 8
    git(repository, "init", "-q", "-b", "main")
    (repository / "old.py").write_bytes(header + b"def reviewed():\n    return 1\n")
    (repository / "gone.py").write_bytes(b"# obsolete\n")
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Common")
    common = git(repository, "rev-parse", "HEAD")
    git(repository, "branch", "feature")
    (repository / "base_only.py").write_bytes(b"# base change\n")
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Advance base")
    base = git(repository, "rev-parse", "HEAD")
    git(repository, "checkout", "feature")
    git(repository, "mv", "old.py", "new.py")
    (repository / "new.py").write_bytes(header + b"def reviewed():\n    return 2\n")
    git(repository, "rm", "gone.py")
    (repository / "binary.dat").write_bytes(b"\0binary")
    git(repository, "add", ".")
    git(repository, "commit", "-m", "Advance head")
    head = git(repository, "rev-parse", "HEAD")
    request = SnapshotRequest(installation_id=1, repository_id=2, pull_number=3, base_sha=base, head_sha=head)
    pull = PullRequestDetails.model_validate({
        "number": 3, "state": "open", "draft": False, "changed_files": 3,
        "base": {"sha": base, "repo": {"id": 2, "full_name": "example/fixture", "private": False}},
        "head": {"sha": head, "repo": {"id": 2, "full_name": "example/fixture", "private": False}},
    })
    client = Mock(spec=GitHubClient)
    client.get_pull_request.return_value = pull
    client.snapshot_token.return_value = InstallationToken("fixture-value", datetime.now(timezone.utc) + timedelta(minutes=10))
    local_patch = git(repository, "diff", "-M", common, head, "--", "old.py", "new.py")
    client.list_pull_request_files.return_value = [
        PullRequestFile(filename="new.py", previous_filename="old.py", status="renamed",
                        additions=1, deletions=1, patch=local_patch),
        PullRequestFile(filename="gone.py", status="removed", additions=0, deletions=1, patch=None),
        PullRequestFile(filename="binary.dat", status="added", additions=0, deletions=0, patch=None),
    ]
    calls = []

    def local_fetch(self, metadata, _credential, ref_base, ref_head):
        calls.append((metadata.id, ref_base, ref_head, self.workspace))
        # Only the fixture fetch uses the file protocol.
        git(self.workspace, "fetch", str(repository), f"{ref_base}:refs/review/base", f"{ref_head}:refs/review/head")

    monkeypatch.setattr(SnapshotGit, "fetch", local_fetch)
    return GitHubSnapshotService(client, workspace), client, request, common, workspace, calls


def test_divergent_snapshot_is_pinned_and_edited_rename_matches_github(setup):
    service, client, request, common, workspace, calls = setup
    with service.acquire(request, "Review the fixture") as prepared:
        assert prepared.snapshot.merge_base_sha == common
        assert prepared.snapshot.base_sha != common
        assert prepared.runtime_policy == "disabled"
        assert git(prepared.repository_path, "rev-parse", "HEAD") == request.head_sha
        assert [path.name for path in prepared.repository_path.iterdir()] == [".git"]
        changes = {change.path: change for change in prepared.changes}
        assert changes["new.py"].old_path == "old.py"
        assert changes["new.py"].github_patch_status == "matched"
        assert changes["gone.py"].change_type == "deleted"
        assert changes["binary.dat"].patch_status == "binary"
        assert "base_only.py" not in changes
        _, coverage = prepare_static_state(prepared)
        assert coverage.files_analyzed == ["new.py"]
        assert coverage.limitations["github_patch_missing"] == ["binary.dat", "gone.py"]
        assert not prepared.snapshot_limitations
    assert not list(workspace.iterdir())
    assert len(calls) == 1 and client.get_pull_request.call_count == 2


@pytest.mark.parametrize("case", ["draft", "closed", "fork", "private", "moved", "retarget"])
def test_unreviewable_pr_is_rejected_before_git_fetch(setup, case):
    service, client, request, _, workspace, calls = setup
    payload = client.get_pull_request.return_value.model_dump()
    if case == "draft":
        payload["draft"] = True
    elif case == "closed":
        payload["state"] = "closed"
    elif case == "fork":
        payload["head"]["repo"]["id"] = 99
    elif case == "private":
        payload["base"]["repo"]["private"] = True
    elif case == "moved":
        payload["head"]["sha"] = "f" * 40
    else:
        payload["base"]["sha"] = "f" * 40
    client.get_pull_request.return_value = PullRequestDetails.model_validate(payload)
    with pytest.raises(SnapshotError):
        with service.acquire(request, "Review fixture"):
            pytest.fail("unreviewable PR produced a snapshot")
    assert not calls and not list(workspace.iterdir())
    client.snapshot_token.assert_not_called()


def test_force_push_during_acquisition_cleans_up_workspace(setup):
    service, client, request, _, workspace, calls = setup
    first = client.get_pull_request.return_value
    moved = first.model_copy(update={"head": first.head.model_copy(update={"sha": "a" * 40})})
    client.get_pull_request.side_effect = [first, moved]
    with pytest.raises(SnapshotError, match="snapshot_pr_changed"):
        with service.acquire(request, "Review fixture"):
            pytest.fail("stale PR produced a snapshot")
    assert calls and not list(workspace.iterdir())


def test_wrong_fetched_sha_is_rejected_and_workspace_removed(setup, monkeypatch):
    service, _, request, _, workspace, _ = setup
    original = SnapshotGit.fetch

    def mismatched(self, *args):
        original(self, *args)
        self.run("update-ref", "refs/review/head", request.base_sha)

    monkeypatch.setattr(SnapshotGit, "fetch", mismatched)
    with pytest.raises(SnapshotError, match="snapshot_commit_mismatch"):
        with service.acquire(request, "Review fixture"):
            pytest.fail("wrong Git ref produced a snapshot")
    assert not list(workspace.iterdir())


def test_fetch_failure_cleans_up_workspace_without_exposing_credentials(setup, monkeypatch):
    service, _, request, _, workspace, _ = setup
    monkeypatch.setattr(SnapshotGit, "fetch", Mock(side_effect=SnapshotError("snapshot_fetch_failed")))
    with pytest.raises(SnapshotError, match="^snapshot_fetch_failed$"):
        with service.acquire(request, "Review fixture"):
            pytest.fail("failed fetch produced a snapshot")
    assert not list(workspace.iterdir())


def test_paginated_files_unavailable_preserves_local_diff_and_marks_gap(setup):
    service, client, request, _, _, _ = setup
    client.list_pull_request_files.side_effect = GitHubError("pagination_limit")
    with service.acquire(request, "Review fixture") as prepared:
        assert prepared.snapshot_limitations == ("github_file_list_unavailable",)
        assert all(change.github_patch_status == "unavailable" for change in prepared.changes)
        assert any(change.path == "new.py" and change.patch for change in prepared.changes)


def test_mismatched_remote_patch_does_not_replace_local_diff(setup):
    service, client, request, _, _, _ = setup
    remote = client.list_pull_request_files.return_value[0]
    client.list_pull_request_files.return_value[0] = remote.model_copy(update={"patch": remote.patch.replace("return 2", "return 9")})
    with service.acquire(request, "Review fixture") as prepared:
        change = next(item for item in prepared.changes if item.path == "new.py")
        assert change.github_patch_status == "mismatch"
        assert "return 2" in change.patch and "return 9" not in change.patch
        _, coverage = prepare_static_state(prepared)
        assert coverage.limitations["github_patch_mismatch"] == ["new.py"]


def test_fetch_has_fixed_https_origin_and_never_puts_token_in_arguments(tmp_path, monkeypatch):
    runner = SnapshotGit(tmp_path)
    run = Mock()
    monkeypatch.setattr(runner, "run", run)
    repository = Repository(id=2, full_name="example/fixture", private=False)
    credential = InstallationToken("fixture-value", datetime.now(timezone.utc) + timedelta(minutes=10))
    runner.fetch(repository, credential, "a" * 40, "b" * 40)
    assert "https://github.com/example/fixture.git" in run.call_args.args
    assert credential.value not in repr(run.call_args.args)
    assert run.call_args.kwargs["credential"] is credential
    assert "--no-recurse-submodules" in run.call_args.args
    with pytest.raises(SnapshotError, match="invalid_snapshot_commit"):
        runner.fetch(repository, credential, "refs/heads/main", "b" * 40)
    run.assert_called_once()


def test_disk_budget_rejects_large_workspace(tmp_path, monkeypatch):
    (tmp_path / "placeholder").write_bytes(b"123456")
    runner = SnapshotGit(tmp_path)
    monkeypatch.setattr(runner, "MAX_DISK_BYTES", 5)
    with pytest.raises(SnapshotError, match="snapshot_disk_limit"):
        runner.run("version")


def test_git_process_clears_inherited_configuration_and_scopes_header(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_COUNT", "99")
    monkeypatch.setenv("GIT_TRACE", "1")
    monkeypatch.setenv("DATABASE_URL", "fixture-database-value")
    monkeypatch.setenv("GITHUB_WEBHOOK_SECRET", "fixture-webhook-value")
    process = MagicMock()
    process.__enter__.return_value = process
    process.poll.return_value = 0
    process.returncode = 0
    launch = Mock(return_value=process)
    monkeypatch.setattr("app.services.github.snapshot_git.subprocess.Popen", launch)
    runner = SnapshotGit(tmp_path)
    credential = InstallationToken("fixture-value", datetime.now(timezone.utc) + timedelta(minutes=10))
    runner.fetch(Repository(id=2, full_name="example/fixture", private=False), credential, "a" * 40, "b" * 40)
    args, options = launch.call_args
    assert "http.followRedirects=false" in args[0] and credential.value not in repr(args[0])
    assert options["env"]["GIT_CONFIG_COUNT"] == "1"
    assert options["env"]["GIT_ALLOW_PROTOCOL"] == "https"
    assert "GIT_TRACE" not in options["env"]
    assert "DATABASE_URL" not in options["env"] and "GITHUB_WEBHOOK_SECRET" not in options["env"]
    assert options["env"]["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"
    encoded = options["env"]["GIT_CONFIG_VALUE_0"].split()[-1]
    assert base64.b64decode(encoded).decode() == "x-access-token:" + credential.value
    runner.run("rev-parse", "HEAD")
    assert launch.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"] == ""
    assert "GIT_CONFIG_VALUE_0" not in launch.call_args.kwargs["env"]


def test_git_output_cap_resolves_without_returning_partial_bytes(tmp_path):
    with pytest.raises(SnapshotError, match="snapshot_output_limit"):
        SnapshotGit(tmp_path).run("version", output_limit=4)


def test_acquisition_uses_read_only_http_for_installation_pr_and_patches(setup, monkeypatch):
    _, fake, request, _, workspace, calls = setup
    pull = fake.get_pull_request.return_value
    repository = pull.base.repo.model_dump()
    history = []

    def respond(http_request):
        path = http_request.url.path
        history.append(path)
        assert http_request.method == "GET" and http_request.url.host == "api.github.com"
        if path == "/installation/repositories":
            return httpx.Response(200, json={"total_count": 1, "repositories": [repository]})
        if path == "/repositories/2":
            return httpx.Response(200, json=repository)
        if path == "/repos/example/fixture/pulls/3":
            return httpx.Response(200, json=pull.model_dump())
        if path == "/repos/example/fixture/pulls/3/files":
            return httpx.Response(200, json=[item.model_dump() for item in fake.list_pull_request_files.return_value])
        pytest.fail("Unexpected GitHub endpoint")

    settings = Settings(_env_file=None)
    client = GitHubClient(settings, http=GitHubHTTP(settings.github_api_version, transport=httpx.MockTransport(respond)))
    token = fake.snapshot_token.return_value
    monkeypatch.setattr(client._auth, "get_installation_token", lambda installation, repository_id: token)
    with GitHubSnapshotService(client, workspace).acquire(request, "Review fixture") as prepared:
        assert prepared.snapshot.head_sha == request.head_sha
        assert prepared.changes
    assert calls
    assert history.count("/installation/repositories") == 4
    assert history.count("/repos/example/fixture/pulls/3") == 4
    assert history.count("/repos/example/fixture/pulls/3/files") == 1
