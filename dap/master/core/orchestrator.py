"""Runs a project on the workers over A2A (contract sections 8 and 13).

Owner: Baran - Sprint 3.

    start_run(project_id) -> bool       False when this project is already running
    run_project(project_id, ...)        the work itself (start_run calls it in a thread)

For one run:
- Every assigned task goes to its agent when all the tasks in its depends_on are
  completed; it gets their files, and those of the tasks before them, as
  dependency_files (the testing task also sees backend/database.py). Tasks without open
  dependencies are sent at once, so they run in parallel on different agents
  (one agent runs its tasks one after another).
- An agent that is offline or has no A2A address is replaced with the section 8
  selection among the online agents; with none online the task fails with
  "no online agent". A task whose dependency failed fails with "dependency failed".
- The master asks each worker every A2A_POLL_INTERVAL_SEC. A task fails when it
  is not finished after TASK_TIMEOUT_SEC or when its worker is unreachable three
  times in a row. Every result is stored (results.store_task_result) and every
  completed task is committed to workspace/<project_id>/ (integrator).
- A worker-level failure (the model broke, bad output, timeout, unreachable
  worker) is retried inside the run on a different agent, at most MAX_TASK_ATTEMPTS
  attempts in total (Sprint 4); a task with no other agent left stays failed. A
  cancelled task, a dependency failure and "no online agent" are never retried.
- Project status: in_progress while running, then integrating, then completed
  (all tasks completed) or failed.
- Integrating: when all tasks completed, the master runs its acceptance check
  (acceptance.py) on workspace/<project_id>/; an application that does not even
  start fails the project. The result is acceptance.json in the project folder.
- cancel(project_id) ("Cancel" in the UI) stops a run at its next round: every task
  not completed fails with "cancelled by the user", the project fails, and every
  task the master had sent is also cancelled on its worker (A2A CancelTask, best
  effort: the worker stops the model at its next check and answers
  TASK_STATE_CANCELED). "Run again" continues afterwards.
- A new run ("Run again" in the UI) sends the failed tasks again, to their agent
  (or a replacement, as above); attempt counts the tries, the old error stays stored.
Choosing another agent for a failed task within one run is Sprint 4.

Parallel mode (RUN_MODE=parallel, team decision of 23 November): tasks whose
dependencies are done start together (the sender already works that way), and the
testing task additionally depends on the backend only, so frontend and testing
run at the same time on different agents. The default stays sequential.

Follow-up requests (Sprint 4): POST /projects/{id}/followup on a completed
project creates one `revision` task that depends on every finished task, so its
run delivers the current files to the worker, and starts the run (core/followup.py).
The run ends with the usual acceptance check and sets the project to completed
or failed again; "Run again" after a failed revision sends the revision again.

Run queue (Sprint 4): POST /projects/{id}/run with registered online agents but
none idle queues the project instead of starting it at once (enqueue, below).
A watcher thread starts the first queued project as soon as an agent is idle
again, so several projects can be started one after another without watching
them. `is_queued` and the queue position are for the API; "Run again" on a
queued project answers 409, and cancel(project_id) removes it from the queue.

Review note (Baran, S3 adoption of master core and api):
- The project is completed when the application starts; failed acceptance checks are
  only reported in acceptance.json, they do not fail the project.
- POST /projects/{id}/run answers 202 with the project as it is at that moment; the
  status changes to in_progress a moment later, so the UI follows /tasks and /projects.
"""

import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

from dap.master import a2a_client
from dap.master.config import get_settings
from dap.master.core import acceptance, context, features, followup, gate, integrator, selector
from dap.master.db import repositories, results
from dap.shared.enums import (
    A2A_TO_TASK_STATUS,
    A2ATaskState,
    AgentStatus,
    MAX_TASK_ATTEMPTS,
    ProjectStatus,
    TaskStatus,
    TaskType,
)
from dap.shared.schemas import (
    A2ATask,
    Agent,
    DapTaskOutput,
    DapTaskPayload,
    GeneratedFile,
    Task,
    TaskCreate,
    TaskResult,
    first_data,
)

