from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock
from uuid import uuid4

import psycopg
import pytest
from pydantic import SecretStr

from app.services.github.database import DatabaseUnavailable, GitHubDatabase
from app.services.github import database as database_module
from app.services.github.job_store import (
    DeliveryConflict, FailureCode, GitHubJobStore, IntakeEvent, IntakeResult, JobLease,
)


EVENT = IntakeEvent("pull_request", "opened", 7, "review", 21, pull_number=2, base_sha="a" * 40, head_sha="b" * 40)
DIGEST = b"a" * 32


@pytest.fixture
def store():
    database = Mock(spec=GitHubDatabase)
    transaction = MagicMock()
    conn = transaction.__enter__.return_value
    database.transaction.return_value = transaction
    return GitHubJobStore(database), conn, transaction


def rows(conn, *results):
    conn.execute.side_effect = [Mock(**{"fetchone.return_value": result}) for result in results]


def lease(kind="review"):
    return JobLease(
        1, uuid4(), 4, datetime.now(timezone.utc), 9, uuid4(), 7, kind, "opened",
        21, [], 2, "a" * 40, "b" * 40, 1, 1, 5,
    )


def test_delivery_digest_and_job_share_one_transaction(store):
    jobs, conn, tx = store
    delivery_id = uuid4()
    rows(conn, {"delivery_id": delivery_id}, {"body_digest": DIGEST}, None, {"id": 1})
    assert jobs.record_delivery(9, delivery_id, DIGEST, EVENT) is IntakeResult.ACCEPTED
    assert tx.__enter__.call_count == tx.__exit__.call_count == 1
    tx.__exit__.assert_called_once_with(None, None, None)
    calls = conn.execute.call_args_list
    assert calls[0].args[1] == (9, delivery_id, "pull_request", DIGEST)
    assert calls[1].args[1] == (9, DIGEST, "pull_request", 30)
    assert calls[2].args[1] == (9, DIGEST, delivery_id)
    assert "WHERE kind = 'review' AND state <> 'cancelled'" in calls[3].args[0]
    assert calls[3].args[1] == (9, delivery_id, 7, "review", "opened", 21, [], 2, "a" * 40, "b" * 40, 1, 5)


def test_existing_delivery_returns_duplicate_without_enqueuing(store):
    jobs, conn, _ = store
    rows(conn, None, {"body_digest": DIGEST, "event_type": "pull_request"})
    assert jobs.record_delivery(9, uuid4(), DIGEST, EVENT) is IntakeResult.DUPLICATE
    assert conn.execute.call_count == 2


def test_delivery_identity_conflict_rolls_back(store):
    jobs, conn, tx = store
    rows(conn, None, {"body_digest": b"b" * 32, "event_type": "pull_request"})
    with pytest.raises(DeliveryConflict, match="delivery_identity_conflict"):
        jobs.record_delivery(9, uuid4(), DIGEST, EVENT)
    assert tx.__exit__.call_args.args[0] is DeliveryConflict


def test_digest_duplicate_keeps_alias_without_enqueuing(store):
    jobs, conn, tx = store
    rows(conn, {"delivery_id": uuid4()}, None, {"event_type": "pull_request"})
    assert jobs.record_delivery(9, uuid4(), DIGEST, EVENT) is IntakeResult.DUPLICATE
    assert conn.execute.call_count == 3
    tx.__exit__.assert_called_once_with(None, None, None)


def test_digest_event_mismatch_is_a_conflict(store):
    jobs, conn, tx = store
    rows(conn, {"delivery_id": uuid4()}, None, {"event_type": "installation"})
    with pytest.raises(DeliveryConflict, match="delivery_event_conflict"):
        jobs.record_delivery(9, uuid4(), DIGEST, EVENT)
    assert tx.__exit__.call_args.args[0] is DeliveryConflict


def test_duplicate_snapshot_does_not_require_a_new_job(store):
    jobs, conn, _ = store
    rows(conn, {"delivery_id": uuid4()}, {"body_digest": DIGEST}, None, None)
    assert jobs.record_delivery(9, uuid4(), DIGEST, EVENT) is IntakeResult.DUPLICATE


def test_expired_marker_does_not_bypass_retained_delivery_history(store):
    jobs, conn, _ = store
    rows(conn, {"delivery_id": uuid4()}, {"body_digest": DIGEST}, {"event_type": "pull_request"})
    assert jobs.record_delivery(9, uuid4(), DIGEST, EVENT) is IntakeResult.DUPLICATE
    assert conn.execute.call_count == 3


def test_commit_failure_is_sanitized(monkeypatch):
    conn = MagicMock()
    marker = "sensitive commit diagnostic"
    conn.__exit__.side_effect = psycopg.OperationalError(marker)
    monkeypatch.setattr(psycopg, "connect", Mock(return_value=conn))
    store = GitHubJobStore(GitHubDatabase(SecretStr("test-only")))
    rows(conn.__enter__.return_value, *([None] * 6), {"delivery_id": uuid4()}, {"body_digest": DIGEST}, None, {"id": 1})
    with pytest.raises(DatabaseUnavailable) as raised:
        store.record_delivery(9, uuid4(), DIGEST, EVENT)
    assert marker not in str(raised.value) and raised.value.__context__ is None


