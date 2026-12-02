from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import (
    get_db, get_current_user,
    get_all_user_settings, set_user_setting,
    PRIVATE_KEYS,
)

router = APIRouter(prefix="/api/settings", tags=["settings"])

EDITABLE_KEYS = {
    "trading_mode", "auto_execute", "paper_auto_execute", "live_auto_execute",
    "monitor_enabled", "monitor_interval_minutes",
    "mv_max_slots", "pb_max_slots",
    "risk_pct", "stop_loss_pct", "max_positions", "max_position_pct", "min_cash_pct",
    "watchlist", "webhook_secret",
    "screener_universe",
    "screener_price_min", "screener_price_max", "screener_top_n",
    "screener_min_score", "screener_vol_surge_pct", "screener_ema20_pct", "screener_ema50_pct",
    "screener_max_ema200_ext_pct", "screener_max_ema50_ext_pct",
    "screener_universe_size",
    "screener_excluded_sectors", "mv_excluded_sectors",
    "screener_auto_run",
    "screener_schedule_day", "screener_schedule_time",       # legacy (single day/time)
    "screener_schedule_days", "screener_schedule_times",     # Minervini multi-day / multi-time
    "pb_screener_auto_run",
    "pb_screener_schedule_days", "pb_screener_schedule_times",  # Pullback schedule
    "tv_username", "tv_password",
    # AI provider settings
    "ai_provider", "ai_api_key", "ai_model", "ai_base_url",
    "alpaca_paper_key", "alpaca_paper_secret",
    "alpaca_live_key",  "alpaca_live_secret",
    # Pullback screener settings
    "pb_price_min", "pb_price_max",
    "pb_rsi_min", "pb_rsi_max",
    "pb_avg_vol_min", "pb_rel_vol_min",
    "pb_market_cap_min", "pb_week_change_min",
    "pb_ema50_proximity", "pb_beta_max",
    "pb_earnings_days_min", "pb_top_n",
    "pb_price_above_ema20", "pb_ema20_above_ema50",
    "pb_ema50_above_ema100", "pb_ema100_above_ema200",
    "pb_ppst_required", "pb_ppst_pivot_period", "pb_ppst_period", "pb_ppst_multiplier",
    "pb_tv_screener_name",
    "pb_block_unknown_earnings",
    "pb_exchanges",
    "pb_ema_spread_min", "pb_adx_min", "pb_52w_high_pct_max", "pb_3m_perf_min",
    "tv_chart_layout_id",
    "pb_ai_chart_review", "pb_ai_chart_min_grade",
    "pb_excluded_sectors", "pb_min_revenue_growth",
    "mv_entry_order_type", "mv_entry_slippage_pct",
    "pb_entry_order_type", "pb_entry_slippage_pct",
    # RS Momentum screener settings
    "rs_screener_enabled",
    "rs_price_min", "rs_price_max",
    "rs_avg_vol_min", "rs_market_cap_min",
    "rs_min_percentile", "rs_require_stage2",
    "rs_max_extension", "rs_top_n", "rs_max_slots",
    "rs_exchanges", "rs_excluded_sectors",
    # Telegram alerts
    "alerts_paper",             # "true" sends paper-trading alerts; default off (system errors always send)
    "retirement_digest",        # "daily" (default) | "weekly" (Fridays) | "off": the retirement check-in message
    # IRA Portfolio Manager
    "alpaca_ira_key", "alpaca_ira_secret",
    "ira_enabled",
    "ira_rebalance_day",        # weekday 0-6 for weekly rebalance (default 4 = Friday)
    "ira_rebalance_threshold_pct",  # drift % before auto-rebalance fires
    "ira_cash_buffer_pct",      # % of portfolio held as cash buffer
    "ira_etf_universe",         # comma-separated ETF tickers override
    "ira_tilt_max_pp",          # max AI tilt per ETF in percentage points (default 5, 0 = off)
    "ira_trend_overlay",        # "true" (default) halves ETFs below their 200-day average; "false" disables
    "ira_birth_year", "ira_retire_age", "ira_risk",
    "ira_filing_status", "ira_magi",                  # Roth income phase-out estimate
    "ira_contribute_max",       # "true": plan assumes the IRS max every year (incl. catch-up) and sends monthly check-ins
    "savings_total_target",     # total retirement goal across all accounts, today's dollars
    "savings_target_model",     # manual-trade helper target, e.g. "VTI:50, VXUS:25, BND:25"
    "retire_spending_target",   # yearly spending wanted in retirement, today's dollars
    "income_va_annual", "income_ss_annual", "income_other_annual",   # guaranteed income per year, today's dollars
    "income_ss_claim_age",      # age Social Security starts (62-70, default 67)
    "ira_target_amount", "ira_target_income",          # today's dollars; income uses 4% rule
    "ira_annual_contribution", "ira_annual_income",
    "ira_max_expense_pct", "ira_max_turnover_pct", "ira_max_stock_pct",   # AI gate hard limits
    # PEAD screener settings
    "pead_max_slots",
    "pead_screener_enabled",
    "pead_lookback_days",
    "pead_gap_min_pct",
    "pead_vol_ratio_min",
    "pead_max_drift_pct",
    "pead_min_rr",
    "pead_min_sepa_score",
    "pead_top_n",
    "pead_screener_auto_run",
    "pead_screener_schedule_days",
    "pead_screener_schedule_times",
    # Plan diversity / merge settings
    "screener_min_rr", "max_picks_per_sector",
    # Cash floor
    "block_on_warn", "tv_excluded_sectors",
    # Daily drawdown halt
    "daily_drawdown_halt_pct",
    # Minervini screener — slot 2 schedule
    "screener_schedule_days_2", "screener_schedule_times_2",
    # Pullback screener — slot 2 schedule
    "pb_screener_schedule_days_2", "pb_screener_schedule_times_2",
    # RS Momentum screener — schedule (all slots)
    "rs_screener_auto_run",
    "rs_screener_schedule_days", "rs_screener_schedule_times",
    "rs_screener_schedule_days_2", "rs_screener_schedule_times_2",
    # Combined screener (runs all 3 strategies in one TV API call)
    "combined_screener_auto_run",
    "combined_screener_schedule_days", "combined_screener_schedule_times",
    "combined_screener_schedule_days_2", "combined_screener_schedule_times_2",
    # Apex system — loss prevention
    "time_stop_days",           # trading days before time stop fires (0 = disabled)
    "time_stop_max_gain_pct",   # close if unrealized < this % after N days
    "min_position_dollars",     # minimum notional for sub-economic order guard
    "entry_max_deviation_pct",  # max % drift from plan entry before skipping buy
    "block_new_entries",        # manual kill-switch: "true" blocks all new buys
}


