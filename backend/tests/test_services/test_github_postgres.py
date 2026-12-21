import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, Event
from time import monotonic
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from pydantic import SecretStr

from app.services.github.database import DatabaseUnavailable, GitHubDatabase
from app.services.github.job_store import DeliveryConflict, FailureCode, GitHubJobStore, IntakeEvent, IntakeResult
from app.services.github.migrations import migrate
from app.services.github import migrations


pytestmark = pytest.mark.postgres
EVENT = IntakeEvent("pull_request", "opened", 7, "review", 21, pull_number=2, base_sha="a" * 40, head_sha="b" * 40)


@pytest.fixture(scope="module")
def test_dsn():
    raw_dsn = os.environ.get("TEST_DATABASE_URL")
    if not raw_dsn:
        pytest.skip("TEST_DATABASE_URL is unset; dedicated PostgreSQL integration database unavailable")
    try:
        parameters = conninfo_to_dict(raw_dsn)
    except psycopg.Error:
        pytest.fail("Invalid TEST_DATABASE_URL", pytrace=False)
    allowed_keys = {"host", "port", "dbname", "user", "password", "sslmode"}
    if (
        parameters.keys() - allowed_keys or parameters.get("host") not in {"localhost", "127.0.0.1"}
        or parameters.get("port") != "55432" or parameters.get("dbname") != "agentic_code_review_test"
        or not parameters.get("user") or not parameters.get("password")
    ):
        pytest.fail("Use the dedicated loopback PostgreSQL test database on port 55432", pytrace=False)
    parameters.update(host="127.0.0.1", hostaddr="127.0.0.1")
    dsn = SecretStr(make_conninfo(**parameters))
    try:
        with GitHubDatabase(dsn).transaction() as conn:
            identity = conn.execute("""
                SELECT current_database() AS database, rolname, rolsuper, rolcreatedb, rolcreaterole
                FROM pg_roles WHERE rolname = current_user
            """).fetchone()
    except DatabaseUnavailable:
        pytest.fail("Dedicated PostgreSQL test connection failed", pytrace=False)
    assert identity["database"] == "agentic_code_review_test"
    assert identity["rolname"] == parameters["user"]
    assert not any(identity[key] for key in ("rolsuper", "rolcreatedb", "rolcreaterole"))
    return dsn


@pytest.fixture
def database(test_dsn):
    database = GitHubDatabase(test_dsn, schema=f"github_test_{uuid4().hex}")
    try:
        assert migrate(database) == ["001_github_review_jobs.sql"]
        yield database
    finally:
        with database.transaction() as conn:
            conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(database.schema)))


def enqueue(store, event=EVENT, *, delivery=None, marker=None, **options):
    return store.record_delivery(
        9, delivery or uuid4(), hashlib.sha256(marker or uuid4().bytes).digest(), event, **options,
    )


def count(database, table):
    with database.transaction() as conn:
        return conn.execute(sql.SQL("SELECT count(*) AS count FROM {}").format(sql.Identifier(table))).fetchone()["count"]


def expire(database, job_id):
    with database.transaction() as conn:
        conn.execute("UPDATE github_jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE id = %s", (job_id,))


def test_migration_is_repeatable(database):
    assert migrate(database) == []
    assert count(database, "schema_migrations") == 1


def test_migration_checksum_mismatch_stops_pending_ddl(database, monkeypatch, tmp_path):
    original = migrations.MIGRATIONS / "001_github_review_jobs.sql"
    (tmp_path / original.name).write_text(
        original.read_text(encoding="utf-8") + "\n-- altered migration\n", encoding="utf-8",
    )
    (tmp_path / "002_probe.sql").write_text("CREATE TABLE migration_probe (id integer PRIMARY KEY);", encoding="utf-8")
    monkeypatch.setattr(migrations, "MIGRATIONS", tmp_path)
    with pytest.raises(RuntimeError, match="migration checksum mismatch"):
        migrate(database)
    assert count(database, "schema_migrations") == 1
    with database.transaction() as conn:
        assert conn.execute("SELECT to_regclass('migration_probe') AS probe").fetchone()["probe"] is None