logger = logging.getLogger(__name__)

UNREACHABLE_LIMIT = 3

_running: set[str] = set()
_cancelled: set[str] = set()  # runs asked to stop; checked once per round
_running_lock = threading.Lock()
CANCELLED = "cancelled by the user"

# Projects waiting for a free agent (Sprint 4): the watcher starts them in order.
_queue: deque[str] = deque()
_queue_lock = threading.Lock()
_watcher: threading.Thread | None = None


def is_queued(project_id: str) -> bool:
    with _queue_lock:
        return project_id in _queue


def queue_position(project_id: str) -> int | None:
    """1-based position in the run queue, or None when it is not queued."""
    with _queue_lock:
        try:
            return list(_queue).index(project_id) + 1
        except ValueError:
            return None


def enqueue_run(project_id: str) -> bool:
    """Put a project in the run queue; False when it is queued already.

    Starts the watcher thread on the first project (daemon; it polls until the
    queue is empty, so it ends by itself).
    """
    global _watcher
    with _queue_lock:
        if project_id in _queue:
            return False
        _queue.append(project_id)
    if _watcher is None or not _watcher.is_alive():
        _watcher = threading.Thread(target=_watch_queue, name="run-queue", daemon=True)
        _watcher.start()
    return True


def _watch_queue() -> None:
    """Start queued projects while an agent is idle; the thread ends with the queue."""
    while True:
        with _queue_lock:
            if not _queue:
                return
        repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
        idle = [a for a in repositories.list_agents() if a.status == AgentStatus.IDLE]
        if not idle:
            time.sleep(min(get_settings().a2a_poll_interval_sec, 2.0))
            continue
        with _queue_lock:  # a cancel may have emptied the queue in the meantime
            project_id = _queue.popleft() if _queue else None
        if project_id is None:
            continue
        results.record_event("run_started_from_queue", "an agent is free again",
                             project_id=project_id)
        start_run(project_id)


def is_running(project_id: str) -> bool:
    with _running_lock:
        return project_id in _running


def cancel(project_id: str) -> bool:
    """Stop the project's run; False when there was nothing to stop.

    A running project stops at its next round. A project whose run is gone (the
    master was restarted half way) gets its unfinished tasks and itself set to failed.
    A queued project leaves the queue (nothing else to stop).
    """
    with _queue_lock:
        if project_id in _queue:
            _queue.remove(project_id)
            return True
    with _running_lock:
        if project_id in _running:
            _cancelled.add(project_id)
            return True
    open_tasks = [t for t in repositories.list_tasks(project_id)
                  if t.status == TaskStatus.IN_PROGRESS]
    project = repositories.get_project(project_id)
    if not open_tasks and (project is None or project.status not in (
            ProjectStatus.IN_PROGRESS, ProjectStatus.INTEGRATING)):
        return False
    for task in open_tasks:
        repositories.set_task_status(task.id, TaskStatus.FAILED)
        results.record_event("task_failed", CANCELLED, task_id=task.id)
    repositories.set_project_status(project_id, ProjectStatus.FAILED)
    return True


def reset_task(project_id: str, task_id: str) -> Task:
    """Put one finished task back in the queue, so the next run sends only it.

    The other tasks keep their status: run_project sends every task that is not
    completed, so on a finished project this reruns just the chosen step, with
    the files of the tasks it depends on.
    """
    task = repositories.get_task(task_id)
    if task is None or task.project_id != project_id:
        raise ValueError("Task not found")
    if task.status not in (TaskStatus.COMPLETED, TaskStatus.FAILED):
        raise ValueError("Only a finished task can run again")
    return repositories.set_task_status(task_id, TaskStatus.FAILED)


