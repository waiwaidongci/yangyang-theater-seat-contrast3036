from uuid import uuid4

from psycopg.types.json import Jsonb


SUMMARY = "id, name, checksum, row_count, created_at, state, archived_at"


def insert(conn, name, checksum, rows, actor_id):
    created = conn.execute(
        f"INSERT INTO datasets(id,name,checksum,rows,row_count,created_by) "
        f"VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(name) DO NOTHING RETURNING {SUMMARY}",
        (uuid4(), name, checksum, Jsonb(rows), len(rows), actor_id),
    ).fetchone()
    if created:
        return created, True
    return conn.execute(f"SELECT {SUMMARY} FROM datasets WHERE name=%s", (name,)).fetchone(), False


def retrieve(conn, dataset_id):
    return conn.execute("SELECT * FROM datasets WHERE id=%s", (dataset_id,)).fetchone()


def retrieve_many(conn, dataset_ids):
    if not dataset_ids:
        return []
    return conn.execute(
        "SELECT * FROM datasets WHERE id = ANY(%s) ORDER BY created_at, id",
        (list(dataset_ids),),
    ).fetchall()


def latest(conn, limit, offset):
    return conn.execute(
        f"SELECT {SUMMARY} FROM datasets ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def archive(conn, dataset_id, actor_id):
    """Archive a venue batch and purge its live per-point original table.

    The row is locked first so the purge serializes with concurrent run data
    retrieval (which locks the same dataset rows).  The raw points are sealed
    into ``archive_rows`` for the consolidated refit lineage; ``rows`` (the
    live original table exposed by ingestion/preview) becomes NULL.
    Idempotent: archiving an already archived batch returns ``(row, False)``;
    a fresh transition returns ``(row, True)``; a missing id returns
    ``(None, False)``.
    """
    current = conn.execute("SELECT * FROM datasets WHERE id=%s FOR UPDATE", (dataset_id,)).fetchone()
    if current is None:
        return None, False
    if current["state"] == "archived":
        return current, False
    updated = conn.execute(
        """UPDATE datasets
           SET state='archived', archived_at=now(), archived_by=%s,
               archive_rows=rows, rows=NULL
           WHERE id=%s RETURNING *""",
        (actor_id, dataset_id),
    ).fetchone()
    return updated, True
