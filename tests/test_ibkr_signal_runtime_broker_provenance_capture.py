from __future__ import annotations

import functools
import os

import ai_asset_platform.execution.ibkr_signal_runtime as module
import ai_asset_platform.execution.strategy_broker_provenance as provenance_module
import ai_asset_platform.brokers.ibkr_commission_snapshot as commission_snapshot_module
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


_FILL = {
    "order_intent_id": "signal-runner:paper-pilot:AAPL:BUY:1:2026-11-27",
    "broker_exec_fills": [{"exec_id": "0000e0d5.6b09300a.01.01", "shares": 1.0}],
}


def test_capture_helper_calls_capture_function_with_the_recorded_fill(monkeypatch):
    captured_args = {}

    def fake_capture(fill, *, local_commission_report):
        captured_args["fill"] = fill
        captured_args["local_commission_report"] = local_commission_report
        raise AssertionError("boom: simulated capture failure")

    monkeypatch.setattr(
        module, "capture_broker_provenance_evidence_for_fill", fake_capture
    )
    monkeypatch.setattr(module, "_load_json_object", lambda path: {"commissions": []})

    # Must never raise, even though the capture function itself raised.
    module._best_effort_capture_broker_provenance_evidence(_FILL)

    assert captured_args["fill"] is _FILL
    assert captured_args["local_commission_report"] == {"commissions": []}


def test_capture_helper_tolerates_unreadable_local_commission_report(monkeypatch):
    captured_args = {}

    def fake_capture(fill, *, local_commission_report):
        captured_args["local_commission_report"] = local_commission_report

    def fake_load_json_object(path):
        raise OSError("no such file")

    monkeypatch.setattr(
        module, "capture_broker_provenance_evidence_for_fill", fake_capture
    )
    monkeypatch.setattr(module, "_load_json_object", fake_load_json_object)

    module._best_effort_capture_broker_provenance_evidence(_FILL)

    assert captured_args["local_commission_report"] is None


def test_capture_helper_never_raises_when_capture_function_itself_is_broken(monkeypatch):
    def fake_capture(fill, *, local_commission_report):
        raise RuntimeError("no broker reachable in this test")

    monkeypatch.setattr(
        module, "capture_broker_provenance_evidence_for_fill", fake_capture
    )
    monkeypatch.setattr(module, "_load_json_object", lambda path: None)

    # The whole point of this helper: a capture failure must never propagate
    # and must never be mistaken for an order-confirmation failure.
    module._best_effort_capture_broker_provenance_evidence(_FILL)


_INTENT_ID = "signal-runner:9432.T:BUY:100:2026-10-16T09:00:00+09:00"
_EXEC_TIME = "20261016 09:00:00 Asia/Tokyo"


def _natural_fill() -> dict:
    return {
        "ticker": "9432.T",
        "side": "BUY",
        "shares": 100,
        "currency": "JPY",
        "reference_price": 172.1,
        "created_at": "2026-10-16T09:00:00+09:00",
        "order_intent_id": _INTENT_ID,
        "broker_exec_fills": [{"exec_id": "exec-1", "shares": 100}],
    }


def _execution_snapshot() -> IbkrPaperExecutionSnapshot:
    row = IbkrExecutionEvidence(
        exec_id="exec-1", order_id=1, perm_id=100, symbol="9432", sec_type="STK",
        currency="JPY", exchange="TSEJ", side="BUY", quantity=100.0, price=172.1,
        time=_EXEC_TIME, account="DU0000001",
    )
    return IbkrPaperExecutionSnapshot(
        connected=True, endpoint_port=4002, executions=(row,), order_sent=False,
    )


def _commission_snapshot() -> IbkrPaperCommissionSnapshot:
    row = IbkrCommissionEvidence(
        exec_id="exec-1", commission=80.0, currency="JPY", realized_pnl=None,
        yield_value=None, yield_redemption_date=None,
    )
    return IbkrPaperCommissionSnapshot(
        connected=True, endpoint_port=4002, commissions=(row,), order_sent=False,
    )


def _completed_order_snapshot() -> IbkrPaperCompletedOrderSnapshot:
    row = IbkrCompletedOrderEvidence(
        order_id=1, perm_id=100, symbol="9432", sec_type="STK", currency="JPY",
        exchange="TSEJ", action="BUY", quantity=100.0, order_type="LMT",
        limit_price=172.1, status="Filled", completed_time=_EXEC_TIME,
        completed_status="", account="DU0000001", order_ref=_INTENT_ID,
    )
    return IbkrPaperCompletedOrderSnapshot(
        connected=True, endpoint_port=4002, orders=(row,), order_sent=False, errors=(),
    )


