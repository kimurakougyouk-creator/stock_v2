from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from ai_asset_platform.brokers.orders import OrderRequest, OrderSide
from ai_asset_platform.core.account_clock import account_today
from ai_asset_platform.core.settings import SETTINGS
from ai_asset_platform.execution.natural_trading_emergency_stop import (
    request_natural_trading_stop,
)
from ai_asset_platform.reports.multicurrency_trade_history import (
    MulticurrencyTradeHistoryError,
)
from ai_asset_platform.execution.shared_risk_gate import (
    LegacyRiskSnapshot,
    _is_unresolved_paper_fx_gap_buy,
    _realized_pnl_for_account_date,
    _realized_trades_resilient,
    _tickers_without_any_sell,
    _today_ibkr_realized_pnl_currency_safe,
    build_shared_risk_gate,
    load_legacy_risk_snapshot,
)


def snapshot(**overrides):
    base = LegacyRiskSnapshot(0, 0, 0.0, 0, 0)
    return replace(base, **overrides)


def provider(value):
    return lambda order, settings: value


def _record(*, side, currency, created_at):
    return {
        "mode": "IBKR_PAPER",
        "status": "FILLED",
        "side": side,
        "currency": currency,
        "created_at": created_at,
    }


def _fill(
    *,
    ticker,
    side,
    shares,
    price,
    currency,
    created_at,
    fx=None,
    mode="IBKR_PAPER",
    status="FILLED",
    intent=None,
    order_id=None,
):
    row = {
        "mode": mode,
        "status": status,
        "ticker": ticker,
        "side": side,
        "shares": shares,
        "reference_price": price,
        "currency": currency,
        "created_at": created_at,
        "order_intent_id": intent or f"{ticker}:{side}:{shares}:{created_at}",
    }
    if fx is not None:
        row["fx_to_account_rate"] = fx
    if order_id is not None:
        row["broker_order_id"] = order_id
    return row


_TODAY = account_today(SETTINGS).isoformat()
_YESTERDAY = (account_today(SETTINGS) - timedelta(days=1)).isoformat()

# The real unresolved row this fix exists for: an open, Paper-confirmed AAPL
# BUY with no fx_to_account_rate, never sold. Field shape mirrors the
# production row (results/paper_orders.jsonl), with test-only identifiers.
_OLD_UNRESOLVED_AAPL_BUY = _fill(
    ticker="AAPL",
    side="BUY",
    shares=1,
    price=357.98,
    currency="USD",
    created_at="2026-11-27T23:35:30+09:00",
    fx=None,
    intent="TEST:signal-runner:paper-pilot:AAPL:BUY:1:2026-11-27",
    order_id=9001,
)


def _today_clean_round_trip(*, buy_price=170.0, sell_price=175.0, shares=100, ticker="SPY"):
    # Uses a ticker distinct from the gate's own BUY candidate (9432.T) in
    # the end-to-end tests below, so the unrelated repurchase-cooldown gate
    # (same-ticker resell/rebuy protection) never interferes with isolating
    # the daily-loss-limit behavior under test.
    return [
        _fill(
            ticker=ticker, side="BUY", shares=shares, price=buy_price,
            currency="JPY", created_at=f"{_TODAY}T09:05:00+09:00",
            intent=f"TEST:{ticker}-buy:{buy_price}",
        ),
        _fill(
            ticker=ticker, side="SELL", shares=shares, price=sell_price,
            currency="JPY", created_at=f"{_TODAY}T10:30:00+09:00",
            intent=f"TEST:{ticker}-sell:{sell_price}",
        ),
    ]


