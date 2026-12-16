"""Login, sessions and the current user. Ready: the agents only wire it.

    init_auth()                 creates its tables and the first account
    router                      POST /api/auth/login, POST /api/auth/logout,
                                GET  /api/auth/me
    current_user(request)       the logged-in user, or None
    require_admin(request)      the user, or 403 (the roles feature uses it)

The first account: admin@example.com / admin123.
"""

import hashlib
import secrets

from fastapi import APIRouter, HTTPException, Request, Response

from backend import db

COOKIE = "dap_session"
router = APIRouter(prefix="/api/auth", tags=["auth"])


def _hash(password: str, salt: str) -> str:
    return hashlib.sha256((salt + password).encode()).hexdigest()


def init_auth() -> None:
    with db.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE, "
            "full_name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user', "
            "salt TEXT NOT NULL, password_hash TEXT NOT NULL)")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sessions ("
            "token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), "
            "created_at TEXT NOT NULL DEFAULT (datetime('now')))")
        empty = connection.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        if empty:
            salt = secrets.token_hex(8)
            connection.execute(
                "INSERT INTO users (email, full_name, role, salt, password_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                ("admin@example.com", "Admin", "admin", salt, _hash("admin123", salt)))


def current_user(request: Request) -> dict | None:
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    return db.fetch_one(
        "SELECT u.id, u.email, u.full_name, u.role FROM sessions s "
        "JOIN users u ON u.id = s.user_id WHERE s.token = ?", (token,))


def require_admin(request: Request) -> dict:
    user = current_user(request)
    if user is None or user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin only")
    return user


@router.post("/login")
def login(body: dict, response: Response) -> dict:
    user = db.fetch_one("SELECT * FROM users WHERE email = ?", (str(body.get("email", "")),))
    password = str(body.get("password", ""))
    if user is None or _hash(password, user["salt"]) != user["password_hash"]:
        raise HTTPException(status_code=401, detail="Wrong email or password")
    token = secrets.token_hex(24)
    db.execute("INSERT INTO sessions (token, user_id) VALUES (?, ?)", (token, user["id"]))
    response.set_cookie(COOKIE, token, httponly=True, samesite="lax")
    return {"id": user["id"], "email": user["email"], "full_name": user["full_name"],
            "role": user["role"]}


@router.post("/logout")
def logout(request: Request, response: Response) -> dict:
    token = request.cookies.get(COOKIE)
    if token:
        db.execute("DELETE FROM sessions WHERE token = ?", (token,))
    response.delete_cookie(COOKIE)
    return {"ok": True}


@router.get("/me")
def me(request: Request) -> dict:
    user = current_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="Not logged in")
    return user