def test_concurrent_migration_runners_serialize(database, monkeypatch, tmp_path):
    original = migrations.MIGRATIONS / "001_github_review_jobs.sql"
    (tmp_path / original.name).write_text(original.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "002_probe.sql").write_text("CREATE TABLE migration_probe (id integer PRIMARY KEY);", encoding="utf-8")
    monkeypatch.setattr(migrations, "MIGRATIONS", tmp_path)
    gate = Barrier(2)

    def run(_):
        gate.wait(timeout=5)
        return migrate(database)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(run, range(2)))
    assert sorted(results) == [[], ["002_probe.sql"]]


def test_failed_migration_rolls_back_ddl_and_history(database, monkeypatch, tmp_path):
    original = migrations.MIGRATIONS / "001_github_review_jobs.sql"
    (tmp_path / original.name).write_text(original.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "002_probe.sql").write_text("CREATE TABLE migration_probe (id integer PRIMARY KEY);", encoding="utf-8")
    (tmp_path / "003_fail.sql").write_text("SELECT 1 / 0;", encoding="utf-8")
    monkeypatch.setattr(migrations, "MIGRATIONS", tmp_path)
    with pytest.raises(DatabaseUnavailable):
        migrate(database)
    assert count(database, "schema_migrations") == 1
    with database.transaction() as conn:
        assert conn.execute("SELECT to_regclass('migration_probe') AS probe").fetchone()["probe"] is None


def test_concurrent_delivery_ids_digests_and_snapshot_are_deduplicated(database):
    store = GitHubJobStore(database)
    original = uuid4()
    alias = uuid4()
    distinct = uuid4()
    deliveries = [(original, b"same")] * 3 + [(alias, b"same")] * 3 + [(distinct, b"distinct")] * 3
    gate = Barrier(len(deliveries))

    def submit(pair):
        gate.wait(timeout=5)
        return enqueue(store, delivery=pair[0], marker=pair[1])

    with ThreadPoolExecutor(max_workers=len(deliveries)) as executor:
        results = list(executor.map(submit, deliveries))
    assert results.count(IntakeResult.ACCEPTED) == 1
    assert results.count(IntakeResult.DUPLICATE) == 8
    assert count(database, "github_deliveries") == 3
    assert count(database, "github_delivery_digests") == 2
    assert count(database, "github_jobs") == 1
    with pytest.raises(DeliveryConflict):
        enqueue(store, delivery=alias, marker=b"different")


def test_failed_enqueue_rolls_back_delivery_and_digest(database):
    store = GitHubJobStore(database)
    delivery = uuid4()
    with pytest.raises(DatabaseUnavailable):
        enqueue(store, delivery=delivery, marker=b"retriable", max_attempts=0)
    assert count(database, "github_deliveries") == 0
    assert count(database, "github_delivery_digests") == 0
    assert enqueue(store, delivery=delivery, marker=b"retriable") is IntakeResult.ACCEPTED


def test_conflicting_event_for_digest_rolls_back_alias(database):
    store = GitHubJobStore(database)
    enqueue(store, marker=b"same")
    with pytest.raises(DeliveryConflict):
        enqueue(store, IntakeEvent("installation", "deleted", 7, "reconcile"), marker=b"same")
    assert count(database, "github_deliveries") == count(database, "github_jobs") == 1


def test_replay_window_and_delivery_guid_are_independent(database):
    store = GitHubJobStore(database)
    original = uuid4()
    event = IntakeEvent("installation", "deleted", 7, "reconcile")
    assert enqueue(store, event, delivery=original, marker=b"replayed") is IntakeResult.ACCEPTED
    assert enqueue(store, event, marker=b"replayed") is IntakeResult.DUPLICATE
    with database.transaction() as conn:
        conn.execute("UPDATE github_delivery_digests SET expires_at = clock_timestamp() - interval '1 second'")
    assert enqueue(store, event, delivery=original, marker=b"replayed") is IntakeResult.DUPLICATE
    assert enqueue(store, event, marker=b"replayed") is IntakeResult.DUPLICATE
    with database.transaction() as conn:
        conn.execute("DELETE FROM github_delivery_digests")
    assert enqueue(store, event, marker=b"replayed") is IntakeResult.DUPLICATE
    assert count(database, "github_jobs") == 1