class TestIsUnresolvedPaperFxGapBuy:
    """Unit coverage for the narrow per-record eligibility predicate."""

    def test_accepts_the_canonical_unresolved_aapl_buy(self):
        never_sold = {"AAPL"}
        assert _is_unresolved_paper_fx_gap_buy(
            _OLD_UNRESOLVED_AAPL_BUY,
            account_currency="JPY",
            tickers_without_any_sell=never_sold,
        ) is True

    def test_rejects_when_ticker_is_not_in_the_never_sold_set(self):
        assert _is_unresolved_paper_fx_gap_buy(
            _OLD_UNRESOLVED_AAPL_BUY,
            account_currency="JPY",
            tickers_without_any_sell=set(),
        ) is False

    @pytest.mark.parametrize("bad_mode", ["", "PAPER", "IBKR", "IBKR_LIVE", "SBI_PAPER"])
    def test_rejects_any_mode_other_than_exactly_ibkr_paper(self, bad_mode):
        # Live and unknown/ambiguous account types must keep failing closed.
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, mode=bad_mode)
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False

    def test_rejects_sell_side(self):
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, side="SELL")
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False

    def test_rejects_non_filled_status(self):
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, status="SUBMITTED")
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False

    def test_rejects_bad_share_count_even_on_a_never_sold_ticker(self):
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, shares="not-a-number")
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False

    def test_rejects_bad_currency_code_even_on_a_never_sold_ticker(self):
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, currency="US")
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False

    def test_rejects_same_currency_fill(self):
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, currency="JPY")
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False

    def test_rejects_a_present_but_wrong_fx_rate(self):
        # A present rate is a different defect than a missing one and must
        # not be silently forgiven here.
        row = dict(_OLD_UNRESOLVED_AAPL_BUY, fx_to_account_rate=-1)
        assert _is_unresolved_paper_fx_gap_buy(
            row, account_currency="JPY", tickers_without_any_sell={"AAPL"}
        ) is False


