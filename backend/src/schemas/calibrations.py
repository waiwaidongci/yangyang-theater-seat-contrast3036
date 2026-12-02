from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain.calibration import BIAS_FIELDS, RECORD_NO_FIELDS, resolve_field

_ID_PATTERN = r"^[A-Za-z0-9._-]+$"


class CalibrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    instrument_id: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)
    device_id: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)
    meter_id: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)
    instrument: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)

    bias_db: float | None = Field(default=None, ge=-30, le=30)
    clarity_bias_db: float | None = Field(default=None, ge=-30, le=30)
    fixed_bias_db: float | None = Field(default=None, ge=-30, le=30)

    record_no: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)
    calibration_no: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)
    code: str | None = Field(default=None, min_length=1, max_length=48, pattern=_ID_PATTERN)

    note: str = Field(default="", max_length=600)

    @model_validator(mode="after")
    def _resolve_canonical(self):
        instrument = resolve_field(self.model_dump(), ("instrument_id", "device_id", "meter_id", "instrument"))
        if instrument is None:
            raise ValueError("instrument_id is required for a calibration record.")
        bias = resolve_field(self.model_dump(), BIAS_FIELDS)
        if bias is None:
            raise ValueError("bias_db (fixed clarity bias in dB) is required.")
        record_no = resolve_field(self.model_dump(), RECORD_NO_FIELDS)
        self.instrument_id = str(instrument)
        self.bias_db = float(bias)
        self.record_no = str(record_no) if record_no is not None else None
        return self


class CalibrationItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    record_no: str
    instrument_id: str
    bias_db: float
    note: str = ""
    created_by: UUID | None = None
    created_at: datetime
    effective: bool = True


class CalibrationList(BaseModel):
    items: list[CalibrationItem]
    total: int
    limit: int
    offset: int
