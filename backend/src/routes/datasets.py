from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from src.cache import write_allowed
from src.domain.contract import RESOURCE
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.datasets import DatasetDetail, DatasetInput, DatasetItem
from src.services import datasets


router = APIRouter(prefix=f"/{RESOURCE}", tags=["Observation batches"])

# Compatibility alias for callers that address batches as /api/datasets.
alias_router = APIRouter(prefix="/datasets", tags=["Observation batches"])


@router.get("", response_model=list[DatasetItem])
def list_batches(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return datasets.list_batches(limit, offset)


@router.post("", response_model=DatasetItem, status_code=201)
def ingest(data: DatasetInput, user=Depends(require(Role.ANALYST))):
    if not write_allowed(f"ingest:{user['id']}", 12):
        raise Problem(429, "ingest_limited", "Ingestion quota reached.")
    return datasets.ingest(data, user["id"])


@router.get("/{dataset_id}", response_model=DatasetDetail)
def inspect(dataset_id: UUID, _user=Depends(current_user)):
    return datasets.detail(dataset_id)


@router.post("/{dataset_id}/archive", response_model=DatasetDetail)
def archive_batch(dataset_id: UUID, user=Depends(require(Role.ANALYST))):
    """Archive a venue batch and purge its live per-point original table."""
    if not write_allowed(f"archive:{user['id']}", 30):
        raise Problem(429, "archive_limited", "Archive quota reached.")
    return datasets.archive(dataset_id, user["id"])


@router.delete("/{dataset_id}/archive", response_model=DatasetDetail)
def archive_batch_delete(dataset_id: UUID, user=Depends(require(Role.ANALYST))):
    """DELETE alias for the archive lifecycle action."""
    if not write_allowed(f"archive:{user['id']}", 30):
        raise Problem(429, "archive_limited", "Archive quota reached.")
    return datasets.archive(dataset_id, user["id"])


@alias_router.post("/{dataset_id}/archive", response_model=DatasetDetail)
def archive_batch_alias(dataset_id: UUID, user=Depends(require(Role.ANALYST))):
    return datasets.archive(dataset_id, user["id"])
