"""SQLite storage for uploaded boxes, ruling lines and human decisions."""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(path, timeout=15.0):
    connection = sqlite3.connect(path, timeout=timeout)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    # WAL + a busy timeout keep two gunicorn workers from tripping over each
    # other's short writes.
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 15000")
    return connection


def init_db(path):
    connection = connect(path)
    try:
        connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _migrate_decisions(connection)
        connection.commit()
    finally:
        connection.close()


def _migrate_decisions(connection):
    """Bring databases created before optimistic undo up to the current schema.

    The decisions table gains a `token` column; rows written by older versions
    have no token, so each of them is assigned a stable one.  The same token
    stays attached while the decision merely becomes "stale" after a line edit:
    only a new human write replaces it.
    """
    columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(decisions)")
    }
    if "token" not in columns:
        connection.execute("ALTER TABLE decisions ADD COLUMN token TEXT NOT NULL DEFAULT ''")
    missing = connection.execute(
        "SELECT job_id, box_id FROM decisions WHERE token = '' OR token IS NULL"
    ).fetchall()
    for row in missing:
        connection.execute(
            "UPDATE decisions SET token = ? WHERE job_id = ? AND box_id = ?",
            (_new_token(), row["job_id"], row["box_id"]),
        )


def _new_token():
    """Opaque identifier of one concrete decision write."""
    return uuid.uuid4().hex


def _rows_to_dicts(rows):
    return [dict(row) for row in rows]


def get_job(connection, job_id):
    row = connection.execute(
        "SELECT * FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()
    return dict(row) if row else None


def list_jobs(connection):
    rows = connection.execute(
        "SELECT j.*, (SELECT COUNT(*) FROM boxes b WHERE b.job_id = j.id) AS box_count,"
        " (SELECT COUNT(*) FROM lines l WHERE l.job_id = j.id) AS line_count"
        " FROM jobs j ORDER BY j.id DESC"
    ).fetchall()
    return _rows_to_dicts(rows)


def create_job(connection, filename):
    cursor = connection.execute(
        "INSERT INTO jobs (filename) VALUES (?)", (filename,)
    )
    connection.commit()
    return cursor.lastrowid


def delete_job(connection, job_id):
    connection.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    connection.commit()


def replace_box(connection, job_id, row):
    """Insert one OCR box; UNIQUE(job_id,row_no) makes re-upload idempotent."""
    connection.execute(
        "INSERT OR REPLACE INTO boxes"
        " (job_id, row_no, box_ref, text, x1, y1, x2, y2)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (job_id, row["row_no"], row["box_ref"], row["text"],
         row["x1"], row["y1"], row["x2"], row["y2"]),
    )


def add_boxes(connection, job_id, rows):
    for row in rows:
        replace_box(connection, job_id, row)
    connection.commit()


def get_boxes(connection, job_id):
    rows = connection.execute(
        "SELECT * FROM boxes WHERE job_id = ? ORDER BY row_no", (job_id,)
    ).fetchall()
    return _rows_to_dicts(rows)


def set_lines(connection, job_id, horizontal, vertical):
    connection.execute("DELETE FROM lines WHERE job_id = ?", (job_id,))
    for position in horizontal:
        connection.execute(
            "INSERT INTO lines (job_id, orientation, position) VALUES (?, 'h', ?)",
            (job_id, position),
        )
    for position in vertical:
        connection.execute(
            "INSERT INTO lines (job_id, orientation, position) VALUES (?, 'v', ?)",
            (job_id, position),
        )
    connection.commit()


def get_lines(connection, job_id):
    rows = connection.execute(
        "SELECT orientation, position FROM lines WHERE job_id = ?"
        " ORDER BY orientation, position", (job_id,)
    ).fetchall()
    horizontal = [row["position"] for row in rows if row["orientation"] == "h"]
    vertical = [row["position"] for row in rows if row["orientation"] == "v"]
    return horizontal, vertical


def get_decisions(connection, job_id):
    rows = connection.execute(
        "SELECT * FROM decisions WHERE job_id = ?", (job_id,)
    ).fetchall()
    decisions = {}
    for row in rows:
        record = dict(row)
        try:
            record["overlap_cells"] = json.loads(record["overlap_cells"] or "[]")
        except ValueError:
            record["overlap_cells"] = []
        decisions[record["box_id"]] = record
    return decisions


def set_decision(connection, job_id, box_id, kind, target_cell, overlap_cells):
    """Insert/replace a decision and return the token of the new write.

    A fresh token is minted on every write -- even when the new content is
    identical -- so a stale window can never undo a decision it never saw.
    """
    token = _new_token()
    connection.execute(
        "INSERT INTO decisions"
        " (job_id, box_id, kind, target_cell, overlap_cells, token)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (job_id, box_id) DO UPDATE SET"
        " kind = excluded.kind, target_cell = excluded.target_cell,"
        " overlap_cells = excluded.overlap_cells, token = excluded.token,"
        " created_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')",
        (job_id, box_id, kind, target_cell,
         json.dumps(sorted(overlap_cells), ensure_ascii=False), token),
    )
    connection.commit()
    return token


def clear_decision_if_token(connection, job_id, box_id, token):
    """Undo the exact decision write identified by ``token``.

    Returns one of:
      * "cleared"   -- the row carrying that token was deleted;
      * "conflict"  -- the box now carries a different, newer decision, which
                       must be kept (the caller refreshes the page instead);
      * "not_found" -- no decision exists for the box.  Repeating an undo after
                       it has already been applied therefore changes nothing.
    """
    cursor = connection.execute(
        "DELETE FROM decisions WHERE job_id = ? AND box_id = ? AND token = ?",
        (job_id, box_id, token),
    )
    if cursor.rowcount:
        connection.commit()
        return "cleared"
    existing = connection.execute(
        "SELECT 1 FROM decisions WHERE job_id = ? AND box_id = ?",
        (job_id, box_id),
    ).fetchone()
    return "conflict" if existing is not None else "not_found"
