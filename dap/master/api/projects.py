"""Project and task endpoints.

Owner: Baran - cards S1-05 and S1-06.

Endpoints to add (paths are relative to /api/v1, see docs/contracts/PROJECT_CONTRACT.md):

    POST /projects                 body ProjectCreate -> 201 Project      (S1-05)
        A missing or too short requirement_text gives 422 automatically.
    GET  /projects                                    -> 200 list[Project] (S1-05)
    GET  /projects/{id}                               -> 200 Project, 404  (S1-05)
    GET  /projects/{id}/tasks                         -> 200 list[Task]    (S1-05)
    POST /projects/{id}/decompose                     -> 200 list[Task]    (S1-06)
        Calls dap.master.core.decomposer and stores the tasks.
    POST /projects/{id}/assign                        -> 200 list[Task]    (S1-06)
        Calls dap.master.core.selector; fills assigned_agent_id and
        assignment_reason.
    POST /projects/{id}/run                           -> 202 Project, 409  (Sprint 3)
        Starts dap.master.core.orchestrator in a background thread. When agents
        are registered and online but none is idle, the project enters the run
        queue (Sprint 4): a watcher starts it when an agent is free again.
    GET  /projects/{id}/results                       -> 200 list[TaskResult]
    GET  /projects/{id}/files                         -> 200 list[str]
    GET  /projects/{id}/files/{path}                  -> 200 text, 404
    POST /projects/{id}/cancel                        -> 200 Project, 409  (Sprint 3)
        Stops the run (core/orchestrator.cancel): unfinished tasks fail.
    GET  /projects/{id}/queue                         -> 200 {"queued", "position"}
        The project's place in the run queue (Sprint 4); the UI polls it for
        the 'queued' banner.
    POST /projects/{id}/preview                       -> 200 {"project_id", "port"}
        Runs the generated application on PREVIEW_PORT (core/preview.py); 409 when
        it has no backend/main.py yet, 502 when it does not start.
    POST /projects/{id}/followup  body FollowupCreate -> 202 Project  (Sprint 4)
        A change on the finished application (core/followup.py): one `revision`
        task over the finished tasks, then the run starts on its own. 404, 409
        while a run is going or when the application is not completed.
    GET  /projects/{id}/export                        -> 200 zip  (Sprint 4)
        The generated application as one zip (integrator.export_zip): the app
        files, the helpers and acceptance.json, without .git, app.db and
        __pycache__. 404, 409 when the project has no files yet.

Status: all endpoints are done. After a successful decompose the project is "in_progress"
(the enum has no "decomposed"); while the model works it is "decomposing".

Rules:
- Use only the functions in dap.master.db.repositories. No SQL or session here.
- When the LLM is down or keeps returning broken JSON: answer with a clear
  {"detail": "..."} error, set the project status to "failed", never crash.
"""

import json
import logging
import subprocess
import sys
import uuid

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import PlainTextResponse

from dap.master import a2a_client
from dap.master.config import get_settings
from dap.master.core import (context, decomposer, features, followup, integrator,
                             orchestrator, preview, selector)
from dap.master.db import repositories, results
from dap.shared.enums import AgentStatus, ProjectStatus, TaskStatus, TaskType
from dap.shared.schemas import (FollowupCreate, Project, ProjectCreate, Task, TaskCreate,
                               TaskResult)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects", tags=["projects"])


def _get_project_or_404(project_id: str) -> Project:
    project = repositories.get_project(project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"Project {project_id!r} not found")
    return project


def _failing_tests(project_id: str) -> list[str]:
    """The FAILED lines of the project's own tests (empty when they pass or do not run)."""
    folder = integrator.project_dir(project_id)
    if not (folder / "tests").is_dir():
        return []
    try:
        done = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rf", "-p", "no:cacheprovider", "tests"],
            cwd=folder, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if done.returncode == 0:
        return []
    return [line for line in done.stdout.splitlines() if line.startswith("FAILED")][:10]


def _acceptance_failures(project_id: str) -> list[str]:
    """The failed checks of the last acceptance report (empty when it is clean or absent)."""
    path = integrator.project_dir(project_id) / "acceptance.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [f"{check.get('record') or 'application'} {check.get('step')}: "
            f"{check.get('detail')}"[:200]
            for check in report.get("checks", []) if check.get("result") == "fail"][:15]


