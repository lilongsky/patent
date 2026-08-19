# Patent review project

- Run the review workflow with `OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS=true opencode`. Select the displayed `coordinator`; OMO Slim maps it internally to `orchestrator` and loads `.opencode/oh-my-opencode-slim/orchestrator.md`. Model/provider routing remains user-managed outside this repository.
- Every task has an absolute `workspace_root` under `workspace/{publication_number}/`. Resolve all task-relative inputs, results, logs and artifacts beneath it; reject absolute or escaping paths.
- Every subagent invocation is one immutable attempt. The coordinator registers `task_key`, `attempt_id`, `attempt_dir` and `output_file` before launch; downstream work uses only selected pointers from `workflow_state.json`.
- Do not discover inputs by fixed legacy filenames, directory scans, mtime, or process cwd. A legacy path is valid only when it is explicitly passed as an input pointer.
- Subagents perform only their declared role and write only their assigned attempt result/artifacts. The coordinator owns state and `report.json`; the `report` agent returns the complete final Markdown and the coordinator writes it verbatim to `report.md`.
