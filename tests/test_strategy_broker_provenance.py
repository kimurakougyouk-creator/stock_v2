from __future__ import annotations

from datetime import datetime, timezone
import json
from dataclasses import asdict

import ai_asset_platform.execution.strategy_broker_provenance as provenance_module
from ai_asset_platform.brokers.ibkr_commission_snapshot import (
    IbkrCommissionEvidence,
    IbkrPaperCommissionSnapshot,
)
from ai_asset_platform.brokers.ibkr_completed_order_evidence import (
    IbkrCompletedOrderEvidence,
    IbkrPaperCompletedOrderSnapshot,
)
from ai_asset_platform.brokers.ibkr_execution_snapshot import (
    IbkrExecutionEvidence,
    IbkrPaperExecutionSnapshot,
)
from ai_asset_platform.execution.strategy_broker_provenance import (
    audit_strategy_profitability_evidence_with_broker_provenance,
    capture_broker_provenance_evidence_for_fill,
    collect_and_verify_broker_provenance,
    verify_broker_provenance_for_strategy_fills,
)
from ai_asset_platform.reports.strategy_promotion_policy import (
    StrategyPromotionPolicy,
    evaluate_strategy_promotion,
)
from ai_asset_platform.reports.strategy_profitability_evidence import evidence_record


DEFAULT_EXEC_TIME = "20261016 09:00:00 Asia/Tokyo"
DEFAULT_CREATED_AT = "2026-10-16T09:00:00+09:00"
DEFAULT_INTENT_ID = "signal-runner:9432.T:BUY:100:2026-10-16T09:00:00+09:00"


def _execution(**overrides) -> IbkrExecutionEvidence:
    base = dict(
        exec_id="exec-1",
        order_id=1,
        perm_id=100,
        symbol="9432",
        sec_type="STK",
        currency="JPY",
        exchange="TSEJ",
        side="BUY",
        quantity=100.0,
        price=172.1,
        time=DEFAULT_EXEC_TIME,
        account="DU0000001",
    )
    base.update(overrides)
    return IbkrExecutionEvidence(**base)


def _commission(**overrides) -> IbkrCommissionEvidence:
    base = dict(
        exec_id="exec-1",
        commission=80.0,
        currency="JPY",
        realized_pnl=None,
        yield_value=None,
        yield_redemption_date=None,
    )
    base.update(overrides)
    return IbkrCommissionEvidence(**base)


def _fill(**overrides) -> dict:
    base = dict(
        ticker="9432.T",
        side="BUY",
        shares=100,
        currency="JPY",
        reference_price=172.1,
        created_at=DEFAULT_CREATED_AT,
        order_intent_id=DEFAULT_INTENT_ID,
        broker_exec_fills=[{"exec_id": "exec-1", "shares": 100}],
    )
    base.update(overrides)
    return base


def _execution_snapshot(*rows: IbkrExecutionEvidence, ready: bool = True) -> IbkrPaperExecutionSnapshot:
    return IbkrPaperExecutionSnapshot(
        connected=ready,
        endpoint_port=4002 if ready else None,
        executions=tuple(rows),
        order_sent=False,
        errors=(),
    )


def _commission_snapshot(*rows: IbkrCommissionEvidence, ready: bool = True) -> IbkrPaperCommissionSnapshot:
    return IbkrPaperCommissionSnapshot(
        connected=ready,
        endpoint_port=4002 if ready else None,
        commissions=tuple(rows),
        duplicate_conflicts=(),
        order_sent=False,
        errors=(),
    )


def _completed_order(**overrides) -> IbkrCompletedOrderEvidence:
    base = dict(
        order_id=1,
        perm_id=100,
        symbol="9432",
        sec_type="STK",
        currency="JPY",
        exchange="TSEJ",
        action="BUY",
        quantity=100.0,
        order_type="LMT",
        limit_price=172.1,
        status="Filled",
        completed_time=DEFAULT_EXEC_TIME,
        completed_status="",
        account="DU0000001",
        order_ref=DEFAULT_INTENT_ID,
    )
    base.update(overrides)
    return IbkrCompletedOrderEvidence(**base)


def _completed_order_snapshot(
    *rows: IbkrCompletedOrderEvidence, ready: bool = True
) -> IbkrPaperCompletedOrderSnapshot:
    return IbkrPaperCompletedOrderSnapshot(
        connected=ready,
        endpoint_port=4002 if ready else None,
        orders=tuple(rows),
        order_sent=False,
        errors=(),
    )


def _local_commission_report(*rows: dict) -> dict:
    return {
        "schema_version": 1,
        "paper_only": True,
        "order_sent": False,
        "live_order_sent": False,
        "commissions": list(rows),
    }


def _local_commission(exec_id: str = "exec-1", commission: float = 80.0, currency: str = "JPY") -> dict:
    return {"exec_id": exec_id, "commission": commission, "currency": currency}


def _unused_fx_fetcher(*args):
    raise AssertionError(
        "fx_rate_fetcher must not be called for a same-currency (non-foreign) fill"
    )


def _fixed_fx_fetcher(rate: float | None):
    def _fetch(base_currency, quote_currency, reference_timestamp, end_datetime):
        return rate

    return _fetch


def _verify(
    fills,
    *,
    account_currency="JPY",
    fx_rate_fetcher=_unused_fx_fetcher,
    completed_order_snapshot=None,
    **snapshots,
):
    if completed_order_snapshot is None:
        completed_order_snapshot = _completed_order_snapshot(_completed_order())
    return verify_broker_provenance_for_strategy_fills(
        fills,
        account_currency=account_currency,
        fx_rate_fetcher=fx_rate_fetcher,
        completed_order_snapshot=completed_order_snapshot,
        **snapshots,
    )


def test_matching_broker_evidence_verifies_provenance():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is True
    assert result.blockers == ()
    assert result.verified_fill_count == 1
    assert result.total_fill_count == 1


def test_not_ready_execution_snapshot_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(), ready=False),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert "execution snapshot is not ready" in result.blockers[0]


def test_not_ready_commission_snapshot_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission(), ready=False),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert "commission snapshot is not ready" in result.blockers[0]


def test_missing_exec_id_in_broker_execution_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("was not found in the broker execution snapshot" in b for b in result.blockers)


def test_symbol_mismatch_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(symbol="AAPL")),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("identity does not match the local fill" in b for b in result.blockers)


def test_side_mismatch_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(side="SELL")),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("identity does not match the local fill" in b for b in result.blockers)


def test_quantity_mismatch_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(quantity=50.0)),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("broker quantity does not match the local quantity" in b for b in result.blockers)


def test_missing_commission_evidence_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("missing broker commission evidence" in b for b in result.blockers)


def test_commission_currency_mismatch_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission(currency="USD")),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("commission currency does not match the fill" in b for b in result.blockers)


