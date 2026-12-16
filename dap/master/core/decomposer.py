"""Task breakdown: turns a requirement text into tasks with the local LLM.

Owner: Baran - card S1-06.

    decompose(requirement_text: str) -> list[TaskCreate]

The model is asked for (member guide, agreement 2):

    {"tasks": [{"key", "title", "description", "type", "depends_on"}]}

"key" is a temporary name inside the answer. Every task gets a UUID4 here.

Rules (Sprint 3, contract section 12):
- Exactly one task of each Sprint 1 type (SPRINT1_TASK_TYPES); each fills fixed
  template files, so two tasks of one type would overwrite each other.
- The order and the dependencies are fixed here, whatever the model answered:
  database -> backend -> frontend -> testing (testing also depends on backend).
  The model writes the titles and descriptions for the requirement.
- The model also lists the records of the requirement ("records", optional);
  every description then ends with that list, so each task builds all records.
- Every card also ends with the build contract of the brief (plan.contract_text:
  records with their fields, the special endpoints with their answer shapes and
  the error format), so all agents build the same application with the same
  names and shapes; the executor checks the database and backend against it.
- A broken answer is retried once; after that a fixed template with one task
  per type is returned.
- When the model cannot be reached, chat() raises RuntimeError. It is not
  caught here: /decompose sets the project to "failed" and answers 502.
"""

import json
import logging
import re
import uuid

from dap.master.core import features as feature_packs
from dap.master.core import plan
from dap.shared.enums import SPRINT1_TASK_TYPES, TaskType
from dap.shared.llm_client import chat
from dap.shared.schemas import TaskCreate

logger = logging.getLogger(__name__)

ATTEMPTS = 2  # first answer + one retry

# Fixed order and dependencies of the four area descriptions (contract section 12).
ORDER = [TaskType.DATABASE, TaskType.BACKEND, TaskType.FRONTEND, TaskType.TESTING]
DEPENDS_ON: dict[TaskType, list[TaskType]] = {
    TaskType.DATABASE: [],
    TaskType.BACKEND: [TaskType.DATABASE],
    TaskType.FRONTEND: [TaskType.BACKEND],
    TaskType.TESTING: [TaskType.BACKEND, TaskType.FRONTEND],
}

_TYPE_NAMES = ", ".join(t.value for t in SPRINT1_TASK_TYPES)

SYSTEM_PROMPT = f"""You are the Master Agent of a multi-agent software platform.
Break the user's software requirement into small, concrete development tasks.

Rules:
- First list in "records" every kind of record of the requirement, as plural
  snake_case table names (for example "customers", "orders"), each after the
  records it links to (customers before orders): the tables are created in this order.
- Produce exactly one area description of each type: {_TYPE_NAMES}.
- The four areas build one small web application from a fixed template:
  database = SQLite tables and functions, backend = FastAPI routes under /api,
  frontend = one HTML page with JavaScript, testing = pytest tests of the API.
- Every task covers ALL records: never give one record to one task and another
  record to another task.
- Write titles and descriptions for THIS requirement, whatever its domain, so each
  developer builds the same application with the same names:
  database: every table (plural snake_case) with its columns and links, the
    business rules (limits, states, checks) and the actions (for example
    "complete a task", "borrow an item");
  backend: the /api/<table> routes of every table and one route per action;
  frontend: one section per table with its form fields and action buttons;
  testing: the business rules and actions to test (the master itself tries
    list, create, get, update and delete of every table).
  Use the same table and field names in all four descriptions.
- "key" is a short unique name such as "T1".
- "depends_on" lists the keys of tasks that must finish first
  (database first, then backend, then frontend, testing last).
- Answer with JSON only, exactly in this shape:

{{
  "records": ["first_table", "second_table"],
  "tasks": [
    {{"key": "T1", "title": "short title", "description": "what must be done",
      "type": "database", "depends_on": []}}
  ]
}}"""

# Fallback when the model keeps answering with broken JSON: one task per type.
FALLBACK_TASKS = [
    {"key": "T1", "type": "database", "title": "Design database schema",
     "description": "Define the tables and relations the application needs.",
     "depends_on": []},
    {"key": "T2", "type": "backend", "title": "Build REST API",
     "description": "Implement the backend endpoints on top of the database.",
     "depends_on": ["T1"]},
    {"key": "T3", "type": "frontend", "title": "Build web pages",
     "description": "Create the user interface that calls the REST API.",
     "depends_on": ["T2"]},
    {"key": "T4", "type": "testing", "title": "Write tests",
     "description": "Test the API and the web pages.",
     "depends_on": ["T2", "T3"]},
]


def _extract_json(text: str) -> dict:
    """Parse JSON from the model's answer, tolerating code fences or stray prose."""
    text = text.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(text[start : end + 1])