class TestDailyRiskGateResilientToUnrelatedUnresolvedFx:
    """Scoped fix: a never-sold, Paper-confirmed BUY with a missing FX rate
    must not block the daily risk gate's judgment for unrelated tickers, while
    any OTHER co-occurring defect -- on the same ticker, a sold ticker, or a
    non-Paper/unknown-mode record -- must still fail closed exactly as
    before. This mirrors the real, currently open AAPL gap (2026-11-27 BUY,
    no fx_to_account_rate, still held/never sold) without touching the real
    ledger.
    """

    def test_tickers_without_any_sell_identifies_only_the_never_sold_side(self):
        records = [_OLD_UNRESOLVED_AAPL_BUY, *_today_clean_round_trip()]
        assert _tickers_without_any_sell(records) == {"AAPL"}

    def test_resilient_trades_excludes_the_unresolved_fx_gap_buy(self):
        records = [_OLD_UNRESOLVED_AAPL_BUY]
        trades = _realized_trades_resilient(records, account_currency="JPY")
        assert trades == ()

    def test_resilient_trades_keeps_unrelated_clean_round_trip(self):
        records = [_OLD_UNRESOLVED_AAPL_BUY, *_today_clean_round_trip()]
        trades = _realized_trades_resilient(records, account_currency="JPY")
        assert len(trades) == 1
        assert trades[0].ticker == "SPY"
        assert trades[0].realized_pnl_account == pytest.approx(500.0)

    def test_resilient_trades_still_fails_closed_when_the_broken_ticker_is_sold(self):
        today_aapl_sell = _fill(
            ticker="AAPL", side="SELL", shares=1, price=360.0, currency="USD",
            created_at=f"{_TODAY}T11:00:00+09:00", intent="TEST:aapl-sell-today",
        )
        records = [_OLD_UNRESOLVED_AAPL_BUY, today_aapl_sell]
        with pytest.raises(MulticurrencyTradeHistoryError, match="fx_to_account_rate"):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_when_nothing_is_eligible(self):
        # The SELL itself is the one missing FX evidence (not an unrelated
        # never-sold BUY) -- nothing is eligible for exclusion, so the
        # original fail-closed error must surface unchanged.
        records = [
            _fill(
                ticker="9432.T", side="BUY", shares=1, price=100.0,
                currency="JPY", created_at=f"{_YESTERDAY}T09:00:00+09:00",
                intent="buy-jpy",
            ),
            _fill(
                ticker="9432.T", side="SELL", shares=1, price=110.0,
                currency="USD", created_at=f"{_TODAY}T09:00:00+09:00",
                intent="sell-bad-currency", fx=None,
            ),
        ]
        with pytest.raises(MulticurrencyTradeHistoryError):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_for_unknown_account_mode(self):
        # Same shape as the real AAPL gap, but mode is blank/unknown rather
        # than the confirmed "IBKR_PAPER" -- account type is not reliably
        # identified, so the original rule must be preserved unchanged.
        ambiguous_mode_buy = dict(_OLD_UNRESOLVED_AAPL_BUY, mode="")
        records = [ambiguous_mode_buy]
        with pytest.raises(MulticurrencyTradeHistoryError):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_for_live_labeled_mode(self):
        # If a row were ever labeled IBKR_LIVE (not currently possible via
        # brokers/manager.py, but defended here regardless), it must never
        # be treated as a forgivable Paper fill.
        live_labeled_buy = dict(_OLD_UNRESOLVED_AAPL_BUY, mode="IBKR_LIVE")
        records = [live_labeled_buy]
        with pytest.raises(MulticurrencyTradeHistoryError):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_when_a_second_defect_coexists(self):
        # A second, unrelated BUY on the SAME never-sold ticker with its own
        # non-FX defect (bad share count) must keep the whole calculation
        # fail-closed: record-level eligibility, not ticker-level.
        bad_shares_same_ticker = _fill(
            ticker="AAPL", side="BUY", shares="not-a-number", price=360.0,
            currency="USD", created_at=f"{_TODAY}T08:00:00+09:00",
            intent="TEST:aapl-bad-shares",
        )
        records = [_OLD_UNRESOLVED_AAPL_BUY, bad_shares_same_ticker, *_today_clean_round_trip()]
        with pytest.raises(MulticurrencyTradeHistoryError, match="whole number"):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_when_two_records_are_each_individually_eligible(
        self,
    ):
        # Codex independent-review requirement: exclusion only applies when
        # EXACTLY ONE record in the whole batch qualifies as an unresolved
        # Paper FX-gap BUY. Two never-sold, Paper-confirmed BUYs each missing
        # their own fx_to_account_rate -- even on two different tickers, each
        # individually matching every condition of
        # _is_unresolved_paper_fx_gap_buy -- must NOT both be excluded. This
        # fix is scoped to the one already-reviewed AAPL gap, not an
        # open-ended class of simultaneous gaps, so the original fail-closed
        # error must stand unchanged.
        second_never_sold_fx_gap_buy = _fill(
            ticker="MSFT", side="BUY", shares=1, price=420.0, currency="USD",
            created_at=f"{_TODAY}T07:00:00+09:00", intent="TEST:msft-fx-gap",
            fx=None,
        )
        records = [
            _OLD_UNRESOLVED_AAPL_BUY,
            second_never_sold_fx_gap_buy,
            *_today_clean_round_trip(),
        ]
        with pytest.raises(MulticurrencyTradeHistoryError, match="fx_to_account_rate"):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_when_excluding_would_hide_a_same_ticker_currency_mismatch(
        self,
    ):
        # Codex independent-review requirement: excluding the single eligible
        # USD gap-BUY must not silently hide that the SAME ticker also has a
        # JPY fill under a different order_intent_id -- a currency
        # inconsistency that calculate_realized_trade_history would
        # otherwise have caught (its "symbol ... changed currency" check),
        # but never actually reaches during a plain run because the USD
        # gap-BUY itself fails first on its own missing FX rate. Removing
        # that USD row must not make the mismatch disappear.
        same_ticker_jpy_fill = _fill(
            ticker="AAPL", side="BUY", shares=1, price=50000.0, currency="JPY",
            created_at=f"{_TODAY}T06:00:00+09:00", intent="TEST:aapl-jpy-other-order",
        )
        records = [_OLD_UNRESOLVED_AAPL_BUY, same_ticker_jpy_fill, *_today_clean_round_trip()]
        with pytest.raises(MulticurrencyTradeHistoryError):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_resilient_trades_still_fails_closed_when_excluded_intent_repeats_on_another_ticker(
        self,
    ):
        # Codex independent-review requirement: calculate_realized_trade_history
        # treats a repeated order_intent_id idempotently -- only the FIRST
        # accounting-eligible record carrying a given intent is processed,
        # any later record sharing that intent is silently skipped,
        # regardless of ticker. If the eligible AAPL gap-BUY is removed, a
        # later SPY BUY that reused the SAME intent id would become the new
        # first occurrence of that intent and would be processed instead --
        # a change in duplicate-order handling this fix must never cause.
        # The exclusion must be rejected and the original FX error must
        # stand, even though SPY itself has no defect of its own.
        same_intent_spy_buy = _fill(
            ticker="SPY", side="BUY", shares=1, price=170.0, currency="JPY",
            created_at=f"{_TODAY}T09:00:00+09:00",
            intent=_OLD_UNRESOLVED_AAPL_BUY["order_intent_id"],
        )
        records = [_OLD_UNRESOLVED_AAPL_BUY, same_intent_spy_buy]
        with pytest.raises(MulticurrencyTradeHistoryError, match="fx_to_account_rate"):
            _realized_trades_resilient(records, account_currency="JPY")

    def test_realized_pnl_for_account_date_ignores_the_unresolved_fx_gap_buy(self):
        records = [_OLD_UNRESOLVED_AAPL_BUY, *_today_clean_round_trip()]
        pnl = _realized_pnl_for_account_date(
            records, target_date=account_today(SETTINGS), settings=SETTINGS
        )
        assert pnl == pytest.approx(500.0)

    def test_realized_pnl_for_account_date_only_counts_the_target_date(self):
        records = [
            _OLD_UNRESOLVED_AAPL_BUY,
            *_today_clean_round_trip(),
            _fill(
                ticker="SPY", side="BUY", shares=1, price=400.0, currency="JPY",
                created_at=f"{_YESTERDAY}T09:00:00+09:00", intent="spy-buy-yesterday",
            ),
            _fill(
                ticker="SPY", side="SELL", shares=1, price=300.0, currency="JPY",
                created_at=f"{_YESTERDAY}T10:00:00+09:00", intent="spy-sell-yesterday",
            ),
        ]
        pnl = _realized_pnl_for_account_date(
            records, target_date=account_today(SETTINGS), settings=SETTINGS
        )
        # Yesterday's -100 loss on SPY must not bleed into today's total.
        assert pnl == pytest.approx(500.0)


