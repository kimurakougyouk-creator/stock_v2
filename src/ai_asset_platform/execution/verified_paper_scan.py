"""Execute analyzed signals through the broker-verified Paper path only.

The legacy signal scanner remains responsible for data/technical/AI analysis and
report generation, but this module owns IBKR Paper execution decisions. It does
not use the legacy JPY/100-share sizing arithmetic. Quantity comes exclusively
from broker-verified instrument metadata, while monetary limits are enforced by
the account-currency preflight in the final order callback.
"""
from __future__ import annotations

import re
from collections.abc import Callable

from ai_asset_platform.execution import order_manager
import signal_runner

from ai_asset_platform.core.settings import PlatformSettings, SETTINGS
from ai_asset_platform.execution.account_calendar_ledger import position_holding_days
from ai_asset_platform.execution.signal_order_bridge import (
    verified_paper_test_quantity_for_ticker,
)


OrderExecutor = Callable[[str, str, int, float, str | None, str | None], dict]

EXECUTION_ERROR_CLASS_MARKET_SESSION_BLOCKED = "MARKET_SESSION_BLOCKED"
EXECUTION_ERROR_CLASS_FX_EVIDENCE_UNAVAILABLE = "FX_EVIDENCE_UNAVAILABLE"
EXECUTION_ERROR_CLASS_PREFLIGHT_BLOCKED = "PREFLIGHT_BLOCKED"
EXECUTION_ERROR_CLASS_QUANTITY_NOT_REGISTERED = "QUANTITY_NOT_REGISTERED"
EXECUTION_ERROR_CLASS_NEGATIVE_POSITION = "NEGATIVE_POSITION_BLOCKED"
EXECUTION_ERROR_CLASS_INSUFFICIENT_HOLDINGS = "INSUFFICIENT_HOLDINGS"
EXECUTION_ERROR_CLASS_INVALID_REFERENCE_PRICE = "INVALID_REFERENCE_PRICE"
EXECUTION_ERROR_CLASS_HOLDING_AGE_ERROR = "HOLDING_AGE_ERROR"
EXECUTION_ERROR_CLASS_BROKER_FILL_UNCONFIRMED = "BROKER_FILL_UNCONFIRMED"
EXECUTION_ERROR_CLASS_BROKER_FILL_CONFIRMATION_TIMEOUT = "BROKER_FILL_CONFIRMATION_TIMEOUT"
EXECUTION_ERROR_CLASS_BROKER_CONNECTION_FAILED = "BROKER_CONNECTION_FAILED"
EXECUTION_ERROR_CLASS_EXECUTION_NOT_ATTEMPTED = "EXECUTION_NOT_ATTEMPTED"
EXECUTION_ERROR_CLASS_BROKER_RESULT_MISSING = "BROKER_RESULT_MISSING"
EXECUTION_ERROR_CLASS_STRATEGY_IDENTITY_ERROR = "STRATEGY_IDENTITY_ERROR"
EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_NOT_CONFIRMED = "PAPER_ACCOUNT_NOT_CONFIRMED"
EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_MISMATCH = "PAPER_ACCOUNT_MISMATCH"
EXECUTION_ERROR_CLASS_OPEN_ORDER_ALREADY_EXISTS = "OPEN_ORDER_ALREADY_EXISTS"
EXECUTION_ERROR_CLASS_UNKNOWN_ERROR = "UNKNOWN_ERROR"

_IBKR_ERROR_CODES_RE = re.compile(r"ibkr_error_codes=\[([0-9, ]*)\]")


def _extract_ibkr_error_codes(text: str) -> list[int]:
    """Pull only the numeric IBKR error codes out of a connection-failure message.

    Never extracts or returns the raw message text itself -- only digits
    inside the already-safe ``ibkr_error_codes=[...]`` marker written by
    _connect_first_available_paper_broker.
    """
    codes: set[int] = set()
    for match in _IBKR_ERROR_CODES_RE.finditer(text):
        for piece in match.group(1).split(","):
            piece = piece.strip()
            if piece.isdigit():
                codes.add(int(piece))
    return sorted(codes)


