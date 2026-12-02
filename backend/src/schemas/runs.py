from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain.contract import MAX_MERGE_BATCHES, Parameters
from src.enums import RunState


def normalized_dataset_ids(data: "RunInput") -> list[UUID]:
    """Ordered, de-duplicated batch references carried by a run submission."""
    ids: list[UUID] = []
    if data.dataset_id is not None:
        ids.append(data.dataset_id)
    for group in (data.dataset_ids, data.batch_ids):
        if group:
            ids.extend(group)
    seen: set[UUID] = set()
    ordered: list[UUID] = []
    for value in ids:
        if value not in seen:
            seen.add(value)
            ordered.append(value)
    return ordered


class RunInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Legacy single-batch submission (documented workflow).
    dataset_id: UUID | None = None
    # Multi-venue merge: ordered batch ids; the pooled fit centers decay on
    # the median of every row across all batches.
    dataset_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=MAX_MERGE_BATCHES)
    # Wire alias for callers that name the merged member list ``batch_ids``.
    batch_ids: list[UUID] | None = Field(default=None, min_length=1, max_length=MAX_MERGE_BATCHES)
    parameters: Parameters = Parameters()

    @model_validator(mode="after")
    def _validate_dataset_refs(self):
        ids = normalized_dataset_ids(self)
        if not ids:
            raise ValueError("Provide dataset_id or dataset_ids (at least one observation batch).")
        if len(ids) > MAX_MERGE_BATCHES:
            raise ValueError(f"At most {MAX_MERGE_BATCHES} batches can be merged in one run.")
        return self


class RecalculateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # Optional parameter override for the recalculation; otherwise the original
    # run parameters are reused.
    parameters: Parameters | None = None


class RunItem(BaseModel):
    id: UUID
    dataset_id: UUID
    dataset_ids: list[UUID] = Field(default_factory=list)
    parameters: Parameters
    state: RunState
    attempts: int
    created_at: datetime
    finished_at: datetime | None
    failure: str | None
    superseded_at: datetime | None = None
    superseded_reason: str | None = None


class RunDetail(RunItem):
    report: dict[str, Any] | None
