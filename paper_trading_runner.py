"""Paper Trading専用ランナー。"""
import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from config import STOP_LOSS_RATE, TRADING_CAPITAL
from ai_asset_platform.brokers.ibkr_fx_evidence import resolve_ibkr_paper_fx_evidence
from ai_asset_platform.core.account_clock import account_now
from ai_asset_platform.core.settings import SETTINGS
from ai_asset_platform.execution.confirmed_fill_evidence import (
    confirmed_fill_from_broker_result,
)
from ai_asset_platform.execution.ibkr_signal_runtime import execute_approved_signal_via_ibkr_paper
from ai_asset_platform.execution.paper_trading_loop import run_paper_trading_loop
from ai_asset_platform.execution.signal_order_bridge import (
    _instrument_for_ticker,
    verified_paper_test_quantity_for_ticker,
    verified_paper_tickers,
)
from ai_asset_platform.execution.verified_market_session import (
    evaluate_verified_market_session,
)
from ai_asset_platform.execution.verified_paper_preflight import (
    VerifiedPaperPreflightError,
    evaluate_verified_paper_preflight,
)
from ai_asset_platform.execution.verified_paper_scan import (
    classify_paper_execution_error,
    execute_verified_actions_from_scan,
)
from ai_asset_platform.reports.equity_history import (
    append_equity_history,
    calculate_maximum_drawdown,
)
from ai_asset_platform.reports.multicurrency_confirmed_accounting import (
    MulticurrencyConfirmedAccountingError,
    audit_multicurrency_confirmed_accounting,
    calculate_multicurrency_equity_curve,
)
from ai_asset_platform.reports.multicurrency_trade_history import (
    MulticurrencyTradeHistoryError,
    calculate_realized_trade_history,
)
from ai_asset_platform.reports.paper_trading_health import evaluate_paper_trading_health
from ai_asset_platform.execution import order_manager
import signal_runner


_US_ET = ZoneInfo("America/New_York")
_JST = ZoneInfo("Asia/Tokyo")


def _paper_signal_session_key(ticker: str, now: datetime | None = None) -> str:
    zone = _JST if str(ticker).strip().upper().endswith(".T") else _US_ET
    current = now.astimezone(zone) if now is not None else datetime.now(zone)
    return current.date().isoformat()