def test_real_concurrent_claims_serialize_same_pull_request(database):
    store = GitHubJobStore(database)
    enqueue(store)
    enqueue(store, replace(EVENT, head_sha="c" * 40))
    gate = Barrier(6)

    def claim(_):
        gate.wait(timeout=5)
        return store.claim("review", uuid4())

    with ThreadPoolExecutor(max_workers=6) as executor:
        leases = list(executor.map(claim, range(6)))
    active = [claim for claim in leases if claim is not None]
    assert len(active) == 1 and store.complete(active[0])
    second = store.claim("review", uuid4())
    assert second is not None and second.id != active[0].id


def test_claim_skips_a_row_locked_by_an_independent_connection(database):
    store = GitHubJobStore(database)
    enqueue(store)
    enqueue(store, replace(EVENT, pull_number=3))
    with database.transaction() as conn:
        locked = conn.execute("SELECT id FROM github_jobs WHERE pull_number = 2 FOR UPDATE").fetchone()["id"]
        claim = store.claim("review", uuid4())
        assert claim is not None and claim.pull_number == 3 and claim.id != locked
    assert store.claim("review", uuid4()).id == locked


def test_expired_owner_is_fenced_after_reclaim(database):
    store = GitHubJobStore(database)
    enqueue(store)
    old = store.claim("review", uuid4())
    assert store.renew(old, lease_seconds=120) > old.lease_until
    expire(database, old.id)
    assert store.renew(old) is None
    replacement = store.claim("review", uuid4())
    assert replacement.id == old.id and replacement.fence == old.fence + 1
    assert replacement.attempt_count == 2
    assert not store.complete(old)
    assert not store.fail(old, FailureCode.TEMPORARY_FAILURE, retry_delay_seconds=1)
    assert store.complete(replacement)


