"""Agent selection: scores the agents for one task (contract section 8).

Owner: Baran - cards S2-01, S2-02.

    select_agent(task, agents) -> (agent, reason) | None

    S = w_c * C + w_r * R + w_x * X + 10 * u - 15 * q

The highest S wins. On a tie the agent whose role_hint equals the task type
wins, then the smaller agent_id. Offline agents are not candidates; with no
candidate None is returned and the task stays pending.

`q` (contract section 8) comes from the repository: the number of the agent's
tasks with status assigned or in_progress. This module calls repository
functions only - no SQL or database session.

Key cards (okan_fix, 9 December): the cards every later card builds on - the
database cards and the page layout (stage "page") - go to the strongest model.
For them only the agents with the highest capability part of S (without role
and queue) are candidates; among those S decides as usual. With equal models
nothing changes. A retry after a failed attempt (strongest_other) also picks the
strongest model left, so a card a small model could not finish goes to a large one.
"""

from dap.master.db import repositories
from dap.shared.enums import AgentStatus, TaskStatus, TaskType
from dap.shared.schemas import Agent, Task

ROLE_BONUS = 10
QUEUE_PENALTY = 15

# Weights (w_c, w_r, w_x) per task type: contract section 9.
WEIGHTS: dict[TaskType, tuple[float, float, float]] = {
    TaskType.FRONTEND: (0.6, 0.2, 0.2),
    TaskType.BACKEND: (0.5, 0.3, 0.2),
    TaskType.DATABASE: (0.4, 0.4, 0.2),
    TaskType.TESTING: (0.4, 0.4, 0.2),
    TaskType.CODE_REVIEW: (0.2, 0.5, 0.3),
    TaskType.INTEGRATION: (0.3, 0.3, 0.4),
    TaskType.REQUIREMENTS_ANALYSIS: (0.1, 0.6, 0.3),
    TaskType.DOCUMENTATION: (0.1, 0.4, 0.5),
    # A revision touches every part of the finished app: balanced weights, from Sprint 4.
    TaskType.REVISION: (0.4, 0.3, 0.3),
}


KEY_STAGES = {"schema", "page"}


def is_key(task: Task) -> bool:
    """A card the rest of the application builds on: a mistake there spreads."""
    return task.type == TaskType.DATABASE or task.stage in KEY_STAGES


def strength(task: Task, agent: Agent) -> float:
    """The capability part of S: what the model can do, without role and queue."""
    w_c, w_r, w_x = WEIGHTS[task.type]
    caps = agent.capabilities
    return w_c * caps.coding + w_r * caps.reasoning + w_x * caps.context


def _strongest(task: Task, agents: list[Agent]) -> list[Agent]:
    if not agents:
        return []
    top = max(round(strength(task, agent), 9) for agent in agents)
    return [agent for agent in agents if round(strength(task, agent), 9) == top]


def score(task: Task, agent: Agent, queued: int = 0) -> tuple[float, str]:
    """Return S and a short text with its parts."""
    w_c, w_r, w_x = WEIGHTS[task.type]
    caps = agent.capabilities
    coding = w_c * caps.coding
    reasoning = w_r * caps.reasoning
    context = w_x * caps.context
    role = ROLE_BONUS if agent.role_hint == task.type else 0
    queue = QUEUE_PENALTY * queued
    total = coding + reasoning + context + role - queue
    reason = (
        f"S={total:.1f} (coding {coding:.1f}, reasoning {reasoning:.1f}, "
        f"context {context:.1f}, role +{role}, queue -{queue})"
    )
    return total, reason


def _queue_counts() -> dict[str, int]:
    """`q` per agent: its tasks with status assigned or in_progress (section 8)."""
    active = {TaskStatus.ASSIGNED, TaskStatus.IN_PROGRESS}
    counts: dict[str, int] = {}
    for project in repositories.list_projects():
        for task in repositories.list_tasks(project.id):
            if task.status in active and task.assigned_agent_id:
                counts[task.assigned_agent_id] = counts.get(task.assigned_agent_id, 0) + 1
    return counts


def select_agent(task: Task, agents: list[Agent]) -> tuple[Agent, str] | None:
    candidates = [agent for agent in agents if agent.status != AgentStatus.OFFLINE]
    note = ""
    if is_key(task):
        strongest = _strongest(task, candidates)
        if len(strongest) < len(candidates):
            note = "; key card: strongest model"
        candidates = strongest
    return _best(task, candidates, note)


def strongest_other(task: Task, agents: list[Agent]) -> tuple[Agent, str] | None:
    """For a retry: the strongest model among agents (the failed one left out already)."""
    candidates = _strongest(task, [a for a in agents if a.status != AgentStatus.OFFLINE])
    return _best(task, candidates, "; retry: strongest model left")


def _best(task: Task, candidates: list[Agent], note: str) -> tuple[Agent, str] | None:
    queue = _queue_counts()
    best: tuple[Agent, float, str] | None = None
    for agent in candidates:
        total, reason = score(task, agent, queue.get(agent.agent_id, 0))
        if best is None or _beats(agent, total, best[0], best[1], task):
            best = (agent, total, reason + note)
    return (best[0], best[2]) if best else None


def _beats(a: Agent, a_score: float, b: Agent, b_score: float, task: Task) -> bool:
    """True when a is chosen over b: higher S, then role match, then smaller agent_id."""
    if round(a_score, 9) != round(b_score, 9):
        return a_score > b_score
    a_role, b_role = a.role_hint == task.type, b.role_hint == task.type
    if a_role != b_role:
        return a_role
    return a.agent_id < b.agent_id