def _patched_order_manager(monkeypatch, *, accounting_orders, paper_orders=None):
    monkeypatch.setattr(
        "ai_asset_platform.execution.order_manager.load_accounting_orders",
        lambda: accounting_orders,
    )
    monkeypatch.setattr(
        "ai_asset_platform.execution.order_manager.load_paper_orders",
        lambda: paper_orders if paper_orders is not None else accounting_orders,
    )


class TestSharedRiskGateEndToEndWithUnresolvedLegacyAapl:
    """Exercises the real production wiring
    (build_shared_risk_gate -> load_legacy_risk_snapshot -> the resilient
    realized-trade helpers) with no file I/O, via monkeypatched ledger
    loaders. No order is sent; this is pure in-memory evaluation.
    """

    def test_new_buy_candidate_is_no_longer_blocked_by_unrelated_legacy_aapl(
        self, monkeypatch
    ):
        _patched_order_manager(
            monkeypatch, accounting_orders=[_OLD_UNRESOLVED_AAPL_BUY]
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is True

    def test_today_profit_within_limit_still_allows_buy(self, monkeypatch):
        _patched_order_manager(
            monkeypatch,
            accounting_orders=[_OLD_UNRESOLVED_AAPL_BUY, *_today_clean_round_trip()],
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is True

    def test_loss_just_under_the_10000_limit_still_allows_buy(self, monkeypatch):
        # -9,999 yen: one yen short of the limit -- existing rule must still
        # allow (gate blocks on daily_realized_pnl <= -limit).
        trip = _today_clean_round_trip(buy_price=200.0, sell_price=100.01, shares=100)
        _patched_order_manager(
            monkeypatch, accounting_orders=[_OLD_UNRESOLVED_AAPL_BUY, *trip]
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is True

    def test_loss_exactly_at_the_10000_limit_still_blocks_buy(self, monkeypatch):
        trip = _today_clean_round_trip(buy_price=200.0, sell_price=100.0, shares=100)
        _patched_order_manager(
            monkeypatch, accounting_orders=[_OLD_UNRESOLVED_AAPL_BUY, *trip]
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is False
        assert "損失上限" in result.reason

    def test_loss_just_over_the_10000_limit_still_blocks_buy(self, monkeypatch):
        trip = _today_clean_round_trip(buy_price=200.0, sell_price=99.99, shares=100)
        _patched_order_manager(
            monkeypatch, accounting_orders=[_OLD_UNRESOLVED_AAPL_BUY, *trip]
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is False
        assert "損失上限" in result.reason

    def test_selling_the_legacy_aapl_position_itself_still_blocks_new_buy(
        self, monkeypatch
    ):
        today_aapl_sell = _fill(
            ticker="AAPL", side="SELL", shares=1, price=360.0, currency="USD",
            created_at=f"{_TODAY}T11:00:00+09:00", intent="TEST:aapl-sell-today",
        )
        _patched_order_manager(
            monkeypatch,
            accounting_orders=[_OLD_UNRESOLVED_AAPL_BUY, today_aapl_sell],
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is False
        assert "円換算" in result.reason

    def test_unknown_account_mode_still_blocks_new_buy(self, monkeypatch):
        # Account type not reliably identified as Paper -- must keep failing
        # closed, exactly like before this fix existed.
        ambiguous_mode_buy = dict(_OLD_UNRESOLVED_AAPL_BUY, mode="")
        _patched_order_manager(
            monkeypatch, accounting_orders=[ambiguous_mode_buy]
        )
        gate = build_shared_risk_gate(
            settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
            snapshot_provider=load_legacy_risk_snapshot,
        )
        result = gate(OrderRequest("9432.T", OrderSide.BUY, 100))
        assert result.allowed is False
        assert "円換算" in result.reason


def test_historical_usd_fill_does_not_poison_todays_jpy_loss_gate():
    yesterday = (datetime.now() - timedelta(days=1)).isoformat(timespec="seconds")
    rows = [_record(side="SELL", currency="USD", created_at=yesterday)]
    assert _today_ibkr_realized_pnl_currency_safe(rows) is True


def test_todays_usd_sell_is_currency_unsafe_for_jpy_daily_loss():
    today = datetime.now().isoformat(timespec="seconds")
    rows = [_record(side="SELL", currency="USD", created_at=today)]
    assert _today_ibkr_realized_pnl_currency_safe(rows) is False


def test_todays_usd_buy_alone_does_not_affect_realized_loss_currency():
    today = datetime.now().isoformat(timespec="seconds")
    rows = [_record(side="BUY", currency="USD", created_at=today)]
    assert _today_ibkr_realized_pnl_currency_safe(rows) is True


def test_malformed_ibkr_sell_date_fails_closed():
    rows = [_record(side="SELL", currency="USD", created_at="not-a-date")]
    assert _today_ibkr_realized_pnl_currency_safe(rows) is False


def test_allows_safe_buy():
    gate = build_shared_risk_gate(snapshot_provider=provider(snapshot()))
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is True


def test_emergency_stop_blocks_before_state_read():
    called = False

    def should_not_run(order, settings):
        nonlocal called
        called = True
        return snapshot()

    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, emergency_stop=True),
        snapshot_provider=should_not_run,
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is False
    assert called is False


def test_local_stop_file_blocks_before_state_read(tmp_path):
    # Regression for the 2026-10-16 Phase 5 safety audit: before
    # natural_trading_emergency_stop.py existed, the only stop source here
    # was the PlatformSettings.emergency_stop code-level default, with no
    # way to assert it at runtime without a code change. A file-based latch
    # must block the gate exactly like the settings flag does, including
    # never reaching the snapshot provider.
    called = False

    def should_not_run(order, settings):
        nonlocal called
        called = True
        return snapshot()

    stop_path = tmp_path / "natural_trading_emergency_stop.json"
    request_natural_trading_stop("operator requested stop", stop_path=stop_path)

    gate = build_shared_risk_gate(
        snapshot_provider=should_not_run,
        stop_path=stop_path,
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is False
    assert called is False


def test_no_local_stop_file_does_not_block_safe_order(tmp_path):
    stop_path = tmp_path / "natural_trading_emergency_stop.json"
    gate = build_shared_risk_gate(
        snapshot_provider=provider(snapshot()),
        stop_path=stop_path,
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is True


def test_paper_disabled_blocks():
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, enable_paper_trading=False),
        snapshot_provider=provider(snapshot()),
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is False


def test_max_order_shares_blocks():
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, max_order_shares=1),
        snapshot_provider=provider(snapshot()),
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 2)).allowed is False


def test_daily_buy_limit_blocks():
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, max_daily_buy_orders=3),
        snapshot_provider=provider(snapshot(daily_buy_orders=3)),
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is False


def test_daily_sell_limit_blocks():
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, max_daily_sell_orders=3),
        snapshot_provider=provider(snapshot(daily_sell_orders=3)),
    )
    assert gate(OrderRequest("SPY", OrderSide.SELL, 1)).allowed is False


