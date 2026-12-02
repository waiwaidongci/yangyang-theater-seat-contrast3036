from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.calibrations import CalibrationInput, CalibrationItem, CalibrationList
from src.services import calibrations as calibrations_service


router = APIRouter(tags=["Instrument calibrations"])

_IdempotencyKey = Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)]


def create_calibration(
    data: CalibrationInput,
    response: Response,
    key: _IdempotencyKey = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"calibration:{user['id']}", 30):
        raise Problem(429, "calibration_limited", "Calibration submission quota reached.")
    item, replay = calibrations_service.create(data, user["id"], key)
    if replay:
        response.status_code = 200
        response.headers["X-Idempotent-Replay"] = "true"
    else:
        response.status_code = 201
    return item


def list_calibrations(
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
) -> CalibrationList:
    return calibrations_service.list_calibrations(limit, offset)


def get_calibration(calibration_id: UUID, _user=Depends(current_user)) -> CalibrationItem:
    return calibrations_service.detail(calibration_id)


# Primary resource plus common wire aliases for the same calibration ledger.
for path in ("/calibrations", "/instrument-calibrations", "/calibration-records"):
    router.add_api_route(path, create_calibration, methods=["POST"], response_model=CalibrationItem)
    router.add_api_route(path, list_calibrations, methods=["GET"], response_model=CalibrationList)
for path in (
    "/calibrations/{calibration_id}",
    "/instrument-calibrations/{calibration_id}",
    "/calibration-records/{calibration_id}",
):
    router.add_api_route(path, get_calibration, methods=["GET"], response_model=CalibrationItem)
