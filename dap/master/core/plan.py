"""Planning: the reflection brief and the file-scoped task cards.

The decomposer asks the model once for a short brief of the requirement (the
nouns, the rules, the actions, the computed values, the dashboard keys, the open
questions), then turns its four area
descriptions into small cards. Each card names the files it writes, the command
that proves it and its dependencies, so the master can schedule it by file,
gate it before the commit and show it in the UI.

    reflect(requirement_text) -> dict
    expand(base_tasks, brief, style) -> list[TaskCreate]
"""

import json
import logging
import re
import uuid

from dap.shared.enums import TaskType
from dap.shared.llm_client import chat
from dap.shared.schemas import TaskCreate

logger = logging.getLogger(__name__)

REFLECTION_ATTEMPTS = 2

REFLECTION_PROMPT = """You are the planner of a team of AI agents that builds one small web application.
Read the requirement and write a short brief of it, in JSON only:

{
  "goal": "one sentence: what the application does",
  "records": [{"name": "plural_snake_case_table", "fields": ["field_name", "..."]}],
  "rules": ["one limit, state or check of the requirement"],
  "actions": ["one operation beyond list/create/get/update/delete, e.g. borrow an item"],
  "computed": ["record.field_name = how it is computed from that record's own fields"],
  "stats": ["snake_case_key: what it counts or adds up"],
  "endpoints": [{"method": "GET", "path": "/api/books/recent", "response": "the newest 3 books as {\\"count\\": 3, \\"books\\": [...]}"}],
  "error_format": "how error answers look, when the requirement defines them; else an empty string",
  "assumptions": ["one thing the requirement leaves open, decided simply"]
}

Rules:
- records: every kind of record (the nouns of the requirement), with the fields it
  gives them; at most 8 records. A value computed from other fields is not a field.
  List each record after the records it links to (customers before orders).
  Copy a record's field list from the requirement word for word when it gives one
  (a list of fields per record), in snake_case: every attribute it names counts —
  who wrote, created or owns the record, its title or name, its dates and status —
  never drop a named attribute, and never invent one it does not name.
- computed: a value of ONE record derived from its own fields, for example
  "students.average = 0.4 * midterm + 0.6 * final" or "loans.overdue = open and
  due_date before today"; at most 6. Counts and sums over many records are stats.
- stats: the dashboard counts and totals (GET /api/stats), as "key: what it counts",
  for example "open_orders: work orders whose status is not done"; at most 6.
- endpoints: the requirement's own special routes outside the standard CRUD
  ones (a recent list, a search variant, one route per action, GET /api/stats),
  each with its method, exact path and the shape of its answer in a few words
  (a bare list, an object like {"count": 3, "books": [...]}, the created record).
  The standard CRUD routes of every record are built from the template and need
  not be listed. At most 12. One convention: the list route of a record itself
  (GET /api/<things>) answers the bare list of its records, never a wrapped
  object; only special routes (recent, reports) answer an object, and then
  state its keys.
- error_format: the error body shape and status codes when the requirement
  defines them (for example: {"error": "<message>"} with 400 for invalid input
  and 409 for a duplicate); an empty string when it does not. One short line.
- actions: also every change of state the requirement names (start, complete,
  return, assign, ...).
- rules: at most 12; actions: at most 10; assumptions: at most 5.
- Keep names in English, short and snake_case where they are code names.
- Answer with the JSON object only, no text around it."""

# Fallback when the brief keeps coming back broken: no records, no rules.
EMPTY_BRIEF = {"goal": "", "records": [], "rules": [], "actions": [], "computed": [],
               "stats": [], "endpoints": [], "error_format": "", "assumptions": []}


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
        return json.loads(text[start:end + 1])