def test_broker_execution_price_mismatch_fails_closed():
    # Regression for Codex P1 finding on PR #350: a locally-edited
    # reference_price must not silently pass just because exec_id/quantity
    # still line up with the broker execution.
    result = _verify(
        [_fill(reference_price=999.0)],
        execution_snapshot=_execution_snapshot(_execution(price=172.1)),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any(
        "weighted average execution price does not match the local reference_price" in b
        for b in result.blockers
    )


def test_broker_commission_amount_mismatch_fails_closed():
    # Regression for Codex P1 finding on PR #350: a locally-edited commission
    # amount (same exec_id/currency) must not silently pass.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission(commission=80.0)),
        local_commission_report=_local_commission_report(
            _local_commission(commission=5.0)
        ),
    )
    assert result.verified is False
    assert any(
        "broker commission amount does not match the local commission ledger" in b
        for b in result.blockers
    )


def test_missing_local_commission_entry_for_exec_id_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(),
    )
    assert result.verified is False
    assert any(
        "no local commission ledger entry to cross-check" in b for b in result.blockers
    )


def test_missing_local_commission_report_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=None,
    )
    assert result.verified is False
    assert any("local commission ledger is unreadable" in b for b in result.blockers)


def test_malformed_local_commission_report_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report={"not": "a valid ledger"},
    )
    assert result.verified is False
    assert any("local commission ledger is unreadable" in b for b in result.blockers)


def test_multiple_execution_rows_summing_to_total_shares_verifies():
    fill = _fill(
        shares=100,
        reference_price=172.0,
        broker_exec_fills=[
            {"exec_id": "exec-1", "shares": 60},
            {"exec_id": "exec-2", "shares": 40},
        ],
    )
    result = _verify(
        [fill],
        execution_snapshot=_execution_snapshot(
            _execution(exec_id="exec-1", quantity=60.0, price=172.0),
            _execution(exec_id="exec-2", quantity=40.0, price=172.0),
        ),
        commission_snapshot=_commission_snapshot(
            _commission(exec_id="exec-1", commission=48.0),
            _commission(exec_id="exec-2", commission=32.0),
        ),
        local_commission_report=_local_commission_report(
            _local_commission(exec_id="exec-1", commission=48.0),
            _local_commission(exec_id="exec-2", commission=32.0),
        ),
    )
    assert result.verified is True
    assert result.verified_fill_count == 1


def test_multi_leg_weighted_average_price_must_match_reference_price():
    # 60 shares @ 170.0 + 40 shares @ 175.0 -> weighted avg = 172.0
    fill = _fill(
        shares=100,
        reference_price=172.0,
        broker_exec_fills=[
            {"exec_id": "exec-1", "shares": 60},
            {"exec_id": "exec-2", "shares": 40},
        ],
    )
    result = _verify(
        [fill],
        execution_snapshot=_execution_snapshot(
            _execution(exec_id="exec-1", quantity=60.0, price=170.0),
            _execution(exec_id="exec-2", quantity=40.0, price=175.0),
        ),
        commission_snapshot=_commission_snapshot(
            _commission(exec_id="exec-1", commission=48.0),
            _commission(exec_id="exec-2", commission=32.0),
        ),
        local_commission_report=_local_commission_report(
            _local_commission(exec_id="exec-1", commission=48.0),
            _local_commission(exec_id="exec-2", commission=32.0),
        ),
    )
    assert result.verified is True


def test_partial_execution_rows_not_summing_to_total_shares_fails_closed():
    fill = _fill(
        shares=100,
        broker_exec_fills=[{"exec_id": "exec-1", "shares": 60}],
    )
    result = _verify(
        [fill],
        execution_snapshot=_execution_snapshot(_execution(exec_id="exec-1", quantity=60.0)),
        commission_snapshot=_commission_snapshot(_commission(exec_id="exec-1", commission=48.0)),
        local_commission_report=_local_commission_report(
            _local_commission(exec_id="exec-1", commission=48.0)
        ),
    )
    assert result.verified is False
    assert any("matched broker quantity does not equal" in b for b in result.blockers)