def _write_accounting_status(*, safe: bool, reason: str | None) -> None:
    path = order_manager.ORDER_LOG_DIR / "paper_accounting_status.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"safe": bool(safe), "reason": reason}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_multicurrency_summary(summary, *, cross_currency: bool) -> None:
    path = order_manager.ORDER_LOG_DIR / "paper_accounting_summary.json"
    payload = {
        "account_currency": summary.account_currency,
        "cross_currency": bool(cross_currency),
        "confirmed_fill_count": summary.confirmed_fill_count,
        "equity_point_count": summary.equity_point_count,
        "ending_cash": summary.ending_cash,
        "ending_holdings": summary.ending_holdings,
        "ending_equity": summary.ending_equity,
        "realized_pnl": summary.realized_pnl,
        "unrealized_pnl": summary.unrealized_pnl,
        "maximum_drawdown": summary.maximum_drawdown,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_account_currency_trade_history(trades, *, account_currency: str) -> None:
    path = order_manager.ORDER_LOG_DIR / "paper_trade_pnls_account_currency.json"
    records = [trade.as_record() for trade in trades]
    payload = {
        "updated_at": account_now().isoformat(timespec="seconds"),
        "account_currency": account_currency,
        "realized_trade_pnls": [record["realized_pnl_account"] for record in records],
        "realized_trades": records,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _sync_confirmed_fill_to_reporting() -> bool:
    """Rebuild account-currency PnL/equity/drawdown from confirmed evidence."""
    orders = order_manager.load_accounting_orders()
    account_currency = str(SETTINGS.account_currency).strip().upper()
    try:
        points = calculate_multicurrency_equity_curve(
            orders,
            initial_capital=float(TRADING_CAPITAL),
            account_currency=account_currency,
        )
        summary = audit_multicurrency_confirmed_accounting(
            orders,
            initial_capital=float(TRADING_CAPITAL),
            account_currency=account_currency,
        )
        realized_trades = calculate_realized_trade_history(
            orders,
            account_currency=account_currency,
        )
    except (MulticurrencyConfirmedAccountingError, MulticurrencyTradeHistoryError) as exc:
        _write_accounting_status(safe=False, reason=str(exc))
        return False

    cross_currency = any(
        str(order.get("currency", "")).strip().upper() not in {"", account_currency}
        for order in orders
        if isinstance(order, dict)
    )
    if not cross_currency:
        order_manager.save_realized_trade_pnls()

    _write_account_currency_trade_history(realized_trades, account_currency=account_currency)
    _write_multicurrency_summary(summary, cross_currency=cross_currency)
    _write_accounting_status(safe=True, reason=None)
    if not points:
        return True

    append_equity_history(points[-1], order_manager.ORDER_LOG_DIR / "equity_history.csv")
    drawdown_path = order_manager.ORDER_LOG_DIR / "paper_drawdown.json"
    drawdown_path.parent.mkdir(parents=True, exist_ok=True)
    drawdown_path.write_text(
        json.dumps(
            {
                "maximum_drawdown": float(calculate_maximum_drawdown(points)),
                "equity_points": len(points),
                "account_currency": account_currency,
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n",
        encoding="utf-8",
    )
    return True


RAW_EXECUTION_DIAGNOSTICS_PATH = Path("results") / "paper_execution_raw_diagnostics.jsonl"

# A real IBKR error/info code is a small non-negative integer (observed
# range: 100s-2100s; TWS documents nothing above five digits). Anything
# outside this bound is rejected rather than persisted, so a value that
# merely happens to be an int -- e.g. something embedded in unrelated
# broker/account content -- can never pass through as a plausible code.
_MAX_PLAUSIBLE_IBKR_ERROR_CODE = 99999


def _order_result_raw_error_codes(broker_result) -> list:
    """Read the already-typed 'code' value out of each entry in the broker
    order result's own structured ``errors`` list (``list[dict]``, populated
    directly from the ibapi error() callback's integer error_code argument --
    see ibkr_session.py). Returns the raw values as-is for the caller to
    type/range-validate; the dict's 'message' key (broker free text) is
    never read here or anywhere downstream.
    """
    if broker_result is None:
        return []
    errors = getattr(broker_result, "errors", None) or []
    return [entry.get("code") for entry in errors if isinstance(entry, dict)]


def _validated_ibkr_error_codes(raw_codes) -> list[int]:
    """Keep only values that are already a plausible IBKR error code: a
    non-bool int within the documented range. Never parses, searches, or
    otherwise reads text -- this only type/range-checks values that were
    already extracted from structured data.
    """
    if not raw_codes:
        return []
    codes = {
        code
        for code in raw_codes
        if isinstance(code, int) and not isinstance(code, bool) and 0 <= code <= _MAX_PLAUSIBLE_IBKR_ERROR_CODE
    }
    return sorted(codes)


def _structured_execution_diagnostic(
    raw_error: str, structured_error_codes=None, fill_confirmation_timed_out=None
) -> dict:
    """Reduce an execution failure to a safe, closed-vocabulary diagnostic.

    Only two things are ever persisted:
    - the fixed classification label from classify_paper_execution_error()'s
      own closed label set (never raw text);
    - numeric IBKR error codes from ``structured_error_codes``, validated by
      _validated_ibkr_error_codes(). The caller is responsible for sourcing
      this list from structured broker data at its origin -- a connect
      failure's ``broker.last_failed_errors`` (see
      ibkr_signal_runtime._connect_first_available_paper_broker) or an order
      result's ``errors`` list (see _order_result_raw_error_codes) -- never
      from any text rendering of either. This function itself never reads
      ``raw_error`` for anything but the fixed classification label.

    ``fill_confirmation_timed_out`` is likewise structured-only (the broker
    order result's own ``timed_out`` boolean, see
    _execute_confirmed_ibkr_paper_order) and is only ever used to pick
    between the two closed BROKER_FILL_UNCONFIRMED / BROKER_FILL_CONFIRMATION_TIMEOUT
    labels inside classify_paper_execution_error() -- it is never itself
    persisted.

    Earlier revisions tried to pull numeric codes (and, before that, other
    free-text fields) out of raw_error's *text*: first an allowlisted-field
    regex, then a regex over the order result's ``errors=[...]`` string
    rendering, and finally the legacy connection-failure
    ``ibkr_error_codes=[...]`` marker parser applied unconditionally to any
    raw_error. Codex review found each of these let broker-controlled text
    (a coincidental or crafted substring inside the broker's own free-text
    ``message``) reach the persisted diagnostic -- including, in the last
    case, bypassing range validation entirely.

    classify_paper_execution_error() itself still embeds that same kind of
    text-derived content for ONE label: for a connection failure it returns
    ``BROKER_CONNECTION_FAILED(ibkr_error_codes=[...])``, with the bracketed
    codes read out of raw_error's text by its own (separate, unmodified)
    _extract_ibkr_error_codes() call -- used for main()'s printed console
    line, where that has always been acceptable. Codex review found that
    persisting that return value verbatim as this diagnostic's ``label``
    reintroduced the exact same leak through a different field. Only the
    fixed prefix before ``"("`` is ever a member of the closed label set, so
    that prefix -- never the full return value -- is what gets persisted;
    the printed console line (main()'s own direct call) is unaffected.
    """
    text = str(raw_error)
    label = classify_paper_execution_error(
        text, fill_confirmation_timed_out=fill_confirmation_timed_out
    )
    base_label = label.split("(", 1)[0]
    diagnostic: dict = {"label": base_label}
    codes = _validated_ibkr_error_codes(structured_error_codes)
    if codes:
        diagnostic["ibkr_error_codes"] = codes
    return diagnostic


def _record_execution_diagnostic(
    ticker: str, raw_error: str, structured_error_codes=None, fill_confirmation_timed_out=None
) -> None:
    """Persist only the fixed classification label and numeric IBKR error
    codes for an execution failure, so a future UNKNOWN_ERROR/
    BROKER_FILL_UNCONFIRMED occurrence can still be root-caused -- without
    ever persisting the raw error text, an account identifier, or anything
    shaped like a credential/token: see _structured_execution_diagnostic().

    Never printed to stdout/the autopilot log -- file-only, append-only. Must
    never raise: a diagnostics-write failure must not fail the trading run.
    """
    try:
        diagnostic = _structured_execution_diagnostic(
            raw_error, structured_error_codes, fill_confirmation_timed_out
        )
        RAW_EXECUTION_DIAGNOSTICS_PATH.parent.mkdir(parents=True, exist_ok=True)
        with RAW_EXECUTION_DIAGNOSTICS_PATH.open("a", encoding="utf-8") as file:
            file.write(
                json.dumps(
                    {
                        "recorded_at": account_now().isoformat(),
                        "ticker": ticker,
                        **diagnostic,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
    except Exception:
        pass


def _describe_unconfirmed_ibkr_result(execution) -> str:
    if not execution.attempted:
        return f"IBKR Paper注文は送信前に停止しました: {execution.reason}"
    result = execution.broker_result
    if result is None:
        return "IBKR Paper注文結果を取得できませんでした。注文済みとして記録しません。"
    details = [
        f"status={getattr(result, 'status', None)}",
        f"sent={getattr(result, 'sent', None)}",
        f"order_id={getattr(result, 'order_id', None)}",
        f"terminal={getattr(result, 'reached_terminal', None)}",
        f"timeout={getattr(result, 'timed_out', None)}",
        f"ib_status={getattr(result, 'last_known_status', None)}",
        f"filled={getattr(result, 'filled_quantity', None)}",
        f"avg_price={getattr(result, 'avg_fill_price', None)}",
        f"message={getattr(result, 'message', None)}",
    ]
    errors = getattr(result, "errors", None)
    if errors:
        details.append(f"errors={errors}")
    return "IBKR PaperでFilledを確認できなかったため、注文済みとして記録しません。" + " / ".join(details)


def _preflight_fx_rate(*, instrument_currency: str, side: str) -> float | None:
    """Get broker-only FX evidence only when a new BUY needs account valuation."""
    if str(side).upper() == "SELL":
        return None
    account_currency = str(SETTINGS.account_currency).strip().upper()
    instrument_currency = str(instrument_currency).strip().upper()
    if instrument_currency == account_currency:
        return 1.0
    evidence = resolve_ibkr_paper_fx_evidence(
        base_currency=instrument_currency,
        quote_currency=account_currency,
    )
    if not evidence.ready or evidence.rate is None or float(evidence.rate) <= 0:
        raise RuntimeError(
            f"{instrument_currency}->{account_currency} broker FX evidence is unavailable; BUY blocked"
        )
    return float(evidence.rate)


def _execute_confirmed_ibkr_paper_order(
    ticker: str,
    signal: str,
    shares: int,
    reference_price: float,
    process_start_source_sha: str | None = None,
    strategy_parameters_sha: str | None = None,
) -> dict:
    normalized_signal = str(signal).upper()
    requested_shares = int(shares)
    if requested_shares <= 0:
        raise RuntimeError("IBKR Paperパイロット注文数量は1以上である必要があります。")

    verified_quantity = verified_paper_test_quantity_for_ticker(ticker)
    if verified_quantity is None:
        raise RuntimeError(
            f"{ticker}: broker-verified Paper pilot quantity is not registered; order blocked."
        )

    session = evaluate_verified_market_session(ticker)
    if not session.allowed:
        raise RuntimeError(
            "verified Paper market-session guard blocked order: "
            f"{session.reason} / venue={session.venue} / "
            f"local={session.local_timestamp}"
        )

    instrument = _instrument_for_ticker(ticker)
    normalized_shares = int(verified_quantity)
    fx_rate = _preflight_fx_rate(
        instrument_currency=instrument.currency,
        side=normalized_signal,
    )
    try:
        preflight = evaluate_verified_paper_preflight(
            records=order_manager.load_accounting_orders(),
            ticker=str(ticker),
            side=normalized_signal,
            quantity=normalized_shares,
            reference_price=float(reference_price),
            instrument_currency=instrument.currency,
            settings=SETTINGS,
            initial_capital=float(TRADING_CAPITAL),
            fx_to_account_rate=fx_rate,
            stop_loss_rate=float(STOP_LOSS_RATE),
        )
    except VerifiedPaperPreflightError as exc:
        raise RuntimeError(f"verified Paper preflight failed: {exc}") from exc
    if not preflight.allowed:
        raise RuntimeError(f"verified Paper preflight blocked order: {preflight.reason}")

    order_intent_id = (
        "signal-runner:paper-pilot:"
        f"{ticker}:{normalized_signal}:{normalized_shares}:"
        f"{_paper_signal_session_key(ticker)}"
    )
    execution = execute_approved_signal_via_ibkr_paper(
        ticker=str(ticker),
        signal=normalized_signal,
        shares=normalized_shares,
        order_intent_id=order_intent_id,
        order_log_path=order_manager.ORDER_LOG_PATH,
        process_start_source_sha=process_start_source_sha,
        strategy_parameters_sha=strategy_parameters_sha,
    )
    result = execution.broker_result
    confirmed = (
        confirmed_fill_from_broker_result(result, normalized_shares)
        if execution.attempted
        else None
    )
    if confirmed is None:
        error = RuntimeError(_describe_unconfirmed_ibkr_result(execution))
        # Structured (never text-derived) signal distinguishing "the fill
        # confirmation wait itself timed out" from "we got a final broker
        # result and it still wasn't a fill" -- read directly from the
        # broker result's own typed ``timed_out`` field, never parsed out of
        # this exception's message. Absent (None) when no broker result was
        # obtained at all (see _describe_unconfirmed_ibkr_result above).
        if result is not None:
            error.broker_fill_timed_out = bool(getattr(result, "timed_out", False))
        # Carry the broker result's own structured error codes on the
        # exception so the diagnostic writer can persist them without ever
        # having to parse this message's text (see
        # _order_result_raw_error_codes / _validated_ibkr_error_codes).
        error.ibkr_error_codes = _order_result_raw_error_codes(result)
        raise error
    confirmed_quantity, confirmed_price = confirmed
    reporting_safe = _sync_confirmed_fill_to_reporting()
    return {
        "mode": "IBKR_PAPER",
        "ticker": str(ticker),
        "side": normalized_signal,
        "shares": int(confirmed_quantity),
        "reference_price": float(confirmed_price),
        "currency": instrument.currency,
        "status": "FILLED",
        "order_intent_id": order_intent_id,
        "strategy_requested_shares": requested_shares,
        "paper_pilot_shares": normalized_shares,
        "preflight_fx_to_account_rate": fx_rate,
        "reporting_safe": reporting_safe,
    }


def run_paper_trading() -> dict:
    if not SETTINGS.enable_paper_trading:
        raise RuntimeError("Paper Tradingが無効です。実行を中止しました。")
    if not SETTINGS.enable_ibkr_paper:
        raise RuntimeError("IBKR Paperが無効です。実行を中止しました。")
    if SETTINGS.enable_live_trading:
        raise RuntimeError("Live Tradingが有効なため、安全のためPaper試運転を中止しました。")
    if SETTINGS.live_trading_unlocked:
        raise RuntimeError("Live Tradingが解除されているため、安全のためPaper試運転を中止しました。")

    ai_provider = signal_runner._create_configured_ai_provider()
    scan_result = signal_runner.run_signal_scan(
        tickers=list(verified_paper_tickers()),
        ai_provider=ai_provider,
        allow_orders=False,
        allow_email=False,
    )
    return execute_verified_actions_from_scan(
        scan_result,
        execute_order=_execute_confirmed_ibkr_paper_order,
        settings=SETTINGS,
    )


def run_continuous_paper_trading(*, max_runs: int = 3):
    return run_paper_trading_loop(run_once=run_paper_trading, max_runs=max_runs)


def main() -> None:
    print("=" * 50)
    print("AI Asset Platform - IBKR PAPER TRADING")
    print("Live Trading : OFF")
    print("IBKR Paper   : ON")
    print("IBKR Pilot Qty: broker-verified per instrument")
    print("=" * 50)
    result = run_paper_trading()
    health = evaluate_paper_trading_health(
        signal_count=len(result["records"]),
        error_count=len(result["errors"]),
    )
    print("=" * 50)
    print("IBKR Paper Trading実行結果")
    print(f"診断結果    : {health.status}")
    print(f"状態        : {health.message}")
    print(f"シグナル件数: {health.signal_count}")
    print(f"エラー件数  : {health.error_count}")
    for entry in result.get("execution_errors") or []:
        if not isinstance(entry, dict):
            continue
        ticker = entry.get("ticker", "UNKNOWN")
        raw_error = entry.get("error", "")
        structured_codes = entry.get("ibkr_error_codes")
        fill_confirmation_timed_out = entry.get("broker_fill_timed_out")
        label = classify_paper_execution_error(
            raw_error, fill_confirmation_timed_out=fill_confirmation_timed_out
        )
        _record_execution_diagnostic(ticker, raw_error, structured_codes, fill_confirmation_timed_out)
        print(f"  - {ticker}: {label}")
    print("=" * 50)


if __name__ == "__main__":
    main()
