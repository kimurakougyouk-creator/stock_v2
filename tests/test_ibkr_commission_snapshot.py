from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import ai_asset_platform.brokers.ibkr_commission_snapshot as module


def _row(exec_id: str, commission: float = 1.25):
    return module.IbkrCommissionEvidence(
        exec_id=exec_id,
        commission=commission,
        currency="USD",
        realized_pnl=10.0,
        yield_value=None,
        yield_redemption_date=None,
    )


def test_commission_report_preserves_exec_linked_evidence():
    probe = module._CommissionSnapshotProbe()
    report = SimpleNamespace(
        execId="0001.abc.01",
        commission=1.25,
        currency="usd",
        realizedPNL=10.5,
        yield_=float("nan"),
        yieldRedemptionDate=0,
    )

    probe.commissionReport(report)

    assert probe.commissions == [
        module.IbkrCommissionEvidence(
            exec_id="0001.abc.01",
            commission=1.25,
            currency="USD",
            realized_pnl=10.5,
            yield_value=None,
            yield_redemption_date=None,
        )
    ]


def test_invalid_commission_evidence_is_rejected_without_guessing():
    probe = module._CommissionSnapshotProbe()
    probe.commissionReport(
        SimpleNamespace(
            execId="",
            commission=1.0,
            currency="USD",
            realizedPNL=0.0,
        )
    )
    probe.commissionReport(
        SimpleNamespace(
            execId="bad-commission",
            commission=float("nan"),
            currency="USD",
            realizedPNL=0.0,
        )
    )
    probe.commissionReport(
        SimpleNamespace(
            execId="bad-currency",
            commission=1.0,
            currency="",
            realizedPNL=0.0,
        )
    )

    assert probe.commissions == []
    assert len(probe.errors) == 3


def test_exact_duplicate_is_deduped_but_conflicting_duplicate_blocks_ready():
    exact = _row("exec-1")
    rows, conflicts = module._dedupe_commissions([exact, exact])
    assert rows == (exact,)
    assert conflicts == ()

    rows, conflicts = module._dedupe_commissions(
        [exact, _row("exec-1", commission=1.50)]
    )
    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=rows,
        duplicate_conflicts=conflicts,
        order_sent=False,
    )
    assert snapshot.ready is False
    assert conflicts == ("conflicting commission reports for exec_id=exec-1",)


def test_match_requires_every_requested_exec_id_and_never_infers_missing_fee():
    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1"),),
        order_sent=False,
    )

    result = module.match_commissions_to_exec_ids(
        snapshot,
        ["exec-1", "exec-2"],
    )

    assert result.ready is False
    assert [row.exec_id for row in result.commissions] == ["exec-1"]
    assert result.missing_exec_ids == ("exec-2",)
    assert "missing commission evidence for broker execution IDs" in result.blockers


def test_matching_complete_exec_set_is_ready():
    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1"), _row("exec-2", commission=0.5)),
        order_sent=False,
    )

    result = module.match_commissions_to_exec_ids(
        snapshot,
        ["exec-2", "exec-1", "exec-1"],
    )

    assert result.ready is True
    assert result.missing_exec_ids == ()
    assert [row.exec_id for row in result.commissions] == ["exec-2", "exec-1"]


def test_commission_ledger_preserves_older_exec_ids_across_new_snapshots(tmp_path):
    ledger = tmp_path / "commission_ledger.json"

    first = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("old-exec", commission=1.25),),
        order_sent=False,
    )
    second = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("new-exec", commission=0.75),),
        order_sent=False,
    )

    module.persist_commission_ledger(first, ledger_path=ledger)
    module.persist_commission_ledger(second, ledger_path=ledger)

    payload = __import__("json").loads(ledger.read_text(encoding="utf-8"))
    assert payload["paper_only"] is True
    assert payload["order_sent"] is False
    assert payload["live_order_sent"] is False
    assert payload["commission_count"] == 2
    assert [row["exec_id"] for row in payload["commissions"]] == [
        "new-exec",
        "old-exec",
    ]


def test_commission_ledger_conflicting_exec_id_fails_closed(tmp_path):
    ledger = tmp_path / "commission_ledger.json"
    first = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=1.25),),
        order_sent=False,
    )
    conflicting = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=9.99),),
        order_sent=False,
    )

    module.persist_commission_ledger(first, ledger_path=ledger)

    import pytest
    with pytest.raises(ValueError, match="conflict"):
        module.persist_commission_ledger(conflicting, ledger_path=ledger)

    payload = __import__("json").loads(ledger.read_text(encoding="utf-8"))
    assert payload["commission_count"] == 1
    assert payload["commissions"][0]["commission"] == 1.25