def test_no_fills_supplied_fails_closed():
    result = _verify(
        [],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert result.blockers == ("no natural strategy fills were supplied",)
    assert result.total_fill_count == 0


def test_missing_created_at_fails_closed():
    result = _verify(
        [_fill(created_at=None)],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any(
        "missing a valid timezone-aware created_at" in b for b in result.blockers
    )


def test_naive_created_at_without_timezone_fails_closed():
    result = _verify(
        [_fill(created_at="2026-10-16T09:00:00")],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any(
        "missing a valid timezone-aware created_at" in b for b in result.blockers
    )


def test_local_created_at_far_from_broker_execution_time_fails_closed():
    # Regression for Codex P1 finding on PR #350: a locally-edited created_at
    # must not silently pass even though exec_id/qty/price/commission match.
    result = _verify(
        [_fill(created_at="2026-10-20T09:00:00+09:00")],  # 4 days away
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any(
        "does not match the broker execution time within tolerance" in b
        for b in result.blockers
    )


def test_local_created_at_within_tolerance_of_broker_execution_time_verifies():
    result = _verify(
        [_fill(created_at="2026-10-16T09:02:00+09:00")],  # 120s after exec
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is True


def test_foreign_currency_fill_matching_broker_fx_rate_verifies():
    result = _verify(
        [
            _fill(
                ticker="AAPL",
                currency="USD",
                fx_to_account_rate=150.0,
            )
        ],
        execution_snapshot=_execution_snapshot(_execution(symbol="AAPL", currency="USD")),
        commission_snapshot=_commission_snapshot(_commission(currency="USD")),
        local_commission_report=_local_commission_report(
            _local_commission(currency="USD")
        ),
        account_currency="JPY",
        fx_rate_fetcher=_fixed_fx_fetcher(150.0),
    )
    assert result.verified is True


def test_foreign_currency_fill_fx_rate_mismatch_fails_closed():
    # Regression for Codex P1 finding on PR #350: an edited local
    # fx_to_account_rate must not silently pass.
    result = _verify(
        [
            _fill(
                ticker="AAPL",
                currency="USD",
                fx_to_account_rate=999.0,
            )
        ],
        execution_snapshot=_execution_snapshot(_execution(symbol="AAPL", currency="USD")),
        commission_snapshot=_commission_snapshot(_commission(currency="USD")),
        local_commission_report=_local_commission_report(
            _local_commission(currency="USD")
        ),
        account_currency="JPY",
        fx_rate_fetcher=_fixed_fx_fetcher(150.0),
    )
    assert result.verified is False
    assert any(
        "fx_to_account_rate does not match the independently fetched broker FX rate" in b
        for b in result.blockers
    )


def test_foreign_currency_fill_fx_fetch_uses_normalized_broker_execution_time():
    """Reproduces the real 2026-12-14 AAPL SELL exec time, which IBKR
    returned with no trailing timezone token and a double space between
    date and time. The independent FX re-check must still anchor to it
    correctly and must not hand the broker-facing fetcher the raw,
    broker-rejected string."""
    observed = {}

    def _fetch(base_currency, quote_currency, reference_timestamp, end_datetime):
        observed["end_datetime"] = end_datetime
        observed["reference_timestamp"] = reference_timestamp
        return 161.819

    result = _verify(
        [
            _fill(
                ticker="AAPL",
                currency="USD",
                fx_to_account_rate=161.819,
                created_at="2026-12-14T23:40:59+09:00",
            )
        ],
        execution_snapshot=_execution_snapshot(
            _execution(symbol="AAPL", currency="USD", time="20261214  23:40:58")
        ),
        commission_snapshot=_commission_snapshot(_commission(currency="USD")),
        local_commission_report=_local_commission_report(
            _local_commission(currency="USD")
        ),
        account_currency="JPY",
        fx_rate_fetcher=_fetch,
    )
    assert result.verified is True
    assert observed["end_datetime"] == "20261214 23:40:58 Asia/Tokyo"
    assert observed["reference_timestamp"] == 1797259258.0


def test_foreign_currency_fill_missing_broker_fx_evidence_fails_closed():
    result = _verify(
        [
            _fill(
                ticker="AAPL",
                currency="USD",
                fx_to_account_rate=150.0,
            )
        ],
        execution_snapshot=_execution_snapshot(_execution(symbol="AAPL", currency="USD")),
        commission_snapshot=_commission_snapshot(_commission(currency="USD")),
        local_commission_report=_local_commission_report(
            _local_commission(currency="USD")
        ),
        account_currency="JPY",
        fx_rate_fetcher=_fixed_fx_fetcher(None),
    )
    assert result.verified is False
    assert any(
        "independent broker FX evidence" in b and "unavailable" in b
        for b in result.blockers
    )


def test_same_currency_fill_never_calls_fx_rate_fetcher():
    # account_currency == fill currency (JPY/JPY): the FX check must be
    # skipped entirely. _unused_fx_fetcher raises if ever invoked.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is True


def test_missing_order_intent_id_fails_closed():
    result = _verify(
        [_fill(order_intent_id="")],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
    )
    assert result.verified is False
    assert any("missing order_intent_id" in b for b in result.blockers)


def test_not_ready_completed_order_snapshot_fails_closed_when_execution_has_no_order_ref():
    # Updated behavior (2026-12-16, user-approved): an unready completed-order
    # snapshot no longer blanket-fails every fill up front. It only fails the
    # fills that actually need it -- i.e. whose execution record carries no
    # usable orderRef of its own.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),  # no order_ref
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(_completed_order(), ready=False),
    )
    assert result.verified is False
    assert any(
        "no execution-record orderRef, and the broker completed-order snapshot "
        "is not ready" in b
        for b in result.blockers
    )


def test_execution_record_order_ref_verifies_even_when_completed_order_snapshot_is_not_ready():
    # New behavior: IBKR's execDetails callback already carries orderRef
    # (IbkrExecutionEvidence.order_ref). When it is present and matches the
    # local order_intent_id, the fill is verified without needing the
    # completed-order snapshot to be ready or to contain this order at all.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(order_ref=DEFAULT_INTENT_ID)),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(ready=False),
    )
    assert result.verified is True
    assert result.blockers == ()


def test_execution_record_order_ref_verifies_even_when_completed_order_snapshot_is_empty():
    # Same as above but the completed-order snapshot IS ready, just empty --
    # reproduces the real 2026-12-14 AAPL SELL, where reqCompletedOrders
    # returned zero rows for a genuinely confirmed fill.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(order_ref=DEFAULT_INTENT_ID)),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(),
    )
    assert result.verified is True
    assert result.blockers == ()


def test_execution_record_order_ref_mismatch_fails_closed_even_without_completed_order():
    # Case A failure mode: execDetails DID return an orderRef, but it does
    # not match the local order_intent_id -- must fail closed exactly like
    # the completed-order-sourced mismatch, never silently ignored.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(
            _execution(order_ref="some-unrelated-manual-proof-trade")
        ),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(),
    )
    assert result.verified is False
    assert any(
        "execution-record orderRef does not match the local order_intent_id" in b
        for b in result.blockers
    )


def test_execution_order_ref_conflicting_with_completed_order_fails_closed():
    # Both independent sources are present but disagree with each other --
    # this must fail closed as an explicit conflict, never resolved by
    # silently preferring one source over the other.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(order_ref=DEFAULT_INTENT_ID)),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(
            _completed_order(order_ref="different-intent-from-completed-order")
        ),
    )
    assert result.verified is False
    assert any(
        "completed-order orderRef conflicts with the execution-record orderRef" in b
        for b in result.blockers
    )


def test_execution_order_ref_agreeing_with_completed_order_verifies():
    # Both independent sources present and agreeing: still verifies, and the
    # agreement is itself a stronger proof (not merely tolerated).
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution(order_ref=DEFAULT_INTENT_ID)),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(
            _completed_order(order_ref=DEFAULT_INTENT_ID)
        ),
    )
    assert result.verified is True


def test_both_order_ref_sources_missing_fails_closed():
    # Both sources missing: no execution-record orderRef, and the
    # completed-order snapshot (ready, but empty) has nothing for this
    # perm_id either. Must fail closed as missing evidence.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),  # no order_ref
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(),  # empty
    )
    assert result.verified is False
    assert any(
        "no execution-record orderRef and no matching broker completed-order "
        "evidence" in b
        for b in result.blockers
    )


def test_missing_completed_order_evidence_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(),
    )
    assert result.verified is False
    assert any(
        "no matching broker completed-order evidence" in b for b in result.blockers
    )


def test_order_ref_mismatch_fails_closed():
    # Regression for Codex P1 finding on PR #350: an unrelated real Paper
    # trade relabeled locally with a signal-runner: intent must not pass
    # just because its other fields happen to match the broker snapshot.
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(
            _completed_order(order_ref="some-unrelated-manual-proof-trade")
        ),
    )
    assert result.verified is False
    assert any(
        "orderRef does not match the local order_intent_id" in b
        for b in result.blockers
    )


def test_order_ref_empty_fails_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(
            _completed_order(order_ref="")
        ),
    )
    assert result.verified is False
    assert any(
        "orderRef does not match the local order_intent_id" in b
        for b in result.blockers
    )


def test_order_ref_matching_local_intent_verifies():
    result = _verify(
        [_fill(order_intent_id="signal-runner:9432.T:BUY:100:bar-key-x")],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(
            _completed_order(order_ref="signal-runner:9432.T:BUY:100:bar-key-x")
        ),
    )
    assert result.verified is True


