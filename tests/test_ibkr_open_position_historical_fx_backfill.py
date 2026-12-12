import json
from pathlib import Path

import pytest

from ai_asset_platform.brokers.ibkr_fx_historical import IbkrHistoricalFxResult
from ai_asset_platform.execution.ibkr_open_position_historical_fx_backfill import (
    HistoricalFxBackfillError,
    backfill_open_position_historical_fx,
)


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
        "broker_exec_ids": ["0000e0d5.6b09300a.01.01"],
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


def test_persists_genuine_historical_rate_with_backup(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")
    captured_kwargs = {}

    def fake_provider(**kwargs):
        captured_kwargs.update(kwargs)
        return _ready_evidence()

    result = backfill_open_position_historical_fx(
        ticker="AAPL",
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=fake_provider,
    )

    assert result.changed is True
    assert result.fx_to_account_rate == 159.457
    assert result.order_sent is False
    assert result.backup_path is not None
    assert result.backup_path.read_text(encoding="utf-8") == before

    repaired = [
        json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()
    ]
    assert repaired[0]["fx_to_account_rate"] == 159.457
    assert repaired[0]["fx_accounting_source"] == "historical-midpoint-backfill"
    assert repaired[0]["fx_accounting_bar_timestamp"] == 1795790100.0
    assert "fx_accounting_backfilled_at" in repaired[0]

    assert captured_kwargs["base_currency"] == "USD"
    assert captured_kwargs["quote_currency"] == "JPY"
    assert captured_kwargs["end_datetime"] == "20261127 23:35:30 Asia/Tokyo"


def test_no_evidence_leaves_ledger_untouched(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy()])
    before = ledger.read_text(encoding="utf-8")

    result = backfill_open_position_historical_fx(
        ticker="AAPL",
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=lambda **_: _not_ready_evidence(),
    )

    assert result.changed is False
    assert "no usable historical FX evidence" in result.reason
    assert result.backup_path is None
    assert ledger.read_text(encoding="utf-8") == before


def test_already_repaired_row_is_idempotent(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy(fx_to_account_rate=159.457)])
    before = ledger.read_text(encoding="utf-8")

    result = backfill_open_position_historical_fx(
        ticker="AAPL",
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=lambda **_: _ready_evidence(),
    )

    assert result.changed is False
    assert "no BUY AAPL row is missing" in result.reason
    assert ledger.read_text(encoding="utf-8") == before


def test_same_currency_row_is_not_a_candidate(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    _write(ledger, [_buy(ticker="9432.T", currency="JPY")])
    before = ledger.read_text(encoding="utf-8")

    result = backfill_open_position_historical_fx(
        ticker="9432.T",
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=lambda **_: _ready_evidence(),
    )

    assert result.changed is False
    assert ledger.read_text(encoding="utf-8") == before


def test_multiple_candidates_fail_closed_without_mutation(tmp_path):
    ledger = tmp_path / "paper_orders.jsonl"
    other = _buy(order_intent_id="signal-runner:paper-pilot:AAPL:BUY:1:2026-12-01")
    _write(ledger, [_buy(), other])
    before = ledger.read_text(encoding="utf-8")

    with pytest.raises(HistoricalFxBackfillError, match="exactly one"):
        backfill_open_position_historical_fx(
            ticker="AAPL",
            order_log_path=ledger,
            backup_dir=tmp_path / "backups",
            fx_rate_provider=lambda **_: _ready_evidence(),
        )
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

    result = backfill_open_position_historical_fx(
        ticker="AAPL",
        order_log_path=ledger,
        backup_dir=tmp_path / "backups",
        fx_rate_provider=fake_provider,
    )

    assert result.changed is False
    assert ledger.read_text(encoding="utf-8") == before