# --- Concurrent-write protection (fix: commission-ledger-auto-sync) --------
#
# persist_commission_ledger is now called both by the manual
# ibkr_commission_evidence_once.sh one-shot AND automatically after every
# natural Paper fill (strategy_broker_provenance.capture_broker_provenance_
# evidence_for_fill). Without a lock around its own read-merge-write, two
# overlapping callers could race and silently lose one caller's row. These
# tests cover the lock added to close that gap.


def test_persist_commission_ledger_retries_through_brief_lock_contention(tmp_path):
    ledger = tmp_path / "commission_ledger.json"
    lock_path = module._commission_ledger_lock_path(ledger)
    # Simulate another writer already holding the lock when this call starts.
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    import os
    os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))

    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 2:
            # The other writer releases the lock partway through our retry
            # budget, exactly as a brief, real overlap would resolve.
            module._release_commission_ledger_lock(ledger)

    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=1.25),),
        order_sent=False,
    )

    module.persist_commission_ledger(
        snapshot,
        ledger_path=ledger,
        lock_retry_attempts=10,
        lock_retry_interval_seconds=0.0,
        sleep_fn=fake_sleep,
    )

    payload = __import__("json").loads(ledger.read_text(encoding="utf-8"))
    assert payload["commission_count"] == 1
    assert len(sleeps) == 2
    # The lock must be released again after a successful write, not left
    # behind to block every future writer.
    assert not lock_path.exists()


def test_persist_commission_ledger_raises_timeout_when_lock_never_clears(tmp_path):
    import os
    import pytest

    ledger = tmp_path / "commission_ledger.json"
    lock_path = module._commission_ledger_lock_path(ledger)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))

    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=1.25),),
        order_sent=False,
    )

    with pytest.raises(TimeoutError, match="locked"):
        module.persist_commission_ledger(
            snapshot,
            ledger_path=ledger,
            lock_retry_attempts=3,
            lock_retry_interval_seconds=0.0,
            sleep_fn=lambda _seconds: None,
        )

    # Never written to, and the pre-existing (other writer's) lock file is
    # left exactly as it was -- this caller must not release a lock it
    # never actually acquired.
    assert not ledger.exists()
    assert lock_path.exists()


def test_persist_commission_ledger_reclaims_a_lock_abandoned_by_a_crashed_writer(
    tmp_path,
):
    # A writer that crashed or was killed mid-write leaves its lock file
    # behind forever -- there is no process left to release it, and no
    # separate monitor retries this later for the automatic per-fill
    # caller. Without staleness detection, that single abandoned lock
    # would permanently block every future writer, manual and automatic
    # alike. A lock file far older than any real write should ever take
    # must be reclaimed instead.
    import os

    ledger = tmp_path / "commission_ledger.json"
    lock_path = module._commission_ledger_lock_path(ledger)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))

    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=1.25),),
        order_sent=False,
    )

    # Simulate the lock being 10 minutes old (well past the 300s default)
    # without actually sleeping in the test.
    module.persist_commission_ledger(
        snapshot,
        ledger_path=ledger,
        lock_retry_attempts=1,
        lock_stale_after_seconds=300.0,
        now_fn=lambda: lock_path.stat().st_mtime + 600.0,
    )

    payload = __import__("json").loads(ledger.read_text(encoding="utf-8"))
    assert payload["commission_count"] == 1
    # Reclaimed and then released again after this (successful) write --
    # not left behind for the next writer either.
    assert not lock_path.exists()


def test_persist_commission_ledger_does_not_reclaim_a_lock_that_is_merely_young(
    tmp_path,
):
    # The mirror image of the above: a lock that is still well within the
    # staleness window must be treated as genuinely held, not reclaimed
    # just because another writer happens to be retrying.
    import os
    import pytest

    ledger = tmp_path / "commission_ledger.json"
    lock_path = module._commission_ledger_lock_path(ledger)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY))

    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=1.25),),
        order_sent=False,
    )

    with pytest.raises(TimeoutError, match="locked"):
        module.persist_commission_ledger(
            snapshot,
            ledger_path=ledger,
            lock_retry_attempts=2,
            lock_retry_interval_seconds=0.0,
            lock_stale_after_seconds=300.0,
            now_fn=lambda: lock_path.stat().st_mtime + 1.0,
            sleep_fn=lambda _seconds: None,
        )

    assert not ledger.exists()
    assert lock_path.exists()


