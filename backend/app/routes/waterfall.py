"""
Where does the next dollar go (read-only plus a few small inputs).

GET /api/waterfall            priority list of buckets with the room left in each
PUT /api/waterfall/inputs     spouse, HSA coverage and year-to-date
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_current_user, get_db
from .. import waterfall_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/waterfall", tags=["waterfall"])


class InputsBody(BaseModel):
    has_spouse: bool | None = None
    spouse_birth_year: int | None = None
    hsa_coverage: str | None = None          # self | family | none
    hsa_ytd: float | None = None


@router.get("")
def get_waterfall(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        return waterfall_service.build(db, current_user["id"])
    except Exception as exc:
        logger.error("waterfall failed: %s", exc)
        raise HTTPException(500, "the contribution priorities could not be built")


@router.put("/inputs")
def put_inputs(body: InputsBody, current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    try:
        waterfall_service.set_inputs(db, current_user["id"], **body.model_dump())
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return waterfall_service.build(db, current_user["id"])
