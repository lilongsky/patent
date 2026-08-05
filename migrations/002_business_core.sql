ALTER TABLE cases ADD COLUMN original_input TEXT NOT NULL DEFAULT '';

CREATE TRIGGER cases_identity_immutable
BEFORE UPDATE OF case_id, original_input ON cases
WHEN NEW.case_id <> OLD.case_id OR NEW.original_input <> OLD.original_input
BEGIN
    SELECT RAISE(ABORT, 'case identity is immutable');
END;

CREATE TRIGGER cases_immutable_delete
BEFORE DELETE ON cases
BEGIN
    SELECT RAISE(ABORT, 'cases cannot be deleted');
END;

CREATE TABLE case_aliases(
    case_id TEXT NOT NULL,
    alias TEXT NOT NULL,
    alias_type TEXT NOT NULL CHECK(alias_type IN ('publication', 'application')),
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_id, alias),
    UNIQUE(alias),
    FOREIGN KEY(case_id) REFERENCES cases(case_id)
);

INSERT INTO case_aliases(case_id, alias, alias_type, created_at)
SELECT
    case_id,
    case_id,
    CASE WHEN instr(case_id, '.') > 0 THEN 'application' ELSE 'publication' END,
    created_at
FROM cases;

CREATE TRIGGER case_aliases_append_only_update
BEFORE UPDATE ON case_aliases
BEGIN
    SELECT RAISE(ABORT, 'case aliases are append-only');
END;

CREATE TRIGGER case_aliases_append_only_delete
BEFORE DELETE ON case_aliases
BEGIN
    SELECT RAISE(ABORT, 'case aliases are append-only');
END;

CREATE TABLE tasks(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN (
        'coordinator', 'feature', 'search', 'paper', 'screen',
        'pscreen', 'fetch', 'compare', 'judge', 'report'
    )),
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_id, task_key),
    FOREIGN KEY(case_id) REFERENCES cases(case_id)
);

CREATE TRIGGER tasks_immutable_update
BEFORE UPDATE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'tasks are immutable');
END;

CREATE TRIGGER tasks_immutable_delete
BEFORE DELETE ON tasks
BEGIN
    SELECT RAISE(ABORT, 'tasks are immutable');
END;

CREATE TABLE route_snapshots(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    execution_version INTEGER NOT NULL CHECK(execution_version > 0),
    primary_provider TEXT NOT NULL,
    primary_protocol TEXT NOT NULL CHECK(primary_protocol IN (
        'anthropic', 'openai_responses', 'openai_chat_completions'
    )),
    primary_model TEXT NOT NULL,
    fallback_provider TEXT,
    fallback_protocol TEXT CHECK(fallback_protocol IS NULL OR fallback_protocol IN (
        'anthropic', 'openai_responses', 'openai_chat_completions'
    )),
    fallback_model TEXT,
    config_sha256 TEXT NOT NULL CHECK(
        length(config_sha256) = 64 AND config_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_id, task_key, execution_version),
    FOREIGN KEY(case_id, task_key) REFERENCES tasks(case_id, task_key),
    CHECK(
        (fallback_provider IS NULL AND fallback_protocol IS NULL AND fallback_model IS NULL)
        OR
        (fallback_provider IS NOT NULL AND fallback_protocol IS NOT NULL AND fallback_model IS NOT NULL)
    )
);

CREATE TRIGGER route_snapshots_immutable_update
BEFORE UPDATE ON route_snapshots
BEGIN
    SELECT RAISE(ABORT, 'route snapshots are immutable');
END;

CREATE TRIGGER route_snapshots_immutable_delete
BEFORE DELETE ON route_snapshots
BEGIN
    SELECT RAISE(ABORT, 'route snapshots are immutable');
END;

CREATE TABLE attempts(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    execution_version INTEGER NOT NULL,
    attempt_dir TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'partial', 'failed', 'cancelled')),
    execution_mode TEXT NOT NULL DEFAULT 'run' CHECK(execution_mode IN ('run', 'reuse')),
    source_attempt_id TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    error_class TEXT,
    PRIMARY KEY(case_id, task_key, attempt_id),
    UNIQUE(case_id, attempt_dir),
    FOREIGN KEY(case_id, task_key, execution_version)
        REFERENCES route_snapshots(case_id, task_key, execution_version),
    FOREIGN KEY(case_id, task_key, source_attempt_id)
        REFERENCES attempts(case_id, task_key, attempt_id),
    CHECK(
        (status = 'running' AND finished_at IS NULL)
        OR
        (status <> 'running' AND finished_at IS NOT NULL)
    ),
    CHECK(
        (execution_mode = 'run' AND source_attempt_id IS NULL)
        OR
        (execution_mode = 'reuse' AND source_attempt_id IS NOT NULL)
    )
);

CREATE UNIQUE INDEX attempts_one_running_per_task
ON attempts(case_id, task_key)
WHERE status = 'running';