def start_run(project_id: str) -> bool:
    """Start run_project in a background thread; False when it already runs."""
    with _running_lock:
        if project_id in _running:
            return False
        _running.add(project_id)

    def work() -> None:
        try:
            run_project(project_id)
        except Exception:  # never let a run die silently
            logger.exception("Run of project %s crashed", project_id)
            repositories.set_project_status(project_id, ProjectStatus.FAILED)
        finally:
            with _running_lock:
                _running.discard(project_id)
                _cancelled.discard(project_id)

    threading.Thread(target=work, name=f"run-{project_id[:8]}", daemon=True).start()
    return True


@dataclass
class _Sent:
    agent: Agent
    remote_id: str
    sent_at: float
    unreachable: int = 0


@dataclass
class _Run:
    project_id: str
    run_id: str
    requirement_text: str
    features: list[str]
    records: list[str]
    token: str
    client: object
    timeout: float
    waiting: dict[str, Task]
    sent: dict[str, _Sent] = field(default_factory=dict)
    files: dict[str, list[GeneratedFile]] = field(default_factory=dict)
    status: dict[str, TaskStatus] = field(default_factory=dict)
    # One task at a time per file: path -> task id (no two agents edit one file).
    locks: dict[str, str] = field(default_factory=dict)


def _drive(run: _Run, poll: float) -> None:
    """Send and follow the tasks until nothing waits and nothing runs."""
    while run.waiting or run.sent:
        with _running_lock:
            stop = run.project_id in _cancelled
        if stop:
            for task_id, sent in list(run.sent.items()):
                try:  # A2A CancelTask: stop the model on the worker, best effort
                    run.client.cancel_task(sent.agent.a2a_url, sent.remote_id, run.token)
                except a2a_client.A2AError:
                    pass
                _fail(run, repositories.get_task(task_id), sent.agent.agent_id, CANCELLED, sent)
            for task in list(run.waiting.values()):
                _fail(run, task, task.assigned_agent_id, CANCELLED)
            run.sent.clear()
            run.waiting.clear()
            break
        before = len(run.waiting)
        _send_ready_tasks(run)
        if not run.sent and len(run.waiting) == before:
            # Nothing runs and nothing can start: a dependency will never finish.
            for task in list(run.waiting.values()):
                del run.waiting[task.id]
                _fail(run, task, task.assigned_agent_id, "dependency never finished")
            break
        _poll_sent_tasks(run)
        if run.waiting or run.sent:
            time.sleep(poll)


def _auto_revision(run: _Run, report: dict) -> Task | None:
    """One revision card with the failed checks of the acceptance report."""
    problems = [f"{check['record'] or 'application'} {check['step']}: {check['detail']}"
                for check in report.get("checks", []) if check["result"] == "fail"][:15]
    if not problems:
        return None
    instruction = ("The application is built but the master's acceptance check fails. "
                   "Repair the application and keep every part that works. Problems: "
                   + " | ".join(problems))[:2000]
    finished = [task.id for task in repositories.list_tasks(run.project_id)
                if task.status == TaskStatus.COMPLETED]
    results.record_event("auto_revision", instruction, project_id=run.project_id)
    return repositories.create_tasks(run.project_id, [TaskCreate(
        id=str(uuid.uuid4()), title="Automatic repair: the acceptance check",
        description=f"Follow-up request from the acceptance check: {instruction}",
        type=TaskType.REVISION, depends_on=finished,
        target_files=followup.revision_files(run.project_id))])[0]


