"""Run-to-batch inclusion ledger: each merged batch is recorded once."""
from uuid import UUID


def replace_for_run(conn, run_id, items):
    """Insert the ordered batch ledger for a freshly enqueued run.

    ``items`` is a list of ``(dataset_id, row_count, checksum)`` in submission
    order.  The primary run row already points at the first batch.
    """
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO run_batches(run_id, dataset_id, position, row_count, checksum)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (run_id, dataset_id) DO NOTHING""",
            [(run_id, dataset_id, position, row_count, checksum)
             for position, (dataset_id, row_count, checksum) in enumerate(items)],
        )


def for_run(conn, run_id):
    return conn.execute(
        """SELECT run_id, dataset_id, position, row_count, checksum
           FROM run_batches WHERE run_id=%s ORDER BY position, dataset_id""",
        (run_id,),
    ).fetchall()


def dataset_ids_for_run(conn, run_id, primary_id):
    rows = for_run(conn, run_id)
    if rows:
        return [row["dataset_id"] for row in rows]
    # Runs created before the merge ledger existed (and the single-batch path
    # where no ledger rows were written) still resolve through runs.dataset_id.
    return [primary_id] if primary_id is not None else []


def for_runs(conn, run_ids):
    if not run_ids:
        return {}
    rows = conn.execute(
        """SELECT run_id, dataset_id FROM run_batches
           WHERE run_id = ANY(%s) ORDER BY position""",
        (list(run_ids),),
    ).fetchall()
    grouped: dict[UUID, list[UUID]] = {}
    for row in rows:
        grouped.setdefault(row["run_id"], []).append(row["dataset_id"])
    return grouped
