from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal
from uuid import UUID

from psycopg.errors import UniqueViolation

from app.services.github.database import GitHubDatabase


JobKind = Literal["review", "reconcile"]


class IntakeResult(Enum):
    ACCEPTED = "accepted"
    DUPLICATE = "duplicate"


class DeliveryConflict(ValueError):
    """An authenticated delivery conflicts with a retained identity or digest."""


@dataclass(frozen=True)
class IntakeEvent:
    event_type: str
    action: str
    installation_id: int
    kind: JobKind
    repository_id: int | None = None
    repository_ids: tuple[int, ...] = ()
    pull_number: int | None = None
    base_sha: str | None = None
    head_sha: str | None = None


@dataclass(frozen=True)
class JobLease:
    id: int
    lease_owner: UUID
    fence: int
    lease_until: datetime
    app_id: int
    delivery_id: UUID
    installation_id: int
    kind: JobKind
    action: str
    repository_id: int | None
    repository_ids: list[int]
    pull_number: int | None
    base_sha: str | None
    head_sha: str | None
    policy_version: int
    attempt_count: int
    max_attempts: int


class FailureCode(str, Enum):
    TEMPORARY_FAILURE = "temporary_failure"
    RATE_LIMITED = "rate_limited"
    ACCESS_REVOKED = "access_revoked"
    INVALID_SNAPSHOT = "invalid_snapshot"
    PERMANENT_FAILURE = "permanent_failure"


class _ClaimContended(Exception):
    pass


_LEASE_GUARD = """
    id = %s AND lease_owner = %s AND fence = %s AND state = 'running'
    AND lease_until > clock_timestamp()
"""