def run_project(project_id: str, *, client=a2a_client, poll_interval: float | None = None,
                task_timeout: float | None = None) -> ProjectStatus:
    """Send, follow and collect every task of the project; return the final status."""
    settings = get_settings()
    project = repositories.get_project(project_id)
    if project is None:
        raise ValueError(f"Project {project_id!r} does not exist")
    poll = settings.a2a_poll_interval_sec if poll_interval is None else poll_interval
    tasks = repositories.list_tasks(project_id)
    if settings.run_mode == "parallel":
        tasks = _relax_for_parallel(tasks)
    run = _Run(
        project_id=project_id, run_id=str(uuid.uuid4()),
        requirement_text=project.requirement_text, features=project.features,
        records=[str(record["name"]) for record in (project.reflection or {}).get("records", [])
                 if isinstance(record, dict) and record.get("name")],
        token=settings.agent_token, client=client,
        timeout=settings.task_timeout_sec if task_timeout is None else task_timeout,
        # in_progress here means a run that stopped half way, failed one that failed in an
        # earlier run: send those tasks again.
        waiting={t.id: t for t in tasks if t.status in (TaskStatus.PENDING, TaskStatus.ASSIGNED,
                                                       TaskStatus.IN_PROGRESS, TaskStatus.FAILED)},
        status={t.id: t.status for t in tasks},
    )
    for task_id, task in run.waiting.items():
        run.status[task_id] = TaskStatus.ASSIGNED if task.assigned_agent_id else TaskStatus.PENDING
    # Tasks completed in an earlier run still give their files to the tasks that need them.
    for result in results.list_project_results(project_id):
        if result.success and run.status.get(result.task_id) == TaskStatus.COMPLETED:
            run.files[result.task_id] = result.files
    repositories.set_project_status(project_id, ProjectStatus.IN_PROGRESS)
    integrator.prepare(project_id)
    features.install(project_id)  # the ready pack files, before the first task
    repositories.mark_stale_agents_offline(settings.heartbeat_timeout_sec)
    logger.info("Run %s of project %s: %d tasks", run.run_id, project_id, len(run.waiting))

    _drive(run, poll)
    accepted = False
    auto_repaired = False
    while True:
        repositories.set_project_status(project_id, ProjectStatus.INTEGRATING)
        all_done = bool(run.status) and all(
            state == TaskStatus.COMPLETED for state in run.status.values())
        if not all_done:
            break  # a task failed: the project fails; the escalation is the human's next step
        report = acceptance.check(project_id,
                                  acceptance.expected_records(tasks) or run.records)
        results.record_event("acceptance", report["summary"], project_id=project_id)
        if report["started"] and report["failed"] == 0:
            accepted = True
            break
        if auto_repaired:
            break  # one automatic repair per run: no endless loop
        auto_repaired = True
        revision = _auto_revision(run, report)
        if revision is None:
            break
        repositories.set_project_status(project_id, ProjectStatus.IN_PROGRESS)
        run.waiting[revision.id] = revision
        run.status[revision.id] = TaskStatus.PENDING
        tasks = repositories.list_tasks(project_id)
        _drive(run, poll)
    final = ProjectStatus.COMPLETED if accepted else ProjectStatus.FAILED
    repositories.set_project_status(project_id, final)
    logger.info("Run %s of project %s finished: %s", run.run_id, project_id, final.value)
    return final


# ------------------------------------------------------------------- sending


def _relax_for_parallel(tasks: list[Task]) -> list[Task]:
    """Parallel mode: the testing task depends on the backend only.

    The generated tests call the API (backend/main.py); they do not need the UI.
    Dropping the frontend dependency lets frontend and testing start together.
    """
    kinds = {t.id: t.type for t in tasks}
    relaxed = []
    for task in tasks:
        if task.type == TaskType.TESTING:
            deps = [d for d in task.depends_on if kinds.get(d) != TaskType.FRONTEND]
            if deps != task.depends_on:
                task = task.model_copy(update={"depends_on": deps})
        relaxed.append(task)
    return relaxed


def _targets(task: Task) -> list[str]:
    """The files a task writes: its card's list, or the fixed file of its type."""
    return task.target_files or integrator.TEMPLATE_FILES.get(task.type, [])


def _files_free(run: _Run, task: Task) -> bool:
    return all(path not in run.locks for path in _targets(task))


def _lock_files(run: _Run, task: Task) -> None:
    for path in _targets(task):
        run.locks[path] = task.id


