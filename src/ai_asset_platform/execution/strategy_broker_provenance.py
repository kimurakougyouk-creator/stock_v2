"""Independent broker-provenance verification for natural Paper strategy fills.

``strategy_profitability_evidence.py`` never connects to a broker: it treats
every local JSONL fill row and the local commission ledger as already-trusted
input, and its own comment is explicit that ``broker_provenance_verified`` may
only become True once a *separate* authenticated broker-provenance mechanism
exists. This module is that separate mechanism.

It independently re-queries the IBKR Paper account for executions,
commissions, and completed orders (reusing the existing, already-tested
read-only collectors in ``ibkr_execution_snapshot.py``,
``ibkr_commission_snapshot.py``, and ``ibkr_completed_order_evidence.py``)
and cross-checks every exec_id referenced by the exact natural-strategy fills
that ``strategy_profitability_evidence`` accounts for. A local ledger that
was hand-edited to look internally consistent cannot pass this check, because
the broker-reported symbol/side/currency/quantity, commission, and the
broker-side order's own ``orderRef`` (set at placement time -- see
``ibkr_paper_order_sender.py``) must independently match.

Read-only throughout. No order is ever created, changed, cancelled, retried,
or transmitted here, and no Live endpoint is ever contacted.
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable

from ai_asset_platform.brokers.ibkr_commission_snapshot import (
    DEFAULT_LEDGER_PATH as DEFAULT_COMMISSION_LEDGER_PATH,
    IbkrCommissionEvidence,
    IbkrPaperCommissionSnapshot,
    persist_commission_ledger,
    preview_ibkr_paper_commission_snapshot,
)
from ai_asset_platform.brokers.ibkr_completed_order_evidence import (
    IbkrCompletedOrderEvidence,
    IbkrPaperCompletedOrderSnapshot,
    preview_ibkr_paper_completed_orders,
)
from ai_asset_platform.brokers.ibkr_execution_snapshot import (
    IbkrExecutionEvidence,
    IbkrPaperExecutionSnapshot,
    preview_ibkr_paper_execution_snapshot,
)
from ai_asset_platform.brokers.ibkr_fx_historical import (
    preview_ibkr_paper_historical_fx_rate,
)
from ai_asset_platform.core.settings import SETTINGS
from ai_asset_platform.execution.ibkr_execution_reconcile import (
    _execution_reference_timestamp,
    _normalized_execution_time,
)
from ai_asset_platform.reports.strategy_profitability_evidence import (
    DEFAULT_COMMISSION_REPORT_PATH,
    DEFAULT_ORDER_LOG_PATH,
    StrategyProfitabilityEvidence,
    StrategyProfitabilityEvidenceError,
    _commission_index,
    _load_json_object,
    _load_jsonl,
    _blocked_input_evidence,
    build_strategy_profitability_evidence,
    exclude_tickers_with_unresolvable_accounting,
    select_and_dedupe_natural_strategy_fills,
)

# Natural-strategy fills are the only fills this module ever verifies (see
# select_and_dedupe_natural_strategy_fills), and those are recorded only by
# ibkr_signal_runtime.py's synchronous call to legacy_fill_sync.record_confirmed_fill
# immediately after the broker's own execDetails callback -- never by the
# separate, asynchronous broker-recovery reconciliation path. The only
# expected gap between a fill's local created_at and the broker's own
# execution.time is therefore processing latency/clock drift, not a batch
# delay. This bound is generous enough to absorb that latency while still
# rejecting any hour/day-scale tampering relevant to the promotion policy's
# observation-span/evidence-age thresholds.
MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS = 300.0

FxRateFetcher = Callable[[str, str, float, str], "float | None"]

# Durable, append-only store of broker-provenance evidence captured
# immediately after a natural fill, while the Paper Gateway still holds that
# session's in-memory execution/commission/completed-order history. IBKR's
# own daily Gateway auto-restart (and any undocumented API retention window)
# can make that history permanently unavailable to a later live requery, so
# this file is the only way such evidence survives past that restart. It is
# only ever written by capture_broker_provenance_evidence_for_fill, each line
# keyed by exec_id, and only ever read back as a fallback for an exec_id a
# live, successfully-connected snapshot can no longer see -- never used to
# override a row a live query DOES still return.
DEFAULT_CAPTURED_EVIDENCE_PATH = Path("results/broker_provenance_captured_evidence.jsonl")

DEFAULT_CAPTURE_MAX_ATTEMPTS = 6
DEFAULT_CAPTURE_RETRY_INTERVAL_SECONDS = 10.0


def _load_captured_evidence_by_exec_id(path: Path) -> dict[str, dict]:
    if not path.exists():
        return {}
    captured: dict[str, dict] = {}
    try:
        with path.open("r", encoding="utf-8") as file:
            for line in file:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                exec_id = str(row.get("exec_id", "")).strip()
                if exec_id:
                    captured[exec_id] = row
    except OSError:
        return {}
    return captured


def _append_captured_evidence(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _augment_snapshot_with_captured_evidence(
    execution_snapshot: IbkrPaperExecutionSnapshot,
    commission_snapshot: IbkrPaperCommissionSnapshot,
    completed_order_snapshot: IbkrPaperCompletedOrderSnapshot,
    *,
    needed_exec_ids: Iterable[str],
    captured_evidence_path: Path = DEFAULT_CAPTURED_EVIDENCE_PATH,
) -> tuple[
    IbkrPaperExecutionSnapshot, IbkrPaperCommissionSnapshot, IbkrPaperCompletedOrderSnapshot
]:
    """Restore exec_ids a live snapshot can no longer see from the durable store.

    Only ever adds a row for an exec_id a live, already-connected snapshot is
    missing; never replaces a row the live snapshot DOES return, and never
    changes the ``connected``/``ready`` state of a snapshot that failed to
    connect at all -- that case stays fail-closed exactly as before.
    """
    needed = {str(value).strip() for value in needed_exec_ids if str(value).strip()}
    if not needed:
        return execution_snapshot, commission_snapshot, completed_order_snapshot

    live_executions_by_id = {
        row.exec_id: row for row in execution_snapshot.executions if row.exec_id
    }
    live_commission_ids = {row.exec_id for row in commission_snapshot.commissions if row.exec_id}
    live_perm_ids = {row.perm_id for row in completed_order_snapshot.orders}
    missing_executions = needed - set(live_executions_by_id)
    missing_commissions = needed - live_commission_ids

    captured = _load_captured_evidence_by_exec_id(captured_evidence_path)

    # A completed order is keyed by perm_id, not exec_id, so "missing" must be
    # determined per exec_id via whichever execution row (live, or otherwise
    # the captured one) carries that exec_id's perm_id -- not merely gated on
    # whether the execution/commission rows themselves are missing. Otherwise
    # an exec_id whose execution and commission are both live, but whose
    # completed order the Gateway has already lost, would never be restored.
    missing_completed_orders: set[str] = set()
    for exec_id in needed:
        live_execution = live_executions_by_id.get(exec_id)
        perm_id = live_execution.perm_id if live_execution is not None else None
        if perm_id is None:
            captured_row = captured.get(exec_id)
            captured_execution = captured_row.get("execution") if captured_row else None
            if captured_execution:
                perm_id = captured_execution.get("perm_id")
        if perm_id is None or perm_id not in live_perm_ids:
            missing_completed_orders.add(exec_id)

    if not missing_executions and not missing_commissions and not missing_completed_orders:
        return execution_snapshot, commission_snapshot, completed_order_snapshot

    added_executions: list[IbkrExecutionEvidence] = []
    added_commissions: list[IbkrCommissionEvidence] = []
    added_completed_orders: list[IbkrCompletedOrderEvidence] = []
    seen_perm_ids = set(live_perm_ids)

    for exec_id in missing_executions | missing_commissions | missing_completed_orders:
        row = captured.get(exec_id)
        if row is None:
            continue
        if exec_id in missing_executions and row.get("execution"):
            try:
                added_executions.append(IbkrExecutionEvidence(**row["execution"]))
            except TypeError:
                continue
        if exec_id in missing_commissions and row.get("commission"):
            try:
                added_commissions.append(IbkrCommissionEvidence(**row["commission"]))
            except TypeError:
                pass
        if exec_id in missing_completed_orders:
            completed_row = row.get("completed_order")
            if completed_row:
                try:
                    candidate = IbkrCompletedOrderEvidence(**completed_row)
                except TypeError:
                    continue
                if candidate.perm_id not in seen_perm_ids:
                    added_completed_orders.append(candidate)
                    seen_perm_ids.add(candidate.perm_id)

    if not added_executions and not added_commissions and not added_completed_orders:
        return execution_snapshot, commission_snapshot, completed_order_snapshot

    if added_executions:
        execution_snapshot = replace(
            execution_snapshot,
            executions=execution_snapshot.executions + tuple(added_executions),
        )
    if added_commissions:
        commission_snapshot = replace(
            commission_snapshot,
            commissions=commission_snapshot.commissions + tuple(added_commissions),
        )
    if added_completed_orders:
        completed_order_snapshot = replace(
            completed_order_snapshot,
            orders=completed_order_snapshot.orders + tuple(added_completed_orders),
        )
    return execution_snapshot, commission_snapshot, completed_order_snapshot


@dataclass(frozen=True)
class BrokerProvenanceResult:
    verified: bool
    blockers: tuple[str, ...]
    verified_fill_count: int
    total_fill_count: int


def _symbol_for_ticker(ticker: str) -> str:
    normalized = str(ticker).strip().upper()
    return "9432" if normalized == "9432.T" else normalized


def _local_created_at_timestamp(record: dict) -> float | None:
    raw = record.get("created_at")
    try:
        parsed = datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def default_fx_rate_fetcher(
    base_currency: str,
    quote_currency: str,
    reference_timestamp: float,
    end_datetime: str,
    *,
    timeout: float = 10.0,
) -> float | None:
    """Independently resolve a broker historical FX rate near a fill's exec time.

    Reuses the existing read-only ``preview_ibkr_paper_historical_fx_rate``
    collector (already used by the natural-strategy reconciliation path in
    ``ibkr_execution_reconcile.py``) instead of inventing a new FX source.
    """
    evidence = preview_ibkr_paper_historical_fx_rate(
        base_currency=base_currency,
        quote_currency=quote_currency,
        end_datetime=end_datetime,
        reference_timestamp=reference_timestamp,
        timeout=timeout,
    )
    if evidence.ready and evidence.rate is not None and float(evidence.rate) > 0:
        return float(evidence.rate)
    return None


def verify_broker_provenance_for_strategy_fills(
    strategy_fills: Iterable[dict],
    *,
    execution_snapshot: IbkrPaperExecutionSnapshot,
    commission_snapshot: IbkrPaperCommissionSnapshot,
    completed_order_snapshot: IbkrPaperCompletedOrderSnapshot,
    local_commission_report: dict | None,
    account_currency: str,
    fx_rate_fetcher: FxRateFetcher,
) -> BrokerProvenanceResult:
    """Cross-check local natural-strategy fills against independent broker evidence.

    Every ``broker_exec_fills`` row on every fill must match exactly one
    broker execution row (same symbol/side/currency/quantity, STK only) that
    also carries exactly one broker commission row in the same currency and
    amount as the local commission ledger entry for that exec_id, and whose
    local ``created_at`` is within
    ``MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS`` of the broker's own
    execution time. The matched quantities must sum to the fill's full share
    count, the broker's quantity-weighted average execution price must equal
    the fill's local ``reference_price`` exactly, and, for any fill whose
    currency differs from ``account_currency``, the local
    ``fx_to_account_rate`` must equal an independently fetched broker
    historical FX rate exactly.

    Every matched execution's own ``orderRef`` (IBKR's immutable,
    broker-persisted field, set at order placement -- see
    ``ibkr_paper_order_sender.py`` -- and now also captured directly off the
    broker's execDetails callback, see ``ibkr_execution_snapshot.py``'s
    ``IbkrExecutionEvidence.order_ref``) must also equal the fill's own
    ``order_intent_id``. Two independent broker-side sources can carry this
    orderRef: the execution record itself (``execution.order_ref``) and the
    broker's completed-order history (``completed_order.order_ref``, via
    ``reqCompletedOrders``). The execution-record source is preferred because
    it arrives on the same already-reliable callback that supplies exec_id and
    perm_id; the completed-order history has been observed empty or
    transiently unavailable even moments after a genuine fill. Precedence:

    - If the execution record carries a non-empty ``order_ref``, it alone is
      sufficient to pass this check (subject to matching ``order_intent_id``
      exactly). The completed-order snapshot is not required to be ready or
      to contain this order in that case. If the completed-order snapshot
      *does* also carry a value for this order, it must agree with the
      execution-record value -- any disagreement between the two independent
      sources fails closed as an explicit conflict, never silently dropped.
    - If the execution record's ``order_ref`` is empty, this check falls back
      to the completed-order snapshot exactly as before: the snapshot must be
      ready and must contain a matching, non-empty, exactly-equal orderRef
      for this order's perm_id.
    - If neither source supplies a usable orderRef, the fill fails closed as
      missing evidence.

    Missing, mismatched, or conflicting evidence fails closed; nothing is
    guessed, back-filled, or tolerance-rounded (other than the bounded,
    justified clock-skew tolerance above).

    Checking identity (symbol/side/currency/quantity) alone is not enough: a
    local fill whose ``reference_price``, commission amount, timestamp, or FX
    rate was edited after the fact would still carry a matching exec_id and
    would otherwise pass unnoticed, silently corrupting the net-PnL evidence
    (and the promotion policy's time-based thresholds) this provenance check
    exists to protect. Nor is matching every field alone enough: without the
    ``orderRef`` check, an entirely unrelated real Paper trade could be
    relabeled locally with a ``signal-runner:`` intent and would pass this
    check as long as its own true symbol/side/currency/quantity/price/
    timestamp/commission happened to be copied correctly, since none of those
    fields say anything about *why* the order was placed.
    """
    normalized_account_currency = str(account_currency).strip().upper()
    fills = [record for record in strategy_fills if isinstance(record, dict)]
    blockers: list[str] = []

    if not execution_snapshot.ready:
        blockers.append("Paper execution snapshot is not ready")
    if not commission_snapshot.ready:
        blockers.append("Paper commission snapshot is not ready")
    if blockers:
        return BrokerProvenanceResult(False, tuple(blockers), 0, len(fills))
    # Unlike the execution/commission snapshots above, an unready
    # completed-order snapshot does not blanket-fail every fill here: a fill
    # whose execution record already carries its own orderRef (see the
    # per-fill orderRef precedence below) can still be verified without it.
    # A fill that has no execution-record orderRef and therefore needs the
    # completed-order snapshot fails per-fill, with an explicit reason,
    # further down -- never silently.
    completed_order_snapshot_unready = not completed_order_snapshot.ready
    if not fills:
        return BrokerProvenanceResult(
            False, ("no natural strategy fills were supplied",), 0, 0
        )

    try:
        if local_commission_report is None:
            raise StrategyProfitabilityEvidenceError(
                "no local commission ledger was supplied"
            )
        local_commissions = _commission_index(local_commission_report)
    except StrategyProfitabilityEvidenceError as exc:
        return BrokerProvenanceResult(
            False,
            (
                "local commission ledger is unreadable; cannot verify broker "
                f"commission amounts: {exc}",
            ),
            0,
            len(fills),
        )

    executions_by_id: dict[str, IbkrExecutionEvidence] = {}
    for row in execution_snapshot.executions:
        exec_id = str(row.exec_id or "").strip()
        if not exec_id:
            continue
        previous = executions_by_id.get(exec_id)
        if previous is not None and previous != row:
            blockers.append(f"conflicting broker execution rows for exec_id={exec_id}")
            continue
        executions_by_id[exec_id] = row
    commissions_by_id = {row.exec_id: row for row in commission_snapshot.commissions}
    completed_orders_by_perm_id: dict[int, IbkrCompletedOrderEvidence] = {}
    for row in completed_order_snapshot.orders:
        previous = completed_orders_by_perm_id.get(row.perm_id)
        if previous is not None and previous != row:
            blockers.append(f"conflicting broker completed-order rows for perm_id={row.perm_id}")
            continue
        completed_orders_by_perm_id[row.perm_id] = row

    verified_fill_count = 0
    for position, record in enumerate(fills, start=1):
        ticker = str(record.get("ticker", "")).strip().upper()
        side = str(record.get("side", "")).strip().upper()
        currency = str(record.get("currency", "")).strip().upper()
        order_intent_id = str(record.get("order_intent_id", "")).strip()
        if not order_intent_id:
            blockers.append(f"strategy fill #{position} is missing order_intent_id")
            continue
        try:
            shares = Decimal(str(int(record.get("shares"))))
        except (TypeError, ValueError):
            blockers.append(f"strategy fill #{position} has invalid shares")
            continue
        try:
            reference_price = Decimal(str(record.get("reference_price")))
        except InvalidOperation:
            blockers.append(f"strategy fill #{position} has an invalid reference_price")
            continue
        local_created_at_epoch = _local_created_at_timestamp(record)
        if local_created_at_epoch is None:
            blockers.append(
                f"strategy fill #{position} is missing a valid timezone-aware created_at"
            )
            continue

        raw_exec_fills = record.get("broker_exec_fills")
        if not isinstance(raw_exec_fills, list) or not raw_exec_fills:
            blockers.append(f"strategy fill #{position} is missing broker_exec_fills")
            continue

        symbol = _symbol_for_ticker(ticker)
        matched_total = Decimal("0")
        matched_price_times_quantity = Decimal("0")
        first_execution_time: str | None = None
        fill_blocked = False
        for raw_fill in raw_exec_fills:
            if not isinstance(raw_fill, dict):
                fill_blocked = True
                blockers.append(f"strategy fill #{position} has an invalid execution row")
                continue
            exec_id = str(raw_fill.get("exec_id", "")).strip()
            execution = executions_by_id.get(exec_id)
            if execution is None:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} was not found in the "
                    "broker execution snapshot"
                )
                continue
            if (
                execution.symbol != symbol
                or execution.side != side
                or execution.currency != currency
                or execution.sec_type != "STK"
            ):
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} broker execution identity "
                    "does not match the local fill"
                )
                continue
            broker_execution_epoch = _execution_reference_timestamp(execution.time)
            if broker_execution_epoch is None:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} has an unparseable "
                    "broker execution time"
                )
                continue
            if (
                abs(local_created_at_epoch - broker_execution_epoch)
                > MAX_LOCAL_VS_BROKER_TIMESTAMP_SKEW_SECONDS
            ):
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} local created_at does "
                    "not match the broker execution time within tolerance"
                )
                continue
            if first_execution_time is None:
                first_execution_time = (
                    _normalized_execution_time(execution.time) or execution.time
                )
            execution_order_ref = str(execution.order_ref or "").strip()
            completed_order = completed_orders_by_perm_id.get(execution.perm_id)
            completed_order_ref = (
                str(completed_order.order_ref or "").strip() if completed_order is not None else ""
            )
            if execution_order_ref:
                if execution_order_ref != order_intent_id:
                    fill_blocked = True
                    blockers.append(
                        f"strategy fill #{position} exec_id={exec_id} execution-record "
                        "orderRef does not match the local order_intent_id"
                    )
                    continue
                if completed_order_ref and completed_order_ref != execution_order_ref:
                    fill_blocked = True
                    blockers.append(
                        f"strategy fill #{position} exec_id={exec_id} completed-order "
                        "orderRef conflicts with the execution-record orderRef"
                    )
                    continue
                # Verified via the execution-record orderRef; the
                # completed-order snapshot is not required to be ready or to
                # contain this order.
            else:
                if completed_order_snapshot_unready:
                    fill_blocked = True
                    blockers.append(
                        f"strategy fill #{position} exec_id={exec_id} has no "
                        "execution-record orderRef, and the broker completed-order "
                        "snapshot is not ready to verify its order_intent_id"
                    )
                    continue
                if completed_order is None:
                    fill_blocked = True
                    blockers.append(
                        f"strategy fill #{position} exec_id={exec_id} has no "
                        "execution-record orderRef and no matching broker "
                        "completed-order evidence to verify its order_intent_id"
                    )
                    continue
                if not completed_order_ref or completed_order_ref != order_intent_id:
                    fill_blocked = True
                    blockers.append(
                        f"strategy fill #{position} exec_id={exec_id} broker order "
                        "orderRef does not match the local order_intent_id"
                    )
                    continue
            commission = commissions_by_id.get(exec_id)
            if commission is None:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} is missing broker "
                    "commission evidence"
                )
                continue
            if commission.currency != currency:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} broker commission "
                    "currency does not match the fill"
                )
                continue
            local_commission = local_commissions.get(exec_id)
            if local_commission is None:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} has no local "
                    "commission ledger entry to cross-check"
                )
                continue
            local_commission_amount, local_commission_currency = local_commission
            try:
                broker_commission_amount = Decimal(str(commission.commission))
            except InvalidOperation:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} has a non-finite "
                    "broker commission amount"
                )
                continue
            if (
                local_commission_currency != currency
                or broker_commission_amount != local_commission_amount
            ):
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} broker commission "
                    "amount does not match the local commission ledger"
                )
                continue
            try:
                local_shares = Decimal(str(raw_fill.get("shares")))
                broker_shares = Decimal(str(execution.quantity))
                broker_price = Decimal(str(execution.price))
            except InvalidOperation:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} has a non-finite "
                    "share quantity or price"
                )
                continue
            if broker_shares != local_shares:
                fill_blocked = True
                blockers.append(
                    f"strategy fill #{position} exec_id={exec_id} broker quantity does "
                    "not match the local quantity"
                )
                continue
            matched_total += local_shares
            matched_price_times_quantity += local_shares * broker_price

        if fill_blocked:
            continue
        if matched_total != shares:
            blockers.append(
                f"strategy fill #{position} matched broker quantity does not equal "
                "the total fill shares"
            )
            continue
        weighted_average_price = matched_price_times_quantity / matched_total
        if weighted_average_price != reference_price:
            blockers.append(
                f"strategy fill #{position} broker quantity-weighted average execution "
                "price does not match the local reference_price"
            )
            continue

        if currency != normalized_account_currency:
            raw_fx_rate = record.get("fx_to_account_rate")
            try:
                local_fx_rate = Decimal(str(raw_fx_rate))
            except InvalidOperation:
                blockers.append(
                    f"strategy fill #{position} has an invalid fx_to_account_rate "
                    "for a foreign-currency fill"
                )
                continue
            assert first_execution_time is not None  # guaranteed by matched_total == shares
            reference_epoch = _execution_reference_timestamp(first_execution_time)
            if reference_epoch is None:
                blockers.append(
                    f"strategy fill #{position} has no parseable broker execution "
                    "time to anchor an independent FX check"
                )
                continue
            broker_fx_rate = fx_rate_fetcher(
                currency, normalized_account_currency, reference_epoch, first_execution_time
            )
            if broker_fx_rate is None:
                blockers.append(
                    f"strategy fill #{position} independent broker FX evidence for "
                    f"{currency}->{normalized_account_currency} near the fill time "
                    "is unavailable"
                )
                continue
            try:
                broker_fx_rate_decimal = Decimal(str(broker_fx_rate))
            except InvalidOperation:
                blockers.append(
                    f"strategy fill #{position} broker FX rate is non-finite"
                )
                continue
            if broker_fx_rate_decimal != local_fx_rate:
                blockers.append(
                    f"strategy fill #{position} local fx_to_account_rate does not "
                    "match the independently fetched broker FX rate"
                )
                continue

        verified_fill_count += 1

    verified = not blockers and verified_fill_count == len(fills)
    return BrokerProvenanceResult(verified, tuple(blockers), verified_fill_count, len(fills))


def collect_and_verify_broker_provenance(
    strategy_fills: Iterable[dict],
    *,
    local_commission_report: dict | None,
    account_currency: str | None = None,
    timeout: float = 10.0,
    captured_evidence_path: Path = DEFAULT_CAPTURED_EVIDENCE_PATH,
) -> BrokerProvenanceResult:
    """Connect to the Paper broker and verify the supplied natural strategy fills.

    This is the only function in this module that opens a broker socket
    unconditionally. It never creates, changes, cancels, retries, or
    transmits an order, and it never contacts a Live endpoint (the underlying
    collectors are hardcoded to the Paper gateway/TWS ports). For any
    foreign-currency fill, ``verify_broker_provenance_for_strategy_fills``
    opens one additional read-only historical-FX socket per fill via the
    injected ``fx_rate_fetcher``.
    """
    normalized_account_currency = str(account_currency or SETTINGS.account_currency)
    fills = list(strategy_fills)
    execution_snapshot = preview_ibkr_paper_execution_snapshot(timeout=timeout)
    commission_snapshot = preview_ibkr_paper_commission_snapshot(timeout=timeout)
    completed_order_snapshot = preview_ibkr_paper_completed_orders(timeout=timeout)

    needed_exec_ids = {
        str(exec_row.get("exec_id", "")).strip()
        for fill in fills
        if isinstance(fill, dict)
        for exec_row in list(fill.get("broker_exec_fills") or [])
        if isinstance(exec_row, dict)
    }
    execution_snapshot, commission_snapshot, completed_order_snapshot = (
        _augment_snapshot_with_captured_evidence(
            execution_snapshot,
            commission_snapshot,
            completed_order_snapshot,
            needed_exec_ids=needed_exec_ids,
            captured_evidence_path=captured_evidence_path,
        )
    )

    def _fetch_fx_rate(
        base_currency: str,
        quote_currency: str,
        reference_timestamp: float,
        end_datetime: str,
    ) -> float | None:
        return default_fx_rate_fetcher(
            base_currency,
            quote_currency,
            reference_timestamp,
            end_datetime,
            timeout=timeout,
        )

    return verify_broker_provenance_for_strategy_fills(
        fills,
        execution_snapshot=execution_snapshot,
        commission_snapshot=commission_snapshot,
        completed_order_snapshot=completed_order_snapshot,
        local_commission_report=local_commission_report,
        account_currency=normalized_account_currency,
        fx_rate_fetcher=_fetch_fx_rate,
    )


def capture_broker_provenance_evidence_for_fill(
    fill: dict,
    *,
    local_commission_report: dict | None,
    account_currency: str | None = None,
    timeout: float = 10.0,
    max_attempts: int = DEFAULT_CAPTURE_MAX_ATTEMPTS,
    retry_interval_seconds: float = DEFAULT_CAPTURE_RETRY_INTERVAL_SECONDS,
    captured_evidence_path: Path = DEFAULT_CAPTURED_EVIDENCE_PATH,
    commission_ledger_path: Path = DEFAULT_COMMISSION_LEDGER_PATH,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> BrokerProvenanceResult:
    """Durably capture broker-provenance evidence for ONE just-confirmed natural fill.

    Intended to be called once, synchronously, right after
    ``legacy_fill_sync.record_confirmed_fill`` durably records a natural
    Paper fill -- while the Paper Gateway still holds this session's
    in-memory execution/commission/completed-order history, and well before
    any later same-day or next-day Gateway auto-restart could erase it (see
    the 2026-11-27 AAPL fill, whose evidence was lost to exactly that
    restart because nothing captured it beforehand).

    IBKR's own execution and commission reports can arrive a few seconds
    apart, so this retries a bounded number of times rather than giving up
    on the first empty commission read. Every row actually observed is
    persisted to ``captured_evidence_path`` even if the fill's other rows
    never arrive within the retry budget -- a partial capture is still real,
    independently-fetched broker evidence and must not be discarded. Nothing
    is ever fabricated: if a row never appears, the final verification
    below simply stays BLOCKED for this fill, exactly as it would without
    this function ever having run.

    Once this call's retries settle, each exec_id's FINAL observed
    commission row (not any earlier, possibly-preliminary value from an
    earlier attempt) is merged into the local accounting commission ledger
    (``persist_commission_ledger`` / ``commission_ledger_path``) -- the
    ledger ``strategy_profitability_evidence`` reads for net-of-fee PnL --
    so a future fee-aware close does not depend on someone remembering to
    run the manual one-shot commission-snapshot tool before IBKR's own
    commission report ages out, exactly as it did for the 2026-11-27 AAPL
    fill. This merge is append-only, fails closed on a genuine conflicting
    value for the same exec_id (never silently overwritten), and a failure
    to merge is swallowed exactly like any other best-effort capture
    failure here -- it never blocks order confirmation or discards the row
    this function already persisted to ``captured_evidence_path``.

    The final verification below never trusts the ``local_commission_report``
    argument: it is always discarded and replaced with a fresh read of
    ``commission_ledger_path`` taken after the merge above, whatever that
    read produces -- the real content if it parses, or ``None`` if the
    file does not exist yet or fails to parse. A caller-supplied value is
    never substituted in any of those cases, so a stale pre-call snapshot
    can never produce a false pass, and a save failure, a not-yet-created
    ledger, and an unreadable ledger all collapse to the same outcome:
    unconfirmed. The ``local_commission_report`` parameter is kept for
    backward compatibility with existing callers and tests but has no
    effect on this function's own return value.

    Read-only throughout; never creates, changes, cancels, retries, or
    transmits an order, and never contacts a Live endpoint. Never raises --
    any exception is a best-effort capture failure, not a Paper order
    failure, since this always runs after the order is already confirmed.
    """
    needed_exec_ids = {
        str(row.get("exec_id", "")).strip()
        for row in list(fill.get("broker_exec_fills") or [])
        if isinstance(row, dict) and str(row.get("exec_id", "")).strip()
    }
    normalized_account_currency = str(account_currency or SETTINGS.account_currency)
    if not needed_exec_ids:
        return BrokerProvenanceResult(
            False, ("fill has no broker_exec_fills to capture",), 0, 1
        )

    def _is_complete(entry: dict) -> bool:
        return (
            entry["execution"] is not None
            and entry["commission"] is not None
            and entry["completed_order"] is not None
        )

    def _signature(entry: dict):
        # Compares the actual evidence objects, not merely which fields are
        # populated -- a later attempt observing a *different* value for an
        # already-populated field (e.g. a corrected commission report) must
        # still be persisted, not silently dropped just because something
        # was already on file for that field.
        return (entry["execution"], entry["commission"], entry["completed_order"])

    # Seed from whatever a previous call (possibly interrupted mid-retry, or
    # completed with some rows still missing) already persisted, so a partial
    # capture can be completed by a later call instead of being treated as
    # permanently done the moment any row for its exec_id exists on disk.
    existing_rows = _load_captured_evidence_by_exec_id(captured_evidence_path)
    collected: dict[str, dict] = {}
    persisted_signature: dict[str, tuple] = {}
    for exec_id in needed_exec_ids:
        existing_row = existing_rows.get(exec_id)
        entry = collected.setdefault(
            exec_id, {"execution": None, "commission": None, "completed_order": None}
        )
        if existing_row is None:
            continue
        if existing_row.get("execution"):
            try:
                entry["execution"] = IbkrExecutionEvidence(**existing_row["execution"])
            except TypeError:
                pass
        if existing_row.get("commission"):
            try:
                entry["commission"] = IbkrCommissionEvidence(**existing_row["commission"])
            except TypeError:
                pass
        if existing_row.get("completed_order"):
            try:
                entry["completed_order"] = IbkrCompletedOrderEvidence(**existing_row["completed_order"])
            except TypeError:
                pass
        persisted_signature[exec_id] = _signature(entry)

    execution_snapshot: IbkrPaperExecutionSnapshot | None = None
    commission_snapshot: IbkrPaperCommissionSnapshot | None = None
    completed_order_snapshot: IbkrPaperCompletedOrderSnapshot | None = None

    for attempt in range(1, max_attempts + 1):
        execution_snapshot = preview_ibkr_paper_execution_snapshot(timeout=timeout)
        commission_snapshot = preview_ibkr_paper_commission_snapshot(timeout=timeout)
        completed_order_snapshot = preview_ibkr_paper_completed_orders(timeout=timeout)

        executions_by_id = {
            row.exec_id: row for row in execution_snapshot.executions if row.exec_id
        }
        commissions_by_id = {
            row.exec_id: row for row in commission_snapshot.commissions if row.exec_id
        }
        # A commission collector that reports a duplicate-conflict for this
        # exec_id has already failed closed (snapshot.ready is False) -- the
        # single retained row it still exposes in .commissions must never be
        # captured as though it were a trustworthy, unconflicted reading,
        # since a later restoration from the durable store would otherwise
        # resurrect it into a fresh snapshot with no conflict record at all.
        # The rejection is enforced on every attempt (not merely the first
        # time it is seen), so a commission accepted before the conflict
        # was detected is retroactively cleared rather than left in place.
        conflicted_exec_ids = {
            exec_id
            for exec_id in needed_exec_ids
            if any(
                f"exec_id={exec_id}" in conflict
                for conflict in commission_snapshot.duplicate_conflicts
            )
        }
        # Mirror verify_broker_provenance_for_strategy_fills' own conflict
        # detection for completed orders: two different rows sharing one
        # perm_id are never resolved by picking either one, and must never
        # be captured either -- same reasoning as the commission case above.
        completed_by_perm_id: dict[int, IbkrCompletedOrderEvidence] = {}
        conflicted_perm_ids: set[int] = set()
        for row in completed_order_snapshot.orders:
            previous = completed_by_perm_id.get(row.perm_id)
            if previous is not None and previous != row:
                conflicted_perm_ids.add(row.perm_id)
                continue
            completed_by_perm_id[row.perm_id] = row

        for exec_id in needed_exec_ids:
            entry = collected[exec_id]
            if _is_complete(entry):
                continue
            execution_row = executions_by_id.get(exec_id)
            if execution_row is not None:
                entry["execution"] = execution_row
            if exec_id in conflicted_exec_ids:
                entry["commission"] = None
            else:
                commission_row = commissions_by_id.get(exec_id)
                if commission_row is not None:
                    entry["commission"] = commission_row
            perm_id_source = execution_row if execution_row is not None else entry["execution"]
            if perm_id_source is not None:
                if perm_id_source.perm_id in conflicted_perm_ids:
                    entry["completed_order"] = None
                else:
                    completed_row = completed_by_perm_id.get(perm_id_source.perm_id)
                    if completed_row is not None:
                        entry["completed_order"] = completed_row

        # Persist every row that newly gained evidence THIS attempt, before
        # sleeping or looping into another collector call that could itself
        # raise -- so a crash, restart, or exception never discards evidence
        # that was already independently observed from the broker.
        for exec_id in needed_exec_ids:
            entry = collected[exec_id]
            if entry["execution"] is None:
                continue
            signature = _signature(entry)
            if persisted_signature.get(exec_id) == signature:
                continue
            payload = {
                "exec_id": exec_id,
                "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "order_intent_id": str(fill.get("order_intent_id", "")),
                "execution": asdict(entry["execution"]),
                "commission": asdict(entry["commission"]) if entry["commission"] is not None else None,
                "completed_order": (
                    asdict(entry["completed_order"]) if entry["completed_order"] is not None else None
                ),
            }
            _append_captured_evidence(captured_evidence_path, payload)
            persisted_signature[exec_id] = signature

        all_complete = all(_is_complete(collected[exec_id]) for exec_id in needed_exec_ids)
        if all_complete or attempt == max_attempts:
            break
        sleep_fn(retry_interval_seconds)

    # Sync commission into the accounting ledger exactly once, using each
    # exec_id's FINAL observed value -- not per-attempt. IBKR's commission
    # report can arrive as a preliminary value that a later attempt
    # corrects (see test_capture_persists_a_changed_commission_value_not_
    # just_its_presence); persisting per-attempt would write the
    # preliminary value first and then have the ledger's own fail-closed
    # conflict detection permanently reject the correction, leaving net
    # PnL silently wrong instead of merely incomplete.
    for exec_id in needed_exec_ids:
        commission_row = collected[exec_id]["commission"]
        if commission_row is None:
            continue
        try:
            persist_commission_ledger(
                IbkrPaperCommissionSnapshot(
                    connected=True,
                    endpoint_port=None,
                    commissions=(commission_row,),
                ),
                ledger_path=commission_ledger_path,
            )
        except (ValueError, TimeoutError, OSError):
            # Best-effort only -- a genuine conflicting ledger row, lock
            # contention outlasting persist_commission_ledger's own bounded
            # retry, or any other known merge failure must never discard
            # the captured-evidence row already persisted above, and must
            # never block order confirmation (this always runs after the
            # fill is already recorded). Deliberately narrower than a bare
            # `except Exception` so an unexpected bug in this new code path
            # is not silently masked here too -- it still cannot reach
            # order confirmation, because the caller of this whole function
            # already wraps it in its own best-effort guard. A conflict
            # here means the ledger disagrees with this exec_id's final
            # commission and needs manual review -- exactly as fail-closed
            # as persist_commission_ledger already is for the manual
            # ibkr_commission_evidence_once.sh path.
            pass

    # Codex finding on PR #386 (round 2): local_commission_report, as
    # passed in by the caller, is a snapshot taken BEFORE this call --
    # from the exact same file this call may have just written to above.
    # Re-reading commission_ledger_path fresh and ALWAYS using that result
    # (never falling back to the caller's stale parameter, even when the
    # fresh read comes back empty) is the only way to guarantee a pass
    # can never be granted on old information: a successful write now
    # verifies correctly against what was actually just written; a failed
    # write, a ledger that does not exist yet, and a ledger that fails to
    # parse all collapse to the SAME unconfirmed state (local_commission_report
    # = None), because none of those three are "the ledger agrees with
    # the broker" -- they are all simply "not yet confirmed," and must be
    # indistinguishable from each other here. The caller-supplied
    # parameter is deliberately never trusted for this decision once this
    # function has had the chance to check the real, current file itself.
    try:
        local_commission_report = _load_json_object(commission_ledger_path)
    except StrategyProfitabilityEvidenceError:
        local_commission_report = None

    assert execution_snapshot is not None
    assert commission_snapshot is not None
    assert completed_order_snapshot is not None
    execution_snapshot, commission_snapshot, completed_order_snapshot = (
        _augment_snapshot_with_captured_evidence(
            execution_snapshot,
            commission_snapshot,
            completed_order_snapshot,
            needed_exec_ids=needed_exec_ids,
            captured_evidence_path=captured_evidence_path,
        )
    )

    def _fetch_fx_rate(
        base_currency: str,
        quote_currency: str,
        reference_timestamp: float,
        end_datetime: str,
    ) -> float | None:
        return default_fx_rate_fetcher(
            base_currency,
            quote_currency,
            reference_timestamp,
            end_datetime,
            timeout=timeout,
        )

    return verify_broker_provenance_for_strategy_fills(
        [fill],
        execution_snapshot=execution_snapshot,
        commission_snapshot=commission_snapshot,
        completed_order_snapshot=completed_order_snapshot,
        local_commission_report=local_commission_report,
        account_currency=normalized_account_currency,
        fx_rate_fetcher=_fetch_fx_rate,
    )


def audit_strategy_profitability_evidence_with_broker_provenance(
    *,
    order_log_path: Path = DEFAULT_ORDER_LOG_PATH,
    commission_report_path: Path = DEFAULT_COMMISSION_REPORT_PATH,
    account_currency: str | None = None,
    timeout: float = 10.0,
) -> tuple[StrategyProfitabilityEvidence, BrokerProvenanceResult | None]:
    """Build the Phase 5 profitability report with real broker-provenance evidence.

    Returns the same ``StrategyProfitabilityEvidence`` as
    ``audit_strategy_profitability_evidence``, except ``broker_provenance_verified``
    is a genuinely computed value instead of a hardcoded False, plus the
    ``BrokerProvenanceResult`` used to compute it (``None`` only when there are
    no natural strategy fills to check, in which case the evidence report
    itself already fails closed with no net-fee claim to verify).
    """
    account = str(account_currency or SETTINGS.account_currency)
    try:
        records = _load_jsonl(order_log_path)
        commission_report = _load_json_object(commission_report_path)
    except (StrategyProfitabilityEvidenceError, UnicodeError, OSError) as exc:
        return (
            _blocked_input_evidence(
                reason=f"Profitability source evidence is unreadable; report blocked: {exc}",
                account_currency=account,
            ),
            None,
        )

    try:
        provenance_fills = select_and_dedupe_natural_strategy_fills(records)
    except StrategyProfitabilityEvidenceError:
        provenance_fills = []

    # The formal strategy-evaluation target and the broker-provenance
    # verification target must match by construction, not by coincidence:
    # exclude_tickers_with_unresolvable_accounting() is the single canonical
    # answer to "which tickers' fills are actually evaluable right now?",
    # computed exactly once here and handed to both the exact fills that get
    # broker-verified below and to build_strategy_profitability_evidence
    # (via precomputed_accounting_exclusion) so it never recomputes a
    # possibly-divergent answer of its own. One ticker's unresolvable local
    # accounting can therefore never force broker_provenance_verified=False
    # for a different ticker's fully provable, independently reconciled
    # fills. The excluded ticker is never silently dropped: its exclusion is
    # still reported via evidence.accounting_excluded_tickers.
    provenance_fills, accounting_excluded_tickers, accounting_exclusion_reasons = (
        exclude_tickers_with_unresolvable_accounting(
            provenance_fills,
            account_currency=account,
        )
    )

    provenance = (
        collect_and_verify_broker_provenance(
            provenance_fills,
            local_commission_report=commission_report,
            account_currency=account,
            timeout=timeout,
        )
        if provenance_fills
        else None
    )
    evidence = build_strategy_profitability_evidence(
        records,
        account_currency=account,
        commission_report=commission_report,
        broker_provenance_verified=bool(provenance and provenance.verified),
        precomputed_accounting_exclusion=(
            accounting_excluded_tickers,
            accounting_exclusion_reasons,
        ),
    )
    return evidence, provenance


def main() -> int:
    evidence, provenance = audit_strategy_profitability_evidence_with_broker_provenance()
    print("===== STRATEGY PROFITABILITY EVIDENCE (BROKER-VERIFIED) =====")
    print("EVIDENCE STATUS            :", evidence.evidence_status)
    print("STRATEGY FILLS             :", evidence.strategy_fill_count)
    print("BROKER PROVENANCE VERIFIED :", evidence.broker_provenance_verified)
    if provenance is not None:
        print("PROVENANCE VERIFIED FILLS  :", f"{provenance.verified_fill_count}/{provenance.total_fill_count}")
        for blocker in provenance.blockers:
            print("PROVENANCE BLOCKER         :", blocker)
    print("ORDER SENT                 : False")
    print("LIVE TRADING                : PROHIBITED")
    return 0 if evidence.broker_provenance_verified else 1


if __name__ == "__main__":
    raise SystemExit(main())