def test_ambiguous_commit_can_be_retried_using_the_same_delivery_id(monkeypatch):
    first = MagicMock()
    first.__exit__.side_effect = psycopg.OperationalError("connection lost at commit")
    second = MagicMock()
    delivery_id = uuid4()
    rows(first.__enter__.return_value, *([None] * 6), {"delivery_id": delivery_id}, {"body_digest": DIGEST}, None, {"id": 1})
    rows(second.__enter__.return_value, *([None] * 6), None, {"body_digest": DIGEST, "event_type": "pull_request"})
    monkeypatch.setattr(psycopg, "connect", Mock(side_effect=[first, second]))
    store = GitHubJobStore(GitHubDatabase(SecretStr("test-only")))
    with pytest.raises(DatabaseUnavailable):
        store.record_delivery(9, delivery_id, DIGEST, EVENT)
    assert store.record_delivery(9, delivery_id, DIGEST, EVENT) is IntakeResult.DUPLICATE


def test_connection_saturation_is_bounded_without_connecting(monkeypatch):
    slots = Mock()
    slots.acquire.return_value = False
    connect = Mock()
    monkeypatch.setattr(database_module, "_CONNECTION_SLOTS", slots)
    monkeypatch.setattr(psycopg, "connect", connect)
    with pytest.raises(DatabaseUnavailable, match="github_database_busy"):
        with GitHubDatabase(SecretStr("test-only")).transaction():
            pytest.fail("Connection limit was bypassed")
    slots.acquire.assert_called_once_with(timeout=2)
    slots.release.assert_not_called()
    connect.assert_not_called()


def test_connection_slot_is_returned_when_connect_fails(monkeypatch):
    slots = Mock()
    slots.acquire.return_value = True
    monkeypatch.setattr(database_module, "_CONNECTION_SLOTS", slots)
    monkeypatch.setattr(psycopg, "connect", Mock(side_effect=psycopg.OperationalError("confidential DSN")))
    with pytest.raises(DatabaseUnavailable) as error:
        with GitHubDatabase(SecretStr("test-only")).transaction():
            pytest.fail("Connection failure was swallowed")
    slots.release.assert_called_once_with()
    assert "confidential DSN" not in str(error.value)
    assert error.value.__context__ is None


def test_claim_returns_fencing_and_uses_database_clock(store):
    jobs, conn, _ = store
    claimed = lease()
    rows(conn, None, vars(claimed))
    assert jobs.claim("review", claimed.lease_owner) == claimed
    retire, acquire = conn.execute.call_args_list
    assert "attempt_count = max_attempts" in retire.args[0]
    assert "SKIP LOCKED" in acquire.args[0]
    assert "fence = job.fence + 1" in acquire.args[0]
    assert "clock_timestamp()" in acquire.args[0]
    assert acquire.args[1] == ("review", claimed.lease_owner, 60)


@pytest.mark.parametrize("operation", ["renew", "complete", "fail", "resolve_reconciliation"])
def test_worker_mutations_are_fenced(store, operation):
    jobs, conn, _ = store
    stale = lease()
    rows(conn, {"id": stale.id}, None)
    args = (stale, FailureCode.TEMPORARY_FAILURE) if operation == "fail" else (stale,)
    assert not getattr(jobs, operation)(*args)
    statement, params = conn.execute.call_args.args
    assert "lease_until > clock_timestamp()" in statement
    assert "lease_owner = %s AND fence = %s" in statement
    assert params[-3:] == (stale.id, stale.lease_owner, stale.fence)
    assert "FOR UPDATE" in conn.execute.call_args_list[0].args[0]


def test_retry_passes_bounded_delay_and_safe_error_code(store):
    jobs, conn, _ = store
    rows(conn, {"id": 1}, {"id": 1})
    assert jobs.fail(lease(), FailureCode.RATE_LIMITED, retry_delay_seconds=90)
    statement, params = conn.execute.call_args.args
    assert "attempt_count < max_attempts" in statement
    assert params[:4] == (True, 90, True, "rate_limited")
    with pytest.raises(ValueError):
        jobs.fail(lease(), FailureCode.RATE_LIMITED, retry_delay_seconds=3601)
    with pytest.raises(ValueError):
        jobs.fail(lease(), "raw driver error")


def test_reconciliation_cancels_only_explicit_ids_in_persisted_scope(store):
    jobs, conn, _ = store
    scoped = {"id": 4, "app_id": 9, "installation_id": 7, "repository_id": None, "repository_ids": [21],
              "pull_number": None, "base_sha": None, "head_sha": None}
    conn.execute.side_effect = [
        Mock(**{"fetchone.return_value": {"id": 4}}), Mock(**{"fetchone.return_value": scoped}), Mock(rowcount=1),
    ]
    assert jobs.resolve_reconciliation(lease("reconcile"), cancel_job_ids=(2, 3)) == 1
    _, _, cancel = conn.execute.call_args_list
    assert "id < %s" in cancel.args[0]
    assert "base_sha = %s AND head_sha = %s" in cancel.args[0]
    assert cancel.args[1] == (9, 7, 4, [2, 3], False, [21], None, None, None, None)