def test_multi_leg_fill_matches_the_same_order_ref_for_both_executions():
    fill = _fill(
        shares=100,
        reference_price=172.0,
        broker_exec_fills=[
            {"exec_id": "exec-1", "shares": 60},
            {"exec_id": "exec-2", "shares": 40},
        ],
    )
    result = _verify(
        [fill],
        execution_snapshot=_execution_snapshot(
            _execution(exec_id="exec-1", quantity=60.0, price=172.0),
            _execution(exec_id="exec-2", quantity=40.0, price=172.0),
        ),
        commission_snapshot=_commission_snapshot(
            _commission(exec_id="exec-1", commission=48.0),
            _commission(exec_id="exec-2", commission=32.0),
        ),
        local_commission_report=_local_commission_report(
            _local_commission(exec_id="exec-1", commission=48.0),
            _local_commission(exec_id="exec-2", commission=32.0),
        ),
        completed_order_snapshot=_completed_order_snapshot(_completed_order()),
    )
    assert result.verified is True


def test_conflicting_completed_order_rows_for_same_perm_id_fail_closed():
    result = _verify(
        [_fill()],
        execution_snapshot=_execution_snapshot(_execution()),
        commission_snapshot=_commission_snapshot(_commission()),
        local_commission_report=_local_commission_report(_local_commission()),
        completed_order_snapshot=_completed_order_snapshot(
            _completed_order(order_ref=DEFAULT_INTENT_ID),
            _completed_order(order_ref="different-intent"),
        ),
    )
    assert result.verified is False
    assert any(
        "conflicting broker completed-order rows" in b for b in result.blockers
    )


def test_module_contains_no_order_transport():
    from pathlib import Path

    source = Path(
        "src/ai_asset_platform/execution/strategy_broker_provenance.py"
    ).read_text(encoding="utf-8")
    forbidden = (
        ".placeOrder(",
        ".cancelOrder(",
        "LIVE_GATEWAY_PORT",
        "LIVE_TWS_PORT",
        "allow_live_trading=True",
    )
    for token in forbidden:
        assert token not in source


def test_augment_snapshot_restores_missing_exec_id_from_captured_store(tmp_path):
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    commission_row = _commission()
    completed_row = _completed_order()
    payload = {
        "exec_id": "exec-1",
        "captured_at": "2026-11-27T14:45:00+00:00",
        "order_intent_id": DEFAULT_INTENT_ID,
        "execution": asdict(execution_row),
        "commission": asdict(commission_row),
        "completed_order": asdict(completed_row),
    }
    captured_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    merged_execution, merged_commission, merged_completed = (
        provenance_module._augment_snapshot_with_captured_evidence(
            _execution_snapshot(),
            _commission_snapshot(),
            _completed_order_snapshot(),
            needed_exec_ids={"exec-1"},
            captured_evidence_path=captured_path,
        )
    )
    assert merged_execution.executions == (execution_row,)
    assert merged_commission.commissions == (commission_row,)
    assert merged_completed.orders == (completed_row,)


def test_augment_snapshot_never_overrides_a_live_row(tmp_path):
    captured_path = tmp_path / "captured.jsonl"
    stale_execution = _execution(price=1.0)
    payload = {"exec_id": "exec-1", "execution": asdict(stale_execution)}
    captured_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    live_execution = _execution(price=172.1)

    merged_execution, _, _ = provenance_module._augment_snapshot_with_captured_evidence(
        _execution_snapshot(live_execution),
        _commission_snapshot(),
        _completed_order_snapshot(),
        needed_exec_ids={"exec-1"},
        captured_evidence_path=captured_path,
    )
    assert merged_execution.executions == (live_execution,)


def test_augment_snapshot_leaves_not_connected_snapshot_fail_closed(tmp_path):
    captured_path = tmp_path / "captured.jsonl"
    payload = {"exec_id": "exec-1", "execution": asdict(_execution())}
    captured_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    not_ready_snapshot = _execution_snapshot(ready=False)
    merged_execution, _, _ = provenance_module._augment_snapshot_with_captured_evidence(
        not_ready_snapshot,
        _commission_snapshot(),
        _completed_order_snapshot(),
        needed_exec_ids={"exec-1"},
        captured_evidence_path=captured_path,
    )
    # A captured row may be appended to the executions tuple, but the
    # snapshot's own connected/ready state is never touched -- verification
    # still fails closed on "not ready", exactly as before this change.
    assert merged_execution.connected is False
    assert merged_execution.ready is False


def test_capture_persists_rows_as_they_arrive_across_retries(tmp_path, monkeypatch):
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    commission_row = _commission()
    completed_row = _completed_order()
    attempts = {"count": 0}
    sleeps: list[float] = []

    def fake_execution(timeout):
        attempts["count"] += 1
        return _execution_snapshot(execution_row)

    def fake_commission(timeout):
        if attempts["count"] >= 2:
            return _commission_snapshot(commission_row)
        return _commission_snapshot()

    def fake_completed_orders(timeout):
        if attempts["count"] >= 3:
            return _completed_order_snapshot(completed_row)
        return _completed_order_snapshot()

    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_execution_snapshot", fake_execution)
    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_commission_snapshot", fake_commission)
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders", fake_completed_orders
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=5,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=sleeps.append,
    )

    assert result.verified is True
    assert attempts["count"] == 3
    # Each attempt that observed new evidence persists immediately (Codex P2
    # fix on PR #381): attempt 1 (execution only), attempt 2 (+ commission),
    # attempt 3 (+ completed order) each append a row, so evidence already
    # observed is durable even if a later attempt never ran.
    saved = captured_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(saved) == 3
    saved_row = json.loads(saved[-1])
    assert saved_row["exec_id"] == "exec-1"
    assert saved_row["commission"] is not None
    assert saved_row["completed_order"] is not None
    assert sleeps == [0.0, 0.0]


def test_capture_persists_partial_evidence_without_fabricating_when_commission_never_arrives(
    tmp_path, monkeypatch
):
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot", lambda timeout: _commission_snapshot()
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=3,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is False
    saved = captured_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(saved) == 1
    saved_row = json.loads(saved[0])
    assert saved_row["execution"] is not None
    assert saved_row["commission"] is None
    assert saved_row["completed_order"] is None


def test_capture_returns_blocked_without_persisting_when_execution_never_arrives(
    tmp_path, monkeypatch
):
    captured_path = tmp_path / "captured.jsonl"
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot", lambda timeout: _execution_snapshot()
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot", lambda timeout: _commission_snapshot()
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is False
    assert not captured_path.exists()


