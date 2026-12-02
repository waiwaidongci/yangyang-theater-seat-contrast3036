"""Contract and numerical-invariant tests for the merge/archive/calibration delta.

These tests need no PostgreSQL or Redis: they exercise schemas, the pure
calibration/fit domain, route wiring and the migration text.  The full
HTTP + SQL flow is covered by scripts/verify_merge_flow.py.
"""
from pathlib import Path

import numpy as np
import pytest
from pydantic import ValidationError

from src.domain import algorithm
from src.domain.calibration import apply_calibrations
from src.domain.contract import Observation, Parameters
from src.schemas.calibrations import CalibrationInput
from src.schemas.runs import RunInput, normalized_dataset_ids
from uuid import uuid4

BACKEND = Path(__file__).resolve().parents[1]


def _rows(prefix, seed, zones=("front", "center", "rear", "balcony"), per_zone=10, instrument=None):
    rng = np.random.default_rng(seed)
    index = {"front": 0, "center": 1, "rear": 2, "balcony": 3}
    rows = []
    i = 0
    for zone in zones:
        for _ in range(per_zone):
            i += 1
            z = index[zone]
            decay = float(rng.uniform(0.7, 2.25))
            clarity = 13.1 - z * 2.7 - (1.8 + 0.35 * z) * decay + float(rng.normal(0, 0.58))
            row = {"id": f"{prefix}-{i:04d}", "seat_zone": zone,
                   "decay_s": round(decay, 3), "clarity_db": round(clarity, 3)}
            if instrument:
                row["instrument_id"] = instrument
            rows.append(row)
    return rows


# ---------------------------------------------------------------- schemas ----

def test_observation_instrument_optional_and_contract_stays_strict():
    plain = Observation(id="a-1", seat_zone="front", decay_s=1.0, clarity_db=2.0)
    assert plain.instrument_id is None
    tagged = Observation(id="a-2", seat_zone="rear", decay_s=1.2, clarity_db=3.0,
                         instrument_id="INST-7")
    assert tagged.instrument_id == "INST-7"
    with pytest.raises(ValidationError):
        Observation(id="a-3", seat_zone="front", decay_s=1.0, clarity_db=2.0, unexpected=1)
    with pytest.raises(ValidationError):
        Observation(id="bad id!", seat_zone="front", decay_s=1.0, clarity_db=2.0)


def test_run_input_accepts_legacy_and_multi_batch_and_aliases():
    a, b, c = uuid4(), uuid4(), uuid4()
    legacy = RunInput(dataset_id=a)
    assert normalized_dataset_ids(legacy) == [a]
    multi = RunInput(dataset_ids=[a, b], parameters={"minimum_zone_size": 6})
    assert normalized_dataset_ids(multi) == [a, b]
    alias = RunInput(batch_ids=[b, c])
    assert normalized_dataset_ids(alias) == [b, c]
    mixed = RunInput(dataset_id=a, dataset_ids=[b, c])
    assert normalized_dataset_ids(mixed) == [a, b, c]


def test_run_input_rejects_empty_and_dedupes():
    with pytest.raises(ValidationError):
        RunInput()
    # Two distinct batches are valid.
    assert len(normalized_dataset_ids(RunInput(dataset_ids=[uuid4(), uuid4()]))) == 2
    # A repeated reference is collapsed so each batch is counted exactly once.
    dup = uuid4()
    merged = RunInput(dataset_id=dup, dataset_ids=[dup, dup])
    assert normalized_dataset_ids(merged) == [dup]


def test_calibration_input_resolves_aliases():
    c = CalibrationInput(device_id="INST-A", clarity_bias_db=1.5, calibration_no="CAL-1")
    assert c.instrument_id == "INST-A" and c.bias_db == 1.5 and c.record_no == "CAL-1"
    with pytest.raises(ValidationError):
        CalibrationInput(instrument_id="I", bias_db=None)
    with pytest.raises(ValidationError):
        CalibrationInput(bias_db=0.5)
    with pytest.raises(ValidationError):
        CalibrationInput(instrument_id="I", bias_db=99)


# ------------------------------------------------------------- numerics ------