class GitHubJobStore:
    def __init__(self, database: GitHubDatabase):
        self._db = database

    def record_delivery(
        self, app_id: int, delivery_id: UUID, digest: bytes, event: IntakeEvent,
        *, policy_version: int = 1, replay_days: int = 30, max_attempts: int = 5,
    ) -> IntakeResult:
        if type(replay_days) is not int or not 1 <= replay_days <= 365:
            raise ValueError("Invalid replay window")
        with self._db.transaction() as conn:
            inserted = conn.execute("""
                INSERT INTO github_deliveries (app_id, delivery_id, event_type, body_digest)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (app_id, delivery_id) DO NOTHING
                RETURNING delivery_id
            """, (app_id, delivery_id, event.event_type, digest)).fetchone()
            if inserted is None:
                previous = conn.execute("""
                    SELECT body_digest, event_type FROM github_deliveries
                    WHERE app_id = %s AND delivery_id = %s
                """, (app_id, delivery_id)).fetchone()
                if previous != {"body_digest": digest, "event_type": event.event_type}:
                    raise DeliveryConflict("delivery_identity_conflict")
                return IntakeResult.DUPLICATE

            # The delivery GUID is unsigned. A second unique key detects the
            # same authenticated bytes arriving under a different GUID.
            fresh = conn.execute("""
                INSERT INTO github_delivery_digests (app_id, body_digest, event_type, expires_at)
                VALUES (%s, %s, %s, clock_timestamp() + make_interval(days => %s))
                ON CONFLICT (app_id, body_digest) DO UPDATE
                SET event_type = excluded.event_type, expires_at = excluded.expires_at
                WHERE github_delivery_digests.expires_at <= clock_timestamp()
                RETURNING body_digest
            """, (app_id, digest, event.event_type, replay_days)).fetchone()
            if fresh is None:
                previous = conn.execute("""
                    SELECT event_type FROM github_delivery_digests WHERE app_id = %s AND body_digest = %s
                """, (app_id, digest)).fetchone()
                if previous != {"event_type": event.event_type}:
                    raise DeliveryConflict("delivery_event_conflict")
                return IntakeResult.DUPLICATE

            # The replay marker serializes concurrent deliveries. Retained
            # receipts still protect cancelled jobs if the marker expired or was pruned.
            earlier = conn.execute("""
                SELECT event_type FROM github_deliveries
                WHERE app_id = %s AND body_digest = %s AND delivery_id <> %s
                LIMIT 1
            """, (app_id, digest, delivery_id)).fetchone()
            if earlier is not None:
                if earlier != {"event_type": event.event_type}:
                    raise DeliveryConflict("delivery_event_conflict")
                return IntakeResult.DUPLICATE

            enqueue = """
                INSERT INTO github_jobs (
                    app_id, delivery_id, installation_id, kind, action, repository_id, repository_ids,
                    pull_number, base_sha, head_sha, policy_version, max_attempts
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            if event.kind == "review":
                enqueue += """
                    ON CONFLICT (app_id, installation_id, repository_id, pull_number, base_sha, head_sha, policy_version)
                    WHERE kind = 'review' AND state <> 'cancelled' DO NOTHING
                """
            created = conn.execute(enqueue + " RETURNING id", (
                app_id, delivery_id, event.installation_id, event.kind, event.action,
                event.repository_id, list(event.repository_ids), event.pull_number, event.base_sha,
                event.head_sha, policy_version, max_attempts,
            )).fetchone()
            return IntakeResult.ACCEPTED if created else IntakeResult.DUPLICATE

    def claim(self, kind: JobKind, worker: UUID, *, lease_seconds: int = 60) -> JobLease | None:
        if kind not in {"review", "reconcile"}:
            raise ValueError("Invalid job kind")
        self._validate_lease_seconds(lease_seconds)
        try:
            with self._db.transaction() as conn:
                conn.execute("""
                    WITH exhausted AS (
                        SELECT id FROM github_jobs
                        WHERE kind = %s AND state = 'running' AND lease_until <= clock_timestamp()
                            AND attempt_count = max_attempts
                        ORDER BY lease_until, id LIMIT 100 FOR UPDATE SKIP LOCKED
                    )
                    UPDATE github_jobs AS job
                    SET state = 'failed', lease_owner = NULL, lease_until = NULL,
                        finished_at = clock_timestamp(), updated_at = clock_timestamp(),
                        last_error_code = 'lease_expired'
                    FROM exhausted WHERE job.id = exhausted.id
                """, (kind,))
                try:
                    row = conn.execute("""
                        WITH candidate AS (
                            SELECT job.id FROM github_jobs AS job
                            WHERE job.kind = %s AND job.attempt_count < job.max_attempts AND (
                                (job.state = 'running' AND job.lease_until <= clock_timestamp())
                                OR (job.state = 'pending' AND job.available_at <= clock_timestamp() AND (
                                    job.kind = 'reconcile' OR NOT EXISTS (
                                        SELECT 1 FROM github_jobs AS active
                                        WHERE active.kind = 'review' AND active.state = 'running'
                                            AND (active.app_id, active.installation_id, active.repository_id, active.pull_number)
                                                = (job.app_id, job.installation_id, job.repository_id, job.pull_number)
                                    )
                                ))
                            )
                            ORDER BY CASE WHEN job.state = 'running' THEN job.lease_until ELSE job.available_at END, job.id
                            LIMIT 1 FOR UPDATE OF job SKIP LOCKED
                        )
                        UPDATE github_jobs AS job
                        SET state = 'running', lease_owner = %s,
                            lease_until = clock_timestamp() + make_interval(secs => %s),
                            fence = job.fence + 1, attempt_count = job.attempt_count + 1,
                            updated_at = clock_timestamp()
                        FROM candidate WHERE job.id = candidate.id
                        RETURNING job.id, job.lease_owner, job.fence, job.lease_until,
                            job.app_id, job.delivery_id, job.installation_id, job.kind, job.action,
                            job.repository_id, job.repository_ids, job.pull_number, job.base_sha, job.head_sha,
                            job.policy_version, job.attempt_count, job.max_attempts
                    """, (kind, worker, lease_seconds)).fetchone()
                except UniqueViolation as error:
                    # Distinct candidate rows from the same PR can race. The
                    # unique index decides; the loser rolls back and polls again.
                    if error.diag.constraint_name == "github_one_running_review":
                        raise _ClaimContended() from None
                    raise
                return JobLease(**row) if row else None
        except _ClaimContended:
            return None

    @staticmethod
    def _validate_lease_seconds(seconds: int) -> None:
        if type(seconds) is not int or not 1 <= seconds <= 3600:
            raise ValueError("Invalid lease duration")

    @staticmethod
    def _lease_params(lease: JobLease) -> tuple:
        return lease.id, lease.lease_owner, lease.fence

    @classmethod
    def _lock_lease(cls, conn, lease: JobLease) -> bool:
        # The subsequent UPDATE checks expiry again after the row lock is held.
        return conn.execute(
            "SELECT id FROM github_jobs WHERE " + _LEASE_GUARD + " FOR UPDATE",
            cls._lease_params(lease),
        ).fetchone() is not None

    def renew(self, lease: JobLease, *, lease_seconds: int = 60) -> datetime | None:
        self._validate_lease_seconds(lease_seconds)
        with self._db.transaction() as conn:
            if not self._lock_lease(conn, lease):
                return None
            row = conn.execute("""
                UPDATE github_jobs SET lease_until = clock_timestamp() + make_interval(secs => %s),
                    updated_at = clock_timestamp()
                WHERE """ + _LEASE_GUARD + " RETURNING lease_until",
                (lease_seconds, *self._lease_params(lease)),
            ).fetchone()
            return row["lease_until"] if row else None

    def fail(self, lease: JobLease, code: FailureCode, *, retry_delay_seconds: int | None = None) -> bool:
        if retry_delay_seconds is not None and (
            type(retry_delay_seconds) is not int or not 1 <= retry_delay_seconds <= 3600
        ):
            raise ValueError("Invalid retry delay")
        if not isinstance(code, FailureCode):
            raise ValueError("Invalid failure code")
        with self._db.transaction() as conn:
            if not self._lock_lease(conn, lease):
                return False
            row = conn.execute("""
                UPDATE github_jobs
                SET state = CASE WHEN %s AND attempt_count < max_attempts THEN 'pending' ELSE 'failed' END,
                    available_at = clock_timestamp() + make_interval(secs => %s),
                    finished_at = CASE WHEN %s AND attempt_count < max_attempts THEN NULL ELSE clock_timestamp() END,
                    updated_at = clock_timestamp(), lease_owner = NULL, lease_until = NULL, last_error_code = %s
                WHERE """ + _LEASE_GUARD + " RETURNING id", (
                    retry_delay_seconds is not None, retry_delay_seconds or 0, retry_delay_seconds is not None,
                    code.value, *self._lease_params(lease),
                ),
            ).fetchone()
            return row is not None

    def complete(self, lease: JobLease) -> bool:
        with self._db.transaction() as conn:
            if not self._lock_lease(conn, lease):
                return False
            row = conn.execute("""
                UPDATE github_jobs
                SET state = 'succeeded', updated_at = clock_timestamp(), finished_at = clock_timestamp(),
                    lease_owner = NULL, lease_until = NULL, last_error_code = NULL
                WHERE """ + _LEASE_GUARD + " AND kind = 'review' RETURNING id", self._lease_params(lease),
            ).fetchone()
            return row is not None

    def cancel(self, job_id: int) -> bool:
        """Cancel an explicitly selected job and invalidate any outstanding lease."""
        with self._db.transaction() as conn:
            row = conn.execute("""
                UPDATE github_jobs
                SET state = 'cancelled', updated_at = clock_timestamp(), finished_at = clock_timestamp(),
                    lease_owner = NULL, lease_until = NULL
                WHERE id = %s AND state IN ('pending', 'running') RETURNING id
            """, (job_id,)).fetchone()
            return row is not None

    def resolve_reconciliation(self, lease: JobLease, *, cancel_job_ids: tuple[int, ...] = ()) -> int | None:
        """Record resolution after a consumer rechecks live state. Cancel only explicitly verified jobs."""
        if len(cancel_job_ids) > 1000 or any(type(item) is not int or item <= 0 for item in cancel_job_ids):
            raise ValueError("Invalid cancellation targets")
        with self._db.transaction() as conn:
            if not self._lock_lease(conn, lease):
                return None
            scope = conn.execute("""
                UPDATE github_jobs
                SET state = 'succeeded', updated_at = clock_timestamp(), finished_at = clock_timestamp(),
                    lease_owner = NULL, lease_until = NULL, last_error_code = NULL
                WHERE """ + _LEASE_GUARD + """ AND kind = 'reconcile'
                RETURNING id, app_id, installation_id, repository_id, repository_ids, pull_number, base_sha, head_sha
            """, self._lease_params(lease)).fetchone()
            if scope is None:
                return None
            if not cancel_job_ids:
                return 0
            # Scope comes from the locked database row, never from caller lease metadata.
            repositories = [scope["repository_id"]] if scope["repository_id"] else scope["repository_ids"]
            pull_number = scope["pull_number"]
            return conn.execute("""
                UPDATE github_jobs
                SET state = 'cancelled', updated_at = clock_timestamp(), finished_at = clock_timestamp(),
                    lease_owner = NULL, lease_until = NULL
                WHERE app_id = %s AND installation_id = %s AND kind = 'review'
                    AND state IN ('pending', 'running') AND id < %s AND id = ANY(%s::bigint[])
                    AND (%s OR repository_id = ANY(%s::bigint[]))
                    AND (%s::bigint IS NULL OR (pull_number = %s AND base_sha = %s AND head_sha = %s))
            """, (scope["app_id"], scope["installation_id"], scope["id"], list(cancel_job_ids), not repositories,
                  repositories, pull_number, pull_number, scope["base_sha"], scope["head_sha"])).rowcount
