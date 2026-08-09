CREATE TRIGGER tool_calls_running_only_terminates
BEFORE UPDATE ON tool_calls
WHEN OLD.status = 'running'
    AND (
        NEW.status IS NULL
        OR NEW.status NOT IN ('completed', 'failed', 'interrupted')
        OR NEW.finished_at IS NULL
        OR TRIM(NEW.finished_at) = ''
    )
BEGIN
    SELECT RAISE(ABORT, 'running tool call may only terminate');
END;

CREATE TRIGGER tool_calls_terminal_immutable
BEFORE UPDATE ON tool_calls
WHEN OLD.status <> 'running'
BEGIN
    SELECT RAISE(ABORT, 'terminal tool call is immutable');
END;

CREATE TRIGGER tool_calls_identity_immutable
BEFORE UPDATE ON tool_calls
WHEN NEW.case_id <> OLD.case_id
    OR NEW.task_key <> OLD.task_key
    OR NEW.attempt_id <> OLD.attempt_id
    OR NEW.call_seq <> OLD.call_seq
    OR NEW.tool_call_id <> OLD.tool_call_id
    OR NEW.tool_name <> OLD.tool_name
    OR NEW.started_at <> OLD.started_at
    OR NEW.args_json IS NOT OLD.args_json
BEGIN
    SELECT RAISE(ABORT, 'tool call identity is immutable');
END;

CREATE TRIGGER tool_calls_immutable_delete
BEFORE DELETE ON tool_calls
BEGIN
    SELECT RAISE(ABORT, 'tool calls cannot be deleted');
END;