def classify_paper_execution_error(
    message: str, *, fill_confirmation_timed_out: bool | None = None
) -> str:
    """Map a raw Paper execution-error message to a fixed, pre-approved label.

    Only the returned label (never ``message`` itself) is safe to print to the
    autopilot log: broker result text embedded in some of these messages
    (order_id, IBKR error strings) is not guaranteed to be free of
    account-identifying detail, so the raw text is intentionally discarded.

    ``fill_confirmation_timed_out`` is an optional *structured* signal (the
    broker order result's own ``timed_out`` boolean, read by the caller --
    never parsed out of ``message``'s text) that further splits the
    BROKER_FILL_UNCONFIRMED case: when the order was attempted, a broker
    result was obtained, and the fill simply could not be confirmed, this
    distinguishes "we never heard back in time" from "we got a final answer
    and it wasn't a fill" without ever reading or persisting the broker's own
    free-text fields.
    """
    text = str(message or "")

    if "market-session guard blocked" in text:
        return EXECUTION_ERROR_CLASS_MARKET_SESSION_BLOCKED
    if "broker FX evidence is unavailable" in text:
        return EXECUTION_ERROR_CLASS_FX_EVIDENCE_UNAVAILABLE
    if "preflight blocked order" in text or "preflight failed" in text:
        return EXECUTION_ERROR_CLASS_PREFLIGHT_BLOCKED
    if "quantity is not registered" in text or "quantity is invalid" in text:
        return EXECUTION_ERROR_CLASS_QUANTITY_NOT_REGISTERED
    if "negative position" in text:
        return EXECUTION_ERROR_CLASS_NEGATIVE_POSITION
    if "confirmed holdings are smaller" in text:
        return EXECUTION_ERROR_CLASS_INSUFFICIENT_HOLDINGS
    if "no positive reference price" in text:
        return EXECUTION_ERROR_CLASS_INVALID_REFERENCE_PRICE
    if "holding age cannot be reconstructed" in text:
        return EXECUTION_ERROR_CLASS_HOLDING_AGE_ERROR
    if "送信前に停止しました" in text:
        return EXECUTION_ERROR_CLASS_EXECUTION_NOT_ATTEMPTED
    if "結果を取得できませんでした" in text:
        return EXECUTION_ERROR_CLASS_BROKER_RESULT_MISSING
    if "Filledを確認できなかった" in text:
        if fill_confirmation_timed_out:
            return EXECUTION_ERROR_CLASS_BROKER_FILL_CONFIRMATION_TIMEOUT
        return EXECUTION_ERROR_CLASS_BROKER_FILL_UNCONFIRMED
    if (
        "strategy checkout changed" in text
        or "source SHA is unavailable" in text
        or "parameter identity is unavailable" in text
    ):
        return EXECUTION_ERROR_CLASS_STRATEGY_IDENTITY_ERROR
    if "connected account is not confirmed Paper" in text:
        return EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_NOT_CONFIRMED
    if "broker position guard account id is unavailable" in text:
        return EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_NOT_CONFIRMED
    if "order-connection account does not match" in text:
        return EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_MISMATCH
    if "an open order already exists at the broker" in text:
        return EXECUTION_ERROR_CLASS_OPEN_ORDER_ALREADY_EXISTS
    if "broker open-order snapshot is not ready" in text:
        return EXECUTION_ERROR_CLASS_OPEN_ORDER_ALREADY_EXISTS
    if "IBKR Paperへ接続できません" in text:
        codes = _extract_ibkr_error_codes(text)
        if codes:
            return f"{EXECUTION_ERROR_CLASS_BROKER_CONNECTION_FAILED}(ibkr_error_codes={codes})"
        return EXECUTION_ERROR_CLASS_BROKER_CONNECTION_FAILED
    # ExecutionService.execute_ibkr_paper_order()'s own pre-send connection
    # check (service.py) raises this distinct message -- a connection loss
    # discovered right before placing the order, not during the initial
    # broker-selection loop above. Previously unmatched here, so it fell
    # through to the generic UNKNOWN_ERROR (Codex review finding).
    if "IBKRへ接続されていません" in text:
        return EXECUTION_ERROR_CLASS_BROKER_CONNECTION_FAILED
    return EXECUTION_ERROR_CLASS_UNKNOWN_ERROR


def _safe_position_holding_days(ticker: str, settings: PlatformSettings) -> int | None:
    """Use explicit account calendar for real settings; keep legacy test adapters compatible."""
    if not getattr(settings, "account_timezone", None):
        return order_manager.calculate_position_holding_days(ticker)
    return position_holding_days(
        order_manager.load_accounting_orders(),
        ticker=ticker,
        settings=settings,
    )


