# History of changes

`backend/audit.py` is a ready file, already in the project.

## backend

- At the top of `backend/main.py`: `from backend import audit`.
- After `app = FastAPI(...)`: `audit.init_audit()` once (it creates its table; do it at
  startup, never inside a route).
- Add one route:
  `@app.get("/api/audit")` with `def audit_entries(): return audit.list_log()`
- In every POST, PUT and DELETE route, after the change succeeded:
  `audit.log("create <things>", str(record["id"]))` (the verb and table of the route).

## frontend

- Add a small "History" panel: `fetch("/api/audit")` and one line per entry with its
  `action`, `detail` and `created_at`; call its load function after every change.

## testing

- Add at most one test: create one record, then `GET /api/audit` answers a non-empty list.
