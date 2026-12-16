"""Fixed tests of the generated application. Run from the application folder:

    python -m pytest

These tests are part of the template and are NEVER written by an agent or a
model: the master runs them in seconds after the code tasks finish. They read
the application's own OpenAPI schema, so the same suite fits every requirement:
for every /api/<things> collection they try list, search, create, get, update,
delete and gone, with request bodies built from the declared fields.

tests/conftest.py gives a fresh database file and the `client` fixture.

The master's acceptance check already tries the same steps over real HTTP; this
suite repeats them in-process so a broken application is caught here too.
Requirement-specific rules of the requirement may be added below the marker line
by a follow-up revision task.

Rules every agent follows:
- Keep everything above the line "--- write below this line ---" unchanged. The ready
  tests/conftest.py gives the tests a fresh database file of their own (never app.db)
  and a `client` fixture: use the `client` below, or take it as a parameter
  (def test_x(client): ...). Do not start a server and do not write a conftest.py.
- The master's acceptance check already tries list, search, create, get, update and
  delete of every record type. Here: one short test per record type (create answers 201,
  the new record is in the list), then what only the requirement says:
- One test per business rule and action of the requirement (a broken rule answers 400).
  Refused input answers 400 (a rule of database.py) or 422 (a Field limit of the
  request model): assert response.status_code in (400, 422).
- Use only routes and fields that backend/main.py really has.
- Each test creates the data it needs. Every test starts with a fresh database that
  holds only the sample records of init_db(): a unique value (a number, a code, an
  e-mail) is one the sample data does not use (for example 900000001), and a test
  reads the id of the record it created instead of guessing one.
"""

from datetime import date
import random

from fastapi.testclient import TestClient

from backend.main import app

client = TestClient(app)
schema = app.openapi()


def _collections() -> list[str]:
    """Every /api/<things> collection the app declares with GET + POST."""
    names = []
    for path, methods in schema["paths"].items():
        if (path.startswith("/api/") and "{" not in path
                and "get" in methods and "post" in methods):
            names.append(path.removeprefix("/api/"))
    return sorted(names)


def _value(name: str, part: dict):
    """One valid value for a body field, from its name and OpenAPI description."""
    low = name.lower()
    kind = part.get("type", "string")
    if kind == "integer":
        return _ref_id(low) if low.endswith("_id") else 1
    if kind == "number":
        return 1.5
    if kind == "boolean":
        return True
    fmt = part.get("format", "")
    if "date" in fmt:
        return date.today().isoformat()
    if "time" in fmt:
        return "12:00"
    if "email" in low or "email" in fmt:
        return f"check{random.randint(1000, 9999)}@example.com"
    text = f"Check {low.replace('_', ' ')} {random.randint(1000, 9999)}"
    if part.get("maxLength"):
        text = text[: part["maxLength"]]
    return text.ljust(part.get("minLength", 0), "x")


def _ref_id(field: str):
    """A real id for a <thing>_id field: the first id of GET /api/<things>."""
    plural = field[:-3] + "s"
    rows = client.get(f"/api/{plural}").json()
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return rows[0].get("id", 1)
    return 1


def _body(path: str, method: str) -> dict:
    """A valid request body from the route's declared request model."""
    operation = schema["paths"][path][method]
    ref = (operation.get("requestBody", {}).get("content", {})
           .get("application/json", {}).get("schema", {}).get("$ref", ""))
    model = schema.get("components", {}).get("schemas", {}).get(ref.rsplit("/", 1)[-1], {})
    return {name: _value(name, part)
            for name, part in model.get("properties", {}).items()}


def test_the_app_serves_the_page():
    page = client.get("/")
    assert page.status_code == 200 and "<html" in page.text.lower()


def test_the_dashboard_stats_answer():
    if "/api/stats" in schema["paths"]:
        assert client.get("/api/stats").status_code == 200


def test_every_record_supports_the_contract_routes():
    problems = []
    for name in _collections():
        problems += _check_collection(name, f"/api/{name}")
    assert problems == []


def _check_collection(name: str, base: str) -> list[str]:
    """One full CRUD round over a record type; a list of human-readable problems."""
    listing = client.get(base)
    if listing.status_code != 200 or not isinstance(listing.json(), list):
        return [f"GET {base} did not answer a list ({listing.status_code})"]
    body = _body(base, "post")
    if not body:
        return [f"POST {base} declares no request body to build a record from"]
    created = client.post(base, json=body)
    if created.status_code not in (200, 201):
        return [f"POST {base} -> {created.status_code}: {created.text[:120]}"]
    record = created.json()
    if not isinstance(record, dict) or record.get("id") is None:
        return [f"POST {base} answered no record with an id"]
    new_id = record["id"]
    problems = []
    one = client.get(f"{base}/{new_id}")
    if one.status_code != 200:
        problems.append(f"GET {base}/{new_id} -> {one.status_code}")
    needles = [v for v in record.values()
               if isinstance(v, str) and len(v.strip()) >= 3]
    if needles:
        found = client.get(f"{base}?search={needles[0]}")
        rows = found.json() if found.status_code == 200 else None
        if not (isinstance(rows, list)
                and any(isinstance(r, dict) and r.get("id") == new_id for r in rows)):
            problems.append(f"GET {base}?search= did not find the record it just created")
    updated = client.put(f"{base}/{new_id}", json=body)
    if updated.status_code not in (200, 204):
        problems.append(f"PUT {base}/{new_id} -> {updated.status_code}: {updated.text[:120]}")
    deleted = client.delete(f"{base}/{new_id}")
    if deleted.status_code not in (200, 204):
        problems.append(f"DELETE {base}/{new_id} -> {deleted.status_code}")
    gone = client.get(f"{base}/{new_id}")
    if gone.status_code != 404:
        problems.append(f"GET {base}/{new_id} after the delete -> {gone.status_code} (not 404)")
    return problems


# --- write below this line ---