@router.post("", response_model=Project, status_code=201)
def create_project(body: ProjectCreate) -> Project:
    try:
        features.names(body.features)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return repositories.create_project(body)


@router.get("", response_model=list[Project])
def list_projects() -> list[Project]:
    return repositories.list_projects()


@router.get("/features")
def list_features() -> list[dict]:
    """The feature packs a project may choose (templates/features/)."""
    return features.registry()


@router.get("/{project_id}", response_model=Project)
def get_project(project_id: str) -> Project:
    return _get_project_or_404(project_id)


@router.get("/{project_id}/tasks", response_model=list[Task])
def list_tasks(project_id: str) -> list[Task]:
    _get_project_or_404(project_id)
    return repositories.list_tasks(project_id)


@router.post("/{project_id}/decompose", response_model=list[Task])
def decompose_project(project_id: str) -> list[Task]:
    project = _get_project_or_404(project_id)
    existing = repositories.list_tasks(project_id)
    if existing:
        return existing

    repositories.set_project_status(project_id, ProjectStatus.DECOMPOSING)
    try:
        brief, task_creates = decomposer.decompose_with_brief(project.requirement_text,
                                                              project.style,
                                                              project.features)
    except RuntimeError as exc:
        logger.error("Decomposition of project %s failed: %s", project_id, exc)
        repositories.set_project_status(project_id, ProjectStatus.FAILED)
        raise HTTPException(status_code=502, detail=f"Decomposition failed: {exc}") from exc

    repositories.set_project_reflection(project_id, brief)
    tasks = repositories.create_tasks(project_id, task_creates)
    repositories.set_project_status(project_id, ProjectStatus.IN_PROGRESS)
    return tasks


@router.post("/{project_id}/assign", response_model=list[Task])
def assign_project(project_id: str) -> list[Task]:
    _get_project_or_404(project_id)
    tasks = repositories.list_tasks(project_id)
    if not tasks:
        raise HTTPException(status_code=409, detail="Project has no tasks; decompose it first")

    # An agent without a recent heartbeat must not get work (contract section 8).
    repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
    agents = repositories.list_agents()
    by_id = {task.id: task for task in tasks}
    done: set[str] = set()
    ordered: list[Task] = []

    def visit(task: Task) -> None:
        if task.id in done:
            return
        done.add(task.id)
        for dep_id in task.depends_on:
            if dep_id in by_id:
                visit(by_id[dep_id])
        ordered.append(task)

    for task in tasks:
        visit(task)

    for task in ordered:
        if task.status != TaskStatus.PENDING:
            continue
        choice = selector.select_agent(task, agents)
        if choice is None:
            continue
        agent, reason = choice
        repositories.assign_task(task.id, agent.agent_id, reason)
    return repositories.list_tasks(project_id)


@router.post("/{project_id}/run", response_model=Project, status_code=202)
def run_project(project_id: str) -> Project:
    """Send the assigned tasks to the workers over A2A; follow /tasks for the progress.

    When every online agent is busy, the project is queued and starts when an
    agent is free again (Sprint 4).
    """
    project = _get_project_or_404(project_id)
    if not repositories.list_tasks(project_id):
        raise HTTPException(status_code=409, detail="Project has no tasks; decompose it first")
    if orchestrator.is_running(project_id):
        raise HTTPException(status_code=409, detail="This project is already running")
    if orchestrator.is_queued(project_id):
        raise HTTPException(status_code=409, detail="This project is already in the run queue")
    repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
    online = [a for a in repositories.list_agents() if a.status != AgentStatus.OFFLINE]
    if online and not any(a.status == AgentStatus.IDLE for a in online):
        orchestrator.enqueue_run(project_id)
        results.record_event("run_queued", "all agents are busy; the run starts "
                             "when one is free again", project_id=project_id)
        return project
    if not orchestrator.start_run(project_id):
        raise HTTPException(status_code=409, detail="This project is already running")
    return project


@router.get("/{project_id}/events")
def list_events(project_id: str) -> list[dict]:
    """The project log: every recorded event, oldest first."""
    _get_project_or_404(project_id)
    return results.list_project_events(project_id)