def _to_task_creates(data: object, style: str = "modern") -> list[TaskCreate]:
    """Validate the model's answer and turn it into TaskCreate objects.

    Raises ValueError when the answer cannot be used.
    """
    if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
        raise ValueError('answer has no "tasks" list')
    raw_tasks = data["tasks"]
    if not raw_tasks:
        raise ValueError("answer has no tasks")

    allowed = {t.value for t in SPRINT1_TASK_TYPES}
    ids: dict[str, str] = {}
    for index, raw in enumerate(raw_tasks, start=1):
        if not isinstance(raw, dict):
            raise ValueError(f"task {index} is not an object")
        task_type = str(raw.get("type") or "").strip().lower()
        if task_type not in allowed:
            raise ValueError(f"task {index} has type {task_type!r}, expected one of {_TYPE_NAMES}")
        if not str(raw.get("title") or "").strip():
            raise ValueError(f"task {index} has no title")
        key = str(raw.get("key") or f"T{index}")
        if key in ids:
            raise ValueError(f"duplicate key {key!r}")
        ids[key] = str(uuid.uuid4())

    types = [str(raw["type"]).strip().lower() for raw in raw_tasks]
    missing = allowed - set(types)
    if missing:
        raise ValueError(f"missing task types: {', '.join(sorted(missing))}")
    doubled = sorted({kind for kind in types if types.count(kind) > 1})
    if doubled:
        raise ValueError(f"more than one task of type {', '.join(doubled)}; expected one of each")

    # The same record list in every description, so no task builds only some records.
    records = [str(r).strip() for r in data.get("records") or [] if str(r).strip()][:12]
    covers = f"\nRecords: {', '.join(records)}. This task covers all of them." if records else ""

    # The chosen visual style rides on the frontend task's description (style.css themes).
    style_line = ""
    if style != "modern":
        style_line = (f"\nVisual style: {style}. Set data-theme=\"{style}\" on the <html> tag "
                      "and shape the page for that theme's mood (style.css does the colors).")

    # One task per type, in the fixed order, with the fixed dependencies.
    by_type = {TaskType(kind): raw for kind, raw in zip(types, raw_tasks)}
    type_ids = {kind: str(uuid.uuid4()) for kind in ORDER}
    tasks = []
    for kind in ORDER:
        raw = by_type[kind]
        title = str(raw["title"]).strip()
        tasks.append(TaskCreate(
            id=type_ids[kind],
            title=title,
            description=str(raw.get("description") or title).strip() + covers
                        + (style_line if kind == TaskType.FRONTEND else ""),
            type=kind,
            depends_on=[type_ids[dep] for dep in DEPENDS_ON[kind]],
        ))
    return tasks


def _merge_records(brief: dict, data: object) -> dict:
    """The brief with the records of the tasks answer when the reflection gave none."""
    if brief.get("records") or not isinstance(data, dict):
        return brief
    records = [{"name": str(name).strip(), "fields": []}
               for name in data.get("records") or [] if str(name).strip()]
    return {**brief, "records": records}


# Which card area reads which section of a feature pack's instructions.
AREA: dict[TaskType, str] = {
    TaskType.DATABASE: "database",
    TaskType.BACKEND: "backend",
    TaskType.FRONTEND: "frontend",
    TaskType.TESTING: "testing",
}


def _with_features(cards: list[TaskCreate], chosen: list[str]) -> list[TaskCreate]:
    """Every card with the integration text of its area, when feature packs are chosen.

    Only the last card of each file gets the text: it starts from the file the
    earlier cards wrote, so the integration lines are added exactly once.
    """
    if not chosen:
        return cards
    last_of_type: dict[TaskType, str] = {}
    for card in cards:
        last_of_type[card.type] = card.id
    out = []
    for card in cards:
        text = ""
        if last_of_type[card.type] == card.id:
            text = feature_packs.instructions(chosen, AREA.get(card.type, ""))
        out.append(card.model_copy(update={
            "description": card.description + (f"\n\n{text}" if text else "")}))
    return out


def _with_contract(cards: list[TaskCreate], brief: dict) -> list[TaskCreate]:
    """Every card with the build contract of the brief appended to its description."""
    text = plan.contract_text(brief)
    if not text:
        return cards
    return [card.model_copy(update={"description": card.description + "\n" + text})
            for card in cards]


def decompose_with_brief(requirement_text: str, style: str = "modern",
                         features: list[str] | None = None) -> tuple[dict, list[TaskCreate]]:
    """Plan a requirement: the reflection brief and the file-scoped cards.

    style names the visual style of the application (a style.css theme); it rides
    on the frontend area description. features are the chosen pack names.
    """
    chosen = list(features or [])
    brief = plan.reflect(requirement_text)  # RuntimeError when the model is down
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": (
            f"Requirement:\n{requirement_text.strip()}"
            + (f"\n\nBrief of the requirement (use its names):\n{plan.brief_text(brief)}"
               if plan.brief_text(brief) else ""))},
    ]
    for attempt in range(1, ATTEMPTS + 1):
        answer = chat(messages, json_mode=True)  # RuntimeError when the model is down
        try:
            data = _extract_json(answer.text)
            full_brief = _merge_records(brief, data)
            return full_brief, _with_contract(_with_features(
                plan.expand(_to_task_creates(data, style), full_brief), chosen), full_brief)
        except (ValueError, json.JSONDecodeError) as exc:
            logger.warning("Decomposition attempt %d/%d unusable: %s", attempt, ATTEMPTS, exc)
            messages.append({"role": "assistant", "content": answer.text})
            messages.append({
                "role": "user",
                "content": f"Your answer was invalid ({exc}). "
                           "Answer again with JSON only, following the shape exactly.",
            })
    logger.warning("Using the fixed fallback template (%d areas)", len(FALLBACK_TASKS))
    return brief, _with_contract(_with_features(
        plan.expand(_to_task_creates({"tasks": FALLBACK_TASKS}, style), brief), chosen), brief)


def decompose(requirement_text: str, style: str = "modern",
              features: list[str] | None = None) -> list[TaskCreate]:
    """The cards of a requirement (see decompose_with_brief)."""
    return decompose_with_brief(requirement_text, style, features)[1]
