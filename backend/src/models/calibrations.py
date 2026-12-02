"""Instrument calibration records and the effective per-instrument bias."""
from uuid import uuid4

from psycopg.types.json import Jsonb  # noqa: F401  (kept for symmetric model imports)


SUMMARY = "id, record_no, instrument_id, bias_db, note, request_key, created_by, created_at"


def insert(conn, *, record_no, instrument_id, bias_db, note, actor_id, request_key):
    return conn.execute(
        f"""INSERT INTO calibrations
                (id, record_no, instrument_id, bias_db, note, request_key, created_by)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (created_by, request_key) DO NOTHING RETURNING {SUMMARY}""",
        (uuid4(), record_no, instrument_id, bias_db, note, request_key, actor_id),
    ).fetchone()


def by_request_key(conn, actor_id, request_key):
    if not request_key:
        return None
    return conn.execute(
        f"SELECT {SUMMARY} FROM calibrations WHERE created_by=%s AND request_key=%s",
        (actor_id, request_key),
    ).fetchone()


def get(conn, calibration_id):
    return conn.execute(f"SELECT {SUMMARY} FROM calibrations WHERE id=%s", (calibration_id,)).fetchone()


def by_record_no(conn, record_no):
    return conn.execute(f"SELECT {SUMMARY} FROM calibrations WHERE record_no=%s", (record_no,)).fetchone()


def latest_for_instrument(conn, instrument_id):
    return conn.execute(
        f"""SELECT {SUMMARY} FROM calibrations
            WHERE instrument_id=%s ORDER BY created_at DESC, id DESC LIMIT 1""",
        (instrument_id,),
    ).fetchone()


def effective_map(conn):
    """Newest calibration row per instrument (the fixed bias currently in force)."""
    rows = conn.execute(
        f"""SELECT DISTINCT ON (instrument_id) {SUMMARY}
            FROM calibrations
            ORDER BY instrument_id, created_at DESC, id DESC""",
    ).fetchall()
    return {row["instrument_id"]: row for row in rows}


def latest_record_nos(conn):
    return {
        row["instrument_id"]: row["record_no"]
        for row in conn.execute(
            """SELECT DISTINCT ON (instrument_id) instrument_id, record_no
               FROM calibrations ORDER BY instrument_id, created_at DESC, id DESC""",
        ).fetchall()
    }


def list_recent(conn, limit, offset):
    return conn.execute(
        f"SELECT {SUMMARY} FROM calibrations ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()


def count(conn):
    return conn.execute("SELECT count(*) AS total FROM calibrations").fetchone()["total"]
