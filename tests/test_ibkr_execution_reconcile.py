import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import ai_asset_platform.execution.ibkr_execution_reconcile as module
from ai_asset_platform.execution.ibkr_execution_reconcile import (
    _execution_reference_timestamp,
    reconcile_execution_snapshot_to_ledger,
)


def _execution(exec_id: str = "E1", *, sec_type=None):
    values = dict(
        exec_id=exec_id,
        symbol="SPY",
        side="BUY",
        quantity=1.0,
        price=765.45,
        currency="USD",
        time="20260821 16:33:06 US/Eastern",
    )
    if sec_type is not None:
        values["sec_type"] = sec_type
    return SimpleNamespace(**values)


def _ready_fx(**kwargs):
    return SimpleNamespace(ready=True, rate=147.25)


def test_reconcile_execution_snapshot_is_idempotent(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(module, "preview_ibkr_paper_historical_fx_rate", _ready_fx)
    log = tmp_path / "paper_orders.jsonl"
    snapshot = SimpleNamespace(ready=True, executions=(_execution(),))

    first = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=log)
    second = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=log)

    assert first.reconciled_count == 1
    assert first.skipped_count == 0
    assert second.reconciled_count == 0
    assert second.skipped_count == 1
    lines = [line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["order_intent_id"] == "broker-recovery:E1"
    assert record["currency"] == "USD"
    assert record["fx_to_account_rate"] == 147.25


def test_reconcile_enriches_existing_recovery_with_fx(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(module, "preview_ibkr_paper_historical_fx_rate", _ready_fx)
    log = tmp_path / "paper_orders.jsonl"
    log.write_text(
        json.dumps({
            "mode": "IBKR_PAPER",
            "ticker": "SPY",
            "side": "BUY",
            "shares": 1,
            "reference_price": 765.45,
            "currency": "USD",
            "status": "FILLED",
            "order_intent_id": "broker-recovery:E1",
        }) + "\n",
        encoding="utf-8",
    )
    snapshot = SimpleNamespace(ready=True, executions=(_execution(),))
    result = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=log)
    record = json.loads(log.read_text(encoding="utf-8").strip())
    assert result.reconciled_count == 1
    assert result.skipped_count == 0
    assert record["fx_to_account_rate"] == 147.25


def test_reconcile_execution_snapshot_skips_missing_exec_id(tmp_path: Path):
    snapshot = SimpleNamespace(ready=True, executions=(_execution(""),))
    result = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=tmp_path / "x.jsonl")
    assert result.reconciled_count == 0
    assert result.skipped_count == 1


def test_reconcile_execution_snapshot_fails_closed_when_not_ready(tmp_path: Path):
    snapshot = SimpleNamespace(ready=False, executions=())
    result = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=tmp_path / "x.jsonl")
    assert result.reconciled_count == 0
    assert result.errors


def test_option_execution_never_enters_legacy_stock_ledger(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        module,
        "preview_ibkr_paper_historical_fx_rate",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("FX lookup must not run")),
    )
    log = tmp_path / "paper_orders.jsonl"
    snapshot = SimpleNamespace(ready=True, executions=(_execution("OPT-1", sec_type="OPT"),))
    result = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=log)
    assert result.reconciled_count == 0
    assert result.skipped_count == 1
    assert result.errors == ()
    assert not log.exists()


def test_future_execution_never_enters_legacy_stock_ledger(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(
        module,
        "preview_ibkr_paper_historical_fx_rate",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("FX lookup must not run")),
    )
    log = tmp_path / "paper_orders.jsonl"
    snapshot = SimpleNamespace(ready=True, executions=(_execution("FUT-1", sec_type="FUT"),))
    result = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=log)
    assert result.reconciled_count == 0
    assert result.skipped_count == 1
    assert result.errors == ()
    assert not log.exists()


def test_execution_reference_timestamp_falls_back_to_account_timezone_without_tz_token(
    monkeypatch,
):
    """Reproduces the real 2026-12-14 AAPL SELL exec time, which IBKR
    returned with no trailing timezone token at all (just two spaces
    between date and time). Before the fix this always returned None,
    which silently blocked FX-rate capture for every fill on this
    account/Gateway."""
    monkeypatch.setattr(module, "SETTINGS", dataclasses.replace(module.SETTINGS, account_timezone="Asia/Tokyo"))
    timestamp = _execution_reference_timestamp("20261214  23:40:58")
    assert timestamp is not None
    # 2026-12-14 23:40:58 JST, independently confirmed against IBKR's own
    # reqCurrentTime UTC epoch while this host's wall clock agreed with it
    # to the second.
    assert timestamp == 1797259258.0


def test_execution_reference_timestamp_still_honors_an_explicit_timezone_token():
    timestamp = _execution_reference_timestamp("20260821 16:33:06 US/Eastern")
    assert timestamp == 1787344386.0


def test_execution_reference_timestamp_fails_closed_on_unparseable_input():
    assert _execution_reference_timestamp("") is None
    assert _execution_reference_timestamp("garbage") is None
    assert _execution_reference_timestamp("20261214 23:40:58 Not/AZone") is None
    assert _execution_reference_timestamp("one two three four") is None


def test_reconcile_captures_fx_when_exec_time_has_no_timezone_token(
    tmp_path: Path, monkeypatch
):
    """End-to-end: an execution time in the real no-timezone-token shape
    must still resolve to a reference timestamp and flow through to a
    persisted ``fx_to_account_rate`` in the ledger, exactly like the
    already-working timezone-suffixed shape does."""
    monkeypatch.setattr(module, "SETTINGS", dataclasses.replace(module.SETTINGS, account_timezone="Asia/Tokyo"))
    captured_kwargs = {}

    def _capture_fx(**kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(ready=True, rate=161.819)

    monkeypatch.setattr(module, "preview_ibkr_paper_historical_fx_rate", _capture_fx)
    log = tmp_path / "paper_orders.jsonl"
    execution = _execution("AAPL-SELL-1")
    execution.time = "20261214  23:40:58"
    snapshot = SimpleNamespace(ready=True, executions=(execution,))

    result = reconcile_execution_snapshot_to_ledger(snapshot, order_log_path=log)

    assert result.reconciled_count == 1
    assert captured_kwargs["reference_timestamp"] == 1797259258.0
    # The broker-facing historical query must receive a single-space,
    # explicit-timezone string -- IBKR itself rejects the raw double-spaced,
    # timezone-less original with its own error 10314 ("invalid date, time
    # or time zone").
    assert captured_kwargs["end_datetime"] == "20261214 23:40:58 Asia/Tokyo"
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert record["fx_to_account_rate"] == 161.819
