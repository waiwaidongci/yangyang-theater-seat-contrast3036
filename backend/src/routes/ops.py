from typing import Annotated

from fastapi import APIRouter, Depends, Query

from src.cache import client
from src.database import pool
from src.domain import contract, decision
from src.enums import Role
from src.models import audit
from src.principal import require
from src.schemas.calibrations import CalibrationInput
from src.schemas.runs import RunInput


router = APIRouter(tags=["Operations"])


@router.get("/healthz")
def health():
    with pool.connection() as conn:
        conn.execute("SELECT 1").fetchone()
    client.ping()
    return {"status": "healthy", "project": contract.SLUG, "postgres": "ready", "redis": "ready"}


@router.get("/api/workflow")
def workflow():
    return {
        "project": contract.SLUG, "title": contract.TITLE, "method": contract.METHOD,
        "team": contract.TEAM, "workflow": contract.WORKFLOW, "downstream": contract.DOWNSTREAM,
        "resource": f"/api/{contract.RESOURCE}", "sample_file": contract.SAMPLE_FILE,
        "observation": contract.Observation.model_json_schema(),
        "parameters": contract.Parameters.model_json_schema(),
        "handoff_rule": decision.RULE,
        "merge": {
            "endpoint": "/api/runs",
            "input_field": "dataset_ids",
            "legacy_field": "dataset_id",
            "alias_field": "batch_ids",
            "max_batches": contract.MAX_MERGE_BATCHES,
            "baseline": "Pool every named batch in submission order; baseline_decay_seconds is the median "
                        "of the pooled decay values (合批混响中位数), not a per-batch median.",
            "equivalence": "Zone mean gaps and Helmert/reverberation interaction coefficients equal a single "
                           "evaluate() fit on the calibration-corrected pooled original rows.",
            "concurrency": "run_batches ledger records each (run, batch) once; dataset row locks serialize "
                           "archival purge with retrieval; every batch is counted fully once.",
            "request_schema": RunInput.model_json_schema(),
        },
        "archive": {
            "endpoint": f"/api/{contract.RESOURCE}/{{dataset_id}}/archive",
            "alias_endpoint": "/api/datasets/{dataset_id}/archive",
            "method": "POST",
            "roles_allowed": [Role.ANALYST.value],
            "effect": "Batch becomes archived; the live per-point original table (datasets.rows) is purged "
                     "and no preview/raw rows are served. A sealed archive basis keeps the venue participating "
                     "in consolidated refits and late fixed-bias calibration.",
            "read": f"GET /api/{contract.RESOURCE}/{{dataset_id}} returns state=archived and empty preview.",
        },
        "calibration": {
            "endpoint": "/api/calibrations",
            "aliases": ["/api/instrument-calibrations", "/api/calibration-records"],
            "read_endpoint": "/api/calibrations/{calibration_id}",
            "roles_allowed": [Role.ANALYST.value],
            "instrument_field": "instrument_id (aliases: device_id, meter_id, instrument) on each observation",
            "bias_field": "bias_db (aliases: clarity_bias_db, fixed_bias_db), fixed clarity correction in dB",
            "rule": "The newest record per instrument is the effective fixed bias; it is added to that "
                    "instrument's clarity values before the pooled fit. Late-arriving records still apply.",
            "supersession": "Posting a calibration supersedes succeeded runs whose basis used the instrument; "
                            "their frozen reports remain readable at GET /api/runs/{id} (凭原号回读当时依据), "
                            "but release endpoints return 409 handoff_superseded until a recalculated run is approved.",
            "recalculate_endpoint": "/api/runs/{run_id}/recalculate",
            "request_schema": CalibrationInput.model_json_schema(),
        },
        "handoff_lifecycle": {
            "readback": "GET /api/runs/{run_id} returns the frozen report, lineage and basis by original run id.",
            "stale_release_code": "handoff_superseded",
            "stale_review_code": "run_superseded",
            "recovery": "Submit POST /api/runs (same dataset_ids) or POST /api/runs/{id}/recalculate, then have "
                        "a reviewer approve the new run; its release channel resumes.",
        },
    }


@router.get("/api/audit")
def recent_audit(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    _user=Depends(require(Role.REVIEWER)),
):
    with pool.connection() as conn:
        return audit.recent(conn, limit)
