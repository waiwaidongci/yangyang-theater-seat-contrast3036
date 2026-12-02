from uuid import uuid4

from psycopg.types.json import Jsonb


SUMMARY = "id, dataset_id, parameters, state, attempts, created_at, finished_at, failure"


def enqueue(conn, data, actor, key, dataset_ids):
    params = Jsonb(data.parameters.model_dump())
    primary_id = dataset_ids[0]
    created = conn.execute(
        f"""INSERT INTO runs(id,dataset_id,parameters,created_by,request_key)
        VALUES (%s,%s,%s,%s,%s) ON CONFLICT(created_by,request_key) DO NOTHING RETURNING {SUMMARY}""",
        (uuid4(), primary_id, params, actor, key),
    ).fetchone()
    if created:
        return created, True
    existing = conn.execute(
        f"SELECT {SUMMARY} FROM runs WHERE created_by=%s AND request_key=%s", (actor, key),
    ).fetchone()
    return existing, False


def retrieve(conn, run_id, lock=False):
    statement = "SELECT * FROM runs WHERE id=%s FOR UPDATE" if lock else "SELECT * FROM runs WHERE id=%s"
    return conn.execute(statement, (run_id,)).fetchone()


def latest(conn, state, limit, offset):
    if state is None:
        query = f"SELECT {SUMMARY} FROM runs"
        args = ()
    else:
        query = f"SELECT {SUMMARY} FROM runs WHERE state=%s"
        args = (state,)
    return conn.execute(query + " ORDER BY created_at DESC,id DESC LIMIT %s OFFSET %s", (*args, limit, offset)).fetchall()


def claim(conn):
    job = conn.execute(
        """WITH candidate AS (
            SELECT id FROM runs
            WHERE state='queued' OR (state='running' AND lease_until<now() AND attempts<3)
            ORDER BY created_at,id FOR UPDATE SKIP LOCKED LIMIT 1
        ) UPDATE runs r SET state='running', attempts=r.attempts+1, claim_token=%s,
            lease_until=now()+interval '3 minutes'
        FROM candidate c WHERE r.id=c.id RETURNING r.*""", (uuid4(),),
    ).fetchone()
    if job is None:
        conn.execute(
            """UPDATE runs SET state='failed', failure='Worker lease expired three times.',
            finished_at=now(), claim_token=NULL, lease_until=NULL
            WHERE state='running' AND lease_until<now() AND attempts>=3"""
        )
    return job


def finish(conn, run_id, claim_token, report, failure):
    state = "failed" if failure else "succeeded"
    payload = Jsonb(report) if report is not None else None
    return conn.execute(
        """UPDATE runs SET state=%s, report=%s, failure=%s, finished_at=now(),
        lease_until=NULL, claim_token=NULL WHERE id=%s AND claim_token=%s AND state='running' RETURNING id""",
        (state, payload, failure, run_id, claim_token),
    ).fetchone()


def mark_superseded_by_instrument(conn, instrument_id, record_no):
    """Freeze new handoffs for completed fits whose basis used an instrument.

    Only succeeded, not-yet-superseded runs are touched; their frozen reports
    remain readable through GET /runs/{id}.
    """
    reason = (
        f"Calibration {record_no} for instrument {instrument_id} changed the fixed "
        "clarity correction; submit a recalculated run and obtain reviewer "
        "approval before new handoffs."
    )
    rows = conn.execute(
        """UPDATE runs SET superseded_at=now(), superseded_reason=%s
           WHERE state='succeeded' AND superseded_at IS NULL
             AND report IS NOT NULL
             AND report->'basis'->'instrument_ids' ? %s
           RETURNING id""",
        (reason, instrument_id),
    ).fetchall()
    return [row["id"] for row in rows]


def clear_supersession(conn, run_id):
    """A recalculated run is a fresh row, so this is only used by tests/admin."""
    return conn.execute(
        "UPDATE runs SET superseded_at=NULL, superseded_reason=NULL WHERE id=%s RETURNING id",
        (run_id,),
    ).fetchone()
