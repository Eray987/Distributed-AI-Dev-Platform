# Master (`dap/master/`)

Owner: Baran. Settings come from `.env` through `config.py`.

## Status

- `python -m dap.master` starts the master on `MASTER_HOST:MASTER_PORT` from `.env`
  (default `0.0.0.0:8000`); the uvicorn command still works.
- `main.py` serves the `/api/v1` routes (health, agents, projects) with CORS
  from `.env`, and the built web interface (`frontend/dist`) at `/`, with
  `index.html` for React routes. Without a build, `/` explains how to build.
- `api/agents.py`: `POST /agents/register` and `POST /agents/{id}/heartbeat`
  behind the `X-Agent-Token` header; `GET /agents` lists agents.
- `api/projects.py`: create/list/get projects and tasks, `POST /decompose`
  (LLM failure → project `failed` + 502) and `POST /assign` with the scoring
  of contract section 8; agents without a recent heartbeat are marked offline first.
- `core/decomposer.py`: builds tasks per contract section 9; `core/selector.py`:
  scores agents per contract section 8 (reads `q` through the repository).
- Sprint 3: `POST /projects/{id}/run` starts `core/orchestrator.py` in a thread. It sends
  the tasks to the workers over A2A (`a2a_client.py`) in dependency order, follows them,
  stores the results and commits each task's files into `workspace/<project_id>/`
  (`core/integrator.py`). `GET /results`, `GET /files`, `GET /files/{path}` show them.
  `GET /agents/{id}/card` shows whether the master reaches a worker's A2A server.
- After the last task `core/acceptance.py` loads a copy of the generated application and
  tries its routes (list, create, get, update, delete per record); the result is
  `workspace/<project_id>/acceptance.json` (read it with `GET /files/acceptance.json`).
  An application that does not start fails the project.
- After each completed task `core/taskcheck.py` checks that task's files against the
  sketch (target file present, valid Python, the database functions and tables, the
  backend routes, the frontend element ids, the tests call every route). If there are
  problems and the task has attempts left, the task goes back to the same worker with
  the problems added to its description; the worker's fixed answer is checked again.
  On the last attempt the answer is committed anyway and the remaining problems are
  stored as a `task_check` event. A check that crashes is logged and skipped; it never
  fails a task.
- "Open the app": `POST /projects/{id}/preview` runs that project's application on
  its own port (`PREVIEW_PORT` 8100 upward, skipping taken ports); already-open
  applications keep running, each project opens its own app. At most five stay
  alive (LRU): opening a sixth stops the oldest. On startup the master also
  kills leftover preview processes from an earlier run (they are uvicorn
  processes whose folder is inside `workspace/`).
- `cli.py`: `python -m dap.master.cli agents` / `project <file or text>`;
  needs `MASTER_URL` in `.env`.
- Tests: `tests/test_agents.py`, `test_projects.py`, `test_decomposer.py`,
  `test_selector.py`, `test_cli.py`, `test_frontend.py`, `test_orchestrator.py`,
  `test_acceptance.py`, `test_taskcheck.py`, `test_preview.py`.
