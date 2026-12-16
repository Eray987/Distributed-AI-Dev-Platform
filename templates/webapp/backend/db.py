"""Ready SQLite helpers of the generated application. Not written by the agents.

    from backend.db import (connect, execute, fetch_all, fetch_one, insert_row,
                            search_rows, update_row)

    fetch_all(sql, params) -> list[dict]     every row as a dict
    fetch_one(sql, params) -> dict | None    the first row, or None
    execute(sql, params) -> int              INSERT: the new id; UPDATE/DELETE: changed rows
    search_rows(table, columns, search)      the list of one table, newest first; a search
                                             keeps the rows whose text columns contain it
    insert_row(table, values)                adds one row; the new row with its "id"
    update_row(table, row_id, values)        changes the given columns of one row; the row
                                             after it, or None when there is no such row
    connect()                                a connection (foreign keys on), for several
                                             statements in one transaction (init_db)

The tests point DB_PATH at a file of their own before the app starts. SQL may use
REGEXP (value REGEXP 'pattern'); a CREATE TABLE missing its last ")" is completed.
"""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "app.db"


def _regexp(pattern: str, value: object) -> bool:
    return value is not None and re.search(pattern, str(value)) is not None


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    # SQLite has no REGEXP of its own; models write CHECK (phone REGEXP '^[0-9]+$').
    connection.create_function("REGEXP", 2, _regexp, deterministic=True)
    return connection


def fetch_all(sql: str, params: tuple = ()) -> list[dict]:
    with closing(connect()) as connection:
        return [dict(row) for row in connection.execute(sql, params)]


def fetch_one(sql: str, params: tuple = ()) -> dict | None:
    with closing(connect()) as connection:
        row = connection.execute(sql, params).fetchone()
        return dict(row) if row else None


def execute(sql: str, params: tuple = ()) -> int:
    if isinstance(sql, str) and sql.lstrip().upper().startswith("CREATE TABLE"):
        # The closing bracket of the column list is the most often forgotten one
        # ("incomplete input"); a missing one is added here.
        sql += ")" * max(0, sql.count("(") - sql.count(")"))
    with closing(connect()) as connection, connection:  # commit, then close
        cursor = connection.execute(sql, params)
        return cursor.lastrowid if sql.lstrip().upper().startswith("INSERT") else cursor.rowcount


def search_rows(table: str, columns: list[str], search: str | None = None,
                order: str = "id DESC") -> list[dict]:
    """Every row of one table; with a search, the rows where a text column contains it.

    Builds the SQL in the right order (SELECT, WHERE, ORDER BY), the part small models
    most often get wrong. table, columns and order are names from the code, never
    user input; the search itself is passed as a parameter.
    """
    sql, params = f"SELECT * FROM {table}", ()
    if search and columns:
        sql += " WHERE " + " OR ".join(f"{column} LIKE ?" for column in columns)
        params = tuple(f"%{search}%" for _ in columns)
    return fetch_all(f"{sql} ORDER BY {order}", params)


def update_row(table: str, row_id: int, values: dict) -> dict | None:
    """Change the given columns of one row (a None value is left as it is).

    The row after the change, or None when the table has no row with that id. Builds
    "UPDATE <table> SET a = ?, b = ? WHERE id = ?", which small models kept writing as
    "SET a, b VALUES (...)" (trials 4 and 7 of 8 December). table and the keys of
    values are names from the code; the values are passed as parameters.
    """
    changes = {column: value for column, value in values.items() if value is not None}
    if changes:
        sets = ", ".join(f"{column} = ?" for column in changes)
        execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*changes.values(), row_id))
    return fetch_one(f"SELECT * FROM {table} WHERE id = ?", (row_id,))


def insert_row(table: str, values: dict) -> dict:
    """Add one row; the new row with its "id" (a whole add_<thing>, after its rules).

    Builds "INSERT INTO <table> (a, b) VALUES (?, ?)". A None value is left out, so
    the column's DEFAULT applies. Trial 18 of 9 December: with a ready helper only for
    updates, the model wrote add_<thing> as update_row(table, 0, ...), which changes
    nothing and answers None.
    """
    given = {column: value for column, value in values.items() if value is not None}
    if given:
        marks = ", ".join("?" for _ in given)
        sql = f"INSERT INTO {table} ({', '.join(given)}) VALUES ({marks})"
    else:
        sql = f"INSERT INTO {table} DEFAULT VALUES"
    new_id = execute(sql, tuple(given.values()))
    return fetch_one(f"SELECT * FROM {table} WHERE id = ?", (new_id,))
