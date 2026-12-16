# CSV download

`backend/export.py` is a ready file, already in the project.

## backend

- At the top of `backend/main.py`: `from backend import export`.
- For every table add this route **before** the `/api/<things>/{id}` route (otherwise
  `{id}` swallows `export.csv` and the answer is 422):
  `@app.get("/api/<things>/export.csv")` with
  `def export_<things>(): return export.csv_response("<things>")`
  (`<things>` is the real table name, written in the code).

## frontend

- Next to every table's title: `<a class="btn" href="/api/<things>/export.csv">Download CSV</a>`

## testing

- Add at most one test: `client.get("/api/<things>/export.csv")` answers 200 and its
  `content-type` starts with `text/csv`.
