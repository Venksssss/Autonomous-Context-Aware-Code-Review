from contextlib import contextmanager
from threading import BoundedSemaphore

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from pydantic import SecretStr


_CONNECTION_SLOTS = BoundedSemaphore(4)
_ACQUIRE_TIMEOUT = 2


class DatabaseUnavailable(RuntimeError):
    """Database connection or transaction failed. Driver diagnostics stay private."""


class GitHubDatabase:
    def __init__(self, dsn: SecretStr, *, schema: str = "github_intake"):
        self._dsn = dsn
        self.schema = schema

    @contextmanager
    def transaction(self):
        # Share capacity across request-scoped stores. Each slot opens a fresh
        # connection, so transaction and session state are never handed to another caller.
        if not _CONNECTION_SLOTS.acquire(timeout=_ACQUIRE_TIMEOUT):
            raise DatabaseUnavailable("github_database_busy")
        try:
            with psycopg.connect(
                self._dsn.get_secret_value(), autocommit=False, connect_timeout=3, row_factory=dict_row,
            ) as conn:
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                conn.execute("SET LOCAL synchronous_commit = on")
                conn.execute("SET LOCAL statement_timeout = '5s'")
                conn.execute("SET LOCAL lock_timeout = '2s'")
                conn.execute("SET LOCAL transaction_timeout = '15s'")
                conn.execute(sql.SQL("SET LOCAL search_path = {}, pg_temp").format(sql.Identifier(self.schema)))
                yield conn
            return
        except psycopg.Error:
            pass
        finally:
            _CONNECTION_SLOTS.release()
        raise DatabaseUnavailable("github_database_unavailable")