def test_daily_loss_limit_blocks_buy_but_not_protective_sell():
    state = snapshot(daily_realized_pnl=-10_000.0)
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
        snapshot_provider=provider(state),
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is False
    assert gate(OrderRequest("SPY", OrderSide.SELL, 1)).allowed is True


def test_unconverted_ibkr_currency_blocks_new_buy_but_not_sell():
    state = snapshot(daily_realized_pnl_currency_safe=False)
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, daily_loss_limit_yen=10_000.0),
        snapshot_provider=provider(state),
    )
    buy = gate(OrderRequest("SPY", OrderSide.BUY, 1))
    sell = gate(OrderRequest("SPY", OrderSide.SELL, 1))
    assert buy.allowed is False
    assert "円換算" in buy.reason
    assert sell.allowed is True


def test_consecutive_loss_limit_blocks_buy_but_not_protective_sell():
    state = snapshot(consecutive_losses=3)
    gate = build_shared_risk_gate(
        settings=replace(SETTINGS, max_consecutive_losses=3),
        snapshot_provider=provider(state),
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is False
    assert gate(OrderRequest("SPY", OrderSide.SELL, 1)).allowed is True


def test_disabled_numeric_limits_do_not_block_safe_order():
    gate = build_shared_risk_gate(
        settings=replace(
            SETTINGS,
            daily_loss_limit_yen=0.0,
            max_consecutive_losses=0,
            max_daily_buy_orders=0,
            max_daily_sell_orders=0,
        ),
        snapshot_provider=provider(
            snapshot(
                daily_buy_orders=999,
                daily_sell_orders=999,
                daily_realized_pnl=-999_999.0,
                consecutive_losses=999,
                daily_realized_pnl_currency_safe=False,
            )
        ),
    )
    assert gate(OrderRequest("SPY", OrderSide.BUY, 1)).allowed is True
    assert gate(OrderRequest("SPY", OrderSide.SELL, 1)).allowed is True


def test_repurchase_cooldown_blocks_buy():
    gate = build_shared_risk_gate(
        snapshot_provider=provider(snapshot(repurchase_cooldown_minutes=12)),
    )
    result = gate(OrderRequest("SPY", OrderSide.BUY, 1))
    assert result.allowed is False
    assert "12" in result.reason


def test_snapshot_failure_fails_closed():
    def broken(order, settings):
        raise OSError("ledger unavailable")

    gate = build_shared_risk_gate(snapshot_provider=broken)
    result = gate(OrderRequest("SPY", OrderSide.BUY, 1))
    assert result.allowed is False
    assert "Risk状態" in result.reason
