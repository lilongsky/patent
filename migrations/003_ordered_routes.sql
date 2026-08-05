CREATE TABLE route_candidates(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    execution_version INTEGER NOT NULL,
    position INTEGER NOT NULL CHECK(position > 0),
    provider TEXT NOT NULL,
    protocol TEXT NOT NULL CHECK(protocol IN (
        'anthropic', 'openai_responses', 'openai_chat_completions'
    )),
    model_alias TEXT NOT NULL,
    model TEXT,
    kind TEXT NOT NULL,
    tier TEXT NOT NULL,
    reasoning_effort_requested TEXT NOT NULL CHECK(
        reasoning_effort_requested IN ('low', 'medium', 'high', 'max')
    ),
    reasoning_effort_applied TEXT CHECK(
        reasoning_effort_applied IS NULL OR reasoning_effort_applied IN ('low', 'medium', 'high', 'max')
    ),
    effort_mode TEXT NOT NULL CHECK(effort_mode IN ('api_parameter', 'model_tier_only')),
    capabilities_json TEXT NOT NULL,
    transport TEXT NOT NULL,
    compatibility_error TEXT CHECK(compatibility_error IN (
        'model_alias_unavailable', 'adapter_unwired'
    )),
    PRIMARY KEY(case_id, task_key, execution_version, position),
    FOREIGN KEY(case_id, task_key, execution_version)
        REFERENCES route_snapshots(case_id, task_key, execution_version)
);

INSERT INTO route_candidates(
    case_id, task_key, execution_version, position, provider, protocol,
    model_alias, model, kind, tier, reasoning_effort_requested,
    reasoning_effort_applied, effort_mode, capabilities_json, transport, compatibility_error
)
SELECT
    case_id, task_key, execution_version, 1, primary_provider, primary_protocol,
    primary_model, primary_model, 'chat', 'legacy', 'low', NULL, 'model_tier_only',
    '[]', 'legacy', NULL
FROM route_snapshots;

INSERT INTO route_candidates(
    case_id, task_key, execution_version, position, provider, protocol,
    model_alias, model, kind, tier, reasoning_effort_requested,
    reasoning_effort_applied, effort_mode, capabilities_json, transport, compatibility_error
)
SELECT
    case_id, task_key, execution_version, 2, fallback_provider, fallback_protocol,
    fallback_model, fallback_model, 'chat', 'legacy', 'low', NULL, 'model_tier_only',
    '[]', 'legacy', NULL
FROM route_snapshots
WHERE fallback_provider IS NOT NULL;

CREATE TRIGGER route_candidates_immutable_update
BEFORE UPDATE ON route_candidates
BEGIN
    SELECT RAISE(ABORT, 'route candidates are immutable');
END;

CREATE TRIGGER route_candidates_immutable_delete
BEFORE DELETE ON route_candidates
BEGIN
    SELECT RAISE(ABORT, 'route candidates are immutable');
END;

ALTER TABLE model_calls ADD COLUMN transport TEXT NOT NULL DEFAULT 'legacy';
ALTER TABLE model_calls ADD COLUMN candidate_position INTEGER NOT NULL DEFAULT 1
    CHECK(candidate_position > 0);
ALTER TABLE model_calls ADD COLUMN reasoning_effort_requested TEXT CHECK(
    reasoning_effort_requested IS NULL OR reasoning_effort_requested IN ('low', 'medium', 'high', 'max')
);
ALTER TABLE model_calls ADD COLUMN reasoning_effort_applied TEXT CHECK(
    reasoning_effort_applied IS NULL OR reasoning_effort_applied IN ('low', 'medium', 'high', 'max')
);
ALTER TABLE model_calls ADD COLUMN effort_mode TEXT CHECK(
    effort_mode IS NULL OR effort_mode IN ('api_parameter', 'model_tier_only')
);

UPDATE model_calls
SET candidate_position = 2
WHERE route_step = 'fallback'
   OR EXISTS (
       SELECT 1
       FROM route_snapshots
       WHERE route_snapshots.case_id = model_calls.case_id
         AND route_snapshots.task_key = model_calls.task_key
         AND route_snapshots.execution_version = (
             SELECT attempts.execution_version
             FROM attempts
             WHERE attempts.case_id = model_calls.case_id
               AND attempts.task_key = model_calls.task_key
               AND attempts.attempt_id = model_calls.attempt_id
         )
         AND route_snapshots.fallback_provider = model_calls.provider
         AND route_snapshots.fallback_protocol = model_calls.protocol
         AND route_snapshots.fallback_model = model_calls.model
         AND (
             route_snapshots.primary_provider <> route_snapshots.fallback_provider
             OR route_snapshots.primary_protocol <> route_snapshots.fallback_protocol
             OR route_snapshots.primary_model <> route_snapshots.fallback_model
         )
   );

ALTER TABLE attempts ADD COLUMN candidate_position INTEGER NOT NULL DEFAULT 1
    CHECK(candidate_position > 0);

DROP TRIGGER attempts_terminal_immutable;

UPDATE attempts
SET candidate_position = 2
WHERE (
    SELECT model_calls.candidate_position
    FROM model_calls
    WHERE model_calls.case_id = attempts.case_id
      AND model_calls.task_key = attempts.task_key
      AND model_calls.attempt_id = attempts.attempt_id
    ORDER BY model_calls.call_seq DESC
    LIMIT 1
) = 2;

CREATE TRIGGER attempts_terminal_immutable
BEFORE UPDATE ON attempts
WHEN OLD.status <> 'running'
BEGIN
    SELECT RAISE(ABORT, 'terminal attempt is immutable');
END;

CREATE TRIGGER attempts_candidate_position_immutable
BEFORE UPDATE OF candidate_position ON attempts
BEGIN
    SELECT RAISE(ABORT, 'attempt candidate position is immutable');
END;
