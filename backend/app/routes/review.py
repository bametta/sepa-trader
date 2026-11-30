"""
Trade post-mortem (read-only): where the strategy makes and loses money, and whether it has earned real money.

GET /api/review/trades?mode=paper|live
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_current_user, get_db
from .. import trade_review_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/review", tags=["review"])


@router.get("/trades")
def trades(mode: str = "paper", current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    if mode not in ("paper", "live"):
        raise HTTPException(400, "mode must be paper or live")
    try:
        return trade_review_service.review(db, current_user["id"], mode, current_user["role"] == "admin")
    except Exception as exc:
        logger.error("trade review failed: %s", exc)
        raise HTTPException(500, "the trade review could not be built")