def test_capture_treats_fully_captured_exec_id_as_complete_without_duplicating(tmp_path, monkeypatch):
    captured_path = tmp_path / "captured.jsonl"
    existing_payload = {
        "exec_id": "exec-1",
        "execution": asdict(_execution()),
        "commission": asdict(_commission()),
        "completed_order": asdict(_completed_order()),
    }
    captured_path.write_text(json.dumps(existing_payload) + "\n", encoding="utf-8")

    calls = {"count": 0}

    def fake_execution(timeout):
        calls["count"] += 1
        return _execution_snapshot(_execution())

    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_execution_snapshot", fake_execution)
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot", lambda timeout: _commission_snapshot()
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=4,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    # Already captured -> treated as complete immediately (no further sleeps
    # needed), and the store is never rewritten/duplicated.
    assert calls["count"] == 1
    saved = captured_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(saved) == 1
    assert result.verified is True


def test_collect_and_verify_falls_back_to_captured_evidence_when_live_snapshot_is_empty(
    tmp_path, monkeypatch
):
    captured_path = tmp_path / "captured.jsonl"
    payload = {
        "exec_id": "exec-1",
        "execution": asdict(_execution()),
        "commission": asdict(_commission()),
        "completed_order": asdict(_completed_order()),
    }
    captured_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot", lambda timeout: _execution_snapshot()
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot", lambda timeout: _commission_snapshot()
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    result = collect_and_verify_broker_provenance(
        [_fill()],
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        captured_evidence_path=captured_path,
    )
    assert result.verified is True


def test_collect_and_verify_stays_blocked_when_nothing_was_ever_captured(tmp_path, monkeypatch):
    captured_path = tmp_path / "captured.jsonl"  # never written to

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot", lambda timeout: _execution_snapshot()
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot", lambda timeout: _commission_snapshot()
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    result = collect_and_verify_broker_provenance(
        [_fill()],
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        captured_evidence_path=captured_path,
    )
    assert result.verified is False


def test_capture_rejects_conflicted_commission_and_stays_blocked(tmp_path, monkeypatch):
    # Codex P1 finding on PR #381: a commission collector that reports a
    # duplicate-conflict for this exec_id has already failed closed
    # (snapshot.ready is False) even though .commissions still carries one
    # retained row. Capturing that row anyway would let a later Gateway
    # restart's fallback restore it into a fresh, ready-looking snapshot and
    # pass verification despite the original conflict.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    conflicted_commission_snapshot = IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_commission(),),
        duplicate_conflicts=("conflicting commission reports for exec_id=exec-1",),
        order_sent=False,
        errors=(),
    )

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_commission_snapshot",
        lambda timeout: conflicted_commission_snapshot,
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(_completed_order()),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is False
    saved = captured_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(saved) == 1
    saved_row = json.loads(saved[0])
    assert saved_row["execution"] is not None
    assert saved_row["commission"] is None


