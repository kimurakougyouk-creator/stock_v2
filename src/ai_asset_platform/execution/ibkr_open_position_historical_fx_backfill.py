"""Persist a genuine IBKR historical-market-data FX rate into one open-position
ledger row that is missing ``fx_to_account_rate``, without any sale or broker
order.

Live automated reconciliation (``ibkr_execution_reconcile``) can only recover
a missing rate from IBKR's *current* ``reqExecutions`` feed, which stops
returning a fill once it ages out (IBKR legacy evidence becomes
unrecoverable through that path). This module needs no live execution
report: it anchors on the ledger row's own already-durable ``created_at``
timestamp and queries IBKR's independent historical MIDPOINT market data,
which stays queryable far longer than the live executions feed. No rate is
ever guessed: a missing or stale historical bar fails closed with no ledger
change. No broker order is created, changed, cancelled, or transmitted.

Safeguards, hardened across two rounds of independent (Codex) review:

1. ``created_at`` is cross-checked against any independent broker execution
   time this repository can still find -- a live ``reqExecutions`` row, or a
   durably captured broker-provenance row from ``strategy_broker_provenance``
   -- using the same tolerance that module already established
   (``MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS``). A disagreement beyond
   that tolerance fails closed. **When no independent evidence exists at
   all, this now also fails closed with no write** (round 2: the first
   version recorded that absence honestly but still proceeded; Codex's
   second review asked that a fill time with zero independent corroboration
   never be trusted enough to write a rate).
2. An exclusive lock file guards the entire read-check-write sequence
   against a concurrent run of this same tool, and the ledger's exact bytes
   are additionally snapshotted before the network-bound historical FX
   lookup and re-checked immediately before writing; either a held lock or
   a byte mismatch aborts with no write, since the in-memory row index this
   function computed could otherwise silently clobber a concurrent change
   from any writer, locked or not.
3. The broker must currently report a non-zero quantity for the ticker,
   checked both before the (network-bound) FX lookup and again immediately
   before writing. A flat/closed position belongs to the closed-position
   repair tool (``ibkr_closed_spy_fx_ledger_repair``-style), not this one.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Callable

from ai_asset_platform.brokers.ibkr_account_snapshot import (
    IbkrPaperAccountSnapshot,
    preview_ibkr_paper_account_snapshot,
)
from ai_asset_platform.brokers.ibkr_execution_snapshot import (
    IbkrPaperExecutionSnapshot,
    preview_ibkr_paper_execution_snapshot,
)
from ai_asset_platform.brokers.ibkr_fx_historical import (
    IbkrHistoricalFxResult,
    preview_ibkr_paper_historical_fx_rate,
)
from ai_asset_platform.core.account_clock import account_now, account_zone
from ai_asset_platform.core.settings import PlatformSettings, SETTINGS
from ai_asset_platform.execution.ibkr_execution_reconcile import (
    _execution_reference_timestamp,
)
from ai_asset_platform.execution.strategy_broker_provenance import (
    DEFAULT_CAPTURED_EVIDENCE_PATH,
    MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS,
    _load_captured_evidence_by_exec_id,
    _symbol_for_ticker,
)

FxRateProvider = Callable[..., IbkrHistoricalFxResult]
ExecutionSnapshotProvider = Callable[[], IbkrPaperExecutionSnapshot]
AccountSnapshotProvider = Callable[[], IbkrPaperAccountSnapshot]


@dataclass(frozen=True)
class HistoricalFxBackfillResult:
    changed: bool
    reason: str
    repaired_intent_id: str | None = None
    fx_to_account_rate: float | None = None
    bar_timestamp: float | None = None
    backup_path: Path | None = None
    timestamp_evidence: str | None = None
    order_sent: bool = False


class HistoricalFxBackfillError(ValueError):
    """Raised when a historical FX backfill cannot be proven safe."""


def _parse_jsonl(text: str) -> list[dict]:
    rows: list[dict] = []
    for line_number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise HistoricalFxBackfillError(
                f"active ledger line {line_number} is invalid JSON"
            ) from exc
        if not isinstance(row, dict):
            raise HistoricalFxBackfillError(
                f"active ledger line {line_number} is not an object"
            )
        rows.append(row)
    return rows


def _is_match(record: dict, *, ticker: str, side: str, account_currency: str) -> bool:
    if str(record.get("mode", "")).strip().upper() != "IBKR_PAPER":
        return False
    if str(record.get("status", "")).strip().upper() != "FILLED":
        return False
    if str(record.get("ticker", "")).strip().upper() != ticker.strip().upper():
        return False
    if str(record.get("side", "")).strip().upper() != side.strip().upper():
        return False
    currency = str(record.get("currency", "")).strip().upper()
    if not currency or currency == account_currency.strip().upper():
        return False
    try:
        existing = float(record.get("fx_to_account_rate"))
    except (TypeError, ValueError):
        existing = 0.0
    return existing <= 0


def _record_exec_ids(record: dict) -> list[str]:
    ids: list[str] = []
    for row in list(record.get("broker_exec_fills") or []):
        if isinstance(row, dict):
            value = str(row.get("exec_id", "")).strip()
            if value and value not in ids:
                ids.append(value)
    for value in list(record.get("broker_exec_ids") or []):
        value = str(value).strip()
        if value and value not in ids:
            ids.append(value)
    return ids


def _independent_broker_execution_epoch(
    record: dict,
    *,
    execution_snapshot: IbkrPaperExecutionSnapshot | None,
    captured_evidence_path: Path,
) -> tuple[float | None, str]:
    """Best-effort: find any independent broker-reported execution time.

    Checked in order: a live ``reqExecutions`` snapshot, then the durable
    broker-provenance capture file. Returns ``(None, reason)`` if neither
    source has evidence for any of this record's exec_ids -- never a guess.
    """
    exec_ids = _record_exec_ids(record)
    if not exec_ids:
        return None, "target row has no exec_id to cross-check"

    if execution_snapshot is not None and execution_snapshot.ready:
        live_by_id = {
            row.exec_id: row for row in execution_snapshot.executions if row.exec_id
        }
        for exec_id in exec_ids:
            execution = live_by_id.get(exec_id)
            if execution is not None:
                epoch = _execution_reference_timestamp(execution.time)
                if epoch is not None:
                    return epoch, "live broker execution snapshot"

    captured = _load_captured_evidence_by_exec_id(captured_evidence_path)
    for exec_id in exec_ids:
        row = captured.get(exec_id)
        execution_row = row.get("execution") if row else None
        if execution_row:
            epoch = _execution_reference_timestamp(str(execution_row.get("time", "")))
            if epoch is not None:
                return epoch, "durably captured broker-provenance evidence"

    return (
        None,
        "no independent broker execution-time evidence (live or captured) was found",
    )


def _broker_quantity(account: IbkrPaperAccountSnapshot, *, symbol: str) -> float:
    matches = [
        position
        for position in account.positions
        if position.symbol == symbol and position.sec_type in {"STK", "ETF"}
    ]
    if len(matches) != 1:
        return 0.0
    return float(matches[0].quantity)


def _try_acquire_lock(lock_path: Path) -> bool:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _release_lock(lock_path: Path) -> None:
    try:
        lock_path.unlink()
    except OSError:
        pass


def backfill_open_position_historical_fx(
    *,
    ticker: str,
    side: str = "BUY",
    order_log_path: Path = Path("results/paper_orders.jsonl"),
    backup_dir: Path = Path("results/historical_fx_backfill_backups"),
    settings: PlatformSettings = SETTINGS,
    max_age_seconds: float = 3600.0,
    fx_rate_provider: FxRateProvider = preview_ibkr_paper_historical_fx_rate,
    execution_snapshot_provider: ExecutionSnapshotProvider = preview_ibkr_paper_execution_snapshot,
    account_snapshot_provider: AccountSnapshotProvider = preview_ibkr_paper_account_snapshot,
    captured_evidence_path: Path = DEFAULT_CAPTURED_EVIDENCE_PATH,
) -> HistoricalFxBackfillResult:
    lock_path = order_log_path.parent / f"{order_log_path.name}.fxbackfill.lock"
    if not _try_acquire_lock(lock_path):
        return HistoricalFxBackfillResult(
            False, "ledger is locked by a concurrent historical FX backfill run"
        )
    try:
        return _backfill_open_position_historical_fx_locked(
            ticker=ticker,
            side=side,
            order_log_path=order_log_path,
            backup_dir=backup_dir,
            settings=settings,
            max_age_seconds=max_age_seconds,
            fx_rate_provider=fx_rate_provider,
            execution_snapshot_provider=execution_snapshot_provider,
            account_snapshot_provider=account_snapshot_provider,
            captured_evidence_path=captured_evidence_path,
        )
    finally:
        _release_lock(lock_path)


def _backfill_open_position_historical_fx_locked(
    *,
    ticker: str,
    side: str,
    order_log_path: Path,
    backup_dir: Path,
    settings: PlatformSettings,
    max_age_seconds: float,
    fx_rate_provider: FxRateProvider,
    execution_snapshot_provider: ExecutionSnapshotProvider,
    account_snapshot_provider: AccountSnapshotProvider,
    captured_evidence_path: Path,
) -> HistoricalFxBackfillResult:
    original_text = order_log_path.read_text(encoding="utf-8") if order_log_path.exists() else ""
    records = _parse_jsonl(original_text)
    if not records:
        return HistoricalFxBackfillResult(
            False, "active ledger is empty; nothing to backfill"
        )

    account_currency = str(settings.account_currency).strip().upper()
    matches = [
        (index, record)
        for index, record in enumerate(records)
        if _is_match(
            record, ticker=ticker, side=side, account_currency=account_currency
        )
    ]
    if not matches:
        return HistoricalFxBackfillResult(
            False, f"no {side} {ticker} row is missing fx_to_account_rate"
        )
    if len(matches) != 1:
        raise HistoricalFxBackfillError(
            f"expected exactly one {side} {ticker} row missing fx_to_account_rate; "
            f"found {len(matches)}"
        )

    index, record = matches[0]
    symbol = _symbol_for_ticker(ticker)

    # Safeguard 3 (pre-check): refuse a flat/closed position. This tool is
    # for an open position only; a closed one belongs to the closed-position
    # repair tool.
    account = account_snapshot_provider()
    if not account.ready:
        return HistoricalFxBackfillResult(
            False, "broker Paper account snapshot is not ready"
        )
    if _broker_quantity(account, symbol=symbol) == 0.0:
        return HistoricalFxBackfillResult(
            False,
            f"{ticker} is broker-flat (quantity 0); this tool only repairs an "
            "open position -- use the closed-position repair tool instead",
        )

    created_at_raw = record.get("created_at")
    if not created_at_raw:
        raise HistoricalFxBackfillError(
            "target row has no created_at timestamp to anchor the backfill"
        )
    try:
        created_at = datetime.fromisoformat(str(created_at_raw))
    except ValueError as exc:
        raise HistoricalFxBackfillError(
            "target row created_at is not a valid timestamp"
        ) from exc

    # Safeguard 1: cross-check created_at against any independent broker
    # execution-time evidence this repository can still find. Round 2 of
    # independent review: when no such evidence exists at all, refuse to
    # write rather than trusting created_at alone -- checked before the
    # (network-bound) FX lookup so an unconfirmable row never reaches it.
    execution_snapshot = execution_snapshot_provider()
    broker_epoch, evidence_source = _independent_broker_execution_epoch(
        record,
        execution_snapshot=execution_snapshot,
        captured_evidence_path=captured_evidence_path,
    )
    if broker_epoch is None:
        return HistoricalFxBackfillResult(
            False,
            "no independent broker execution-time evidence exists to confirm "
            f"created_at; refusing to write a rate ({evidence_source})",
        )
    local_epoch = created_at.timestamp()
    skew = abs(local_epoch - broker_epoch)
    if skew > MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS:
        raise HistoricalFxBackfillError(
            "target row created_at differs from independently verified broker "
            f"execution time by {skew:.0f}s, exceeding the "
            f"{MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS:.0f}s tolerance"
        )
    timestamp_evidence = (
        f"created_at cross-checked against {evidence_source}; skew {skew:.1f}s"
    )

    zone = account_zone(settings)
    local_created_at = created_at.astimezone(zone)
    currency = str(record.get("currency", "")).strip().upper()
    reference_timestamp = local_epoch
    end_datetime = local_created_at.strftime("%Y%m%d %H:%M:%S") + f" {zone.key}"

    evidence = fx_rate_provider(
        base_currency=currency,
        quote_currency=account_currency,
        end_datetime=end_datetime,
        reference_timestamp=reference_timestamp,
        max_age_seconds=max_age_seconds,
    )
    if not evidence.ready or evidence.order_sent or evidence.rate is None:
        return HistoricalFxBackfillResult(
            False,
            "no usable historical FX evidence near the fill timestamp "
            f"(errors={list(evidence.errors)})",
            timestamp_evidence=timestamp_evidence,
        )

    # Safeguard 2/3 (re-check): the FX lookup above was network-bound.
    # Refuse to write if the ledger changed underneath us, or if the broker
    # position went flat, while that call was in flight -- rather than
    # blindly overwriting with our now-stale in-memory row index or
    # repairing a position that is no longer open.
    current_text = (
        order_log_path.read_text(encoding="utf-8") if order_log_path.exists() else ""
    )
    if current_text != original_text:
        return HistoricalFxBackfillResult(
            False,
            "active ledger changed while the historical FX rate was being "
            "retrieved; refusing to overwrite",
            timestamp_evidence=timestamp_evidence,
        )
    recheck_account = account_snapshot_provider()
    if not recheck_account.ready or _broker_quantity(recheck_account, symbol=symbol) == 0.0:
        return HistoricalFxBackfillResult(
            False,
            f"{ticker} broker position is no longer confirmed open as of the "
            "re-check immediately before writing; refusing to overwrite",
            timestamp_evidence=timestamp_evidence,
        )

    now = account_now(settings)
    repaired = dict(record)
    repaired["fx_to_account_rate"] = float(evidence.rate)
    repaired["fx_accounting_source"] = "historical-midpoint-backfill"
    repaired["fx_accounting_reference_timestamp"] = reference_timestamp
    repaired["fx_accounting_bar_timestamp"] = evidence.bar_timestamp
    repaired["fx_accounting_backfilled_at"] = now.isoformat(timespec="seconds")
    repaired["fx_accounting_timestamp_evidence"] = timestamp_evidence

    stamp = now.strftime("%Y%m%dT%H%M%S%z")
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = (
        backup_dir / f"paper_orders.before_historical_fx_backfill.{stamp}.jsonl"
    )
    if backup_path.exists():
        raise HistoricalFxBackfillError(
            "backup path already exists; refusing overwrite"
        )
    backup_path.write_text(original_text, encoding="utf-8")

    updated_records = list(records)
    updated_records[index] = repaired
    temporary = order_log_path.with_suffix(order_log_path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for row in updated_records:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    temporary.replace(order_log_path)

    return HistoricalFxBackfillResult(
        True,
        "genuine IBKR historical MIDPOINT FX rate was persisted without guessing",
        str(repaired.get("order_intent_id", "")).strip() or None,
        float(evidence.rate),
        evidence.bar_timestamp,
        backup_path,
        timestamp_evidence,
        order_sent=False,
    )


def main() -> int:
    result = backfill_open_position_historical_fx(ticker="AAPL", side="BUY")
    print("===== IBKR OPEN-POSITION HISTORICAL FX BACKFILL =====")
    print("CHANGED             :", result.changed)
    print("REASON              :", result.reason)
    print("FX RATE             :", result.fx_to_account_rate)
    print("BAR TIMESTAMP       :", result.bar_timestamp)
    print("TIMESTAMP EVIDENCE  :", result.timestamp_evidence)
    print("BACKUP PATH         :", result.backup_path)
    print("ORDER SENT          :", result.order_sent)
    return 0 if result.changed or result.reason.startswith("no ") else 2


if __name__ == "__main__":
    raise SystemExit(main())
