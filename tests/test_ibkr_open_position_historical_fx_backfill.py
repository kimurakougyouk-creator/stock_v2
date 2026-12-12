import json
from pathlib import Path

import pytest

from ai_asset_platform.brokers.ibkr_account_snapshot import (
    IbkrBrokerPosition,
    IbkrPaperAccountSnapshot,
)
from ai_asset_platform.brokers.ibkr_execution_snapshot import (
    IbkrExecutionEvidence,
    IbkrPaperExecutionSnapshot,
)
from ai_asset_platform.brokers.ibkr_fx_historical import IbkrHistoricalFxResult
from ai_asset_platform.execution.ibkr_open_position_historical_fx_backfill import (
    HistoricalFxBackfillError,
    backfill_open_position_historical_fx,
)

EXEC_ID = "0000e0d5.6b09300a.01.01"


def _buy(**overrides):
    row = {
        "created_at": "2026-11-27T23:35:30+09:00",
        "mode": "IBKR_PAPER",
        "status": "FILLED",
        "ticker": "AAPL",
        "side": "BUY",
        "shares": 1,
        "reference_price": 357.98,
        "currency": "USD",
        "order_intent_id": "signal-runner:paper-pilot:AAPL:BUY:1:2026-11-27",
        "broker_order_id": 1,
        "broker_exec_ids": [EXEC_ID],
        "broker_exec_fills": [{"exec_id": EXEC_ID, "shares": 1.0}],
    }
    row.update(overrides)
    return row


def _write(path: Path, rows):
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


def _ready_evidence(rate=159.457, bar_timestamp=1795790100.0):
    return IbkrHistoricalFxResult(
        connected=True,
        endpoint_port=4002,
        base_currency="USD",
        quote_currency="JPY",
        exchange="IDEALPRO",
        rate=rate,
        bar_timestamp=bar_timestamp,
        age_seconds=30.0,
        order_sent=False,
    )


def _not_ready_evidence():
    return IbkrHistoricalFxResult(
        connected=True,
        endpoint_port=4002,
        base_currency="USD",
        quote_currency="JPY",
        exchange="IDEALPRO",
        rate=None,
        bar_timestamp=None,
        age_seconds=None,
        order_sent=False,
        errors=("502: no historical data",),
    )


def _open_account(symbol="AAPL", quantity=1.0):
    return IbkrPaperAccountSnapshot(
        connected=True,
        endpoint_port=4002,
        account_id="DU_TEST",
        account_ready=True,
        base_currency="JPY",
        net_liquidation=1_000_000.0,
        available_funds=900_000.0,
        gross_position_value=0.0,
        total_cash_value=900_000.0,
        positions=(
            IbkrBrokerPosition(
                symbol=symbol, sec_type="STK", currency="USD", exchange="NASDAQ",
                quantity=quantity, market_price=339.4, market_value=339.4,
                average_cost=358.98, unrealized_pnl=0.0, realized_pnl=0.0,
            ),
        ) if quantity else (),
        order_sent=False,
        errors=(),
    )


def _not_ready_account():
    return IbkrPaperAccountSnapshot(
        connected=False, endpoint_port=None, account_id=None,
        account_ready=False, base_currency=None, net_liquidation=None,
        available_funds=None, gross_position_value=None, total_cash_value=None,
        positions=(), order_sent=False, errors=("not connected",),
    )


def _empty_execution_snapshot():
    return IbkrPaperExecutionSnapshot(
        connected=True, endpoint_port=4002, executions=(), order_sent=False, errors=(),
    )


def _execution_snapshot_with(*, exec_id=EXEC_ID, time="20261127 23:35:45 Asia/Tokyo"):
    return IbkrPaperExecutionSnapshot(
        connected=True,
        endpoint_port=4002,
        executions=(
            IbkrExecutionEvidence(
                exec_id=exec_id, order_id=1, perm_id=1, symbol="AAPL", sec_type="STK",
                currency="USD", exchange="NASDAQ", side="BUY", quantity=1.0,
                price=357.98, time=time, account="DU_TEST",
            ),
        ),
        order_sent=False,
        errors=(),
    )


def _run(
    ledger,
    tmp_path,
    *,
    fx_rate_provider=None,
    execution_snapshot_provider=None,
    account_snapshot_provider=None,
    ticker="AAPL",
):
    return backfill_open_position_historical_fx(
        ticker=ticker,
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=fx_rate_provider or (lambda **_: _ready_evidence()),
        execution_snapshot_provider=execution_snapshot_provider
        or (lambda: _execution_snapshot_with()),
        account_snapshot_provider=account_snapshot_provider
        or (lambda: _open_account()),
        captured_evidence_path=tmp_path / "broker_provenance_captured_evidence.jsonl",
    )


