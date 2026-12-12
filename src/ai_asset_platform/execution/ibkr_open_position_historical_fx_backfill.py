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
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
from typing import Callable

from ai_asset_platform.brokers.ibkr_fx_historical import (
    IbkrHistoricalFxResult,
    preview_ibkr_paper_historical_fx_rate,
)
from ai_asset_platform.core.account_clock import account_now, account_zone
from ai_asset_platform.core.settings import PlatformSettings, SETTINGS

FxRateProvider = Callable[..., IbkrHistoricalFxResult]


@dataclass(frozen=True)
class HistoricalFxBackfillResult:
    changed: bool
    reason: str
    repaired_intent_id: str | None = None
    fx_to_account_rate: float | None = None
    bar_timestamp: float | None = None
    backup_path: Path | None = None
    order_sent: bool = False


class HistoricalFxBackfillError(ValueError):
    """Raised when a historical FX backfill cannot be proven safe."""


def _load_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows: list[dict] = []
    for line_number, raw in enumerate(
        path.read_text(encoding="utf-8", errors="strict").splitlines(), 1
    ):
        text = raw.strip()
        if not text:
            continue
        try:
            row = json.loads(text)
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


def backfill_open_position_historical_fx(
    *,
    ticker: str,
    side: str = "BUY",
    order_log_path: Path = Path("results/paper_orders.jsonl"),
    backup_dir: Path = Path("results/historical_fx_backfill_backups"),
    settings: PlatformSettings = SETTINGS,
    max_age_seconds: float = 3600.0,
    fx_rate_provider: FxRateProvider = preview_ibkr_paper_historical_fx_rate,
) -> HistoricalFxBackfillResult:
    records = _load_jsonl(order_log_path)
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

    zone = account_zone(settings)
    local_created_at = created_at.astimezone(zone)
    currency = str(record.get("currency", "")).strip().upper()
    reference_timestamp = created_at.timestamp()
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
        )

    now = account_now(settings)
    repaired = dict(record)
    repaired["fx_to_account_rate"] = float(evidence.rate)
    repaired["fx_accounting_source"] = "historical-midpoint-backfill"
    repaired["fx_accounting_reference_timestamp"] = reference_timestamp
    repaired["fx_accounting_bar_timestamp"] = evidence.bar_timestamp
    repaired["fx_accounting_backfilled_at"] = now.isoformat(timespec="seconds")

    stamp = now.strftime("%Y%m%dT%H%M%S%z")
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = (
        backup_dir / f"paper_orders.before_historical_fx_backfill.{stamp}.jsonl"
    )
    if backup_path.exists():
        raise HistoricalFxBackfillError(
            "backup path already exists; refusing overwrite"
        )
    original_text = order_log_path.read_text(encoding="utf-8")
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
        order_sent=False,
    )


def main() -> int:
    result = backfill_open_position_historical_fx(ticker="AAPL", side="BUY")
    print("===== IBKR OPEN-POSITION HISTORICAL FX BACKFILL =====")
    print("CHANGED        :", result.changed)
    print("REASON         :", result.reason)
    print("FX RATE        :", result.fx_to_account_rate)
    print("BAR TIMESTAMP  :", result.bar_timestamp)
    print("BACKUP PATH    :", result.backup_path)
    print("ORDER SENT     :", result.order_sent)
    return 0 if result.changed or result.reason.startswith("no ") else 2


if __name__ == "__main__":
    raise SystemExit(main())
