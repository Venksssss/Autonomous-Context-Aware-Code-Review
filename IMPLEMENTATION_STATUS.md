# Implementation status

- Last updated: 2026-12-21 11:47 IST
- Branch / HEAD: `main` / `c6d671ba9e692695b95fcdd1f2f657e1ada298f1`
- Working tree: Phase 5.2B remains uncommitted and unstaged. Eight tracked files are modified. Six new Phase 5.2B implementation/test files and both roadmap/status documents are untracked. Local `origin/main` tracking ref matches HEAD.
- Current segment: **5.2B.2 — live PostgreSQL and Docker verification**
- Verdict: **VERIFIED — commit approval pending**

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

## Approval gate and proposed commit

- All mandatory verification groups passed. The service recreation test verified persisted state from a fresh application instance. A PostgreSQL server restart was not exercised. Live GitHub activation and publication remain out of scope and disabled.
- Proposed subject: `feat(phase-5): add durable PostgreSQL webhook intake and review jobs`.
- Proposed implementation scope: `README.md`, `backend/.env.example`, `backend/app/api/routes/github.py`, `backend/app/config.py`, `backend/app/services/github/{database,job_store,migrations,webhook}.py`, `backend/migrations/001_github_review_jobs.sql`, `backend/pytest.ini`, `backend/requirements.txt`, `backend/tests/test_api/test_github_webhooks.py`, and `backend/tests/test_services/{test_github_job_store,test_github_postgres}.py`. Review the roadmap/status documents separately before staging. No commit or push has been made.

## Phase checklist

| Phase | Implementation | Audit | Required integration verification | Commit |
| --- | --- | --- | --- | --- |
| 1–4 | Existing baseline | Previously reviewed | Historical baseline | Committed |
| 5.1 | Architecture audit and design | Complete | Not applicable | Design checkpoint |
| 5.2A | Complete | Complete | Passed its accepted gate | `c6d671b` |
| 5.2B | Implemented | Source audit complete | Verified on the final source revision. 280 passed across the three gates. | Pending explicit approval |
| 5.3–5.5 | Not started | Pending | Pending | Pending |
| 6–10 | Not started | Pending | Pending | Pending |

**Next action:** Obtain approval to stage and commit the verified Phase 5.2B checkpoint. Once that approval gate is cleared, resume Phase 5.3A in roadmap order. Any push requires separate authorization.
