import json
import logging

from src.database import pool
from src.domain import algorithm, decision
from src.domain.calibration import apply_calibrations, merge_checksum
from src.domain.contract import Parameters
from src.models import audit, calibrations, datasets, run_batches, runs


logger = logging.getLogger(__name__)


class BasisUnavailable(ValueError):
    """A merged batch has no usable point basis (should not happen after archive)."""


def load_merge_basis(run_id, primary_dataset_id):
    """Load every batch of a run in submission order and apply current biases.

    Batch rows and the dataset rows are locked together in id order so an
    archival purge serializes against retrieval; each ledger batch contributes
    its full row set exactly once.  Archived batches have had their live
    ``rows`` purged but keep the sealed ``archive_rows`` basis.
    """
    with pool.connection() as conn:
        ledger = run_batches.for_run(conn, run_id)
        if not ledger:
            ledger = [{"dataset_id": primary_dataset_id, "position": 0,
                       "row_count": None, "checksum": None}]
        ids = [item["dataset_id"] for item in ledger]
        locked = conn.execute(
            "SELECT id, name, checksum, row_count, state, rows, archive_rows "
            "FROM datasets WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
            (ids,),
        ).fetchall()
        by_id = {row["id"]: row for row in locked}
        effective = calibrations.effective_map(conn)

    merged_rows: list[dict] = []
    lineage: list[dict] = []
    instrument_ids: set[str] = set()
    applied_records: dict[str, dict] = {}

    for position, item in enumerate(sorted(ledger, key=lambda entry: entry["position"])):
        batch = by_id.get(item["dataset_id"])
        if batch is None:
            raise BasisUnavailable(f"Batch {item['dataset_id']} no longer exists.")
        raw_rows = batch["rows"]
        source = "live"
        if raw_rows is None:
            raw_rows = batch["archive_rows"]
            source = "archive_basis"
        if not isinstance(raw_rows, list) or not raw_rows:
            raise BasisUnavailable(f"Batch {batch['name']} has no retained observation points.")
        if batch["row_count"] is not None and len(raw_rows) != batch["row_count"]:
            raise BasisUnavailable(
                f"Batch {batch['name']} is incomplete: {len(raw_rows)} of {batch['row_count']} points."
            )
        corrected, used = apply_calibrations(raw_rows, effective)
        for row in corrected:
            row["_dataset_id"] = str(batch["id"])
        merged_rows.extend(corrected)
        for instrument_id, detail in used.items():
            instrument_ids.add(instrument_id)
            applied_records[instrument_id] = detail
        # Instruments present in the points even without a calibration are part
        # of the run basis so a later late calibration can supersede the fit.
        for row in raw_rows:
            key = row.get("instrument_id") or row.get("device_id") or row.get("meter_id") or row.get("instrument")
            if key:
                instrument_ids.add(str(key).strip())
        lineage.append({
            "position": position,
            "dataset_id": str(batch["id"]),
            "name": batch["name"],
            "state": batch["state"],
            "source": source,
            "row_count": len(raw_rows),
            "checksum": batch["checksum"],
            "calibrations_applied": [
                {"instrument_id": key, **detail} for key, detail in sorted(used.items())
            ],
        })

    if len(lineage) == 1:
        input_sha = lineage[0]["checksum"]
    else:
        input_sha = merge_checksum(lineage)
    basis = {
        "instrument_ids": sorted(instrument_ids),
        "calibrations_applied": [
            {"instrument_id": key, "bias_db": detail["bias_db"], "record_no": detail["record_no"]}
            for key, detail in sorted(applied_records.items())
        ],
        "batch_count": len(lineage),
    }
    return merged_rows, lineage, basis, input_sha


def process_one():
    with pool.connection() as conn:
        job = runs.claim(conn)
        if job is None:
            return False
    report = None
    failure = None
    try:
        parameters = Parameters.model_validate(job["parameters"])
        rows, lineage, basis, input_sha = load_merge_basis(job["id"], job["dataset_id"])
        result = algorithm.evaluate(rows, parameters)
        records = result["records"]
        if not records or any(set(record) != set(records[0]) for record in records):
            raise ValueError("Calculation returned inconsistent output rows.")
        # The delivered artifact keeps the exact baseline observation schema;
        # batch/instrument provenance is carried by report.lineage/basis.
        report = {
            "dataset_sha256": input_sha,
            "observations": len(rows),
            "metrics": result["metrics"],
            "diagnostics": result["diagnostics"],
            "handoff": decision.handoff(result),
            "lineage": lineage,
            "basis": basis,
            "artifact": {"columns": list(records[0]), "records": records},
        }
        json.dumps(report, allow_nan=False)
    except ValueError as error:
        failure = str(error)[:300]
        report = None
    except Exception:
        logger.exception("Run %s failed", job["id"])
        failure = "Calculation failed. Review the runtime log and submit a new run."
        report = None
    with pool.connection() as conn:
        saved = runs.finish(conn, job["id"], job["claim_token"], report, failure)
        if saved:
            audit.record(conn, job["created_by"], "run.failed" if failure else "run.succeeded", job["id"], {"attempt": job["attempts"]})
    return True
