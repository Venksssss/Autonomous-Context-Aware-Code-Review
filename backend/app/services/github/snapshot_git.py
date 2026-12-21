import base64
import os
import re
import signal
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from app.schemas.github import Repository
from app.services.git_environment import isolated_git_environment
from app.services.github.auth import InstallationToken


class SnapshotError(RuntimeError):
    """A sanitized, classifiable snapshot acquisition failure."""


class SnapshotGit:
    MAX_DISK_BYTES = 64 * 1024 * 1024
    MAX_DISK_ENTRIES = 4096
    MAX_OUTPUT_BYTES = 512 * 1024
    MAX_FETCH_SECONDS = 35
    FETCH_DEPTH = 128

    def __init__(self, workspace: Path):
        self.workspace = workspace
        self.deadline = time.monotonic() + 90

    def _check_disk(self) -> None:
        count = size = 0
        pending = [self.workspace]
        while pending:
            directory = pending.pop()
            try:
                entries = os.scandir(directory)
            except FileNotFoundError:
                continue  # Git may remove a temporary directory between scans.
            with entries:
                for entry in entries:
                    count += 1
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(info.st_mode) or (
                        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    ):
                        raise SnapshotError("unexpected_snapshot_link")
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(entry.path)
                    else:
                        size += info.st_size
                    if size > self.MAX_DISK_BYTES or count > self.MAX_DISK_ENTRIES:
                        raise SnapshotError("snapshot_disk_limit")

    @staticmethod
    def _stop(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False,
            )
            if process.poll() is None:
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        process.wait(timeout=3)

    def run(
        self, *args: str, credential: InstallationToken | None = None, output_limit: int | None = None,
    ) -> bytes:
        env = isolated_git_environment()
        if credential is not None:
            auth = base64.b64encode(f"x-access-token:{credential.value}".encode()).decode("ascii")
            env.update(
                GIT_ALLOW_PROTOCOL="https", GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0=f"Authorization: Basic {auth}",
            )
        limit = self.MAX_OUTPUT_BYTES if output_limit is None else output_limit
        deadline = min(self.deadline, time.monotonic() + (self.MAX_FETCH_SECONDS if credential else 10))
        if time.monotonic() >= deadline:
            raise SnapshotError("snapshot_timeout")
        command = [
            "git", "--no-replace-objects", "--no-optional-locks", "--literal-pathspecs",
            "-c", "credential.helper=", "-c", "http.followRedirects=false",
            "-c", "core.hooksPath=" + os.devnull, "-c", "transfer.fsckObjects=true",
            "-c", "fetch.fsckObjects=true", *args,
        ]
        try:
            with tempfile.TemporaryFile(dir=self.workspace) as output:
                with subprocess.Popen(
                    command, cwd=self.workspace, env=env, stdin=subprocess.DEVNULL, stdout=output,
                    stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
                ) as process:
                    try:
                        while process.poll() is None:
                            if time.monotonic() >= deadline:
                                raise SnapshotError("snapshot_timeout")
                            if os.fstat(output.fileno()).st_size > limit:
                                raise SnapshotError("snapshot_output_limit")
                            self._check_disk()
                            time.sleep(0.025)
                    finally:
                        self._stop(process)
                    if process.returncode:
                        raise SnapshotError("snapshot_fetch_failed" if credential else "snapshot_git_failed")
                self._check_disk()
                output.seek(0)
                content = output.read(limit + 1)
                if len(content) > limit:
                    raise SnapshotError("snapshot_output_limit")
                return content
        except (OSError, subprocess.SubprocessError):
            raise SnapshotError("snapshot_git_unavailable") from None

    def fetch(self, repository: Repository, credential: InstallationToken, base: str, head: str) -> None:
        repository = Repository.model_validate(repository.model_dump())
        if not all(re.fullmatch(r"[0-9a-f]{40}", ref) for ref in (base, head)):
            raise SnapshotError("invalid_snapshot_commit")
        self.run(
            "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
            "--no-write-fetch-head", f"--depth={self.FETCH_DEPTH}", "--",
            f"https://github.com/{repository.full_name}.git",
            f"{base}:refs/review/base", f"{head}:refs/review/head", credential=credential,
        )