def test_persist_commission_ledger_releases_lock_after_a_conflict(tmp_path):
    import pytest

    ledger = tmp_path / "commission_ledger.json"
    lock_path = module._commission_ledger_lock_path(ledger)
    first = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=1.25),),
        order_sent=False,
    )
    conflicting = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1", commission=9.99),),
        order_sent=False,
    )

    module.persist_commission_ledger(first, ledger_path=ledger)
    with pytest.raises(ValueError, match="conflict"):
        module.persist_commission_ledger(conflicting, ledger_path=ledger)

    # A failed (conflicting) write must still release the lock -- otherwise
    # one conflict would permanently jam every future writer, including the
    # manual ibkr_commission_evidence_once.sh path.
    assert not lock_path.exists()
    # And a third, non-conflicting write must still be able to proceed.
    third = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-2", commission=2.5),),
        order_sent=False,
    )
    module.persist_commission_ledger(third, ledger_path=ledger)
    payload = __import__("json").loads(ledger.read_text(encoding="utf-8"))
    assert payload["commission_count"] == 2


def test_persist_snapshot_updates_latest_and_durable_ledger(tmp_path):
    latest = tmp_path / "latest.json"
    ledger = tmp_path / "ledger.json"
    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-1"),),
        order_sent=False,
    )

    module.persist_commission_snapshot(
        snapshot,
        report_path=latest,
        ledger_path=ledger,
    )

    assert latest.exists()
    assert ledger.exists()


def test_first_ledger_write_migrates_prior_latest_before_replacement(tmp_path):
    import json

    latest = tmp_path / "latest.json"
    ledger = tmp_path / "ledger.json"
    latest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "connected": True,
                "endpoint_port": 4002,
                "ready": True,
                "commission_count": 1,
                "commissions": [
                    {
                        "exec_id": "old-exec",
                        "commission": 1.25,
                        "currency": "USD",
                        "realized_pnl": 10.0,
                        "yield_value": None,
                        "yield_redemption_date": None,
                    }
                ],
                "duplicate_conflicts": [],
                "errors": [],
                "broker_connection_used": True,
                "order_sent": False,
                "live_order_sent": False,
                "live_trading": "PROHIBITED",
            }
        ),
        encoding="utf-8",
    )
    current = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("new-exec", commission=0.75),),
        order_sent=False,
    )

    module.persist_commission_snapshot(
        current,
        report_path=latest,
        ledger_path=ledger,
    )

    payload = json.loads(ledger.read_text(encoding="utf-8"))
    assert [row["exec_id"] for row in payload["commissions"]] == [
        "new-exec",
        "old-exec",
    ]


def test_failed_refresh_still_migrates_prior_latest_to_ledger(tmp_path):
    import json

    latest = tmp_path / "latest.json"
    ledger = tmp_path / "ledger.json"
    latest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "connected": True,
                "endpoint_port": 4002,
                "ready": True,
                "commission_count": 1,
                "commissions": [
                    {
                        "exec_id": "old-exec",
                        "commission": 1.25,
                        "currency": "USD",
                        "realized_pnl": 10.0,
                        "yield_value": None,
                        "yield_redemption_date": None,
                    }
                ],
                "duplicate_conflicts": [],
                "errors": [],
                "broker_connection_used": True,
                "order_sent": False,
                "live_order_sent": False,
                "live_trading": "PROHIBITED",
            }
        ),
        encoding="utf-8",
    )
    failed = module.IbkrPaperCommissionSnapshot(
        connected=False,
        endpoint_port=None,
        commissions=(),
        order_sent=False,
        errors=("connection failed",),
    )

    module.persist_commission_snapshot(
        failed,
        report_path=latest,
        ledger_path=ledger,
    )

    ledger_payload = json.loads(ledger.read_text(encoding="utf-8"))
    assert ledger_payload["commission_count"] == 1
    assert ledger_payload["commissions"][0]["exec_id"] == "old-exec"