def test_persists_genuine_historical_rate_with_backup(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")
    captured_kwargs = {}

    def fake_provider(**kwargs):
        captured_kwargs.update(kwargs)
        return _ready_evidence()

    result = _run(ledger, tmp_path, fx_rate_provider=fake_provider)

    assert result.changed is True
    assert result.fx_to_account_rate == 159.457
    assert result.order_sent is False
    assert result.backup_path is not None
    assert result.backup_path.read_text(encoding="utf-8") == before
    assert "live broker execution snapshot" in result.timestamp_evidence

    repaired = [
        json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert repaired[0]["fx_to_account_rate"] == 159.457
    assert repaired[0]["fx_accounting_source"] == "historical-midpoint-backfill"
    assert repaired[0]["fx_accounting_bar_timestamp"] == 1795790100.0
    assert "fx_accounting_backfilled_at" in repaired[0]
    assert "fx_accounting_timestamp_evidence" in repaired[0]

    assert captured_kwargs["base_currency"] == "USD"
    assert captured_kwargs["quote_currency"] == "JPY"
    assert captured_kwargs["end_datetime"] == "20261127 23:35:30 Asia/Tokyo"


def test_no_evidence_leaves_ledger_untouched(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    result = _run(ledger, tmp_path, fx_rate_provider=lambda **_: _not_ready_evidence())

    assert result.changed is False
    assert "no usable historical FX evidence" in result.reason
    assert result.backup_path is None
    assert ledger.read_text(encoding="utf-8") == before


def test_already_repaired_row_is_idempotent(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy(fx_to_account_rate=159.457)])
    before = ledger.read_text(encoding="utf-8")

    result = _run(ledger, tmp_path)

    assert result.changed is False
    assert "no BUY AAPL row is missing" in result.reason
    assert ledger.read_text(encoding="utf-8") == before


def test_same_currency_row_is_not_a_candidate(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy(ticker="9432.T", currency="JPY")])
    before = ledger.read_text(encoding="utf-8")

    result = _run(ledger, tmp_path, ticker="9432.T")

    assert result.changed is False
    assert ledger.read_text(encoding="utf-8") == before


def test_multiple_candidates_fail_closed_without_mutation(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    other = _buy(order_intent_id="signal-runner:paper-pilot:AAPL:BUY:1:2026-12-01")
    _write(ledger, [_buy(), other])
    before = ledger.read_text(encoding="utf-8")

    with pytest.raises(HistoricalFxBackfillError, match="exactly one"):
        _run(ledger, tmp_path)
    assert ledger.read_text(encoding="utf-8") == before


def test_order_sent_evidence_is_never_trusted(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    def fake_provider(**_):
        evidence = _ready_evidence()
        return IbkrHistoricalFxResult(
            connected=evidence.connected,
            endpoint_port=evidence.endpoint_port,
            base_currency=evidence.base_currency,
            quote_currency=evidence.quote_currency,
            exchange=evidence.exchange,
            rate=evidence.rate,
            bar_timestamp=evidence.bar_timestamp,
            age_seconds=evidence.age_seconds,
            order_sent=True,
        )

    result = _run(ledger, tmp_path, fx_rate_provider=fake_provider)

    assert result.changed is False
    assert ledger.read_text(encoding="utf-8") == before


# --- Safeguard 1: created_at vs independent broker execution time -----------


def test_matching_live_execution_time_is_accepted_and_recorded(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])

    result = _run(
        ledger,
        tmp_path,
        execution_snapshot_provider=lambda: _execution_snapshot_with(
            time="20261127 23:35:45 Asia/Tokyo"
        ),
    )

    assert result.changed is True
    assert "live broker execution snapshot" in result.timestamp_evidence
    assert "skew" in result.timestamp_evidence


def test_captured_provenance_evidence_is_used_when_live_snapshot_is_empty(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    captured_path = tmp_path / "broker_provenance_captured_evidence.jsonl"
    captured_path.write_text(
        json.dumps(
            {
                "exec_id": EXEC_ID,
                "execution": {
                    "exec_id": EXEC_ID, "order_id": 1, "perm_id": 1, "symbol": "AAPL",
                    "sec_type": "STK", "currency": "USD", "exchange": "NASDAQ",
                    "side": "BUY", "quantity": 1.0, "price": 357.98,
                    "time": "20261127 23:35:45 Asia/Tokyo", "account": "DU_TEST",
                },
                "commission": None,
                "completed_order": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = backfill_open_position_historical_fx(
        ticker="AAPL",
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=lambda **_: _ready_evidence(),
        execution_snapshot_provider=lambda: _empty_execution_snapshot(),
        account_snapshot_provider=lambda: _open_account(),
        captured_evidence_path=captured_path,
    )

    assert result.changed is True
    assert "durably captured broker-provenance evidence" in result.timestamp_evidence


def test_no_independent_evidence_refuses_without_mutation(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    result = _run(
        ledger,
        tmp_path,
        execution_snapshot_provider=lambda: _empty_execution_snapshot(),
    )

    assert result.changed is False
    assert "no independent broker execution-time evidence exists" in result.reason
    assert ledger.read_text(encoding="utf-8") == before


def test_broker_execution_time_far_from_created_at_fails_closed(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    with pytest.raises(HistoricalFxBackfillError, match="exceeding the"):
        _run(
            ledger,
            tmp_path,
            execution_snapshot_provider=lambda: _execution_snapshot_with(
                time="20261127 16:23:54 Asia/Tokyo"
            ),
        )
    assert ledger.read_text(encoding="utf-8") == before


# --- Safeguard 2: ledger changed during rate retrieval -----------------------


def test_ledger_change_during_fx_lookup_aborts_without_overwrite(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    def fake_provider(**_):
        # Simulate a concurrent writer mutating the ledger while this
        # (network-bound, in real life) FX lookup is in flight.
        _write(ledger, [_buy(), _buy(ticker="MSFT", order_intent_id="other:1")])
        return _ready_evidence()

    result = _run(ledger, tmp_path, fx_rate_provider=fake_provider)

    assert result.changed is False
    assert "ledger changed while the historical FX rate was being retrieved" in result.reason
    # The concurrent writer's content must survive untouched -- not clobbered.
    assert ledger.read_text(encoding="utf-8") != before
    assert "MSFT" in ledger.read_text(encoding="utf-8")


# --- Safeguard 3: broker must still hold the position -----------------------


def test_flat_broker_position_refuses_without_mutation(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    result = _run(
        ledger, tmp_path, account_snapshot_provider=lambda: _open_account(quantity=0.0)
    )

    assert result.changed is False
    assert "broker-flat" in result.reason
    assert ledger.read_text(encoding="utf-8") == before


def test_account_snapshot_not_ready_refuses_without_mutation(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    result = _run(
        ledger, tmp_path, account_snapshot_provider=lambda: _not_ready_account()
    )

    assert result.changed is False
    assert "not ready" in result.reason
    assert ledger.read_text(encoding="utf-8") == before


def test_position_closed_during_fx_lookup_aborts_without_overwrite(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")
    calls = {"count": 0}

    def flaky_account_provider():
        calls["count"] += 1
        # Open on the pre-check (before the FX lookup), flat on the
        # re-check (immediately before writing) -- simulates the position
        # being closed out while the network-bound FX lookup was in flight.
        return _open_account(quantity=1.0 if calls["count"] == 1 else 0.0)

    result = _run(ledger, tmp_path, account_snapshot_provider=flaky_account_provider)

    assert result.changed is False
    assert "no longer confirmed open" in result.reason
    assert ledger.read_text(encoding="utf-8") == before


# --- Lock guarding the whole read-check-write sequence -----------------------


def test_held_lock_refuses_without_mutation(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")
    lock_path = tmp_path / "paper_orders.jsonl.fxbackfill.lock"
    lock_path.write_text("", encoding="utf-8")

    result = _run(ledger, tmp_path)

    assert result.changed is False
    assert "locked" in result.reason
    assert ledger.read_text(encoding="utf-8") == before
    # A lock this function did not acquire must not be cleaned up by it.
    assert lock_path.exists()


def test_lock_is_released_after_a_successful_run(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    lock_path = tmp_path / "paper_orders.jsonl.fxbackfill.lock"

    result = _run(ledger, tmp_path)

    assert result.changed is True
    assert not lock_path.exists()


def test_lock_is_released_after_a_refused_run(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    lock_path = tmp_path / "paper_orders.jsonl.fxbackfill.lock"

    result = _run(ledger, tmp_path, fx_rate_provider=lambda **_: _not_ready_evidence())

    assert result.changed is False
    assert not lock_path.exists()