CREATE TRIGGER attempts_identity_immutable
BEFORE UPDATE ON attempts
WHEN NEW.case_id <> OLD.case_id
    OR NEW.task_key <> OLD.task_key
    OR NEW.attempt_id <> OLD.attempt_id
    OR NEW.execution_version <> OLD.execution_version
    OR NEW.attempt_dir <> OLD.attempt_dir
    OR NEW.execution_mode <> OLD.execution_mode
    OR NEW.source_attempt_id IS NOT OLD.source_attempt_id
    OR NEW.started_at <> OLD.started_at
BEGIN
    SELECT RAISE(ABORT, 'attempt identity is immutable');
END;

CREATE TRIGGER attempts_terminal_immutable
BEFORE UPDATE ON attempts
WHEN OLD.status <> 'running'
BEGIN
    SELECT RAISE(ABORT, 'terminal attempt is immutable');
END;

CREATE TRIGGER attempts_running_only_terminates
BEFORE UPDATE ON attempts
WHEN OLD.status = 'running' AND NEW.status = 'running'
BEGIN
    SELECT RAISE(ABORT, 'running attempt may only terminate');
END;

CREATE TRIGGER attempts_immutable_delete
BEFORE DELETE ON attempts
BEGIN
    SELECT RAISE(ABORT, 'attempts are immutable');
END;

CREATE TABLE artifacts(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    kind TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK(length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
    validation_status TEXT NOT NULL CHECK(validation_status IN ('passed', 'failed')),
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_id, task_key, attempt_id, relative_path),
    UNIQUE(case_id, relative_path),
    FOREIGN KEY(case_id, task_key, attempt_id)
        REFERENCES attempts(case_id, task_key, attempt_id)
);

CREATE TRIGGER artifacts_immutable_update
BEFORE UPDATE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts are immutable');
END;

CREATE TRIGGER artifacts_immutable_delete
BEFORE DELETE ON artifacts
BEGIN
    SELECT RAISE(ABORT, 'artifacts are immutable');
END;

CREATE TABLE task_selections(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    selection_seq INTEGER NOT NULL CHECK(selection_seq > 0),
    action TEXT NOT NULL CHECK(action IN ('select', 'clear')),
    attempt_id TEXT,
    artifact_path TEXT,
    artifact_sha256 TEXT,
    actor TEXT NOT NULL CHECK(actor IN ('coordinator', 'user')),
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_id, task_key, selection_seq),
    FOREIGN KEY(case_id, task_key) REFERENCES tasks(case_id, task_key),
    FOREIGN KEY(case_id, task_key, attempt_id, artifact_path)
        REFERENCES artifacts(case_id, task_key, attempt_id, relative_path),
    CHECK(
        (action = 'select' AND attempt_id IS NOT NULL AND artifact_path IS NOT NULL
            AND length(artifact_sha256) = 64
            AND artifact_sha256 NOT GLOB '*[^0-9a-f]*')
        OR
        (action = 'clear' AND attempt_id IS NULL AND artifact_path IS NULL
            AND artifact_sha256 IS NULL)
    )
);

CREATE TRIGGER task_selections_append_only_update
BEFORE UPDATE ON task_selections
BEGIN
    SELECT RAISE(ABORT, 'task selections are append-only');
END;

CREATE TRIGGER task_selections_append_only_delete
BEFORE DELETE ON task_selections
BEGIN
    SELECT RAISE(ABORT, 'task selections are append-only');
END;

CREATE TABLE model_calls(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    call_seq INTEGER NOT NULL CHECK(call_seq > 0),
    provider TEXT NOT NULL,
    protocol TEXT NOT NULL,
    model TEXT NOT NULL,
    route_step TEXT NOT NULL CHECK(route_step IN ('primary', 'retry', 'fallback')),
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'failed')),
    duration_ms INTEGER CHECK(duration_ms IS NULL OR duration_ms >= 0),
    input_tokens INTEGER CHECK(input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK(output_tokens IS NULL OR output_tokens >= 0),
    error_class TEXT,
    error_code TEXT,
    prompt_sha256 TEXT NOT NULL CHECK(
        length(prompt_sha256) = 64 AND prompt_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    config_sha256 TEXT NOT NULL CHECK(
        length(config_sha256) = 64 AND config_sha256 NOT GLOB '*[^0-9a-f]*'
    ),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY(case_id, task_key, attempt_id, call_seq),
    FOREIGN KEY(case_id, task_key, attempt_id)
        REFERENCES attempts(case_id, task_key, attempt_id)
);

CREATE TABLE tool_calls(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    call_seq INTEGER NOT NULL CHECK(call_seq > 0),
    tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'failed', 'interrupted')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    args_json TEXT,
    result_summary_json TEXT,
    artifact_path TEXT,
    artifact_sha256 TEXT,
    error_class TEXT,
    PRIMARY KEY(case_id, task_key, attempt_id, call_seq),
    UNIQUE(case_id, task_key, attempt_id, tool_call_id),
    FOREIGN KEY(case_id, task_key, attempt_id)
        REFERENCES attempts(case_id, task_key, attempt_id)
);
