# Implementation status

- Last updated: 2026-12-21 11:52 IST
- Branch / HEAD: `main` / `be19a6ea72e604b91051c9ce16236ac663176972`
- Working tree: Both Phase 5.2B and 5.3A were verified on `origin/main`. Phase 5.3B changes remain unstaged.
- Current segment: **5.3B — authorized snapshot acquisition**
- Verdict: **VERIFIED**

## Completed changes

- Preserved the existing intake, migrations, job store, and audit fixes. Live verification found no defects requiring source changes.
- Added four real PostgreSQL cases to `backend/tests/test_services/test_github_postgres.py`: checksum drift blocks pending DDL, a renewal that waits on a held row lock rechecks expiry, committed work survives service-object recreation, and statement timeout rolls back DDL with a clean subsequent connection.
- Created this checkpoint when `IMPLEMENTATION_STATUS.md` was absent. Updated both roadmap documents to accept sequential local verification. Application and test code were unchanged during the strategy update.

## Decisions and security

- GitHub integration remains disabled, runtime is disabled, and publication stays in dry-run mode.
- Verified Docker Engine 29.10.2 on `desktop-linux`, 2,101 MiB Windows available RAM, and 12.26 GiB free disk before provisioning. The existing production containers were left untouched.
- Provisioned `agentic-code-review-postgres-test` with one CPU, 512 MiB RAM, and the dedicated volume `agentic-code-review-postgres-test-data`. The image was official `postgres:17.12-bookworm`, digest `sha256:b05ed042e6779f57c6a9b67eb475035c254a7ac8b6dfb1280491aa5bd83da3b8`. The verified server was PostgreSQL 17.12. The sample just before shutdown showed 42.52 MiB memory and 0.02% CPU.
- Verified a dedicated IPv4 NAT bridge containing only the test container, a single published endpoint at `127.0.0.1:55432`, and failed connection attempts to other local IPv4 addresses and IPv6 loopback. `pg_isready` succeeded. Authentication confirmed the dedicated database and test role, with no cluster administration privileges or connectivity privilege on the administrative database. Fresh bootstrap and test credentials were used without exposing values. Only the PostgreSQL test process received `TEST_DATABASE_URL`.
- Stopped the PostgreSQL container after its test group and confirmed the volume was preserved. The live Docker tests used project-owned sandbox image ID `sha256:6b2fc4741f7a50e79c1bc6123b64c91c94a6b495cf7b046a9098843e8561d5cc`. No production container, volume, host firewall setting, or GitHub setting changed. [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/) · [Official PostgreSQL image](https://hub.docker.com/_/postgres)

## Verification

From `backend`, each group used `.\.venv\Scripts\python.exe -m pytest -q -rs --tb=short -p no:cacheprovider` with bytecode disabled and the following arguments.

| Order | Pytest arguments | Selected | Passed | Failed | Skipped | Warnings reported | Time |
| --- | --- | ---: | ---: | ---: | ---: | ---: | --- |
| 1 | `tests/test_services/test_github_postgres.py -m postgres` | 18 | 18 | 0 | 0 | 0 | 8.30 s |
| 2 | `tests/test_services/test_docker_sandbox.py::TestDockerSandboxIntegration` | 5 | 5 | 0 | 0 | 0 | 6.99 s |
| 3 | `-m "not postgres" -k "not TestDockerSandboxIntegration"` | 257 | 257 | 0 | 0 | 0 | 52.31 s |
| | Combined | 280 | 280 | 0 | 0 | 0 | |

The regression run deselected the 23 integration tests that passed in the first two groups. Separate `pytest --collect-only -q -p no:cacheprovider` runs independently confirmed that the three selections were disjoint and that their union exactly matched the 280 collected node IDs. The SHA-256 of the sorted full node IDs is `DBA5470C744E6B5B9042AFAC79124BF1621DF1FC101021E7960444F818A127D1`.

All three results correspond to the same source fingerprint `B9932D3CF362B8AF4D50BCEF5C8986301C6A638E40D1AC9EAC7BA786C9C96C64`. This is the SHA-256 of sorted `file SHA-256  path` lines for tracked and non-ignored source inputs under `backend` and `docker`, including the untracked Phase 5.2B code, migration, and tests. It matched before the PostgreSQL run, before the sandbox/regression sequence, and after those runs. `pip check`, tracked and untracked whitespace checks, the credential-pattern scan, and the default-flag check passed.

## Phase 5.2B synchronization

- All mandatory verification groups passed. The service recreation test verified persisted state from a fresh application instance. A PostgreSQL server restart was not exercised. Live GitHub activation and publication remain out of scope and disabled.
- `e015071` (`feat(phase-5): add durable PostgreSQL webhook intake and review jobs`) contains the 14 approved Phase 5.2B files and both roadmap documents. The staged scope and credential checks passed. A normal push updated `origin/main` from `c6d671b` to `e015071`, and an independent ref check confirmed synchronization.

## Phase 5.3A verification

- The internal `PreparedReviewInput` requires an absolute managed Git root, exact repository and PR identity, pinned base/head/merge-base, file digests, normalized changes, and a disabled runtime policy. `run_prepared()` verifies the Git identity and reads bounded committed blobs. It never passes a worktree path to the graph.
- Prepared finding coordinates must fall within verified Python text and overlap a changed head line. Evidence excerpts are reconstructed from that text, and the synthesized findings retain the validated originals. The patch parser checks both sides and unchanged gaps against pinned blobs where available. The result exposes the snapshot identity, analyzed-file digests, and coverage limitations.
- Local finding and targeted test paths now reject escapes, links, special files, and ambiguous Windows spellings. Directory targets remain supported for trusted-local test requests. The prepared runtime node exits before constructing a test service. Structural context reuses one bounded repository graph.
- Sequential regression on source manifest SHA-256 `0B0F93996C7BA0C505F73871A31369C56716EB1ED3EE1C6AD768D355C74F8D1B` passed all **301 tests** with no failures, skips, or pytest warnings reported. Used `python -m pytest -q -rs --tb=short -p no:cacheprovider` with the roadmap selectors: PostgreSQL **18** (8.45 s), Docker sandbox **5** (7.24 s), and remaining regression **278** (116.98 s). The dedicated PostgreSQL container was stopped after its group and its volume preserved. `pip check` and whitespace checks passed.
- New coverage includes dirty checkout bytes excluded from prepared review, worktree revision mismatch, forged merge-base/head text, missing and binary patches, rename and deletion coordinates, unverified model paths, malicious Windows path forms, link and directory handling, and both execution backends remaining unreachable.
- The prepared entry point is internal. Live credentials, an authorized snapshot fetcher, worker execution, remote runtime, and publication were outside this gate.

## Phase 5.3B verification

- Added authorized acquisition against the current installation and an open, non-draft, same-repository public PR. The fetch process uses exact pinned SHAs and a fixed HTTPS GitHub destination. It receives only its scoped token and a small allowlist of process environment variables. Remote URLs from payloads, redirects, hooks, helpers, partial object fetching, and worktree checkout are excluded.
- The service verifies fetched refs and the detached HEAD, identifies the merge base, and retains source only as Git blobs inside a temporary workspace. It uses bounded stdout, timeouts, and a monitored disk limit. The latter aborts after observing excess usage and is not a hard quota. Remote patch discrepancies are surfaced as coverage limitations and do not replace the local diff.
- Validated with divergent local Git histories and mocked GitHub HTTP. Fixtures check wrong refs, force pushes, unsupported forks/private PRs, edited renames, binary and deleted paths, incomplete or mismatched GitHub patches, bounded Git output and disk usage, credential scope, and workspace cleanup. No live GitHub operation ran.
- Sequential verification passed **318 tests** with no failures, skips, or pytest warnings reported. Source manifest SHA-256 `74E5427A477196820533F45EC1FC0447E78C91C8DFB3EBFB7B8A39A4629A7F99`. Ran `python -m pytest -q -rs --tb=short -p no:cacheprovider` with the roadmap partition: PostgreSQL **18** (15.70 s), sandbox **5** (8.86 s), and remaining regression **295** (152.63 s). PostgreSQL stopped after its group; its volume remains. `pip check`, whitespace, credential-pattern, and default-flag checks passed.

## Phase checklist

| Phase | Implementation | Audit | Required integration verification | Commit |
| --- | --- | --- | --- | --- |
| 1–4 | Existing baseline | Previously reviewed | Historical baseline | Committed |
| 5.1 | Architecture audit and design | Complete | Not applicable | Design checkpoint |
| 5.2A | Complete | Complete | Passed its accepted gate | `c6d671b` |
| 5.2B | Implemented | Source audit complete | Verified on the final source revision. 280 passed across the three gates. | `e015071`, pushed |
| 5.3A | Implemented | Source and path-boundary audit complete | 301 passed in sequential verification | `be19a6e`, pushed |
| 5.3B | Implemented | Snapshot safety audit complete | 318 passed in sequential verification | Authorized |
| 5.3C–5.5 | Not started | Pending | Pending | Pending |
| 6–10 | Not started | Pending | Pending | Pending |

**Next action:** Commit and push the verified Phase 5.3B scope, then start Phase 5.3C. Routine commits and normal pushes for verified roadmap phases are authorized. Live publication, remote execution enablement, destructive operations, security policy changes, and paid infrastructure remain outside that authorization.
