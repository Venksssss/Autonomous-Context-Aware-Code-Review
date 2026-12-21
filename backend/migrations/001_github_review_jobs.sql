CREATE TABLE github_deliveries (
    app_id bigint NOT NULL CHECK (app_id > 0),
    delivery_id uuid NOT NULL,
    event_type text NOT NULL CHECK (event_type IN ('pull_request', 'installation', 'installation_repositories')),
    body_digest bytea NOT NULL CHECK (octet_length(body_digest) = 32),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (app_id, delivery_id)
);
CREATE INDEX github_deliveries_digest_history ON github_deliveries (app_id, body_digest);

CREATE TABLE github_delivery_digests (
    app_id bigint NOT NULL CHECK (app_id > 0),
    body_digest bytea NOT NULL CHECK (octet_length(body_digest) = 32),
    event_type text NOT NULL CHECK (event_type IN ('pull_request', 'installation', 'installation_repositories')),
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (app_id, body_digest)
);
CREATE INDEX github_delivery_digest_expiry ON github_delivery_digests (expires_at);

CREATE TABLE github_jobs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    app_id bigint NOT NULL,
    delivery_id uuid NOT NULL,
    installation_id bigint NOT NULL CHECK (installation_id > 0),
    repository_id bigint CHECK (repository_id > 0),
    repository_ids bigint[] NOT NULL DEFAULT '{}',
    pull_number bigint CHECK (pull_number > 0),
    base_sha text CHECK (base_sha ~ '^[0-9a-f]{40}$'),
    head_sha text CHECK (head_sha ~ '^[0-9a-f]{40}$'),
    policy_version integer NOT NULL CHECK (policy_version > 0),
    action text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_]{0,63}$'),
    kind text NOT NULL CHECK (kind IN ('review', 'reconcile')),
    state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'running', 'succeeded', 'failed', 'cancelled')),
    max_attempts smallint NOT NULL CHECK (max_attempts BETWEEN 1 AND 20),
    attempt_count smallint NOT NULL DEFAULT 0 CHECK (attempt_count BETWEEN 0 AND max_attempts),
    fence bigint NOT NULL DEFAULT 0 CHECK (fence >= 0),
    lease_owner uuid,
    lease_until timestamptz,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    last_error_code text CHECK (last_error_code IN (
        'lease_expired', 'temporary_failure', 'rate_limited', 'access_revoked', 'invalid_snapshot', 'permanent_failure'
    )),
    FOREIGN KEY (app_id, delivery_id) REFERENCES github_deliveries (app_id, delivery_id) ON DELETE RESTRICT,
    UNIQUE (app_id, delivery_id),
    CHECK (
        (pull_number IS NULL AND base_sha IS NULL AND head_sha IS NULL)
        OR (repository_id IS NOT NULL AND pull_number IS NOT NULL AND base_sha IS NOT NULL AND head_sha IS NOT NULL)
    ),
    CHECK (kind <> 'review' OR pull_number IS NOT NULL),
    CHECK (repository_id IS NULL OR cardinality(repository_ids) = 0),
    CHECK (0 < ALL(repository_ids) AND array_position(repository_ids, NULL) IS NULL),
    CHECK (state <> 'pending' OR attempt_count < max_attempts),
    CHECK (state <> 'running' OR attempt_count > 0),
    CHECK ((state = 'running' AND lease_owner IS NOT NULL AND lease_until IS NOT NULL)
        OR (state <> 'running' AND lease_owner IS NULL AND lease_until IS NULL)),
    CHECK ((state IN ('succeeded', 'failed', 'cancelled')) = (finished_at IS NOT NULL))
);

CREATE UNIQUE INDEX github_review_snapshot ON github_jobs
    (app_id, installation_id, repository_id, pull_number, base_sha, head_sha, policy_version)
    WHERE kind = 'review' AND state <> 'cancelled';

CREATE UNIQUE INDEX github_one_running_review ON github_jobs
    (app_id, installation_id, repository_id, pull_number)
    WHERE kind = 'review' AND state = 'running';

CREATE INDEX github_pending_jobs ON github_jobs (kind, available_at, id) WHERE state = 'pending';
CREATE INDEX github_running_jobs ON github_jobs (kind, lease_until, id) WHERE state = 'running';
