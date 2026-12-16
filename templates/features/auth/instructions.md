# Login and sessions

`backend/auth.py` and `frontend/login.html` are ready files, already in the project.
Your job is only to wire them.

## backend

- At the top of `backend/main.py`: `from backend import auth`.
- After `app = FastAPI(...)`: `app.include_router(auth.router)` and then
  `auth.init_auth()` once (it creates its tables; do it at startup, never inside a route).
- Keep every route you write; the auth routes live under `/api/auth`.

## frontend

- At the very start of the page's `<script>`, before anything else:
  `fetch("/api/auth/me").then((r) => { if (!r.ok) location.href = "/login.html"; });`
- Add a "Log out" button in the sidebar or header:
  `<button class="btn" onclick="fetch('/api/auth/logout', {method: 'POST'}).then(() => location.href = '/login.html')">Log out</button>`

## testing

- Add at most two tests:
  - `client.post("/api/auth/login", json={"email": "admin@example.com", "password": "admin123"})`
    answers 200;
  - a wrong password answers 401.
- When the roles feature is also chosen, a test that DELETEs first logs in as admin
  (the `client` keeps the cookie of a login).