@router.get("")
def get_all(current_user: dict = Depends(get_current_user), db: Session = Depends(get_db)):
    """Return merged settings: global defaults overlaid with user-specific overrides.
    Sensitive credentials are masked (••••XXXX) and a `has_<key>` boolean is added
    so the UI knows whether a value is set without ever seeing it in plain text.
    """
    merged = get_all_user_settings(db, current_user["id"])
    safe: dict = {}
    for k, v in merged.items():
        if k in PRIVATE_KEYS:
            plain = v or ""
            safe[k] = ("•" * 8 + plain[-4:]) if len(plain) > 4 else ("•" * len(plain))
            safe[f"has_{k}"] = bool(plain)
        else:
            safe[k] = v
    return safe


class SettingUpdate(BaseModel):
    value: str


@router.patch("/{key}")
def update(
    key: str,
    body: SettingUpdate,
    current_user: dict = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if key not in EDITABLE_KEYS:
        raise HTTPException(400, f"Key '{key}' is not editable")
    if key == "trading_mode" and body.value not in ("paper", "live"):
        raise HTTPException(400, "trading_mode must be 'paper' or 'live'")
    # Skip masked placeholder writes — UI sends ••••XXXX when the user didn't
    # touch the field; persisting that would corrupt the real credential.
    if key in PRIVATE_KEYS and isinstance(body.value, str) and body.value.startswith("•"):
        return {"key": key, "value": body.value, "skipped": True}
    set_user_setting(db, key, body.value, current_user["id"])
    return {"key": key, "value": body.value}