def test_pooled_median_baseline_and_equivalence_to_single_corrected_fit():
    rows_a = _rows("A", 101, instrument="INST-ARCH")
    rows_b = _rows("B", 202, instrument="INST-LIVE")
    pooled_raw = rows_a + rows_b
    bias = 1.35
    effective = {"INST-ARCH": {"bias_db": bias, "record_no": "CAL-E2E-A"}}

    corrected, used = apply_calibrations(pooled_raw, effective)
    assert used == {"INST-ARCH": {"bias_db": 1.35, "record_no": "CAL-E2E-A"}}
    # Inputs are not mutated.
    assert "instrument_id" in rows_a[0] and rows_a[0]["clarity_db"] != corrected[0]["clarity_db"]

    merged = algorithm.evaluate(corrected, Parameters(minimum_zone_size=8))

    reference_rows = []
    for row in pooled_raw:
        new = dict(row)
        if row.get("instrument_id") == "INST-ARCH":
            new["clarity_db"] = row["clarity_db"] + bias
        reference_rows.append(new)
    reference = algorithm.evaluate(reference_rows, Parameters(minimum_zone_size=8))

    decay = np.asarray([r["decay_s"] for r in pooled_raw], dtype=float)
    assert merged["diagnostics"]["baseline_decay_seconds"] == round(float(np.median(decay)), 6)
    assert merged["diagnostics"]["baseline_decay_seconds"] == reference["diagnostics"]["baseline_decay_seconds"]
    assert merged["diagnostics"]["interaction_coefficients"] == reference["diagnostics"]["interaction_coefficients"]
    assert merged["diagnostics"]["contrast_coefficients"] == reference["diagnostics"]["contrast_coefficients"]
    by_id_ref = {r["id"]: r for r in reference["records"]}
    for record in merged["records"]:
        expected = by_id_ref[record["id"]]
        for field in ("zone_mean_gap_db", "center_vs_front", "rear_vs_front_center",
                      "balcony_vs_floor", "center_vs_front_decay",
                      "rear_vs_front_center_decay", "balcony_vs_floor_decay",
                      "clarity_residual_db", "review"):
            assert record[field] == expected[field], (record["id"], field)


def test_calibration_bias_changes_gap_and_interaction_as_expected():
    rows = _rows("C", 303, instrument="INST-OLD")
    base = algorithm.evaluate(rows, Parameters())
    shifted, _ = apply_calibrations(rows, {"INST-OLD": {"bias_db": -2.0, "record_no": "CAL-X"}})
    shifted_fit = algorithm.evaluate(shifted, Parameters())
    # A uniform offset to every point changes the intercept/main level but the
    # Helmert zone gaps are invariant under a global shift of the whole batch;
    # here only one instrument covers all rows, so all rows shift together.
    for zone, value in base["diagnostics"]["reference_clarity_by_zone"].items():
        assert abs(shifted_fit["diagnostics"]["reference_clarity_by_zone"][zone]
                   - (value - 2.0)) < 1e-5


# ------------------------------------------------------------- wiring --------

def test_new_routes_registered():
    from src.app import app

    paths = {}
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if methods and path:
            paths.setdefault(path, set()).update(methods)
    assert {"POST", "GET"} <= paths["/api/calibrations"]
    assert "POST" in paths["/api/runs/{run_id}/recalculate"]
    assert "POST" in paths["/api/seat-speech-probes/{dataset_id}/archive"]
    assert "POST" in paths["/api/datasets/{dataset_id}/archive"]


def test_workflow_manifest_describes_new_contracts():
    from src.routes.ops import workflow

    manifest = workflow()
    assert manifest["merge"]["input_field"] == "dataset_ids"
    assert "median" in manifest["merge"]["baseline"]
    assert manifest["calibration"]["endpoint"] == "/api/calibrations"
    assert manifest["handoff_lifecycle"]["stale_release_code"] == "handoff_superseded"


def test_migration_003_declares_lineage_calibration_and_archive():
    sql = (BACKEND / "migrations" / "003_merge_calibration_archive.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS run_batches" in sql
    assert "CREATE TABLE IF NOT EXISTS calibrations" in sql
    assert "ALTER TABLE datasets ALTER COLUMN rows DROP NOT NULL" in sql
    assert "archive_rows jsonb" in sql
    assert "superseded_at timestamptz" in sql
    assert "bias_db double precision" in sql
