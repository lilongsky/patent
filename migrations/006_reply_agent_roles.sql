-- M7.1 introduces business Agent roles without rewriting immutable task history.
-- SQLite has no ALTER TABLE form for a CHECK constraint, so use its documented
-- table-rebuild procedure while deferring the existing child foreign keys.
PRAGMA defer_foreign_keys = ON;

CREATE TABLE tasks_new(
    case_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN (
        'coordinator', 'feature', 'search', 'paper', 'screen',
        'pscreen', 'fetch', 'compare', 'judge', 'amendment-review',
        'reply-review', 'reply', 'report'
    )),
    created_at TEXT NOT NULL,
    PRIMARY KEY(case_id, task_key),
    FOREIGN KEY(case_id) REFERENCES cases(case_id)
);

INSERT INTO tasks_new(case_id, task_key, role, created_at)
SELECT case_id, task_key, role, created_at FROM tasks;

DROP TRIGGER tasks_immutable_update;
DROP TRIGGER tasks_immutable_delete;
DROP TABLE tasks;
ALTER TABLE tasks_new RENAME TO tasks;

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

PRAGMA foreign_key_check;
PRAGMA defer_foreign_keys = OFF;