def _unlock_files(run: _Run, task: Task) -> None:
    for path in [path for path, owner in run.locks.items() if owner == task.id]:
        del run.locks[path]


def _send_ready_tasks(run: _Run) -> None:
    for task_id, task in list(run.waiting.items()):
        deps = [run.status.get(dep) for dep in task.depends_on]
        if any(s == TaskStatus.FAILED for s in deps):
            del run.waiting[task_id]
            _fail(run, task, task.assigned_agent_id, "dependency failed")
        elif all(s == TaskStatus.COMPLETED for s in deps):
            if not _files_free(run, task):
                continue  # another task edits one of its files: wait for it
            del run.waiting[task_id]
            _send(run, task)


def _dependency_files(run: _Run, task: Task) -> list[GeneratedFile]:
    """Files of every completed task this one depends on, directly or through others."""
    depends = {t.id: t.depends_on for t in repositories.list_tasks(run.project_id)}
    seen: list[str] = []
    stack = list(task.depends_on)
    while stack:
        dep = stack.pop(0)
        if dep not in seen:
            seen.append(dep)
            stack.extend(depends.get(dep, []))
    files: dict[str, GeneratedFile] = {}
    for dep in reversed(seen):  # earlier tasks first; a later file of one path wins
        for file in run.files.get(dep, []):
            files[file.path] = file
    # The ready files of the feature packs are part of the project too: the worker
    # must see them to import them (auth.py and friends), but only the ones of the
    # folders it works on (a database card does not need the page's scripts).
    wanted = {path.split("/")[0] for path in _targets(task)}
    if task.type == TaskType.TESTING:
        wanted = {"backend"}
    elif task.type == TaskType.FRONTEND:
        # The page calls the API, including the ready routers (auth): it needs both.
        wanted = {"backend", "frontend"}
    for file in features.pack_files(run.features):
        if file.path.split("/")[0] in wanted:
            files.setdefault(file.path, file)
    # The tests call the API; the page is not what they check, and it is the biggest
    # file, so the testing task gets the backend files only (a shorter prompt).
    if task.type == TaskType.TESTING:
        for path in [p for p in files if p.startswith("frontend/")]:
            del files[path]
    return list(files.values())


def _usable(agent: Agent | None) -> bool:
    return agent is not None and agent.status != AgentStatus.OFFLINE and bool(agent.a2a_url)


def _send(run: _Run, task: Task) -> None:
    agent = repositories.get_agent(task.assigned_agent_id) if task.assigned_agent_id else None
    if not _usable(agent):
        repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
        candidates = [a for a in repositories.list_agents() if _usable(a)]
        choice = selector.select_agent(task, candidates)
        if choice is None:
            _fail(run, task, task.assigned_agent_id, "no online agent")
            return
        agent, reason = choice
        task = repositories.assign_task(task.id, agent.agent_id, f"reassigned at run: {reason}")
        logger.info("Task %s reassigned to %s", task.title, agent.agent_id)

    previous_errors = list(task.lessons or [])
    previous_errors += [r.error for r in results.list_task_results(task.id)
                        if not r.success and r.error]
    previous_errors = list(dict.fromkeys(previous_errors))[-3:]
    payload = DapTaskPayload(
        task_id=task.id, project_id=run.project_id, type=task.type, title=task.title,
        description=task.description, requirement_text=run.requirement_text,
        # A revision task rewrites the application files that exist right now (Sprint 4);
        # a card names its own files; an older task falls back to its type's file.
        target_files=(task.target_files or followup.revision_files(run.project_id))
        if task.type == TaskType.REVISION else _targets(task),
        stage=task.stage,
        dependency_files=_dependency_files(run, task),
        repo_map=context.repo_map(run.project_id),
        previous_errors=previous_errors,
    )
    _lock_files(run, task)
    repositories.increment_attempt(task.id)
    try:
        remote = run.client.send_task(agent.a2a_url, payload, run.token)
    except a2a_client.A2AError as exc:
        _fail(run, task, agent.agent_id, f"could not send the task: {exc}")
        return
    repositories.set_task_status(task.id, TaskStatus.IN_PROGRESS, remote_task_id=remote.id)
    run.status[task.id] = TaskStatus.IN_PROGRESS
    run.sent[task.id] = _Sent(agent=agent, remote_id=remote.id, sent_at=time.monotonic())
    logger.info("Sent %s to %s at %s (remote task %s)", task.title, agent.agent_id,
                agent.a2a_url, remote.id)


