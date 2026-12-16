# Generated application

Written by the agents of the Distributed AI Software Development Platform from a
requirement document. `git log` shows which agent wrote which part.

| File | Written by |
| --- | --- |
| `backend/database.py` | database task: SQLite tables and functions |
| `backend/main.py` | backend task: FastAPI routes under `/api` |
| `frontend/index.html` | frontend task: the page, HTML and its JavaScript in one file |
| `tests/test_app.py` | testing task: pytest tests of the API |
| `backend/db.py`, `frontend/lib.js`, `frontend/style.css`, `tests/conftest.py` | ready parts of the template |

## Run

From this folder, with Python 3.11 or newer:

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn backend.main:app        # then open http://localhost:8000
```

Tests: `python -m pytest` (they use a database file of their own). The data is
stored in `app.db` in this folder, with some sample records; delete it to start again.

## Optional feature packs

A project can also include ready modules from `templates/features/` (chosen on the
platform when the project is created): login and sessions, admin-only deletes, CSV
downloads, a history of changes, a light/dark switch and toast messages. Their
files arrive before the agents start, and the agents only wire them in.