def execute_verified_actions_from_scan(
    scan_result: dict,
    *,
    execute_order: OrderExecutor,
    settings: PlatformSettings = SETTINGS,
) -> dict:
    """Execute only verified BUY/SELL actions from an analysis-only scan."""
    result = dict(scan_result)
    paper_orders: list[dict] = []
    execution_errors: list[dict[str, str]] = []

    for record in list(scan_result.get("records") or []):
        if not isinstance(record, dict):
            continue
        ticker = str(record.get("Ticker", "")).strip()
        final_signal = str(record.get("FinalSignal", "HOLD")).strip().upper()
        try:
            price = float(record.get("Close"))
        except (TypeError, ValueError):
            if final_signal in {"BUY", "SELL"}:
                execution_errors.append({
                    "ticker": ticker or "UNKNOWN",
                    "error": "actionable signal has no positive reference price",
                })
            continue
        if not ticker or price <= 0:
            continue

        positions = order_manager.get_open_positions()
        held_shares = int(positions.get(ticker, 0))
        if held_shares < 0:
            execution_errors.append({
                "ticker": ticker,
                "error": "confirmed ledger contains a negative position; execution blocked",
            })
            continue

        order_signal = final_signal
        forced_exit = False
        if held_shares > 0:
            highest = order_manager.update_trailing_high_price(
                ticker,
                price,
                held_shares=held_shares,
            )
            trailing_percent = float(getattr(settings, "trailing_stop_percent", 0.0))
            trailing_triggered, _ = signal_runner.evaluate_trailing_stop(
                current_price=price,
                highest_price=highest,
                trailing_stop_percent=trailing_percent,
                held_shares=held_shares,
            )
            try:
                holding_days = _safe_position_holding_days(ticker, settings)
            except Exception as exc:
                execution_errors.append({
                    "ticker": ticker,
                    "error": f"confirmed holding age cannot be reconstructed safely: {exc}",
                })
                continue
            max_holding_days = int(getattr(settings, "max_holding_days", 0))
            time_triggered = (
                max_holding_days > 0
                and holding_days is not None
                and holding_days >= max_holding_days
            )
            if trailing_triggered or time_triggered:
                order_signal = "SELL"
                forced_exit = True

        if order_signal not in {"BUY", "SELL"}:
            continue
        if order_signal == "BUY" and held_shares > 0:
            continue
        if order_signal == "SELL" and held_shares <= 0:
            continue

        verified_quantity = verified_paper_test_quantity_for_ticker(ticker)
        if verified_quantity is None:
            execution_errors.append({
                "ticker": ticker,
                "error": "broker-verified Paper quantity is not registered",
            })
            continue
        quantity = int(verified_quantity)
        if quantity <= 0:
            execution_errors.append({
                "ticker": ticker,
                "error": "broker-verified Paper quantity is invalid",
            })
            continue
        if order_signal == "SELL" and held_shares < quantity:
            execution_errors.append({
                "ticker": ticker,
                "error": (
                    "confirmed holdings are smaller than the broker-verified "
                    "Paper SELL quantity"
                ),
            })
            continue

        strategy_source_sha = record.get("StrategySourceSHA")
        strategy_parameters_sha = record.get("StrategyParametersSHA")
        try:
            paper_order = execute_order(
                ticker,
                order_signal,
                quantity,
                price,
                strategy_source_sha,
                strategy_parameters_sha,
            )
        except Exception as exc:
            error_entry = {"ticker": ticker, "error": str(exc)}
            # execute_order (paper_trading_runner._execute_confirmed_ibkr_paper_order)
            # may attach the broker result's own structured, already-validated
            # error codes to the exception so callers can persist them without
            # ever parsing this message's text. Absent for every other error
            # path here, so this is a no-op for those.
            structured_codes = getattr(exc, "ibkr_error_codes", None)
            if structured_codes:
                error_entry["ibkr_error_codes"] = structured_codes
            # Same pattern for the broker order result's own structured
            # ``timed_out`` boolean: present only when an order was attempted
            # and a broker result was obtained but the fill could not be
            # confirmed (see paper_trading_runner._execute_confirmed_ibkr_paper_order).
            # Never derived from this message's text.
            fill_confirmation_timed_out = getattr(exc, "broker_fill_timed_out", None)
            if fill_confirmation_timed_out is not None:
                error_entry["broker_fill_timed_out"] = bool(fill_confirmation_timed_out)
            execution_errors.append(error_entry)
            continue

        enriched = dict(paper_order)
        enriched["forced_exit"] = bool(forced_exit)
        paper_orders.append(enriched)

    result["paper_orders"] = paper_orders
    result["execution_errors"] = execution_errors
    if execution_errors:
        result["errors"] = list(result.get("errors") or []) + execution_errors
    return result
