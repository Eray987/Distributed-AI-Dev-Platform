# Architecture

How the Distributed AI Software Development Platform is built (Sprint 3). The
binding names, fields and endpoints are in
[`contracts/PROJECT_CONTRACT.md`](contracts/PROJECT_CONTRACT.md); this page explains
how the parts work together.

```text
                    Browser (any PC on Tailscale)
                               |
                http://<master-ip>:8000   (UI and API on ONE address)
                               |
+--------------------------- MASTER PC -----------------------------+
| FastAPI :8000                                                      |
|   /            -> built React UI (frontend/dist), SPA fallback     |
|   /api/v1/...  -> REST API                                         |
| core: decomposer -> selector -> orchestrator -> integrator         |
| SQLite data/dap.db      workspace/<project_id>/ (git repo)         |
+----------------------------------+--------------------------------+
     ^ register + heartbeat        |  A2A over HTTP+JSON (master is the client)
     | (worker -> master)          v  POST /message:send, GET /tasks/{id}
+------------------------- WORKER PC (x6) ---------------------------+
| FastAPI :9000  A2A server                                          |
|   GET  /.well-known/agent-card.json                                |
|   POST /message:send   (returns a Task immediately)                |
|   GET  /tasks/{id}     (status + artifacts with generated files)   |
| executor thread -> llm_client.chat() -> local Ollama model         |
+--------------------------------------------------------------------+
```

## The parts

| Part | Code | What it does |
| --- | --- | --- |
| Web interface | `frontend/` | Project form, task board, results and files, agents with status and reachability. Built once (`npm run build`); the master serves it. Polls every 3 s. |
| Master API | `dap/master/main.py`, `api/` | REST API under `/api/v1`, plus the UI at `/` |
| Decomposer | `dap/master/core/decomposer.py`, `core/plan.py` | One reflection call writes a brief of the requirement (records, rules, actions); the model then writes one area description per type, and `plan.expand` turns them into file-scoped cards (target files, acceptance command, dependency DAG) |
| Selector | `dap/master/core/selector.py` | Scores every online agent for a task: `S = w_c*C + w_r*R + w_x*X + 10*u - 15*q`; the reason is stored and shown |
| Orchestrator | `dap/master/core/orchestrator.py` | Sends ready tasks to their workers over A2A, follows them, collects the results; one task at a time per file (locks); retries on another agent; escalation after the last attempt |
| Gate | `dap/master/core/gate.py` | Deterministic check before a commit: the new files compile and import; the generated tests run and their counts are reported (a failing test does not block, it states a requirement) |
| Context map | `dap/master/core/context.py` | A compact map of the project (functions, routes, classes) for the prompts and the UI |
| Feature packs | `templates/features/`, `core/features.py` | Optional ready modules a project can choose (login, roles, CSV, audit log, dark mode, toasts): their files are installed before the first task and their instructions go into the cards |
| Integrator | `dap/master/core/integrator.py` | Copies `templates/webapp/` into `workspace/<project_id>/`, writes each task's files, one git commit per task |
| Database | `dap/master/db/` | SQLite: agents, projects (with the planning brief), tasks (card files, gate, failure kind, lessons), events, task results |
| Worker | `dap/worker/` | A2A server, a queue that runs one task at a time with the local model, registration and heartbeats |
| LLM client | `dap/shared/llm_client.py` | Local models only (Ollama, OpenAI-compatible API); `LLM_MOCK=1` for tests |

## One project, step by step

1. **Requirement.** The user enters a requirement document (20 to 12 000
   characters) on the web interface: `POST /projects`.
2. **Reflect and decompose.** One model call writes a brief of the requirement
   (goal, records with their fields, rules, actions, computed values, dashboard
   keys, assumptions). The master's model then writes one area description per
   type; the planner expands them into file-scoped cards, each with its target
   files, an acceptance command and a dependency DAG. The computed values and the
   dashboard keys go only to the cards that use them, so every agent uses the same
   names for them.
3. **Assign.** For each card the selector scores the online agents with their
   measured capabilities (coding, reasoning, context), the role bonus and the
   current load. The best agent and the reason are stored: the answer to "why
   did this task go to this agent?"
4. **Run.** The orchestrator installs the ready files of the chosen feature packs,
   then sends every card whose dependencies are completed
   to its agent's A2A server (`POST /message:send`) with the requirement, its
   target files, the files of the tasks it depends on, a map of the project and
   the lessons of its earlier attempts. Cards that write the same file wait for
   each other (file locks); independent cards run in parallel on different PCs.
5. **Execute.** The worker builds a prompt from the template file and asks its
   local model; the answer must contain exactly the task's files. The worker
   then loads every new Python file next to the files of the earlier tasks; on
   an error the model gets the error message and corrects its files, with
   PATCH (search/replace) corrections when it can, at most twice. A testing card
   is written in three small groups, each checked by running pytest.
6. **Gate and collect.** The master polls `GET /tasks/{id}`. A completed task's
   files pass the deterministic gate (compile, import, test report) and are
   committed to `workspace/<project_id>/`; every result (or error), the gate
   report and the failure kind are stored and shown on the web interface.
7. **Result.** When every card is completed, `workspace/<project_id>/` is a
   runnable application (`uvicorn backend.main:app`) whose git log shows which
   agent wrote which part. The acceptance check tries its pages and routes.
   Failed cards can be escalated into one revision card that gets their errors.

## Feature packs

A project may choose optional ready modules when it is created (`POST /projects`
with `features: ["auth", "csv_export"]`; the web interface shows a checkbox per
pack). `templates/features/<name>/` holds their `files/` (copied into the project
before the first task, never written by an agent) and `instructions.md` (the exact
integration lines, one section per card area). The available packs:

| Pack | What it adds | Needs |
| --- | --- | --- |
| `auth` | users/sessions tables, login/logout/me routes, a login page | - |
| `roles` | admin-only DELETE routes | `auth` |
| `csv_export` | one `/api/<things>/export.csv` route per table and a download link | - |
| `audit_log` | an audit table written by every change, and its route | - |
| `dark_mode` | a ready light/dark switch | - |
| `toasts` | small corner messages instead of `alert()` | - |

## Network

All PCs are in one Tailscale network. Connections go both ways: workers call
the master on port 8000 (register, heartbeat), the master calls the workers on
port 9000 (tasks). Every call between them carries the team's `X-Agent-Token`.
The setup and a first-run checklist are in [`SETUP.md`](SETUP.md);
`scripts/check_connection.py` tests a worker PC.

## What is deliberately simple

- No queue system, no WebSocket or SSE: the database holds the state, the UI polls.
- The A2A subset is written by hand (three operations); the deviations from the
  specification are listed in contract section 13.
- The generated application always has the same shape (FastAPI + SQLite + plain
  HTML/JavaScript), so small local models only fill in files.
- The gate and the acceptance check are deterministic scripts; the model is
  never the judge of whether its own work runs.
- Retrying a failed card on another agent, the escalation to a revision card,
  the metrics endpoint and the project map are in the prototype; the shared
  contract still needs the team's agreement for the new task fields.
