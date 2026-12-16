"""Small audit trail. Ready: init_audit() makes the table, log() writes one line."""

from backend import db


def init_audit() -> None:
    with db.connect() as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS audit_log ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL, detail TEXT, "
            "created_at TEXT NOT NULL DEFAULT (datetime('now')))")


def log(action: str, detail: str = "") -> None:
    db.execute("INSERT INTO audit_log (action, detail) VALUES (?, ?)", (action, detail))


def list_log(limit: int = 50) -> list[dict]:
    return db.fetch_all("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