def test_best_effort_capture_retries_the_whole_call_until_a_transient_ledger_lock_clears(
    tmp_path, monkeypatch
):
    # Codex finding on PR #386, point (c): persist_commission_ledger's own
    # lock retry is bounded (~1s by default); there is no separate monitor
    # that retries THIS fill's capture later -- _best_effort_capture_
    # broker_provenance_evidence is the only real caller in production.
    # A lock held by another writer (e.g. the manual
    # ibkr_commission_evidence_once.sh one-shot) for longer than that
    # bounded retry must not permanently lose this fill's automatic
    # commission-ledger sync: the OUTER caller must retry the whole
    # capture call itself. This reproduces that end to end, using the
    # real (unmocked) capture_broker_provenance_evidence_for_fill and the
    # real (unmocked) persist_commission_ledger, with only the IBKR
    # broker-snapshot collectors stubbed out -- not the ledger logic
    # being tested.
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"
    lock_path = ledger_path.parent / f"{ledger_path.name}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # A genuinely separate, OS-locked file descriptor, simulating another
    # live writer -- not merely a sentinel file's existence, which the
    # real persist_commission_ledger no longer checks (Codex finding on
    # PR #386 round 3: removed the time-based staleness override that
    # could preempt a still-alive holder).
    other_descriptor = os.open(str(lock_path), os.O_RDWR | os.O_CREAT)
    assert commission_snapshot_module._lock_commission_ledger_nonblocking(
        other_descriptor
    )

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        lambda timeout: _execution_snapshot(),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )
    # The real capture function, but pinned to tmp_path so nothing in this
    # test can ever touch the real results/ directory, and with its own
    # internal broker-collector retries disabled (max_attempts=1) so this
    # test exercises only the OUTER retry being added here.
    monkeypatch.setattr(
        module,
        "capture_broker_provenance_evidence_for_fill",
        functools.partial(
            provenance_module.capture_broker_provenance_evidence_for_fill,
            account_currency="JPY",
            max_attempts=1,
            retry_interval_seconds=0.0,
            captured_evidence_path=captured_path,
            commission_ledger_path=ledger_path,
            sleep_fn=lambda _seconds: None,
        ),
    )
    monkeypatch.setattr(module, "_load_json_object", lambda path: None)

    # The lock clears only after the first whole-call attempt has already
    # failed -- proving the SECOND attempt (not a lucky first one) is what
    # succeeds.
    release_after = {"attempts": 0}

    def fake_sleep(seconds: float) -> None:
        release_after["attempts"] += 1
        if release_after["attempts"] == 1:
            commission_snapshot_module._unlock_commission_ledger(other_descriptor)
            os.close(other_descriptor)

    module._best_effort_capture_broker_provenance_evidence(
        _natural_fill(),
        max_attempts=3,
        retry_interval_seconds=0.0,
        sleep_fn=fake_sleep,
    )

    assert release_after["attempts"] == 1
    ledger = __import__("json").loads(ledger_path.read_text(encoding="utf-8"))
    assert ledger["commission_count"] == 1
    assert ledger["commissions"][0]["exec_id"] == "exec-1"


def test_best_effort_capture_does_not_retry_a_non_recoverable_mismatch(
    tmp_path, monkeypatch
):
    # The retry gate must not fire for every unverified result -- only for
    # the specific "ledger doesn't have this exec_id yet" shape. A genuine
    # broker-identity mismatch (here: the broker simply has no execution
    # for this exec_id at all) can never be fixed by retrying, and against
    # the inner capture call's own up-to-60s broker-collector retry
    # budget, blindly retrying the whole call here could triple that wait
    # for no benefit.
    captured_path = tmp_path / "captured.jsonl"
    ledger_path = tmp_path / "commission_ledger.json"

    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_execution_snapshot",
        # Empty: the broker reports no execution at all for this exec_id --
        # a genuine mismatch no retry can fix.
        lambda timeout: IbkrPaperExecutionSnapshot(
            connected=True, endpoint_port=4002, executions=(), order_sent=False,
        ),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_commission_snapshot",
        lambda timeout: _commission_snapshot(),
    )
    monkeypatch.setattr(
        provenance_module, "preview_ibkr_paper_completed_orders",
        lambda timeout: _completed_order_snapshot(),
    )

    attempts = {"count": 0}

    def counting_capture(fill, *, local_commission_report):
        attempts["count"] += 1
        return provenance_module.capture_broker_provenance_evidence_for_fill(
            fill,
            local_commission_report=local_commission_report,
            account_currency="JPY",
            max_attempts=1,
            retry_interval_seconds=0.0,
            captured_evidence_path=captured_path,
            commission_ledger_path=ledger_path,
            sleep_fn=lambda _seconds: None,
        )

    monkeypatch.setattr(module, "capture_broker_provenance_evidence_for_fill", counting_capture)
    monkeypatch.setattr(module, "_load_json_object", lambda path: None)

    def fake_sleep(seconds: float) -> None:
        raise AssertionError("must not retry a non-recoverable mismatch")

    module._best_effort_capture_broker_provenance_evidence(
        _natural_fill(),
        max_attempts=3,
        retry_interval_seconds=0.0,
        sleep_fn=fake_sleep,
    )

    assert attempts["count"] == 1
