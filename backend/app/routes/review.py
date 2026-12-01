"""
Trade post-mortem (read-only): where the strategy makes and loses money, and whether it has earned real money.

GET /api/review/trades?mode=paper|live&source=auto|broker|log
    auto (default): built from the broker's own fills when they have been synced, otherwise the bot's trade log.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_current_user, get_db
from .. import trade_review_service

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/review", tags=["review"])


@router.get("/trades")
def trades(mode: str = "paper", source: str = "auto", current_user: dict = Depends(get_current_user),
           db: Session = Depends(get_db)):
    if mode not in ("paper", "live"):
        raise HTTPException(400, "mode must be paper or live")
    if source not in ("auto", "broker", "log"):
        raise HTTPException(400, "source must be auto, broker or log")
    try:
        return trade_review_service.review(db, current_user["id"], mode, current_user["role"] == "admin", source)
    except Exception as exc:
        logger.error("trade review failed: %s", exc)
        raise HTTPException(500, "the trade review could not be built")
