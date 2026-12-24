"""Read-only post-fill evidence for one future IBKR Live pilot.

The collector uses one Live socket to identify the managed account, request
execution history, and receive matching commissionReport callbacks. Raw account
IDs are used only in memory and are never persisted. No order API exists here.

A single order may produce multiple execution rows. Evidence is therefore kept
per ``exec_id`` and must reconcile all matching executions and one commission
record per execution before a fill is considered proven.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
import json
import math
import os
from pathlib import Path
from threading import Event, Thread
import time

from ibapi.client import EClient
from ibapi.execution import ExecutionFilter
from ibapi.wrapper import EWrapper

from ai_asset_platform.brokers.ibkr_live_readonly_account import (
    CONFIRMATION_ENV,
    CONFIRMATION_VALUE,
    LIVE_GATEWAY_PORT,
    LIVE_TWS_PORT,
    _account_fingerprint,
)
from ai_asset_platform.brokers.ibkr_thread_runner import run_ibapi_message_loop_safely
from ai_asset_platform.execution.live_pilot_same_run_preflight import (
    _INSTRUMENT_CURRENCY,
)

DEFAULT_REPORT_PATH = Path("results/ibkr_live_postfill_evidence_latest.json")
REPORT_SCHEMA_VERSION = 3


@dataclass(frozen=True)
class LiveExecutionEvidence:
    exec_id: str
    order_id: int
    perm_id: int
    client_id: int
    symbol: str
    sec_type: str
    currency: str
    side: str
    quantity: float
    price: float
    time: str
    account_fingerprint: str


@dataclass(frozen=True)
class LiveCommissionEvidence:
    exec_id: str
    commission: float
    currency: str
    realized_pnl: float | None


@dataclass(frozen=True)
class IbkrLivePostFillSnapshot:
    attempted: bool
    connected: bool
    endpoint_port: int | None
    account_fingerprint: str | None
    executions: tuple[LiveExecutionEvidence, ...] = ()
    commissions: tuple[LiveCommissionEvidence, ...] = ()
    blocked_reason: str | None = None
    errors: tuple[str, ...] = field(default_factory=tuple)
    order_sent: bool = False
    live_order_sent: bool = False

    @property
    def ready(self) -> bool:
        return bool(
            self.attempted
            and self.connected
            and self.endpoint_port in {LIVE_GATEWAY_PORT, LIVE_TWS_PORT}
            and self.account_fingerprint
            and self.blocked_reason is None
            and not self.order_sent
            and not self.live_order_sent
        )


@dataclass(frozen=True)
class LivePostFillMatch:
    ready: bool
    blockers: tuple[str, ...]
    execution: LiveExecutionEvidence | None
    commission: LiveCommissionEvidence | None
    native_cash_effect: float | None
    executions: tuple[LiveExecutionEvidence, ...] = ()
    commissions: tuple[LiveCommissionEvidence, ...] = ()
    filled_quantity: float | None = None
    vwap_price: float | None = None
    commission_total: float | None = None


def _finite(value: object) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _positive(value: object) -> float | None:
    parsed = _finite(value)
    return parsed if parsed is not None and parsed > 0 else None


def _decimal(value: object) -> Decimal | None:
    """Parse to an exact, finite ``Decimal`` (never NaN/Infinity)."""
    try:
        parsed = Decimal(str(value))
    except (DecimalException, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _positive_decimal(value: object) -> Decimal | None:
    parsed = _decimal(value)
    return parsed if parsed is not None and parsed > 0 else None


def _finite_float_from_decimal(value: Decimal | None) -> float | None:
    if value is None or not value.is_finite():
        return None
    try:
        parsed = float(value)
    except (OverflowError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


class _LivePostFillProbe(EWrapper, EClient):
    def __init__(self) -> None:
        EWrapper.__init__(self)
        EClient.__init__(self, self)
        self.connected_ready = Event()
        self.accounts_ready = Event()
        self.executions_ready = Event()
        self.accounts: list[str] = []
        self.raw_executions: list[tuple[object, object]] = []
        self.commissions: list[LiveCommissionEvidence] = []
        self.errors: list[str] = []
        self.fatal = False

    def nextValidId(self, orderId: int) -> None:  # noqa: N802
        self.connected_ready.set()

    def managedAccounts(self, accountsList: str) -> None:  # noqa: N802
        self.accounts = [x.strip() for x in str(accountsList).split(",") if x.strip()]
        self.accounts_ready.set()

    def execDetails(self, reqId, contract, execution) -> None:  # noqa: N802
        self.raw_executions.append((contract, execution))

    def execDetailsEnd(self, reqId: int) -> None:  # noqa: N802
        self.executions_ready.set()

    def commissionReport(self, report) -> None:  # noqa: N802
        exec_id = str(getattr(report, "execId", "") or "").strip()
        commission = _finite(getattr(report, "commission", None))
        currency = str(getattr(report, "currency", "") or "").strip().upper()
        if not exec_id or commission is None or len(currency) != 3:
            return
        self.commissions.append(
            LiveCommissionEvidence(
                exec_id=exec_id,
                commission=commission,
                currency=currency,
                realized_pnl=_finite(getattr(report, "realizedPNL", None)),
            )
        )

    def error(self, reqId, *args):
        if len(args) >= 2:
            try:
                code = int(args[-2])
                text = str(args[-1])
            except (TypeError, ValueError):
                return
            self.errors.append(f"{code}: {text}")
            if code in {326, 502, 503, 504, 1100}:
                self.fatal = True
                self.connected_ready.set()
                self.accounts_ready.set()
                self.executions_ready.set()


def _execution_row(contract, execution, account_id: str) -> LiveExecutionEvidence | None:
    if str(getattr(execution, "acctNumber", "") or "").strip() != account_id:
        return None
    raw_side = str(getattr(execution, "side", "") or "").strip().upper()
    side = {"BOT": "BUY", "SLD": "SELL"}.get(raw_side, raw_side)
    raw_order_id = getattr(execution, "orderId", None)
    raw_perm_id = getattr(execution, "permId", None)
    raw_client_id = getattr(execution, "clientId", None)
    if (
        not isinstance(raw_order_id, int)
        or isinstance(raw_order_id, bool)
        or raw_order_id <= 0
        or not isinstance(raw_perm_id, int)
        or isinstance(raw_perm_id, bool)
        or raw_perm_id <= 0
        or not isinstance(raw_client_id, int)
        or isinstance(raw_client_id, bool)
        or raw_client_id < 0
    ):
        return None
    order_id = raw_order_id
    perm_id = raw_perm_id
    client_id = raw_client_id
    try:
        quantity = float(getattr(execution, "shares", 0) or 0)
        price = float(getattr(execution, "price", 0) or 0)
    except (TypeError, ValueError):
        return None
    exec_id = str(getattr(execution, "execId", "") or "").strip()
    if (
        not exec_id
        or not math.isfinite(quantity)
        or not math.isfinite(price)
        or quantity <= 0
        or price <= 0
        or side not in {"BUY", "SELL"}
    ):
        return None
    return LiveExecutionEvidence(
        exec_id=exec_id,
        order_id=order_id,
        perm_id=perm_id,
        client_id=client_id,
        symbol=str(getattr(contract, "symbol", "") or "").strip().upper(),
        sec_type=str(getattr(contract, "secType", "") or "").strip().upper(),
        currency=str(getattr(contract, "currency", "") or "").strip().upper(),
        side=side,
        quantity=quantity,
        price=price,
        time=str(getattr(execution, "time", "") or "").strip(),
        account_fingerprint=_account_fingerprint(account_id),
    )


def preview_ibkr_live_postfill_snapshot(
    *,
    timeout: float = 10.0,
    settle_seconds: float = 0.25,
    confirmation: str | None = None,
    expected_client_id: int | None = None,
    endpoint_port: int | None = None,
) -> IbkrLivePostFillSnapshot:
    supplied = str(confirmation).strip() if confirmation is not None else os.getenv(CONFIRMATION_ENV, "").strip()
    if supplied != CONFIRMATION_VALUE:
        return IbkrLivePostFillSnapshot(False, False, None, None, blocked_reason="exact Live read-only confirmation is missing")
    if timeout <= 0 or settle_seconds < 0 or settle_seconds > 2:
        raise ValueError("invalid timeout or settle_seconds")
    if expected_client_id is not None and (
        not isinstance(expected_client_id, int)
        or isinstance(expected_client_id, bool)
        or expected_client_id < 0
    ):
        raise ValueError("expected_client_id must be a non-negative exact int")

    if endpoint_port is not None and endpoint_port not in {LIVE_GATEWAY_PORT, LIVE_TWS_PORT}:
        raise ValueError("endpoint_port must identify an audited Live endpoint")

    ports = (endpoint_port,) if endpoint_port is not None else (LIVE_GATEWAY_PORT, LIVE_TWS_PORT)
    errors: list[str] = []
    for index, port in enumerate(ports, start=1):
        probe = _LivePostFillProbe()
        try:
            try:
                probe.connect("127.0.0.1", port, 670 + index)
            except OSError as exc:
                errors.append(f"{port}: {exc}")
                continue
            Thread(target=run_ibapi_message_loop_safely, kwargs={"client": probe, "errors": probe.errors}, daemon=True).start()
            if not probe.connected_ready.wait(timeout) or probe.fatal:
                errors.extend(probe.errors)
                continue
            probe.reqManagedAccts()
            if not probe.accounts_ready.wait(timeout) or len(probe.accounts) != 1:
                errors.extend(probe.errors)
                errors.append(f"{port}: expected exactly one managed Live account")
                continue
            account_id = probe.accounts[0]
            execution_filter = ExecutionFilter()
            # Do not filter by API client at the broker. IBKR order IDs are
            # client-scoped, but permIds are broker-global. Cross-client rows
            # must remain visible so downstream reconciliation can detect a
            # conflicting claim on the selected permId.
            probe.reqExecutions(1997, execution_filter)
            if not probe.executions_ready.wait(timeout) or probe.fatal:
                errors.extend(probe.errors)
                continue
            if settle_seconds:
                time.sleep(settle_seconds)
            rows: list[LiveExecutionEvidence] = []
            invalid_execution_evidence = False
            for contract, execution in probe.raw_executions:
                raw_account = str(
                    getattr(execution, "acctNumber", "") or ""
                ).strip()
                if raw_account != account_id:
                    invalid_execution_evidence = True
                    continue
                row = _execution_row(contract, execution, account_id)
                if row is None:
                    invalid_execution_evidence = True
                    continue
                rows.append(row)

            # Never silently discard malformed evidence for the managed account.
            # Once all-client execution collection is enabled, a malformed row
            # could otherwise hide a broker-global permId conflict.
            blocked_reason = (
                "malformed Live execution evidence"
                if invalid_execution_evidence
                else None
            )
            # Keep every valid row. Duplicate/conflicting exec_id or commission
            # evidence must remain visible so reconciliation can fail closed.
            return IbkrLivePostFillSnapshot(
                attempted=True,
                connected=True,
                endpoint_port=port,
                account_fingerprint=_account_fingerprint(account_id),
                executions=tuple(rows),
                commissions=tuple(probe.commissions),
                blocked_reason=blocked_reason,
                errors=tuple(errors + probe.errors),
            )
        finally:
            if probe.isConnected():
                probe.disconnect()
    return IbkrLivePostFillSnapshot(True, False, None, None, blocked_reason="no Live endpoint produced complete post-fill evidence", errors=tuple(errors))


def match_live_postfill(
    snapshot: IbkrLivePostFillSnapshot,
    *,
    expected_account_fingerprint: str,
    ticker: str,
    side: str,
    quantity: int,
    order_id: int,
    perm_id: int,
    expected_client_id: int,
) -> LivePostFillMatch:
    blockers: list[str] = []
    if not snapshot.ready:
        blockers.append("Live post-fill snapshot is not ready")
    expected_fp = str(expected_account_fingerprint or "").strip().lower()
    if snapshot.account_fingerprint != expected_fp:
        blockers.append("Live account fingerprint mismatch")

    symbol = "9432" if str(ticker).strip().upper() == "9432.T" else str(ticker).strip().upper()
    normalized_side = str(side).strip().upper()
    expected_quantity = _positive_decimal(quantity)
    if (
        not isinstance(expected_client_id, int)
        or isinstance(expected_client_id, bool)
        or expected_client_id < 0
    ):
        blockers.append("expected_client_id must be a non-negative exact int")
    if normalized_side not in {"BUY", "SELL"}:
        blockers.append("side must be BUY or SELL")
    if expected_quantity is None:
        blockers.append("quantity must be positive and finite")

    matches = [
        row
        for row in snapshot.executions
        if row.symbol == symbol
        and row.sec_type == "STK"
        and row.side == normalized_side
        and row.order_id == int(order_id)
        and row.perm_id == int(perm_id)
        and row.client_id == expected_client_id
        and row.account_fingerprint == expected_fp
    ]

    # A row can carry the expected order_id/perm_id while disagreeing on
    # symbol/sec_type/side/client/account. That broker-global permId
    # conflict must fail closed rather than being silently excluded by the
    # `matches` filter above.
    conflicting = [
        row
        for row in snapshot.executions
        if row.order_id == int(order_id)
        and row.perm_id == int(perm_id)
        and (
            row.symbol != symbol
            or row.sec_type != "STK"
            or row.side != normalized_side
            or row.client_id != expected_client_id
            or row.account_fingerprint != expected_fp
        )
    ]
    if conflicting:
        blockers.append(
            "execution evidence with the expected order_id/perm_id contains a "
            "conflicting symbol/sec_type/side/client_id/account row"
        )

    if not matches:
        blockers.append("no matching Live execution rows were found")
        return LivePostFillMatch(False, tuple(blockers), None, None, None)
    if blockers:
        return LivePostFillMatch(
            False,
            tuple(blockers),
            matches[0],
            None,
            None,
            executions=tuple(matches),
        )

    exec_ids = [str(row.exec_id or "").strip() for row in matches]
    if any(not value for value in exec_ids) or len(exec_ids) != len(set(exec_ids)):
        blockers.append("matching Live executions contain missing or duplicate exec_id evidence")

    currencies = {str(row.currency or "").strip().upper() for row in matches}
    if len(currencies) != 1 or any(len(value) != 3 for value in currencies):
        blockers.append("matching Live executions do not share one valid currency")
    execution_currency = next(iter(currencies)) if len(currencies) == 1 else None

    total_quantity = Decimal("0")
    gross = Decimal("0")
    for row in matches:
        row_quantity = _positive_decimal(row.quantity)
        row_price = _positive_decimal(row.price)
        if row_quantity is None or row_price is None:
            blockers.append("matching Live execution contains non-positive or non-finite quantity/price")
            continue
        try:
            product = row_quantity * row_price
            if not product.is_finite():
                raise DecimalException
            total_quantity += row_quantity
            gross += product
            if not total_quantity.is_finite() or not gross.is_finite():
                raise DecimalException
        except DecimalException:
            blockers.append("matching Live execution aggregate is non-finite")

    if expected_quantity is not None and total_quantity != expected_quantity:
        blockers.append(
            f"matching Live execution quantity does not equal expected total: {total_quantity} != {expected_quantity}"
        )

    matched_commissions: list[LiveCommissionEvidence] = []
    commission_total = Decimal("0")
    for execution in matches:
        rows = [row for row in snapshot.commissions if row.exec_id == execution.exec_id]
        if len(rows) != 1:
            blockers.append(
                f"expected exactly one commission for exec_id {execution.exec_id}; found {len(rows)}"
            )
            continue
        commission = rows[0]
        parsed_commission = _decimal(commission.commission)
        if parsed_commission is None:
            blockers.append(f"commission for exec_id {execution.exec_id} is non-finite")
            continue
        if execution_currency is None or commission.currency != execution_currency:
            blockers.append(
                f"commission currency for exec_id {execution.exec_id} does not match execution currency"
            )
            continue
        try:
            commission_total += parsed_commission
            if not commission_total.is_finite():
                raise DecimalException
        except DecimalException:
            blockers.append(f"commission aggregate is non-finite at exec_id {execution.exec_id}")
            continue
        matched_commissions.append(commission)

    normalized_ticker = str(ticker).strip().upper()
    expected_instrument_currency = _INSTRUMENT_CURRENCY.get(normalized_ticker)
    if expected_instrument_currency is None:
        blockers.append(f"no bounded instrument-currency mapping for ticker {ticker!r}")
    elif execution_currency is not None and execution_currency != expected_instrument_currency:
        blockers.append(
            "execution currency does not match the ticker's expected instrument currency: "
            f"{execution_currency} != {expected_instrument_currency}"
        )

    filled_quantity = _finite_float_from_decimal(total_quantity) if matches else None
    try:
        vwap_decimal = gross / total_quantity if total_quantity > 0 else None
    except DecimalException:
        vwap_decimal = None
    vwap_price = _finite_float_from_decimal(vwap_decimal) if vwap_decimal is not None else None
    commission_total_float = _finite_float_from_decimal(commission_total) if matched_commissions else None

    if blockers:
        return LivePostFillMatch(
            False,
            tuple(blockers),
            matches[0] if matches else None,
            matched_commissions[0] if matched_commissions else None,
            None,
            executions=tuple(matches),
            commissions=tuple(matched_commissions),
            filled_quantity=filled_quantity,
            vwap_price=vwap_price,
            commission_total=commission_total_float,
        )

    try:
        cash_effect_decimal = (
            -(gross + commission_total) if normalized_side == "BUY" else gross - commission_total
        )
        if not cash_effect_decimal.is_finite():
            raise DecimalException
    except DecimalException:
        return LivePostFillMatch(
            False,
            ("native cash effect is non-finite",),
            matches[0],
            matched_commissions[0],
            None,
            executions=tuple(matches),
            commissions=tuple(matched_commissions),
            filled_quantity=filled_quantity,
            vwap_price=vwap_price,
            commission_total=commission_total_float,
        )
    cash_effect = _finite_float_from_decimal(cash_effect_decimal)
    if vwap_price is None or cash_effect is None or commission_total_float is None:
        return LivePostFillMatch(
            False,
            ("aggregate result cannot be represented finitely",),
            matches[0],
            matched_commissions[0],
            None,
            executions=tuple(matches),
            commissions=tuple(matched_commissions),
            filled_quantity=filled_quantity,
            vwap_price=vwap_price,
            commission_total=commission_total_float,
        )
    return LivePostFillMatch(
        True,
        (),
        matches[0],
        matched_commissions[0],
        cash_effect,
        executions=tuple(matches),
        commissions=tuple(matched_commissions),
        filled_quantity=filled_quantity,
        vwap_price=vwap_price,
        commission_total=commission_total_float,
    )


def persist_live_postfill_snapshot(snapshot: IbkrLivePostFillSnapshot, *, report_path: Path = DEFAULT_REPORT_PATH) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ready": snapshot.ready,
        "attempted": snapshot.attempted,
        "connected": snapshot.connected,
        "endpoint_port": snapshot.endpoint_port,
        "account_fingerprint": snapshot.account_fingerprint,
        "executions": [asdict(row) for row in snapshot.executions],
        "commissions": [asdict(row) for row in snapshot.commissions],
        "blocked_reason": snapshot.blocked_reason,
        "errors": list(snapshot.errors),
        "raw_account_id_persisted": False,
        "connection_mode": "LIVE_READ_ONLY",
        "order_sent": False,
        "live_order_sent": False,
    }
    temporary = report_path.with_suffix(report_path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(report_path)
