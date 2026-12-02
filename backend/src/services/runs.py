from src.cache import wake_worker
from src.database import pool
from src.errors import Problem
from src.models import audit, datasets, run_batches, runs
from src.schemas.runs import normalized_dataset_ids


def _batch_refs(conn, data):
    ids = normalized_dataset_ids(data)
    rows = datasets.retrieve_many(conn, ids)
    by_id = {row["id"]: row for row in rows}
    missing = [str(dataset_id) for dataset_id in ids if dataset_id not in by_id]
    if missing:
        raise Problem(404, "dataset_missing", f"Observation batch not found: {', '.join(missing[:3])}")
    return ids, [(by_id[dataset_id], position) for position, dataset_id in enumerate(ids)]


def _dataset_ids_for_run(conn, run):
    return run_batches.dataset_ids_for_run(conn, run["id"], run["dataset_id"])


def _enrich(conn, run):
    run = dict(run)
    run["dataset_ids"] = _dataset_ids_for_run(conn, run)
    return run


def submit(data, actor_id, key):
    with pool.connection() as conn:
        ids, ordered_batches = _batch_refs(conn, data)
        run, created = runs.enqueue(conn, data, actor_id, key, ids)
        if created:
            # Persist the inclusion ledger before any replay comparison so the
            # new run's own batch set is visible to readers and the worker.
            run_batches.replace_for_run(
                conn, run["id"],
                [(batch["id"], batch["row_count"], batch["checksum"]) for batch, _position in ordered_batches],
            )
            audit.record(
                conn, actor_id, "run.queued", run["id"],
                {"dataset_ids": [str(value) for value in ids], "batch_count": len(ids)},
            )
        else:
            submitted_parameters = data.parameters.model_dump()
            existing_ids = _dataset_ids_for_run(conn, run)
            if run["parameters"] != submitted_parameters or \
                    [str(value) for value in existing_ids] != [str(value) for value in ids]:
                raise Problem(409, "request_key_conflict", "Use a different idempotency key for this run.")
        run = _enrich(conn, run)
    if created:
        wake_worker()
    return run


def detail(run_id):
    with pool.connection() as conn:
        run = runs.retrieve(conn, run_id)
        if run is None:
            raise Problem(404, "run_missing", "Run was not found.")
        return _enrich(conn, run)


def list_runs(state, limit, offset):
    with pool.connection() as conn:
        rows = runs.latest(conn, state.value if state else None, limit, offset)
        grouped = run_batches.for_runs(conn, [row["id"] for row in rows])
        result = []
        for row in rows:
            item = dict(row)
            item["dataset_ids"] = grouped.get(row["id"], [row["dataset_id"]])
            result.append(item)
        return result


def recalculate(run_id, actor_id, parameters_override, key):
    """Start a fresh fit over the same batches after a correction.

    The new run carries the current calibration basis when the worker fits it;
    once reviewer-approved it restores the handoff channel for the tour.
    """
    with pool.connection() as conn:
        original = runs.retrieve(conn, run_id)
        if original is None:
            raise Problem(404, "run_missing", "Run was not found.")
        ids = _dataset_ids_for_run(conn, original)
        batches = datasets.retrieve_many(conn, ids)
        if len(batches) != len(ids):
            raise Problem(409, "run_basis_incomplete", "A batch referenced by the original run is unavailable.")
        parameters = parameters_override or original["parameters"]
        # Build a RunInput-like payload without going through HTTP validation.
        from src.schemas.runs import RunInput

        payload = RunInput(
            dataset_id=ids[0] if len(ids) == 1 else None,
            dataset_ids=ids if len(ids) > 1 else None,
            parameters=parameters,
        )
        run, created = runs.enqueue(conn, payload, actor_id, key, ids)
        if run["parameters"] != payload.parameters.model_dump():
            raise Problem(409, "request_key_conflict", "Use a different idempotency key for this recalculation.")
        if created:
            by_id = {batch["id"]: batch for batch in batches}
            ordered = [(by_id[dataset_id]["row_count"], by_id[dataset_id]["checksum"]) for dataset_id in ids]
            run_batches.replace_for_run(conn, run["id"], [(dataset_id, count, checksum)
                                                          for dataset_id, (count, checksum) in zip(ids, ordered)])
            audit.record(
                conn, actor_id, "run.recalculation_queued", run["id"],
                {"source_run_id": str(run_id), "dataset_ids": [str(value) for value in ids]},
            )
        run = _enrich(conn, run)
    if created:
        wake_worker()
    return run
