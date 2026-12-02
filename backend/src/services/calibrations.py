"""Business operations for instrument calibration records."""
import secrets

from src.database import pool
from src.errors import Problem
from src.models import audit, calibrations, runs


def _new_record_no():
    return f"CAL-{secrets.token_hex(6).upper()}"


def _item(row, effective_map):
    item = dict(row)
    latest = effective_map.get(row["instrument_id"])
    item["effective"] = latest is not None and latest["id"] == row["id"]
    return item


def create(data, actor_id, request_key):
    record_no = data.record_no or _new_record_no()
    with pool.connection() as conn:
        if request_key:
            replay = calibrations.by_request_key(conn, actor_id, request_key)
            if replay is not None:
                return _item(replay, calibrations.effective_map(conn)), True
        if calibrations.by_record_no(conn, record_no) is not None:
            raise Problem(409, "calibration_record_exists", f"Calibration record {record_no} already exists.")
        row = calibrations.insert(
            conn,
            record_no=record_no,
            instrument_id=data.instrument_id,
            bias_db=data.bias_db,
            note=data.note or "",
            actor_id=actor_id,
            request_key=request_key,
        )
        if row is None:
            # Concurrent same-idempotency-key insertion won the race.
            replay = calibrations.by_request_key(conn, actor_id, request_key)
            if replay is None:
                raise Problem(409, "calibration_conflict", "Calibration could not be recorded.")
            return _item(replay, calibrations.effective_map(conn)), True
        affected = runs.mark_superseded_by_instrument(conn, data.instrument_id, record_no)
        audit.record(
            conn, actor_id, "calibration.recorded", row["id"],
            {
                "record_no": record_no,
                "instrument_id": data.instrument_id,
                "bias_db": data.bias_db,
                "superseded_runs": [str(run_id) for run_id in affected],
            },
        )
        effective = calibrations.effective_map(conn)
        return _item(row, effective), False


def list_calibrations(limit, offset):
    with pool.connection() as conn:
        rows = calibrations.list_recent(conn, limit, offset)
        effective = calibrations.effective_map(conn)
        total = calibrations.count(conn)
    return {"items": [_item(row, effective) for row in rows], "total": total, "limit": limit, "offset": offset}


def detail(calibration_id):
    with pool.connection() as conn:
        row = calibrations.get(conn, calibration_id)
        if row is None:
            raise Problem(404, "calibration_missing", "Calibration record was not found.")
        effective = calibrations.effective_map(conn)
        return _item(row, effective)
