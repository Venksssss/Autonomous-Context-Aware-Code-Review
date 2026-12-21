from hashlib import sha256
from pathlib import Path

from psycopg import sql

from app.config import settings
from app.services.github.database import DatabaseUnavailable, GitHubDatabase


MIGRATIONS = Path(__file__).resolve().parents[3] / "migrations"


def migrate(database: GitHubDatabase) -> list[str]:
    """Apply the checked-in migrations in one transaction using a migration role."""
    applied = []
    files = sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql"))
    if not files or [path.name[:3] for path in files] != [f"{index:03}" for index in range(1, len(files) + 1)]:
        raise RuntimeError("GitHub migrations must form a contiguous sequence")
    with database.transaction() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"github-migrations:{database.schema}",))
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(database.schema)))
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version text PRIMARY KEY,
                checksum text NOT NULL,
                applied_at timestamptz NOT NULL DEFAULT clock_timestamp()
            )
        """)
        known = {row["version"]: row["checksum"] for row in conn.execute("SELECT version, checksum FROM schema_migrations")}
        if known.keys() != {path.name for path in files[:len(known)]}:
            raise RuntimeError("Database migration history is not a prefix of the checked-in migrations")
        for path in files:
            source = path.read_text(encoding="utf-8")
            checksum = sha256(source.encode("utf-8")).hexdigest()
            if path.name in known:
                if known[path.name] != checksum:
                    raise RuntimeError(f"GitHub migration checksum mismatch: {path.name}")
                continue
            # The only multi-statement command comes from the checked-in migration.
            conn.execute(source, prepare=False)
            conn.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)", (path.name, checksum))
            applied.append(path.name)
    return applied


def main() -> int:
    if settings.database_url is None or not settings.database_url.get_secret_value().strip():
        print("DATABASE_URL is required for GitHub migrations.")
        return 1
    try:
        applied = migrate(GitHubDatabase(settings.database_url))
    except (DatabaseUnavailable, OSError, RuntimeError):
        print("GitHub migration failed. Check database availability, migration role, and schema history.")
        return 1
    print("Applied GitHub migrations: " + (", ".join(applied) if applied else "none"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