def test_waiting_renewal_rechecks_expiry_after_lock(database):
    store = GitHubJobStore(database)
    enqueue(store)
    lease = store.claim("review", uuid4())
    with database.transaction() as conn:
        expiry = conn.execute("""
            UPDATE github_jobs SET lease_until = clock_timestamp() + interval '1.5 seconds'
            WHERE id = %s RETURNING lease_until
        """, (lease.id,)).fetchone()["lease_until"]

    # Hold an unchanged row lock, then confirm the renewal has actually
    # reached PostgreSQL and is blocked before allowing the lease to expire.
    with ThreadPoolExecutor(max_workers=1) as executor:
        with database.transaction() as blocker:
            blocker.execute("SELECT id FROM github_jobs WHERE id = %s FOR UPDATE", (lease.id,))
            blocker_pid = blocker.info.backend_pid
            pending = executor.submit(store.renew, lease, lease_seconds=120)
            deadline = monotonic() + 1
            with database.transaction() as observer:
                while True:
                    waiting = observer.execute("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_stat_activity
                            WHERE datname = current_database() AND usename = current_user
                                AND %s = ANY(pg_blocking_pids(pid))
                        ) AS waiting
                    """, (blocker_pid,)).fetchone()["waiting"]
                    if waiting or pending.done() or monotonic() >= deadline:
                        break
                    Event().wait(0.01)
                assert waiting, "Renewal did not reach the held row lock before the test deadline"
            blocker.execute("SELECT pg_sleep_until(%s::timestamptz + interval '10 milliseconds')", (expiry,))
        assert pending.result(timeout=5) is None
    recovered = store.claim("review", uuid4())
    assert (recovered.id, recovered.fence) == (lease.id, lease.fence + 1)


def test_committed_receipts_and_job_survive_service_recreation(database, test_dsn):
    delivery = uuid4()
    assert enqueue(GitHubJobStore(database), delivery=delivery, marker=b"restart") is IntakeResult.ACCEPTED
    reopened = GitHubDatabase(test_dsn, schema=database.schema)
    new_store = GitHubJobStore(reopened)
    assert enqueue(new_store, delivery=delivery, marker=b"restart") is IntakeResult.DUPLICATE
    recovered = new_store.claim("review", uuid4())
    assert recovered.delivery_id == delivery
    assert new_store.complete(recovered)
    assert GitHubJobStore(GitHubDatabase(test_dsn, schema=database.schema)).claim("review", uuid4()) is None


def test_statement_timeout_rolls_back_and_next_connection_is_clean(database):
    with pytest.raises(DatabaseUnavailable):
        with database.transaction() as conn:
            limits = conn.execute("""
                SELECT current_setting('statement_timeout') AS statement_timeout,
                    current_setting('lock_timeout') AS lock_timeout,
                    current_setting('transaction_timeout') AS transaction_timeout
            """).fetchone()
            assert limits == {"statement_timeout": "5s", "lock_timeout": "2s", "transaction_timeout": "15s"}
            conn.execute("CREATE TABLE timeout_probe (id integer)")
            conn.execute("SET LOCAL statement_timeout = '50ms'")
            conn.execute("SELECT pg_sleep(0.2)")
    with database.transaction() as conn:
        assert conn.execute("SELECT to_regclass('timeout_probe') AS probe").fetchone()["probe"] is None
        assert conn.execute("SHOW statement_timeout").fetchone()["statement_timeout"] == "5s"


def test_scheduled_retry_and_exhausted_lease_become_terminal(database):
    store = GitHubJobStore(database)
    enqueue(store, max_attempts=2)
    first = store.claim("review", uuid4())
    assert store.fail(first, FailureCode.RATE_LIMITED, retry_delay_seconds=120)
    assert store.claim("review", uuid4()) is None
    with database.transaction() as conn:
        conn.execute("UPDATE github_jobs SET available_at = clock_timestamp() WHERE id = %s", (first.id,))
    final = store.claim("review", uuid4())
    assert final.id == first.id and final.attempt_count == 2
    expire(database, final.id)
    assert store.claim("review", uuid4()) is None
    with database.transaction() as conn:
        assert conn.execute("SELECT state, last_error_code FROM github_jobs").fetchone() == {
            "state": "failed", "last_error_code": "lease_expired",
        }


def test_cancellation_invalidates_the_lease_and_can_reopen_snapshot(database):
    store = GitHubJobStore(database)
    enqueue(store)
    active = store.claim("review", uuid4())
    assert store.cancel(active.id)
    assert not store.cancel(active.id)
    assert not store.complete(active)
    assert enqueue(store, replace(EVENT, action="reopened")) is IntakeResult.ACCEPTED
    assert store.claim("review", uuid4()).id != active.id


def test_reconciliation_scope_and_fencing_are_enforced_by_postgres(database):
    store = GitHubJobStore(database)
    enqueue(store)
    enqueue(store, replace(EVENT, repository_id=22))
    enqueue(store, IntakeEvent("installation_repositories", "removed", 7, "reconcile", repository_ids=(21,)))
    active = store.claim("review", uuid4())
    unrelated = store.claim("review", uuid4())
    stale = store.claim("reconcile", uuid4())
    expire(database, stale.id)
    current = store.claim("reconcile", uuid4())
    assert store.resolve_reconciliation(stale, cancel_job_ids=(active.id, unrelated.id)) is None
    assert store.resolve_reconciliation(current, cancel_job_ids=(active.id, unrelated.id)) == 1
    assert not store.complete(active)
    assert store.complete(unrelated)


def test_pull_reconciliation_cannot_cancel_a_different_snapshot_or_later_job(database):
    store = GitHubJobStore(database)
    enqueue(store)
    enqueue(store, replace(EVENT, head_sha="c" * 40))
    enqueue(store, replace(EVENT, action="closed", kind="reconcile"))
    enqueue(store, policy_version=2)
    reconcile = store.claim("reconcile", uuid4())
    with database.transaction() as conn:
        before, different, later = [row["id"] for row in conn.execute(
            "SELECT id FROM github_jobs WHERE kind = 'review' ORDER BY id",
        )]
    assert store.resolve_reconciliation(reconcile, cancel_job_ids=(before, different, later)) == 1
    assert store.claim("review", uuid4()).id == different