def _text_list(value: object, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    out = []
    for item in value:
        text = " ".join(str(item).split())
        if text and text not in out:
            out.append(text)
    return out[:limit]


def _stats(value: object) -> list[str]:
    """The dashboard keys as "key: what it counts" (or just "key"), keys snake_case."""
    out, keys = [], set()
    for text in _text_list(value, 6):
        key, _, meaning = text.partition(":")
        key = re.sub(r"[^a-z0-9_]+", "_", key.lower()).strip("_")
        if key and key not in keys:
            keys.add(key)
            out.append(f"{key}: {meaning.strip()}" if meaning.strip() else key)
    return out


_ENDPOINT_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _endpoints(value: object) -> list[dict]:
    """The special routes of the brief: method, path and answer shape, bounded."""
    out = []
    for raw in value if isinstance(value, list) else []:
        if not isinstance(raw, dict):
            continue
        method = str(raw.get("method") or "").strip().upper()
        path = " ".join(str(raw.get("path") or "").split())[:80]
        response = " ".join(str(raw.get("response") or "").split())[:90]
        if method in _ENDPOINT_METHODS and path.startswith("/") and response:
            out.append({"method": method, "path": path, "response": response})
        if len(out) == 12:
            break
    return out


def stat_keys(brief: dict) -> list[str]:
    return [text.partition(":")[0] for text in brief.get("stats") or []]


def normalize_brief(data: object) -> dict:
    """A brief with only the known keys, every list bounded; never raises."""
    if not isinstance(data, dict):
        return dict(EMPTY_BRIEF)
    records = []
    raw_records = data.get("records")
    for raw in raw_records if isinstance(raw_records, list) else []:
        if isinstance(raw, dict):
            name = re.sub(r"[^a-z0-9_]+", "_", str(raw.get("name") or "").strip().lower()).strip("_")
            fields = _text_list(raw.get("fields"), 20)
        else:
            name = re.sub(r"[^a-z0-9_]+", "_", str(raw).strip().lower()).strip("_")
            fields = []
        if name and all(r["name"] != name for r in records):
            records.append({"name": name, "fields": fields})
        if len(records) == 8:
            break
    return {
        "goal": " ".join(str(data.get("goal") or "").split())[:300],
        "records": records,
        "rules": _text_list(data.get("rules"), 12),
        "actions": _text_list(data.get("actions"), 10),
        "computed": _text_list(data.get("computed"), 6),
        "stats": _stats(data.get("stats")),
        "endpoints": _endpoints(data.get("endpoints")),
        "error_format": " ".join(str(data.get("error_format") or "").split())[:200],
        "assumptions": _text_list(data.get("assumptions"), 5),
    }


def reflect(requirement_text: str) -> dict:
    """One model call: a short brief of the requirement (records, rules, actions)."""
    messages = [
        {"role": "system", "content": REFLECTION_PROMPT},
        {"role": "user", "content": f"Requirement:\n{requirement_text.strip()}"},
    ]
    for attempt in range(1, REFLECTION_ATTEMPTS + 1):
        answer = chat(messages, json_mode=True)  # RuntimeError when the model is down
        try:
            return normalize_brief(_extract_json(answer.text))
        except (ValueError, json.JSONDecodeError) as exc:
            logger.warning("Reflection attempt %d/%d unusable: %s", attempt,
                           REFLECTION_ATTEMPTS, exc)
            messages.append({"role": "assistant", "content": answer.text})
            messages.append({"role": "user", "content": (
                f"Your answer was invalid ({exc}). Answer again with the JSON object only.")})
    return dict(EMPTY_BRIEF)


def brief_text(brief: dict) -> str:
    """The brief as a few prompt lines."""
    lines = []
    if brief.get("goal"):
        lines.append(f"Goal: {brief['goal']}")
    if brief.get("records"):
        lines.append("Records: " + ", ".join(
            f"{r['name']} ({', '.join(r['fields'])})" if r["fields"] else r["name"]
            for r in brief["records"]))
    for key in ("rules", "actions", "computed", "stats", "assumptions"):
        if brief.get(key):
            lines.append(f"{key.capitalize()}: " + "; ".join(brief[key]))
    if brief.get("endpoints"):
        lines.append("Endpoints: " + "; ".join(
            f"{e['method']} {e['path']} -> {e['response']}" for e in brief["endpoints"]))
    if brief.get("error_format"):
        lines.append(f"Errors: {brief['error_format']}")
    return "\n".join(lines)


def contract_text(brief: dict) -> str:
    """The build contract: the names and shapes every agent must agree on.

    The decomposer appends it to every card description, so the worker prompts
    carry it verbatim and the executor checker can read it back from the task
    (executor.contract_from_description). Empty when the brief has none.
    """
    lines = []
    for record in brief.get("records") or []:
        fields = ", ".join(record.get("fields") or [])
        lines.append(f"- {record['name']}: {fields}" if fields else f"- {record['name']}")
    for endpoint in brief.get("endpoints") or []:
        lines.append(f"- {endpoint['method']} {endpoint['path']} -> {endpoint['response']}")
    if brief.get("error_format"):
        lines.append(f"- Errors: {brief['error_format']}")
    if not lines:
        return ""
    return ("\nBUILD CONTRACT (binding: use exactly these table names, field names, "
            "endpoints and answer shapes in every file; where the template differs, "
            "the contract and the requirement win):\n" + "\n".join(lines))


def records_of(brief: dict) -> list[str]:
    return [record["name"] for record in brief.get("records", [])]


def _detail(brief: dict, key: str) -> str:
    values = brief.get(key) or []
    return "\n" + key.capitalize() + ": " + "; ".join(values) + "." if values else ""


def _shared(brief: dict, label: str, key: str, separator: str = "; ") -> str:
    """One line of names every card that needs them shares, so the agents agree on
    them (trials of 8 December: s["average"] that no row had, stat ids and stats keys
    that the page, the API and the tests each named differently)."""
    values = brief.get(key) or []
    return f"\n{label}: " + separator.join(values) + "." if values else ""


def expand(base_tasks: list[TaskCreate], brief: dict) -> list[TaskCreate]:
    """Turn the four area descriptions into file-scoped cards with a dependency DAG.

    Two cards per application file (schema then logic, routes then actions, layout
    then wiring) and one testing card, which the worker writes in small groups.
    """
    by_type = {task.type: task for task in base_tasks}
    rules = _detail(brief, "rules")
    actions = _detail(brief, "actions")
    # The shared names, each only on the cards that use it.
    computed_db = _shared(brief, "Computed values (never table columns; every function "
                                 "that answers records, list_, get_, add_ and update_, adds "
                                 "them to each record)", "computed")
    computed = _shared(brief, "Computed values in every record", "computed")
    stats_db = _shared(brief, "One function for the dashboard answers a dict with exactly "
                              "these keys", "stats")
    stats = _shared(brief, "GET /api/stats answers exactly these keys", "stats")
    stats_page = _shared({"keys": stat_keys(brief)}, "Dashboard cards, one per key of "
                         "GET /api/stats (<span id=\"stat-<key>\">)", "keys", ", ")

    ids = {name: str(uuid.uuid4()) for name in (
        "db_schema", "db_logic", "be_routes", "be_actions", "fe_page", "fe_actions", "tests")}

    # The records line the worker splits the schema by and the acceptance check reads.
    # The decomposer adds it from its own answer; when that answer was unusable and
    # the fallback cards were used, the records of the brief give it (trial 11 of 9
    # December: no line, so both tables were written in one long answer).
    covers = (f"\nRecords: {', '.join(records_of(brief))}. This task covers all of them."
              if records_of(brief) else "")

    def card(key: str, kind: TaskType, title: str, description: str,
             depends: list[str], files: list[str], acceptance: list[str],
             stage: str | None = None) -> TaskCreate:
        if covers and "This task covers all of them" not in description:
            description += covers
        return TaskCreate(id=ids[key], title=title, description=description,
                          type=kind, depends_on=[ids[d] for d in depends],
                          target_files=files, acceptance=acceptance, stage=stage)

    database = by_type.get(TaskType.DATABASE)
    backend = by_type.get(TaskType.BACKEND)
    frontend = by_type.get(TaskType.FRONTEND)
    testing = by_type.get(TaskType.TESTING)
    db_note = f"\nThe area to build ({database.title}): {database.description}" if database else ""
    be_note = f"\nThe area to build ({backend.title}): {backend.description}" if backend else ""
    fe_note = f"\nThe area to build ({frontend.title}): {frontend.description}" if frontend else ""

    return [
        card("db_schema", TaskType.DATABASE,
             "Database: schema, tables and sample data",
             "Write backend/database.py from the template: init_db() creates one table per "
             "record with its columns, keys and constraints, inserts sample data only when a "
             "table is empty, and can run twice safely. This is the first of two steps on "
             "the same file; the next step adds the functions." + db_note + rules + computed_db,
             [], ["backend/database.py"],
             ["from backend import database; database.init_db()"], stage="schema"),
        card("db_logic", TaskType.DATABASE,
             "Database: CRUD and business-rule functions",
             "Extend backend/database.py: the five list_/get_/add_/update_/delete_ functions "
             "for EVERY table, the search filtering a text column, and one function per "
             "business rule or action of the requirement. Keep the schema of the previous "
             "step; the file you receive already has it." + db_note + rules + actions +
             computed_db + stats_db,
             ["db_schema"], ["backend/database.py"],
             ["from backend import database; database.init_db()"]),
        card("be_routes", TaskType.BACKEND,
             "Backend: CRUD routes for every record",
             "Write backend/main.py from the template: the FastAPI /api routes for every "
             "table of backend/database.py (list with ?search=, get, create, update, delete), "
             "calling only functions that database.py really defines. This is the first of "
             "two steps on the same file." + be_note,
             ["db_logic"], ["backend/main.py"],
             ["from backend.main import app"]),
        card("be_actions", TaskType.BACKEND,
             "Backend: action routes, validation and stats",
             "Extend backend/main.py: one route per action of the requirement, GET /api/stats, "
             "and the pydantic validation of every body. Keep the routes of the previous step." +
             be_note + rules + actions + stats + computed,
             ["be_routes"], ["backend/main.py"],
             ["from backend.main import app"]),
        card("fe_page", TaskType.FRONTEND,
             "Frontend: layout, dashboard and record sections",
             "Write frontend/index.html from the template: the sidebar and sections, the "
             "dashboard with the most important count first, one panel per record with its "
             "table and search box, and the forms. This is the first of two steps on the "
             "same file." + fe_note + stats_page + computed,
             ["be_routes"], ["frontend/index.html"], [], stage="page"),
        card("fe_actions", TaskType.FRONTEND,
             "Frontend: forms, actions and error handling",
             "Extend frontend/index.html: wire every form, Edit/Delete button, search box and "
             "action button to its /api route, show errors in a message area and keep the "
             "form values on error. Keep the layout of the previous step." + fe_note + actions,
             ["fe_page", "be_actions"], ["frontend/index.html"], []),
        card("tests", TaskType.TESTING,
             testing.title if testing else "Automated tests",
             (testing.description if testing else
              "Write pytest tests of the API and the business rules.") +
             f"\nTest groups: {'; '.join(_GROUPS)}." + rules + actions + stats + computed,
             ["be_actions"], ["tests/test_app.py"],
             ["python -m pytest -q tests/test_app.py"]),
    ]


_GROUPS = ("records (create and list per record)", "actions (one per action)",
           "rules and counts (a broken rule answers 400, GET /api/stats)")
