import hashlib
import json

from src.database import pool
from src.domain.calibration import canonicalize_observation
from src.domain.contract import MIN_ROWS, normalize
from src.errors import Problem
from src.models import audit, datasets


def prepare(data):
    rows = [canonicalize_observation(row.model_dump()) for row in data.rows]
    try:
        rows = normalize(rows)
    except ValueError as error:
        raise Problem(422, "invalid_observations", str(error)) from None
    if len(rows) < MIN_ROWS:
        raise Problem(422, "insufficient_rows", f"This project requires at least {MIN_ROWS} observations.")
    checksum = hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
    ).hexdigest()
    return rows, checksum


def ingest(data, actor_id):
    rows, checksum = prepare(data)
    with pool.connection() as conn:
        item, created = datasets.insert(conn, data.name, checksum, rows, actor_id)
        if item["checksum"] != checksum:
            raise Problem(409, "dataset_name_conflict", "That name already identifies different observations.")
        if created:
            audit.record(conn, actor_id, "dataset.ingested", item["id"], {"rows": len(rows), "checksum": checksum})
    return item


def detail(dataset_id):
    with pool.connection() as conn:
        record = datasets.retrieve(conn, dataset_id)
    if record is None:
        raise Problem(404, "dataset_missing", "Observation batch was not found.")
    return dataset_view(record)


def dataset_view(record):
    # Archived venues have purged the live per-point table; only an empty
    # preview is ever served.  The full rows never leave this service anyway
    # (DatasetDetail projects only the preview).
    preview = []
    if record.get("state") != "archived" and record.get("rows"):
        preview = record["rows"][:5]
    return {**record, "preview": preview}


def archive(dataset_id, actor_id):
    with pool.connection() as conn:
        record, changed = datasets.archive(conn, dataset_id, actor_id)
        if record is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        if changed:
            audit.record(
                conn, actor_id, "dataset.archived", dataset_id,
                {"row_count": record["row_count"], "checksum": record["checksum"]},
            )
        fresh = datasets.retrieve(conn, dataset_id)
    return dataset_view(fresh)


def list_batches(limit, offset):
    with pool.connection() as conn:
        return datasets.latest(conn, limit, offset)