def test_successful_refresh_recovers_after_prior_unready_latest(tmp_path):
    import json

    latest = tmp_path / "latest.json"
    ledger = tmp_path / "ledger.json"
    latest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "connected": False,
                "endpoint_port": None,
                "ready": False,
                "commission_count": 0,
                "commissions": [],
                "duplicate_conflicts": [],
                "errors": ["temporary connection failure"],
                "broker_connection_used": True,
                "order_sent": False,
                "live_order_sent": False,
                "live_trading": "PROHIBITED",
            }
        ),
        encoding="utf-8",
    )
    recovered = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("exec-recovered", commission=0.5),),
        order_sent=False,
    )

    module.persist_commission_snapshot(
        recovered,
        report_path=latest,
        ledger_path=ledger,
    )

    ledger_payload = json.loads(ledger.read_text(encoding="utf-8"))
    assert ledger_payload["commission_count"] == 1
    assert ledger_payload["commissions"][0]["exec_id"] == "exec-recovered"
    latest_payload = json.loads(latest.read_text(encoding="utf-8"))
    assert latest_payload["ready"] is True


def test_existing_ledger_without_explicit_paper_only_is_rejected(tmp_path):
    import json
    import pytest

    ledger = tmp_path / "ledger.json"
    ledger.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "paper_only": False,
                "commission_count": 1,
                "commissions": [
                    {
                        "exec_id": "unverified-exec",
                        "commission": 1.0,
                        "currency": "USD",
                        "realized_pnl": None,
                        "yield_value": None,
                        "yield_redemption_date": None,
                    }
                ],
                "order_sent": False,
                "live_order_sent": False,
                "live_trading": "PROHIBITED",
            }
        ),
        encoding="utf-8",
    )
    snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("paper-exec", commission=0.5),),
        order_sent=False,
    )

    with pytest.raises(ValueError, match="Paper-only"):
        module.persist_commission_ledger(snapshot, ledger_path=ledger)

    payload = json.loads(ledger.read_text(encoding="utf-8"))
    assert payload["paper_only"] is False
    assert payload["commissions"][0]["exec_id"] == "unverified-exec"


def test_latest_snapshot_from_live_endpoint_is_rejected_before_ledger_migration(tmp_path):
    import json
    import pytest

    latest = tmp_path / "latest.json"
    ledger = tmp_path / "ledger.json"
    latest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "connected": True,
                "endpoint_port": 4001,
                "ready": True,
                "commission_count": 1,
                "commissions": [
                    {
                        "exec_id": "live-exec",
                        "commission": 1.0,
                        "currency": "USD",
                        "realized_pnl": None,
                        "yield_value": None,
                        "yield_redemption_date": None,
                    }
                ],
                "duplicate_conflicts": [],
                "errors": [],
                "broker_connection_used": True,
                "order_sent": False,
                "live_order_sent": False,
                "live_trading": "PROHIBITED",
            }
        ),
        encoding="utf-8",
    )
    paper_snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("paper-exec", commission=0.5),),
        order_sent=False,
    )

    with pytest.raises(ValueError, match="Paper endpoint"):
        module.persist_commission_snapshot(
            paper_snapshot,
            report_path=latest,
            ledger_path=ledger,
        )

    assert not ledger.exists()


def test_latest_snapshot_without_collector_provenance_is_rejected(tmp_path):
    import json
    import pytest

    latest = tmp_path / "latest.json"
    ledger = tmp_path / "ledger.json"
    latest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "connected": True,
                "endpoint_port": 4002,
                "ready": True,
                "commission_count": 1,
                "commissions": [
                    {
                        "exec_id": "unknown-exec",
                        "commission": 1.0,
                        "currency": "USD",
                        "realized_pnl": None,
                        "yield_value": None,
                        "yield_redemption_date": None,
                    }
                ],
                "duplicate_conflicts": [],
                "errors": [],
                "broker_connection_used": False,
                "order_sent": False,
                "live_order_sent": False,
                "live_trading": "PROHIBITED",
            }
        ),
        encoding="utf-8",
    )
    paper_snapshot = module.IbkrPaperCommissionSnapshot(
        connected=True,
        endpoint_port=4002,
        commissions=(_row("paper-exec", commission=0.5),),
        order_sent=False,
    )

    with pytest.raises(ValueError, match="collector provenance"):
        module.persist_commission_snapshot(
            paper_snapshot,
            report_path=latest,
            ledger_path=ledger,
        )

    assert not ledger.exists()


def test_module_is_read_only_and_contains_no_order_mutation_api():
    source = Path(
        "src/ai_asset_platform/brokers/ibkr_commission_snapshot.py"
    ).read_text(encoding="utf-8")

    forbidden = (
        ".placeOrder(",
        ".cancelOrder(",
        "transmit_ibkr_paper_order",
        "enable_live_trading = True",
        "allow_live_trading=True",
    )
    for token in forbidden:
        assert token not in source
