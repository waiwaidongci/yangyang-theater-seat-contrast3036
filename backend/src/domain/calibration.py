"""Instrument fixed-bias calibration applied before the pooled fit.

A late calibration record for an instrument still corrects every point taken
by that instrument: ``clarity_corrected = clarity_raw + bias_db``.  The merge
engine concatenates batches in submission order and lets
:mod:`src.domain.algorithm` center decay on the *pooled* median, so the result
is exactly the one-shot fit on the corrected original tables.
"""
import hashlib
import json
from typing import Any

# Wire aliases accepted for the instrument identity.  The canonical key stored
# on each observation is ``instrument_id``; the other names are tolerated so
# batches exported under older column names still join the calibration ledger.
INSTRUMENT_FIELDS = ("instrument_id", "device_id", "meter_id", "instrument")
BIAS_FIELDS = ("bias_db", "clarity_bias_db", "fixed_bias_db")
RECORD_NO_FIELDS = ("record_no", "calibration_no", "code")


def instrument_key(row: dict[str, Any]) -> str | None:
    for field in INSTRUMENT_FIELDS:
        value = row.get(field)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


def resolve_field(data: dict[str, Any], fields: tuple[str, ...]) -> Any:
    for field in fields:
        value = data.get(field)
        if value is not None and (not isinstance(value, str) or value.strip()):
            return value
    return None


def canonicalize_observation(row: dict[str, Any]) -> dict[str, Any]:
    """Return a stored-row copy with the canonical instrument_id filled in."""
    normalized = dict(row)
    key = instrument_key(row)
    if key is not None:
        normalized["instrument_id"] = key
    return normalized


def apply_calibrations(
    rows: list[dict[str, Any]],
    effective: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Add each instrument's fixed bias to its clarity values.

    ``effective`` maps instrument id -> newest calibration row (with
    ``bias_db`` and ``record_no``).  Rows without an instrument or without a
    calibration pass through unchanged.  Input rows are never mutated.
    """
    corrected: list[dict[str, Any]] = []
    used: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = instrument_key(row)
        calibration = effective.get(key) if key else None
        new_row = dict(row)
        if calibration is not None:
            bias = float(calibration["bias_db"])
            if bias != 0.0:
                new_row["clarity_db"] = float(row["clarity_db"]) + bias
            if key is not None:
                used[key] = {"bias_db": number6(bias), "record_no": calibration["record_no"]}
        corrected.append(new_row)
    return corrected, used


def number6(value: float) -> float:
    return round(float(value), 6)


def merge_checksum(lineage: list[dict[str, Any]]) -> str:
    """Stable SHA-256 over the ordered batch lineage of a merged run."""
    payload = [
        {"dataset_id": str(item["dataset_id"]), "checksum": item["checksum"]}
        for item in lineage
    ]
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
