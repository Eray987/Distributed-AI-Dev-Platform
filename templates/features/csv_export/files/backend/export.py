"""CSV download of one table. Ready: the backend agent adds one route per table."""

import csv
import io

from fastapi import Response

from backend import db


def csv_response(table: str) -> Response:
    """Every row of one table as a CSV download.

    `table` must be a table name written in the code (never a value from a request):
    it is put into the SQL text.
    """
    rows = db.fetch_all(f"SELECT * FROM {table}")
    columns = list(rows[0]) if rows else ["id"]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns)
    writer.writeheader()
    writer.writerows(rows)
    return Response(content=buffer.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{table}.csv"'})