def test_capture_retroactively_clears_commission_accepted_before_conflict_detected(
    tmp_path, monkeypatch
):
    # Codex re-flagged P1 on PR #381 commit 61c1c1b: a commission accepted on
    # an earlier attempt (before any conflict was visible) must not survive
    # unexamined once a later attempt's snapshot reports a conflict for the
    # same exec_id -- rejection must be enforced on every attempt, not only
    # the first time the row is seen.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    attempts = {"count": 0}

    def fake_commission(timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return _commission_snapshot(_commission())
        return IbkrPaperCommissionSnapshot(
            connected=True,
            endpoint_port=4002,
            commissions=(_commission(),),
            duplicate_conflicts=("conflicting commission reports for exec_id=exec-1",),
            order_sent=False,
            errors=(),
        )

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_commission_snapshot", fake_commission)
    monkeypatch.setattr(
        # Completed order never arrives, so the retry loop keeps running
        # (rather than stopping as soon as commission+execution look
        # complete) and reaches the attempt where the conflict appears.
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is False
    saved_rows = [
        json.loads(line)
        for line in captured_path.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert saved_rows[-1]["commission"] is None


def test_capture_rejects_conflicting_completed_order_rows_for_the_same_perm_id(
    tmp_path, monkeypatch
):
    # Codex P1 finding on PR #381 commit 61c1c1b: two different completed-order
    # rows sharing one perm_id must never be captured -- picking either one
    # (as a plain dict keyed by perm_id would) could persist evidence the
    # live verifier would otherwise reject as conflicting.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    commission_row = _commission()
    conflicting_snapshot = _completed_order_snapshot(
        _completed_order(order_ref=DEFAULT_INTENT_ID),
        _completed_order(order_ref="different-intent"),
    )

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(commission_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders", lambda timeout: conflicting_snapshot
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is False
    saved_rows = [
        json.loads(line)
        for line in captured_path.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert saved_rows[-1]["completed_order"] is None


def test_capture_persists_a_changed_commission_value_not_just_its_presence(
    tmp_path, monkeypatch
):
    # Codex P2 finding on PR #381 commit dd693f4: the persisted signature
    # must compare actual evidence values, not merely which fields are
    # populated -- observing a corrected commission value (e.g. 80.0 then
    # 81.0) on a later attempt must still be written to disk, not silently
    # dropped because "commission" was already non-None on an earlier write.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    attempts = {"count": 0}

    def fake_commission(timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return _commission_snapshot(_commission(commission=80.0))
        return _commission_snapshot(_commission(commission=81.0))

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_commission_snapshot", fake_commission)
    monkeypatch.setattr(
        # Completed order never arrives, forcing both attempts to run.
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    saved_rows = [
        json.loads(line)
        for line in captured_path.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert len(saved_rows) == 2
    assert saved_rows[0]["commission"]["commission"] == 80.0
    assert saved_rows[1]["commission"]["commission"] == 81.0


def test_capture_syncs_the_final_corrected_commission_value_to_the_ledger_not_the_preliminary_one(
    tmp_path, monkeypatch
):
    # Self-review finding before requesting Codex review on PR #386: if the
    # ledger sync ran per-attempt (like the captured_evidence_path append
    # above), the preliminary 80.0 would be written to the ledger first,
    # then the corrected 81.0 would collide with it under
    # persist_commission_ledger's own fail-closed same-exec_id conflict
    # check -- permanently discarding the correction and leaving net PnL
    # silently wrong, not merely incomplete. The ledger sync must use only
    # the FINAL value observed once this call's retries are done.
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"
    execution_row = _execution()
    attempts = {"count": 0}

    def fake_commission(timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            return _commission_snapshot(_commission(commission=80.0))
        return _commission_snapshot(_commission(commission=81.0))

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_commission_snapshot", fake_commission)
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=ledger_path,
        sleep_fn=lambda _seconds: None,
    )

    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["commission_count"] == 1
    assert ledger["commissions"][0]["commission"] == 81.0


def test_capture_never_raises_when_the_ledger_lock_is_held_by_another_writer(
    tmp_path, monkeypatch
):
    # The ledger lock (added to prevent the manual
    # ibkr_commission_evidence_once.sh path and this automatic path from
    # racing each other) can time out under sustained contention. That
    # TimeoutError must be absorbed here exactly like a genuine ledger
    # conflict -- never propagated, never discarded the already-persisted
    # captured-evidence row, never blocking order confirmation.
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"
    lock_path = ledger_path.parent / f"{ledger_path.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    import os

    import ai_asset_platform.brokers.ibkr_commission_snapshot as commission_snapshot_module

    # A genuinely separate file descriptor, OS-locked, simulating another
    # live writer -- not merely a sentinel file's existence, which the
    # real persist_commission_ledger no longer checks (Codex finding on
    # PR #386 round 3: a time-based staleness override on a sentinel file
    # let a second writer preempt a still-alive holder).
    other_descriptor = os.open(str(lock_path), os.O_RDWR | os.O_CREAT)
    assert commission_snapshot_module._lock_commission_ledger_nonblocking(
        other_descriptor
    )

    execution_row = _execution()
    commission_row = _commission()

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(commission_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(_completed_order()),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=1,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=ledger_path,
        sleep_fn=lambda _seconds: None,
    )

    # Codex finding on PR #386 (round 2): the ledger genuinely was NOT
    # written (the lock was held the whole time), so this fill's
    # accounting evidence must come back unconfirmed -- not verified=True
    # from the caller's stale local_commission_report parameter, which is
    # exactly the false-pass-on-old-information this fix exists to close.
    assert result.verified is False
    assert any(
        "local commission ledger is unreadable" in blocker
        for blocker in result.blockers
    )
    # The lock was never ours to release, and the ledger was never written.
    assert lock_path.exists()
    assert not ledger_path.exists()
    saved = [
        json.loads(line)
        for line in captured_path.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert saved[-1]["commission"] is not None

    commission_snapshot_module._unlock_commission_ledger(other_descriptor)
    os.close(other_descriptor)


def test_capture_persists_execution_row_even_if_a_later_attempt_raises(tmp_path, monkeypatch):
    # Codex P2 finding on PR #381: evidence already observed must be durable
    # before the next, potentially-failing collector call -- not held only in
    # memory until the whole retry loop finishes.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    attempts = {"count": 0}

    def fake_execution(timeout):
        attempts["count"] += 1
        return _execution_snapshot(execution_row)

    def fake_commission(timeout):
        if attempts["count"] >= 2:
            raise RuntimeError("simulated commission collector crash")
        return _commission_snapshot()

    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_execution_snapshot", fake_execution)
    monkeypatch.setattr(provenance_module, "preview_ibkr_paper_commission_snapshot", fake_commission)
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    try:
        capture_broker_provenance_evidence_for_fill(
            _fill(),
            local_commission_report=_local_commission_report(_local_commission()),
            account_currency="JPY",
            max_attempts=3,
            retry_interval_seconds=0.0,
            captured_evidence_path=captured_path,
            commission_ledger_path=tmp_path / "commission_ledger.json",
            sleep_fn=lambda _seconds: None,
        )
        raise AssertionError("expected the simulated crash to propagate")
    except RuntimeError:
        pass

    saved = captured_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(saved) == 1
    saved_row = json.loads(saved[0])
    assert saved_row["execution"] is not None
    assert saved_row["commission"] is None


def test_capture_completes_a_previously_partial_capture_when_commission_arrives_later(
    tmp_path, monkeypatch
):
    # Codex P3 finding on PR #381: an exec_id that was partially captured by
    # an earlier call (execution only) must still be completed by a later
    # call once the missing row becomes available -- not skipped forever
    # just because some row for it already exists on disk.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    commission_row = _commission()
    completed_row = _completed_order()
    partial_payload = {
        "exec_id": "exec-1",
        "execution": asdict(execution_row),
        "commission": None,
        "completed_order": None,
    }
    captured_path.write_text(json.dumps(partial_payload) + "\n", encoding="utf-8")

    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(commission_row),
    )
    monkeypatch.setattr(
        provenance_module,
        "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(completed_row),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=2,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=tmp_path / "commission_ledger.json",
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is True
    saved = captured_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(saved) == 2
    final_row = json.loads(saved[-1])
    assert final_row["commission"] is not None
    assert final_row["completed_order"] is not None


def test_augment_snapshot_restores_missing_completed_order_when_execution_and_commission_are_live(
    tmp_path,
):
    # Codex P4 finding on PR #381: a completed order that only the durable
    # store still has must be restored even when the live execution and
    # commission snapshots both already carry this exec_id -- the original
    # early-return only checked missing_executions/missing_commissions and
    # never looked at completed orders at all.
    captured_path = tmp_path / "captured.jsonl"
    execution_row = _execution()
    commission_row = _commission()
    completed_row = _completed_order()
    payload = {
        "exec_id": "exec-1",
        "execution": asdict(execution_row),
        "commission": asdict(commission_row),
        "completed_order": asdict(completed_row),
    }
    captured_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    merged_execution, merged_commission, merged_completed = (
        provenance_module._augment_snapshot_with_captured_evidence(
            _execution_snapshot(execution_row),
            _commission_snapshot(commission_row),
            _completed_order_snapshot(),  # live completed-order snapshot is empty
            needed_exec_ids={"exec-1"},
            captured_evidence_path=captured_path,
        )
    )
    assert merged_execution.executions == (execution_row,)
    assert merged_commission.commissions == (commission_row,)
    assert merged_completed.orders == (completed_row,)


# --- Commission ledger auto-sync (fix: commission-ledger-auto-sync) --------
#
# Before this fix, a newly captured commission row only landed in
# captured_evidence_path (used by provenance verification); the separate
# accounting ledger that strategy_profitability_evidence reads for
# net-of-fee PnL stayed empty unless someone manually ran the one-shot
# ibkr_commission_snapshot CLI before IBKR's own commission report aged
# out -- exactly the same failure mode as the 2026-11-27 AAPL FX gap, for
# a different field. These tests cover the fix.


def test_capture_persists_a_new_commission_row_into_the_accounting_ledger(
    tmp_path, monkeypatch
):
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"
    execution_row = _execution()
    commission_row = _commission()

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(commission_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(_completed_order()),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=1,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=ledger_path,
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is True
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["commission_count"] == 1
    assert ledger["commissions"][0]["exec_id"] == commission_row.exec_id
    assert ledger["commissions"][0]["commission"] == commission_row.commission
    assert ledger["order_sent"] is False
    assert ledger["live_order_sent"] is False


def test_capture_verifies_against_the_freshly_written_ledger_not_a_stale_local_report(
    tmp_path, monkeypatch
):
    # Codex finding on PR #386: local_commission_report, as the real
    # caller (ibkr_signal_runtime._best_effort_capture_broker_provenance_evidence)
    # supplies it, is loaded from commission_ledger_path BEFORE this call
    # even starts -- i.e. before this call's own ledger write below has
    # happened. Verifying against that stale copy would make even a
    # perfectly successful ledger sync look unverified, because the
    # pre-write snapshot still has no entry for this exec_id at all. This
    # reproduces exactly that: the caller passes an empty local
    # commission report (as if it had been loaded moments before this
    # exec_id's row existed anywhere), and the fill must still verify as
    # True because the ledger is re-read fresh after a successful write.
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"
    execution_row = _execution()
    commission_row = _commission()

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(commission_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(_completed_order()),
    )

    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(),  # empty: no rows yet
        account_currency="JPY",
        max_attempts=1,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=ledger_path,
        sleep_fn=lambda _seconds: None,
    )

    assert result.verified is True, result.blockers


def test_capture_never_raises_when_ledger_already_has_a_conflicting_row(
    tmp_path, monkeypatch
):
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"
    ledger_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "paper_only": True,
                "commission_count": 1,
                "commissions": [
                    {
                        "exec_id": "exec-1",
                        "commission": 999.0,
                        "currency": "JPY",
                        "realized_pnl": None,
                        "yield_value": None,
                        "yield_redemption_date": None,
                    }
                ],
                "order_sent": False,
                "live_order_sent": False,
            }
        ),
        encoding="utf-8",
    )
    before = ledger_path.read_text(encoding="utf-8")

    execution_row = _execution()
    commission_row = _commission()  # exec_id="exec-1", a different commission value

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(execution_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(commission_row),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(_completed_order()),
    )

    # Must never raise -- a conflicting ledger value is a best-effort
    # ledger-merge failure, not a capture failure, and must not propagate.
    result = capture_broker_provenance_evidence_for_fill(
        _fill(),
        local_commission_report=_local_commission_report(_local_commission()),
        account_currency="JPY",
        max_attempts=1,
        retry_interval_seconds=0.0,
        captured_evidence_path=captured_path,
        commission_ledger_path=ledger_path,
        sleep_fn=lambda _seconds: None,
    )

    # Codex finding on PR #386: this fill's accounting evidence must come
    # back as genuinely UNCONFIRMED, not falsely "verified" -- the ledger
    # really does still disagree with the broker (999.0 vs the broker's
    # 80.0) after the merge correctly refused to overwrite it, and
    # verification now re-reads that real, current ledger state instead
    # of trusting a stale local_commission_report passed in before this
    # call started.
    assert result.verified is False
    assert any(
        "broker commission amount does not match the local commission ledger" in blocker
        for blocker in result.blockers
    )
    # The conflicting ledger row must survive untouched, not be clobbered.
    assert ledger_path.read_text(encoding="utf-8") == before
    # The captured-evidence row (a separate, independent store) must still
    # have been persisted even though the ledger merge failed.
    saved = [
        json.loads(line)
        for line in captured_path.read_text(encoding="utf-8").strip().splitlines()
    ]
    assert saved[-1]["commission"] is not None


def test_capture_merges_a_second_fills_commission_without_losing_the_first(
    tmp_path, monkeypatch
):
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"

    def _run(fill, execution_row, commission_row):
        monkeypatch.setattr(
            provenance_module, "preview_ibkr_paper_execution_snapshot",
            lambda timeout: _execution_snapshot(execution_row),
        )
        monkeypatch.setattr(
            provenance_module, "preview_ibkr_paper_commission_snapshot",
            lambda timeout: _commission_snapshot(commission_row),
        )
        monkeypatch.setattr(
            provenance_module, "preview_ibkr_paper_completed_orders",
            lambda timeout: _completed_order_snapshot(_completed_order()),
        )
        return capture_broker_provenance_evidence_for_fill(
            fill,
            local_commission_report=_local_commission_report(_local_commission()),
            account_currency="JPY",
            max_attempts=1,
            retry_interval_seconds=0.0,
            captured_evidence_path=captured_path,
            commission_ledger_path=ledger_path,
            sleep_fn=lambda _seconds: None,
        )

    first_execution = _execution(exec_id="exec-1")
    first_commission = _commission(exec_id="exec-1")
    _run(_fill(broker_exec_fills=[{"exec_id": "exec-1", "shares": 1.0}]), first_execution, first_commission)

    second_execution = _execution(exec_id="exec-2")
    second_commission = _commission(exec_id="exec-2", commission=55.0)
    _run(_fill(broker_exec_fills=[{"exec_id": "exec-2", "shares": 1.0}]), second_execution, second_commission)

    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["commission_count"] == 2
    exec_ids = {row["exec_id"] for row in ledger["commissions"]}
    assert exec_ids == {"exec-1", "exec-2"}


def test_real_verification_chain_matches_scope_but_exclusion_still_blocks_promotion(
    tmp_path, monkeypatch
):
    """Full real chain, no shortcuts: writes real order-log/commission-ledger
    files, monkeypatches only the broker network boundary (snapshot preview
    functions + historical FX fetcher) so the ACTUAL
    verify_broker_provenance_for_strategy_fills matching logic runs, then
    calls the real audit_strategy_profitability_evidence_with_broker_provenance
    (what strategy_promotion_policy.py main() uses) and the real
    evaluate_strategy_promotion. broker_provenance_verified is never hardcoded
    to True anywhere in this test.

    AAPL's local fill is missing fx_to_account_rate, so it independently
    fails BOTH the accounting layer (PR #387's first fix) AND the broker
    provenance layer on its own (a foreign-currency fill must have its local
    FX rate independently matched against broker evidence). Before the
    scope-matching fix, verify_broker_provenance_for_strategy_fills's
    blockers list was shared across all fills, so AAPL's one provenance
    failure would have forced broker_provenance_verified=False for 9432.T's
    fully verifiable trades too. audit_strategy_profitability_evidence_with_broker_provenance
    now excludes the same ticker(s) build_strategy_profitability_evidence
    itself excludes before requesting provenance, so the verification
    target matches the evaluation target, and 9432.T's own evidence is
    genuinely, correctly verified (provenance.verified is True, computed for
    real, not hardcoded).

    That correct, matching verification is NOT, by itself, enough to reach
    PROMOTION_POLICY_PASS: evaluate_strategy_promotion separately refuses to
    pass while accounting_excluded_fill_count is non-zero anywhere, because
    excluding AAPL from the report is how the report stays honest about a
    real unresolved problem -- it is not how that problem gets resolved.
    """
    strategy_source_sha = "b" * 40
    strategy_parameters_sha = "2" * 64

    aapl_fill = _fill(
        ticker="AAPL",
        side="BUY",
        shares=1,
        currency="USD",
        reference_price=100.0,
        created_at="2026-09-01T10:00:00+09:00",
        order_intent_id="signal-runner:AAPL:BUY:1:2026-09-01T10:00:00+09:00",
        broker_exec_fills=[{"exec_id": "aapl-buy-1", "shares": 1.0}],
        mode="IBKR_PAPER",
        status="FILLED",
    )
    aapl_fill["strategy_source_sha"] = strategy_source_sha
    aapl_fill["strategy_parameters_sha"] = strategy_parameters_sha
    # Deliberately no fx_to_account_rate: the real, currently-unresolved gap.

    buy_fill = _fill(
        order_intent_id="signal-runner:9432.T:BUY:100:2026-09-02T10:00:00+09:00",
        created_at="2026-09-02T10:00:00+09:00",
        broker_exec_fills=[{"exec_id": "ntt-buy-1", "shares": 100.0}],
        broker_exec_ids=["ntt-buy-1"],
        mode="IBKR_PAPER",
        status="FILLED",
    )
    buy_fill["strategy_source_sha"] = strategy_source_sha
    buy_fill["strategy_parameters_sha"] = strategy_parameters_sha
    sell_fill = _fill(
        side="SELL",
        reference_price=180.0,
        order_intent_id="signal-runner:9432.T:SELL:100:2026-09-03T10:00:00+09:00",
        created_at="2026-09-03T10:00:00+09:00",
        broker_exec_fills=[{"exec_id": "ntt-sell-1", "shares": 100.0}],
        broker_exec_ids=["ntt-sell-1"],
        mode="IBKR_PAPER",
        status="FILLED",
    )
    sell_fill["strategy_source_sha"] = strategy_source_sha
    sell_fill["strategy_parameters_sha"] = strategy_parameters_sha

    order_log_path = tmp_path / "paper_orders.jsonl"
    order_log_path.write_text(
        "\n".join(
            json.dumps(row) for row in (aapl_fill, buy_fill, sell_fill)
        )
        + "\n",
        encoding="utf-8",
    )

    local_commission_report = _local_commission_report(
        _local_commission("aapl-buy-1", 5.0, "USD"),
        _local_commission("ntt-buy-1", 5.0, "JPY"),
        _local_commission("ntt-sell-1", 5.0, "JPY"),
    )
    commission_report_path = tmp_path / "commission_ledger.json"
    commission_report_path.write_text(
        json.dumps(local_commission_report), encoding="utf-8"
    )

    execution_snapshot = _execution_snapshot(
        _execution(
            exec_id="aapl-buy-1",
            order_id=10,
            perm_id=900,
            symbol="AAPL",
            currency="USD",
            side="BUY",
            quantity=1.0,
            price=100.0,
            time="20260901 10:00:00 Asia/Tokyo",
        ),
        _execution(
            exec_id="ntt-buy-1",
            order_id=11,
            perm_id=901,
            side="BUY",
            quantity=100.0,
            price=172.1,
            time="20260902 10:00:00 Asia/Tokyo",
        ),
        _execution(
            exec_id="ntt-sell-1",
            order_id=12,
            perm_id=902,
            side="SELL",
            quantity=100.0,
            price=180.0,
            time="20260903 10:00:00 Asia/Tokyo",
        ),
    )
    commission_snapshot = _commission_snapshot(
        _commission(exec_id="aapl-buy-1", commission=5.0, currency="USD"),
        _commission(exec_id="ntt-buy-1", commission=5.0, currency="JPY"),
        _commission(exec_id="ntt-sell-1", commission=5.0, currency="JPY"),
    )
    completed_order_snapshot = _completed_order_snapshot(
        _completed_order(
            order_id=10,
            perm_id=900,
            symbol="AAPL",
            currency="USD",
            action="BUY",
            quantity=1.0,
            limit_price=100.0,
            completed_time="20260901 10:00:00 Asia/Tokyo",
            order_ref="signal-runner:AAPL:BUY:1:2026-09-01T10:00:00+09:00",
        ),
        _completed_order(
            order_id=11,
            perm_id=901,
            action="BUY",
            quantity=100.0,
            limit_price=172.1,
            completed_time="20260902 10:00:00 Asia/Tokyo",
            order_ref="signal-runner:9432.T:BUY:100:2026-09-02T10:00:00+09:00",
        ),
        _completed_order(
            order_id=12,
            perm_id=902,
            action="SELL",
            quantity=100.0,
            limit_price=180.0,
            completed_time="20260903 10:00:00 Asia/Tokyo",
            order_ref="signal-runner:9432.T:SELL:100:2026-09-03T10:00:00+09:00",
        ),
    )

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        lambda timeout: execution_snapshot,
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: commission_snapshot,
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: completed_order_snapshot,
    )
    monkeypatch.setattr(
        provenance_module, "default_fx_rate_fetcher",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("AAPL must be excluded before any FX lookup is attempted")
        ),
    )

    evidence, provenance = audit_strategy_profitability_evidence_with_broker_provenance(
        order_log_path=order_log_path,
        commission_report_path=commission_report_path,
        account_currency="JPY",
        timeout=5.0,
    )

    assert evidence.accounting_excluded_tickers == ("AAPL",)
    assert evidence.closed_trade_count == 1
    assert provenance is not None
    assert provenance.verified is True, provenance.blockers
    assert provenance.total_fill_count == 2
    assert evidence.broker_provenance_verified is True

    profitability = evidence_record(
        evidence,
        source_sha="a" * 40,
        generated_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
        broker_connection_used=True,
    )
    policy = StrategyPromotionPolicy(
        schema_version=1,
        policy_version="integration-test-v1",
        enabled=True,
        strategy_source_sha=strategy_source_sha,
        strategy_parameters_sha=strategy_parameters_sha,
        minimum_closed_trades=1,
        minimum_net_profit_account_currency=1.0,
        maximum_drawdown_account_currency=1_000_000.0,
        minimum_observation_span_seconds=1,
        maximum_evidence_age_seconds=365 * 24 * 60 * 60,
    )
    decision = evaluate_strategy_promotion(
        profitability,
        policy,
        source_sha="a" * 40,
        now=datetime(2026, 9, 10, 1, 0, tzinfo=timezone.utc),
    )

    # The real verification chain above proves 9432.T's own broker evidence
    # is genuinely verified and matches the evaluation target -- but AAPL's
    # fill remains excluded for unresolvable accounting, and
    # evaluate_strategy_promotion must still refuse PROMOTION_POLICY_PASS
    # while that exclusion exists anywhere, regardless of how clean 9432.T
    # is on its own.
    assert decision.status == "PROMOTION_POLICY_BLOCKED", decision.blockers
    assert decision.promotion_policy_passed is False
    assert any(
        "accounting_excluded_fill_count" in blocker for blocker in decision.blockers
    )
    assert decision.normal_live_strategy_deployment_allowed is False