# ------------------------------------------------------------------- following


def _poll_sent_tasks(run: _Run) -> None:
    for task_id, sent in list(run.sent.items()):
        task = repositories.get_task(task_id)
        try:
            remote = run.client.get_task(sent.agent.a2a_url, sent.remote_id, run.token)
        except a2a_client.A2AError as exc:
            sent.unreachable += 1
            logger.warning("Task %s: %s (%d/%d)", task.title, exc, sent.unreachable,
                           UNREACHABLE_LIMIT)
            if sent.unreachable >= UNREACHABLE_LIMIT:
                del run.sent[task_id]
                _fail(run, task, sent.agent.agent_id, f"worker unreachable: {exc}")
            continue
        sent.unreachable = 0
        status = A2A_TO_TASK_STATUS[remote.status.state]
        if status == TaskStatus.COMPLETED:
            del run.sent[task_id]
            _complete(run, task, sent, remote)
        elif status == TaskStatus.FAILED:
            del run.sent[task_id]
            _fail(run, task, sent.agent.agent_id, _error_text(remote), sent)
        elif time.monotonic() - sent.sent_at > run.timeout:
            del run.sent[task_id]
            _fail(run, task, sent.agent.agent_id,
                  f"timeout: not finished after {run.timeout:g} s", sent)


def _error_text(remote: A2ATask) -> str:
    message = remote.status.message
    texts = [p.text for p in message.parts if p.text] if message else []
    return "; ".join(texts) or f"the worker reported {remote.status.state.value}"


def _complete(run: _Run, task: Task, sent: _Sent, remote: A2ATask) -> None:
    _unlock_files(run, task)
    data = first_data(remote.artifacts[0].parts) if remote.artifacts else None
    try:
        output = DapTaskOutput.model_validate(data)
        report = gate.check(run.project_id, output.files)
        if not report["ok"]:
            problems = "; ".join(f"{item['name']}: {item['detail']}"
                                 for item in report["checks"] if not item["ok"])
            _fail(run, task, sent.agent.agent_id, f"gate: {problems}", sent, gate=report)
            return
        result = TaskResult(
            task_id=task.id, agent_id=sent.agent.agent_id, success=True, summary=output.summary,
            files=output.files, duration_ms=max(output.duration_ms, 0),
            tokens_used=max(output.completion_tokens, 0),
            gate=report,
        )
        integrator.commit_task(run.project_id, task, sent.agent.agent_id, output.files,
                               agent=sent.agent)
        results.store_task_result(result, run_id=run.run_id)
    except Exception as exc:  # bad output, unsafe path, disk problem
        _fail(run, task, sent.agent.agent_id, f"result could not be stored: {exc}", sent)
        return
    repositories.set_task_failure_kind(task.id, None)
    run.files[task.id] = output.files
    run.status[task.id] = TaskStatus.COMPLETED
    logger.info("Completed %s by %s", task.title, sent.agent.agent_id)


def _failure_kind(error: str, sent: _Sent | None) -> str:
    """One short word for the reason, stored on the task and shown in the UI."""
    if error == CANCELLED:
        return "cancelled"
    if error.startswith("dependency"):
        return "dependency"
    if error.startswith("no online agent"):
        return "no_agent"
    if error.startswith("gate:"):
        return "gate"
    if error.startswith("result could not be stored"):
        return "output"
    if sent is not None or error.startswith(("could not send", "timeout", "worker unreachable")):
        return "worker"
    return "output"


