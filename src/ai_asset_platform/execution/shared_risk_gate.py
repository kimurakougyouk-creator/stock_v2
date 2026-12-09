"""Shared fail-closed pre-send risk gate for migrated execution paths.

The gate reads the durable Paper ledger but evaluates realized PnL, daily order
counts, cooldowns and loss streaks in the configured account currency/calendar.
Cross-currency IBKR fills require explicit per-fill FX evidence. No FX rate is
guessed and no broker order is created here.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Callable

from ai_asset_platform.brokers.orders import OrderRequest, OrderSide
from ai_asset_platform.core.account_clock import account_today
from ai_asset_platform.core.settings import PlatformSettings, SETTINGS
from ai_asset_platform.execution.account_calendar_ledger import (
    daily_order_count,
    record_time_in_account_zone,
    repurchase_cooldown_remaining_minutes,
)
from ai_asset_platform.execution.natural_trading_emergency_stop import (
    DEFAULT_STOP_PATH as DEFAULT_NATURAL_TRADING_STOP_PATH,
    natural_trading_stop_is_active,
)
from ai_asset_platform.execution.service import RiskGateResult
from ai_asset_platform.reports.multicurrency_trade_history import (
    MulticurrencyTradeHistoryError,
    RealizedTradeAccountCurrency,
    _currency,
    _fill_currency,
    _is_accounting_record,
    _positive_decimal,
    calculate_realized_trade_history,
)


@dataclass(frozen=True)
class LegacyRiskSnapshot:
    daily_buy_orders: int
    daily_sell_orders: int
    daily_realized_pnl: float
    consecutive_losses: int
    repurchase_cooldown_minutes: int
    daily_realized_pnl_currency_safe: bool = True


SnapshotProvider = Callable[[OrderRequest, PlatformSettings], LegacyRiskSnapshot]


def _today_ibkr_realized_pnl_currency_safe(records: list[dict]) -> bool:
    """Legacy diagnostic helper retained for compatibility tests only."""
    today = date.today()
    for record in records:
        if str(record.get("mode", "")).strip().upper() != "IBKR_PAPER":
            continue
        if str(record.get("side", "")).strip().upper() != "SELL":
            continue
        try:
            created = datetime.fromisoformat(str(record["created_at"]))
        except (KeyError, TypeError, ValueError):
            return False
        if created.date() != today:
            continue
        currency = str(record.get("currency", "")).strip().upper()
        if currency == "JPY":
            continue
        try:
            rate = float(record.get("fx_to_account_rate"))
        except (TypeError, ValueError):
            return False
        if rate <= 0:
            return False
    return True


def _tickers_without_any_sell(records: list[dict]) -> set[str]:
    """Tickers with at least one accounting-eligible fill but zero SELLs.

    A ticker that is never sold anywhere in ``records`` cannot contribute to
    any realized trade: realization only happens on a SELL in
    ``calculate_realized_trade_history``. This is a necessary (not
    sufficient) precondition for ``_is_unresolved_paper_fx_gap_buy`` below --
    it is combined there with much stricter per-record checks before any
    record is actually excluded.
    """
    all_tickers: set[str] = set()
    sold_tickers: set[str] = set()
    for record in records:
        if not isinstance(record, dict) or not _is_accounting_record(record):
            continue
        ticker = str(record.get("ticker", "")).strip().upper()
        if not ticker:
            continue
        all_tickers.add(ticker)
        if str(record.get("side", "")).strip().upper() == "SELL":
            sold_tickers.add(ticker)
    return all_tickers - sold_tickers


def _is_unresolved_paper_fx_gap_buy(
    record: dict,
    *,
    account_currency: str,
    tickers_without_any_sell: set[str],
) -> bool:
    """True only for a genuinely Paper-confirmed BUY whose sole defect is a
    missing ``fx_to_account_rate`` for an unsold, cross-currency fill.

    This is deliberately narrow and self-contained (duplicates, rather than
    reuses, ``calculate_realized_trade_history``'s own field validation) so
    that nothing is ever excluded for any OTHER reason:

    - ``mode`` must be exactly ``"IBKR_PAPER"`` (case-insensitive, as used
      everywhere else in this codebase, e.g. ``order_manager.py`` and
      ``multicurrency_trade_history.py``). ``brokers/manager.py`` only ever
      constructs a broker adapter for the literal string ``"IBKR_PAPER"``
      and explicitly refuses ``"IBKR"``/``"IBKR_LIVE"``, so this string is
      the same per-fill identification this codebase already trusts
      throughout the accounting/reporting layer to mean "a real, confirmed
      IBKR Paper fill" -- never a Live fill, and never an unknown account
      type. Any other mode value (missing, blank, legacy ``"PAPER"``, or
      anything unrecognized) returns False here, so the record is kept and
      the gate keeps failing closed exactly as before this fix.
    - ``status`` must be exactly ``"FILLED"``.
    - ``side`` must be ``"BUY"``.
    - the ticker must have zero SELLs anywhere in this exact record batch
      (so excluding it cannot affect any realized trade, today's or any
      other date's).
    - ``shares``, ``reference_price``, and ``currency`` must ALL already be
      independently valid (whole positive share count, positive numeric
      price, valid 3-letter currency code). If any of those is itself wrong,
      this returns False -- that record is not excluded and still fails
      closed on retry, even on an otherwise-eligible never-sold ticker.
    - the fill currency must genuinely differ from the account currency
      (same-currency fills never need an explicit rate and are not this
      defect).
    - ``fx_to_account_rate`` must be missing or blank. If a rate is present
      -- even a wrong one -- this returns False, since that is a different
      defect than a missing rate and must keep failing closed.
    """
    if not isinstance(record, dict) or not _is_accounting_record(record):
        return False
    if str(record.get("mode", "")).strip().upper() != "IBKR_PAPER":
        return False
    if str(record.get("status", "")).strip().upper() != "FILLED":
        return False
    if str(record.get("side", "")).strip().upper() != "BUY":
        return False
    ticker = str(record.get("ticker", "")).strip().upper()
    if not ticker or ticker not in tickers_without_any_sell:
        return False
    try:
        shares = int(record.get("shares"))
    except (TypeError, ValueError):
        return False
    if shares <= 0:
        return False
    try:
        _positive_decimal(record.get("reference_price"), field="reference_price")
    except MulticurrencyTradeHistoryError:
        return False
    try:
        fill_currency = _fill_currency(record, account_currency=account_currency)
    except MulticurrencyTradeHistoryError:
        return False
    if fill_currency == _currency(account_currency, field="account_currency"):
        return False
    return record.get("fx_to_account_rate") in (None, "")


def _same_ticker_currency_consistent_without_the_gap_buy(
    records: list[dict],
    *,
    excluded_index: int,
    account_currency: str,
) -> bool:
    """Guard against the one exclusion hiding a currency inconsistency.

    ``calculate_realized_trade_history`` only ever raises its "symbol ...
    changed currency" error by comparing a ticker's fill currency across
    MULTIPLE fills. The excluded gap-BUY always fails on its OWN missing-FX
    check first (before any such comparison runs), so a currency mismatch
    against another fill of the same ticker is never actually surfaced by a
    plain run -- removing the gap-BUY must not be allowed to make that
    mismatch disappear by removing one side of the comparison.

    This walks every OTHER record for the same ticker using the exact same
    eligibility (``_is_accounting_record``) and duplicate ``order_intent_id``
    rules ``calculate_realized_trade_history`` itself applies, and requires
    every one of them to share the excluded record's fill currency. Any
    mismatch, or any failure to even determine a fill currency, means the
    exclusion is rejected and the original fail-closed error must stand.
    """
    excluded = records[excluded_index]
    ticker = str(excluded.get("ticker", "")).strip().upper()
    try:
        excluded_currency = _fill_currency(excluded, account_currency=account_currency)
    except MulticurrencyTradeHistoryError:
        return False
    seen_intents: set[str] = set()
    for index, record in enumerate(records):
        if index == excluded_index:
            continue
        if not isinstance(record, dict) or not _is_accounting_record(record):
            continue
        if str(record.get("ticker", "")).strip().upper() != ticker:
            continue
        intent = str(record.get("order_intent_id", "")).strip()
        if intent and intent in seen_intents:
            continue
        if intent:
            seen_intents.add(intent)
        try:
            other_currency = _fill_currency(record, account_currency=account_currency)
        except MulticurrencyTradeHistoryError:
            return False
        if other_currency != excluded_currency:
            return False
    return True


def _excluded_intent_duplicated_elsewhere(
    records: list[dict],
    *,
    excluded_index: int,
) -> bool:
    """Guard against the one exclusion changing duplicate-order handling.

    ``calculate_realized_trade_history`` treats a repeated non-empty
    ``order_intent_id`` idempotently: only the FIRST accounting-eligible
    record carrying a given intent is processed; every later record sharing
    that same intent is silently skipped, regardless of ticker. If the
    excluded gap-BUY record is the first (or only) occurrence of its intent
    in the batch, removing it would let a later, previously-skipped record
    with the SAME intent id become the new first occurrence -- changing
    which record actually enters the realized-trade calculation, on
    whatever ticker that later record happens to be for. That is a change
    in duplicate-order handling this fix must never cause, independent of
    ticker, currency, or any other field. If the excluded record's intent
    (when non-empty) appears on ANY other accounting-eligible record in the
    batch, the exclusion is rejected and the original fail-closed error
    must stand.
    """
    excluded = records[excluded_index]
    intent = str(excluded.get("order_intent_id", "")).strip()
    if not intent:
        return False
    for index, record in enumerate(records):
        if index == excluded_index:
            continue
        if not isinstance(record, dict) or not _is_accounting_record(record):
            continue
        if str(record.get("order_intent_id", "")).strip() == intent:
            return True
    return False


def _realized_trades_resilient(
    records: list[dict],
    *,
    account_currency: str,
) -> tuple[RealizedTradeAccountCurrency, ...]:
    """Daily-risk-gate-only resilience around the shared realized-trade engine.

    This never changes ``calculate_realized_trade_history`` itself, and
    never reuses this fallback path outside this module: Phase 5 strategy
    evidence, the Paper operations monitor, and the Live completion audit
    all continue to call the original, unmodified, fully fail-closed engine
    directly, and see every defect unfiltered.

    On a first failure here, exclusion is considered ONLY when records
    individually qualifying as ``_is_unresolved_paper_fx_gap_buy`` number
    EXACTLY ONE across the whole batch. Two or more such records -- even if
    each is individually eligible -- are left in place and the original
    fail-closed exception is re-raised unchanged: this fix exists for the
    one known, already-investigated AAPL gap, not for an open-ended class of
    simultaneous gaps whose combined safety has not been reviewed.

    If the same never-sold ticker has a second BUY with an unrelated defect
    (bad share count, bad currency, a present-but-wrong fx rate, etc.), that
    second record is NOT eligible and remains in the retry -- so the retry
    fails again and the original fail-closed exception propagates unchanged.

    Before excluding the single eligible record, this also checks that doing
    so cannot hide a currency inconsistency for the same ticker (see
    ``_same_ticker_currency_consistent_without_the_gap_buy``), and cannot
    change which record is treated as the first occurrence of a duplicated
    ``order_intent_id`` (see ``_excluded_intent_duplicated_elsewhere``). If
    nothing is eligible at all (including: account/mode unknown or
    non-Paper, or the only defects present are not a missing-fx-rate gap),
    or if excluding the one eligible record would hide a same-ticker
    currency mismatch or a duplicated intent id, the original exception is
    re-raised immediately without a retry.
    """
    try:
        return tuple(
            calculate_realized_trade_history(records, account_currency=account_currency)
        )
    except MulticurrencyTradeHistoryError:
        never_sold = _tickers_without_any_sell(records)
        if not never_sold:
            raise
        eligible_indices = [
            index
            for index, record in enumerate(records)
            if _is_unresolved_paper_fx_gap_buy(
                record,
                account_currency=account_currency,
                tickers_without_any_sell=never_sold,
            )
        ]
        if len(eligible_indices) != 1:
            raise
        excluded_index = eligible_indices[0]
        if not _same_ticker_currency_consistent_without_the_gap_buy(
            records,
            excluded_index=excluded_index,
            account_currency=account_currency,
        ):
            raise
        if _excluded_intent_duplicated_elsewhere(records, excluded_index=excluded_index):
            raise
        filtered = [
            record for index, record in enumerate(records) if index != excluded_index
        ]
        return tuple(
            calculate_realized_trade_history(filtered, account_currency=account_currency)
        )


def _consecutive_losses_from_trades(
    trades: tuple[RealizedTradeAccountCurrency, ...],
) -> int:
    count = 0
    for trade in reversed(trades):
        if trade.realized_pnl_account < 0:
            count += 1
            continue
        break
    return count


def _realized_pnl_for_account_date(
    records: list[dict],
    *,
    target_date: date,
    settings: PlatformSettings,
) -> float:
    total = Decimal("0")
    trades = _realized_trades_resilient(
        records,
        account_currency=settings.account_currency,
    )
    for trade in trades:
        if not trade.sold_at:
            raise MulticurrencyTradeHistoryError("realized trade is missing sold_at")
        try:
            sold = record_time_in_account_zone(
                {"created_at": trade.sold_at},
                settings,
            )
        except Exception as exc:
            raise MulticurrencyTradeHistoryError(
                "realized trade cannot be mapped to account calendar"
            ) from exc
        if sold.date() == target_date:
            total += Decimal(str(trade.realized_pnl_account))
    return float(total)


def load_legacy_risk_snapshot(
    order: OrderRequest,
    settings: PlatformSettings = SETTINGS,
) -> LegacyRiskSnapshot:
    from ai_asset_platform.execution.order_manager import (
        load_accounting_orders,
        load_paper_orders,
    )

    raw_orders = load_paper_orders()
    accounting_orders = load_accounting_orders()

    cooldown = 0
    if order.side is OrderSide.BUY:
        cooldown = repurchase_cooldown_remaining_minutes(
            accounting_orders,
            ticker=order.symbol,
            cooldown_minutes=settings.repurchase_cooldown_minutes,
            settings=settings,
        )

    currency_safe = True
    daily_realized = 0.0
    consecutive_losses = 0
    try:
        resilient_trades = _realized_trades_resilient(
            accounting_orders,
            account_currency=settings.account_currency,
        )
        daily_realized = _realized_pnl_for_account_date(
            accounting_orders,
            target_date=account_today(settings),
            settings=settings,
        )
        consecutive_losses = _consecutive_losses_from_trades(resilient_trades)
    except MulticurrencyTradeHistoryError:
        currency_safe = False

    return LegacyRiskSnapshot(
        daily_buy_orders=daily_order_count(
            raw_orders,
            side="BUY",
            settings=settings,
        ),
        daily_sell_orders=daily_order_count(
            raw_orders,
            side="SELL",
            settings=settings,
        ),
        daily_realized_pnl=daily_realized,
        consecutive_losses=consecutive_losses,
        repurchase_cooldown_minutes=cooldown,
        daily_realized_pnl_currency_safe=currency_safe,
    )


def build_shared_risk_gate(
    *,
    settings: PlatformSettings = SETTINGS,
    snapshot_provider: SnapshotProvider = load_legacy_risk_snapshot,
    stop_path: Path = DEFAULT_NATURAL_TRADING_STOP_PATH,
):
    def gate(order: OrderRequest) -> RiskGateResult:
        # Two independent stop sources, combined: the existing immutable
        # PlatformSettings.emergency_stop flag (code-level default, requires
        # a code change to assert), and a durable local stop file that can be
        # asserted at runtime without any code or config change -- see
        # natural_trading_emergency_stop.py's own module docstring for why
        # the settings flag alone was an operationally unusable kill switch.
        if natural_trading_stop_is_active(settings=settings, stop_path=stop_path):
            return RiskGateResult(False, "緊急停止が有効なため注文を拒否しました")
        if not settings.enable_paper_trading:
            return RiskGateResult(False, "Paper Tradingが無効なため注文を拒否しました")
        if order.quantity <= 0:
            return RiskGateResult(False, "注文数量は1以上である必要があります")
        if settings.max_order_shares <= 0 or order.quantity > settings.max_order_shares:
            return RiskGateResult(False, "1注文の最大株数を超えています")

        try:
            snapshot = snapshot_provider(order, settings)
        except Exception as exc:
            return RiskGateResult(False, f"Risk状態を確認できないため注文を拒否しました: {exc}")

        if order.side is OrderSide.BUY:
            if settings.daily_loss_limit_yen > 0 and not snapshot.daily_realized_pnl_currency_safe:
                return RiskGateResult(
                    False,
                    "IBKR損益を口座通貨へ安全に換算（円換算を含む）できないため新規BUYを拒否しました",
                )
            if settings.daily_loss_limit_yen > 0 and snapshot.daily_realized_pnl <= -settings.daily_loss_limit_yen:
                return RiskGateResult(False, "1日の損失上限に到達しています")
            if settings.max_consecutive_losses > 0 and snapshot.consecutive_losses >= settings.max_consecutive_losses:
                return RiskGateResult(False, "連続損失上限に到達しています")
            if settings.max_daily_buy_orders > 0 and snapshot.daily_buy_orders >= settings.max_daily_buy_orders:
                return RiskGateResult(False, "1日のBUY注文上限に到達しています")
            if snapshot.repurchase_cooldown_minutes > 0:
                return RiskGateResult(False, f"再購入クールダウン中です（残り{snapshot.repurchase_cooldown_minutes}分）")
        elif order.side is OrderSide.SELL:
            if settings.max_daily_sell_orders > 0 and snapshot.daily_sell_orders >= settings.max_daily_sell_orders:
                return RiskGateResult(False, "1日のSELL注文上限に到達しています")
        else:
            return RiskGateResult(False, "未対応の注文サイドです")

        return RiskGateResult(True, "shared risk gate passed")

    return gate