@router.get("/{project_id}/results", response_model=list[TaskResult])
def list_results(project_id: str) -> list[TaskResult]:
    _get_project_or_404(project_id)
    return results.list_project_results(project_id)


@router.get("/{project_id}/files", response_model=list[str])
def list_files(project_id: str) -> list[str]:
    _get_project_or_404(project_id)
    return integrator.list_files(project_id)


@router.get("/{project_id}/files/{path:path}", response_class=PlainTextResponse)
def read_file(project_id: str, path: str) -> str:
    _get_project_or_404(project_id)
    try:
        return integrator.read_file(project_id, path)
    except (ValueError, FileNotFoundError):
        raise HTTPException(status_code=404, detail=f"File {path!r} not found")


@router.get("/{project_id}/export")
def export_project(project_id: str):
    """Download the generated application as one zip."""
    _get_project_or_404(project_id)
    try:
        content, filename = integrator.export_zip(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=f"Nothing to export: {exc}") from exc
    return Response(content=content, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/{project_id}/live")
def live_progress(project_id: str) -> list[dict]:
    """The model's writing progress of the running tasks (Sprint 4, streaming).

    The UI polls this every few seconds; each answer is fetched from the task's
    worker at that moment. A worker that does not answer is skipped.
    """
    _get_project_or_404(project_id)
    live = []
    for task in repositories.list_tasks(project_id):
        if task.status != TaskStatus.IN_PROGRESS:
            continue
        remote_id = repositories.remote_task_id(task.id)
        if not remote_id:
            continue
        agent = repositories.get_agent(task.assigned_agent_id)
        if agent is None or not agent.a2a_url:
            continue
        try:
            progress = a2a_client.get_progress(agent.a2a_url, remote_id,
                                               get_settings().agent_token)
        except a2a_client.A2AError:
            continue  # an unreachable worker shows nothing, it does not fail the page
        if "round" not in progress:
            continue  # the task stopped generating between polls: nothing live to show
        # the worker's own task_id/state stay out: the UI matches on the master's id
        live.append({"task_id": task.id, "type": task.type.value, "agent": agent.agent_id,
                     "round": progress.get("round"),
                     "generated_tokens": progress.get("generatedTokens", progress.get("generated_tokens")),
                     "current_file": progress.get("current_file"), "tail": progress.get("tail")})
    return live


@router.post("/{project_id}/preview")
def start_preview(project_id: str) -> dict:
    """Run the project's generated application; the UI opens http://<master>:<port>/."""
    _get_project_or_404(project_id)
    try:
        port = preview.start(project_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=409, detail=f"Cannot open the app: {exc}")
    except preview.PreviewError as exc:
        raise HTTPException(status_code=502, detail=f"The app does not start: {exc}")
    return {"project_id": project_id, "port": port}


@router.get("/{project_id}/queue")
def project_queue(project_id: str) -> dict:
    """Where the project stands in the run queue (the UI's 'queued' banner)."""
    _get_project_or_404(project_id)
    return {"queued": orchestrator.is_queued(project_id),
            "position": orchestrator.queue_position(project_id)}


@router.get("/{project_id}/map")
def project_map(project_id: str) -> dict:
    """The compact map of the project's code (symbols and routes), for the UI."""
    _get_project_or_404(project_id)
    return {"map": context.repo_map(project_id)}


@router.get("/{project_id}/metrics")
def project_metrics(project_id: str) -> dict:
    """Per-task instrumentation: attempts, tokens, time, failure kind, gate, tests."""
    _get_project_or_404(project_id)
    tasks = repositories.list_tasks(project_id)
    latest: dict[str, TaskResult] = {}
    for result in results.list_project_results(project_id):
        latest[result.task_id] = result
    rows = []
    for task in tasks:
        result = latest.get(task.id)
        gate = result.gate if result else None
        rows.append({
            "task_id": task.id, "title": task.title, "type": task.type.value,
            "status": task.status.value, "attempt": task.attempt,
            "agent_id": task.assigned_agent_id, "failure_kind": task.failure_kind,
            "lessons": task.lessons,
            "tokens_used": result.tokens_used if result else 0,
            "duration_ms": result.duration_ms if result else 0,
            "success": result.success if result else None,
            "gate": gate, "tests": (gate or {}).get("tests"),
        })
    return {
        "tasks": rows,
        "totals": {
            "tasks": len(tasks),
            "completed": sum(t.status == TaskStatus.COMPLETED for t in tasks),
            "failed": sum(t.status == TaskStatus.FAILED for t in tasks),
            "attempts": sum(t.attempt for t in tasks),
            "tokens": sum(row["tokens_used"] for row in rows),
            "agent_time_ms": sum(row["duration_ms"] for row in rows),
        },
    }


@router.post("/{project_id}/escalate", response_model=Project, status_code=202)
def escalate_project(project_id: str) -> Project:
    """The next step of the ladder after a failed run: one revision task with the errors.

    It reads the latest error of every failed task and the failing generated tests,
    creates a revision card over the finished tasks and starts the run. The human
    presses it (the UI shows the failures first); nothing loops by itself.
    """
    project = _get_project_or_404(project_id)
    if orchestrator.is_running(project_id):
        raise HTTPException(status_code=409, detail="This project is running; wait for it to finish")
    tasks = repositories.list_tasks(project_id)
    failed = [task for task in tasks if task.status == TaskStatus.FAILED]
    failing_tests = _failing_tests(project_id)
    acceptance_failures = _acceptance_failures(project_id)
    if not failed and not failing_tests and not acceptance_failures:
        raise HTTPException(status_code=409,
                            detail="Nothing to escalate: no failed task, the tests pass "
                                   "and the acceptance check is clean")
    problems = []
    for task in failed:
        last = [r for r in results.list_task_results(task.id) if not r.success]
        if last:
            problems.append(f"{task.title}: {(last[-1].error or last[-1].summary)[:200]}")
        else:
            problems.append(f"{task.title}: failed")
    if failing_tests:
        problems.append("The generated tests fail: " + "; ".join(failing_tests))
    if acceptance_failures:
        problems.append("The master's acceptance check fails: "
                        + "; ".join(acceptance_failures))
    instruction = ("The run failed. Repair the application and keep every part that works. "
                   "Problems: " + " | ".join(problems))[:2000]
    finished = [task.id for task in tasks if task.status == TaskStatus.COMPLETED]
    repositories.create_tasks(project_id, [TaskCreate(
        id=str(uuid.uuid4()), title="Escalation: repair the failed steps",
        description=f"Follow-up request from the escalation of a failed run: {instruction}",
        type=TaskType.REVISION, depends_on=finished,
        target_files=followup.revision_files(project_id),
    )])
    results.record_event("escalated", instruction, project_id=project_id)
    if not orchestrator.start_run(project_id):
        raise HTTPException(status_code=409, detail="This project is already running")
    return project


@router.post("/{project_id}/cancel", response_model=Project)
def cancel_project(project_id: str) -> Project:
    """Stop the project's run: unfinished tasks and the project become failed."""
    _get_project_or_404(project_id)
    if not orchestrator.cancel(project_id):
        raise HTTPException(status_code=409, detail="This project is not running")
    return _get_project_or_404(project_id)


@router.post("/{project_id}/tasks/{task_id}/rerun", response_model=Project, status_code=202)
def rerun_task(project_id: str, task_id: str) -> Project:
    """Run one finished task again (only it; the other steps keep their files)."""
    project = _get_project_or_404(project_id)
    task = repositories.get_task(task_id)
    if task is None or task.project_id != project_id:
        raise HTTPException(status_code=404, detail="Task not found")
    if orchestrator.is_running(project_id):
        raise HTTPException(status_code=409, detail="This project is running; wait for it to finish")
    try:
        orchestrator.reset_task(project_id, task_id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not orchestrator.start_run(project_id):
        raise HTTPException(status_code=409, detail="This project is already running")
    return project


@router.post("/{project_id}/followup", response_model=Project, status_code=202)
def followup_project(project_id: str, body: FollowupCreate) -> Project:
    """Apply a change to the finished application: one revision task, then a run.

    The tasks endpoint list shows the progress like any run; the revision task is
    the last one in GET /tasks.
    """
    project = _get_project_or_404(project_id)
    if orchestrator.is_running(project_id):
        raise HTTPException(status_code=409, detail="This project is running; wait for it to finish")
    try:
        followup.create_followup(project_id, body.instruction)
    except followup.FollowupError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not orchestrator.start_run(project_id):
        raise HTTPException(status_code=409, detail="This project is already running")
    return project