def _fail(run: _Run, task: Task, agent_id: str | None, error: str,
          sent: _Sent | None = None, gate: dict | None = None) -> None:
    """Mark the task failed; the reason is stored as a failed result when final.

    A worker-level failure is retried in the run on a different agent (Sprint 4),
    while the task has attempts left and another usable agent exists: the task
    goes back into the waiting queue with the new agent, the stored failure is
    only an event (the final result of this run is stored when the last try also
    fails), and the tasks that depend on it wait (their dependency is not finally
    failed yet). A final failure records its kind and a lesson, and the ladder's
    next step is an escalation to a revision task.
    """
    _unlock_files(run, task)
    kind = _failure_kind(error, sent)
    repositories.set_task_failure_kind(task.id, kind)
    repositories.add_task_lesson(task.id, error)
    run.status[task.id] = TaskStatus.FAILED
    if _retry_on_other_agent(run, task, agent_id, error, sent):
        repositories.set_task_status(task.id, TaskStatus.FAILED)
        results.record_event("task_failed", error, task_id=task.id)
        run.status[task.id] = TaskStatus.ASSIGNED  # the dependents wait for the retry
        logger.warning("Task %s failed (retrying): %s", task.title, error)
        return
    current = repositories.get_task(task.id)
    if agent_id and current is not None and current.assigned_agent_id == agent_id \
            and current.status in (TaskStatus.ASSIGNED, TaskStatus.IN_PROGRESS):
        elapsed = int((time.monotonic() - sent.sent_at) * 1000) if sent else 0
        results.store_task_result(TaskResult(
            task_id=task.id, agent_id=agent_id, success=False, summary=task.title,
            error=error, duration_ms=elapsed, tokens_used=0,
            failure_kind=kind, gate=gate,
        ), run_id=run.run_id)  # also sets the task to failed
    else:
        repositories.set_task_status(task.id, TaskStatus.FAILED)
        results.record_event("task_failed", error, task_id=task.id)
    results.record_event("task_escalated",
                         f"{kind}: no more attempts; ask for a revision to repair it",
                         task_id=task.id)
    logger.warning("Task %s failed: %s", task.title, error)


def _retry_on_other_agent(run: _Run, task: Task, agent_id: str | None,
                          error: str, sent: _Sent | None) -> bool:
    """Send the failed task again on another agent within the same run; False when not.

    Only worker-level failures are retried (the model broke, bad output, timeout,
    unreachable worker, could not send); never cancelled tasks, dependency
    failures or "no online agent". The attempts total MAX_TASK_ATTEMPTS.
    """
    with _running_lock:
        cancelled = run.project_id in _cancelled
    # The same worker-level failures that _failure_kind knows: a worker that
    # became unreachable mid-task (sent is None then) is retried too.
    worker_failure = sent is not None or error.startswith(
        ("could not send", "timeout", "worker unreachable"))
    if cancelled or error == CANCELLED or not worker_failure \
            or task.attempt >= MAX_TASK_ATTEMPTS:
        return False
    repositories.mark_stale_agents_offline(get_settings().heartbeat_timeout_sec)
    candidates = [a for a in repositories.list_agents()
                  if _usable(a) and a.agent_id != agent_id]
    # The strongest model left, whatever its queue: a card a small model could not
    # finish should not go to another small one (okan_fix, 9 December).
    choice = selector.strongest_other(task, candidates)
    if choice is None:
        return False
    new_agent, reason = choice
    repositories.assign_task(task.id, new_agent.agent_id,
                             f"retry after: {error} ({reason})")
    run.waiting[task.id] = repositories.get_task(task.id)
    results.record_event("task_retry", f"attempt {task.attempt + 1} on {new_agent.agent_id}: "
                         f"{error}", task_id=task.id)
    logger.info("Task %s retried on %s", task.title, new_agent.agent_id)
    return True
