"""Final safe runtime for one already-approved signal -> IBKR Paper fill."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess
import time

from ai_asset_platform.account import Account
from ai_asset_platform.brokers.ibkr import IbkrBrokerAdapter
from ai_asset_platform.brokers.ibkr_config import create_ibkr_paper_config
from ai_asset_platform.brokers.ibkr_fx_historical import (
    preview_ibkr_paper_historical_fx_rate,
)
from ai_asset_platform.core.settings import SETTINGS
from ai_asset_platform.reports.strategy_source_attestation import (
    attest_strategy_source,
)
from ai_asset_platform.execution.broker_open_order_guard import evaluate_open_order_guard
from ai_asset_platform.execution.broker_position_guard import evaluate_broker_position_guard
from ai_asset_platform.execution.confirmed_fill_evidence import confirmed_fill_from_broker_result
from ai_asset_platform.execution.ibkr_execution_reconcile import (
    _execution_reference_timestamp,
    _normalized_execution_time,
)
from ai_asset_platform.execution.legacy_fill_sync import record_confirmed_fill
from ai_asset_platform.execution.service import ExecutionService
from ai_asset_platform.execution.strategy_broker_provenance import (
    capture_broker_provenance_evidence_for_fill,
)
from ai_asset_platform.reports.strategy_profitability_evidence import (
    DEFAULT_COMMISSION_REPORT_PATH,
    _load_json_object,
)
from ai_asset_platform.execution.shared_risk_gate import build_shared_risk_gate
from ai_asset_platform.execution.signal_order_bridge import (
    SignalExecutionResult,
    _instrument_for_ticker,
    execute_signal_via_ibkr_paper,
)

_confirmed_fill_from_broker_result = confirmed_fill_from_broker_result
# Reproducibility, not freshness, is what later broker-provenance
# verification (ai_asset_platform.execution.strategy_broker_provenance) needs:
# a live/delayed market quote can never be fetched again after the fact, but
# a closed historical MIDPOINT bar can. ibkr_execution_reconcile.py's own FX
# resolution already uses this same historical-only source for exactly this
# reason; this capture point is switched to match it so a captured rate is
# independently reproducible later instead of merely being "fresh" at capture
# time.
preview_ibkr_paper_fx_rate = preview_ibkr_paper_historical_fx_rate

_SOURCE_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_PARAMETERS_SHA_RE = re.compile(r"^[0-9a-f]{64}$")

_BOUND_PROCESS_START_SOURCE_SHA: str | None = None
_BOUND_STRATEGY_PARAMETERS_SHA: str | None = None


def bind_strategy_runtime_identity(
    *, process_start_source_sha: str | None, strategy_parameters_sha: str | None
) -> None:
    """Bind the pre-import source and effective strategy identity for one process."""
    global _BOUND_PROCESS_START_SOURCE_SHA, _BOUND_STRATEGY_PARAMETERS_SHA
    source = str(process_start_source_sha or "").strip().lower()
    params = str(strategy_parameters_sha or "").strip().lower()
    if not _SOURCE_SHA_RE.fullmatch(source):
        raise RuntimeError("process-start strategy source SHA is unavailable")
    if not _PARAMETERS_SHA_RE.fullmatch(params):
        raise RuntimeError("effective strategy parameter identity is unavailable")
    _BOUND_PROCESS_START_SOURCE_SHA = source
    _BOUND_STRATEGY_PARAMETERS_SHA = params


def _exact_runtime_source_sha(repository_root: Path = Path(".")) -> str:
    """Resolve the exact source revision before any Paper broker transport."""
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(
            "exact strategy source SHA is unavailable; Paper order blocked"
        ) from exc
    sha = completed.stdout.strip().lower()
    if not _SOURCE_SHA_RE.fullmatch(sha):
        raise RuntimeError(
            "exact strategy source SHA is malformed; Paper order blocked"
        )
    return sha


_PAPER_ACCOUNT_PREFIX = "DU"
_ACCOUNT_VERIFICATION_TIMEOUT_SECONDS = 2.0
_ACCOUNT_VERIFICATION_POLL_INTERVAL_SECONDS = 0.1


def _managed_accounts_are_confirmed_paper(accounts: tuple[str, ...]) -> bool:
    """IBKR's own Paper-account convention: every managed account ID starts with 'DU'.

    Zero accounts (callback not yet observed, or empty) is treated as NOT confirmed,
    never as an implicit pass -- this guard is fail-closed by design.
    """
    return bool(accounts) and all(
        account.strip().upper().startswith(_PAPER_ACCOUNT_PREFIX) for account in accounts
    )


def _await_managed_accounts(broker: IbkrBrokerAdapter) -> tuple[str, ...]:
    """Wait up to a short bound for IBKR's managedAccounts callback.

    connect() only waits on the nextValidId readiness event; managedAccounts
    can legitimately arrive slightly after it (timing is not guaranteed by the
    IBKR API), so an empty accounts tuple immediately after connect() does not
    by itself mean the endpoint lacks a Paper account. Mirrors the existing
    bounded-wait pattern in ibkr_first_paper_test.py's _verify_required_account.
    """
    deadline = time.monotonic() + _ACCOUNT_VERIFICATION_TIMEOUT_SECONDS
    accounts = broker.managed_accounts()
    while not accounts and time.monotonic() < deadline:
        time.sleep(_ACCOUNT_VERIFICATION_POLL_INTERVAL_SECONDS)
        accounts = broker.managed_accounts()
    return accounts


def _connect_first_available_paper_broker(
    *, expected_account_id: str | None = None
) -> IbkrBrokerAdapter:
    """Connect to a confirmed-Paper IBKR endpoint for the actual order.

    When ``expected_account_id`` is given (the account already confirmed by
    the pre-order broker_position_guard snapshot, which is a SEPARATE
    connection), this connection's managed account must match it exactly.
    Without this check, the holdings safety check and the order transmission
    could silently run against two different "DU"-prefixed Paper accounts.
    Fail-closed: a mismatch is treated the same as "not confirmed Paper".
    """
    errors: list[str] = []
    # Collected only from broker.last_failed_errors -- the connection probe's
    # own structured error list (list[dict], the 'code' key already an int
    # from the ibapi error() callback) -- never from any text. Never
    # includes each entry's 'message' free text. Attached to the final
    # exception below so callers can persist a validated code without
    # parsing this function's error-detail strings.
    structured_error_codes: set[int] = set()
    for use_gateway in (True, False):
        config = create_ibkr_paper_config(use_gateway=use_gateway)
        broker = IbkrBrokerAdapter(config=config, enable_paper_order_transmission=True)
        try:
            if broker.connect():
                accounts = _await_managed_accounts(broker)
                if not _managed_accounts_are_confirmed_paper(accounts):
                    errors.append(
                        f"port={config.port}: connected account is not confirmed Paper "
                        f"(managed account count={len(accounts)})"
                    )
                    continue
                if expected_account_id is not None and accounts != (expected_account_id,):
                    errors.append(
                        f"port={config.port}: order-connection account does not match "
                        "the account verified by the pre-order position guard"
                    )
                    continue
                return broker
            codes = sorted({int(e.get("code")) for e in broker.last_failed_errors if e.get("code") is not None})
            structured_error_codes.update(codes)
            errors.append(
                f"port={config.port}: connect returned False (ibkr_error_codes={codes})"
            )
        except Exception as exc:
            errors.append(f"port={config.port}: {exc}")
        finally:
            if not broker.is_connected():
                try:
                    broker.disconnect()
                except Exception:
                    pass
            elif not _managed_accounts_are_confirmed_paper(broker.managed_accounts()):
                try:
                    broker.disconnect()
                except Exception:
                    pass
            elif (
                expected_account_id is not None
                and broker.managed_accounts() != (expected_account_id,)
            ):
                try:
                    broker.disconnect()
                except Exception:
                    pass
    detail = " | ".join(errors) if errors else "no Paper endpoint was reachable"
    error = RuntimeError(f"IBKR Paperへ接続できません: {detail}")
    # Plain attribute, not parsed back out of `detail` by any caller -- see
    # paper_trading_runner._validated_ibkr_error_codes() for the final
    # type/range check applied before persistence.
    error.ibkr_error_codes = sorted(structured_error_codes)
    raise error


def _capture_account_fx_rate(
    instrument_currency: str, *, execution_time: str | None = None
) -> float | None:
    instrument = str(instrument_currency).strip().upper()
    account = str(SETTINGS.account_currency).strip().upper()
    if len(instrument) != 3 or len(account) != 3:
        return None
    if instrument == account:
        return 1.0
    # The historical bar this resolves to is anchored to execution_time (the
    # broker's own exec timestamp) rather than "now": later independent
    # broker-provenance verification (strategy_broker_provenance.py) can only
    # re-query anchored to that same broker timestamp, and a discretized
    # historical bar selected by any other anchor could land in a different
    # bucket, permanently failing an honest fill's verification.
    reference_timestamp = (
        _execution_reference_timestamp(execution_time) if execution_time else None
    )
    normalized_end_datetime = (
        _normalized_execution_time(execution_time) if execution_time else None
    )
    if reference_timestamp is None or normalized_end_datetime is None:
        return None
    try:
        snapshot = preview_ibkr_paper_fx_rate(
            base_currency=instrument,
            quote_currency=account,
            end_datetime=normalized_end_datetime,
            reference_timestamp=reference_timestamp,
        )
    except Exception:
        return None
    if not snapshot.ready or snapshot.rate is None:
        return None
    rate = float(snapshot.rate)
    return rate if rate > 0 else None


def _first_broker_execution_time(result: object | None) -> str | None:
    for row in list(getattr(result, "executions", None) or []):
        if not isinstance(row, dict):
            continue
        value = str(row.get("time", "") or "").strip()
        if value:
            return value
    return None


def _broker_exec_ids(result: object | None) -> list[str]:
    ids: list[str] = []
    for row in list(getattr(result, "executions", None) or []):
        if not isinstance(row, dict):
            continue
        value = str(row.get("exec_id", "")).strip()
        if value and value not in ids:
            ids.append(value)
    return ids


def _broker_exec_fills(result: object | None) -> list[dict]:
    fills: list[dict] = []
    seen: set[str] = set()
    for row in list(getattr(result, "executions", None) or []):
        if not isinstance(row, dict):
            continue
        exec_id = str(row.get("exec_id", "")).strip()
        if not exec_id or exec_id in seen:
            continue
        try:
            shares = float(row.get("shares"))
        except (TypeError, ValueError):
            continue
        if shares <= 0:
            continue
        seen.add(exec_id)
        fills.append({"exec_id": exec_id, "shares": shares})
    return fills


def _local_ledger_gap_exec_ids(recorded_fill: dict) -> set[str]:
    return {
        str(row.get("exec_id", "")).strip()
        for row in list(recorded_fill.get("broker_exec_fills") or [])
        if isinstance(row, dict) and str(row.get("exec_id", "")).strip()
    }


def _blockers_indicate_a_transient_local_ledger_gap(
    blockers: tuple[str, ...], recorded_fill: dict
) -> bool:
    """True only if every blocker is explainable by the commission ledger
    not yet having this fill's own exec_id(s) -- the one failure mode a
    retry of the whole capture call can actually fix. Any other blocker
    (a genuine broker-identity mismatch, a missing broker execution, a
    timestamp skew, ...) means retrying would just repeat the same
    outcome, so this deliberately does not retry on every `verified is
    False` -- only on this one recoverable shape, so a non-recoverable
    fill is never retried for no reason.

    Covers both of the two shapes verify_broker_provenance_for_strategy_fills
    can report for this: a per-exec_id "has no local commission ledger
    entry to cross-check" blocker when some local commission report
    exists but is missing this exec_id, and a single blanket "local
    commission ledger is unreadable" blocker when local_commission_report
    is None entirely (e.g. DEFAULT_COMMISSION_REPORT_PATH did not exist
    yet, or the earlier read in this same call raced the ledger's own
    first-ever creation) -- both mean the same thing: the ledger does not
    yet reflect this fill, not that it never will.
    """
    if not blockers:
        return False
    exec_ids = _local_ledger_gap_exec_ids(recorded_fill)
    if not exec_ids:
        return False
    return all(
        "local commission ledger is unreadable" in blocker
        or any(
            f"exec_id={exec_id} has no local commission ledger entry to cross-check"
            in blocker
            for exec_id in exec_ids
        )
        for blocker in blockers
    )


def _best_effort_capture_broker_provenance_evidence(
    recorded_fill: dict,
    *,
    max_attempts: int = 3,
    retry_interval_seconds: float = 0.5,
    sleep_fn=time.sleep,
) -> None:
    """Durably capture this fill's broker evidence before it can be lost.

    Runs synchronously, right after the fill is already confirmed and
    recorded, using a separate read-only connection (never the order
    connection). The Paper Gateway's daily auto-restart (observed to erase
    its in-session execution/commission/completed-order history -- see the
    2026-11-27 AAPL fill) can happen at any later point the same day, so
    this must run now rather than being deferred to a later, manually
    triggered check.

    This is the only place in the real runtime that calls
    ``capture_broker_provenance_evidence_for_fill`` for a natural fill --
    there is no separate monitor that retries a fill's capture later, so a
    transient failure here (most notably: the accounting commission
    ledger's own write lock still held by a concurrent writer, such as the
    manual ``ibkr_commission_evidence_once.sh`` one-shot, for longer than
    that lock's own bounded retry) would otherwise be lost for good, not
    merely delayed. ``capture_broker_provenance_evidence_for_fill`` is
    idempotent and safe to call again (it seeds from whatever was already
    captured), so a short bounded retry of the whole call gives that kind
    of transient contention a real chance to clear within this one
    synchronous post-fill window.

    The retry is deliberately gated on
    ``_blockers_indicate_a_transient_local_ledger_gap`` rather than on
    ``not result.verified`` by itself: the inner capture call already has
    its own bounded wait for broker evidence to arrive (up to
    ``DEFAULT_CAPTURE_MAX_ATTEMPTS`` x ``DEFAULT_CAPTURE_RETRY_INTERVAL_SECONDS``,
    60s by default), so blindly retrying the WHOLE call on any unverified
    result could triple that worst case for a fill that is unverified for
    a genuine, non-recoverable reason (a real broker-identity mismatch, a
    missing execution, a timestamp skew) that a retry can never fix.

    Never raises and never blocks order confirmation: this always runs
    after ``record_confirmed_fill`` has already durably recorded the fill,
    so a capture failure here can only mean this fill's broker-provenance
    evidence stays BLOCKED until someone retries it -- never a lost or
    corrupted order record, and never a fabricated evidence row.
    """
    try:
        for attempt in range(1, max_attempts + 1):
            try:
                local_commission_report = _load_json_object(DEFAULT_COMMISSION_REPORT_PATH)
            except Exception:
                local_commission_report = None
            result = capture_broker_provenance_evidence_for_fill(
                recorded_fill, local_commission_report=local_commission_report
            )
            if result.verified or attempt == max_attempts:
                return
            if not _blockers_indicate_a_transient_local_ledger_gap(
                result.blockers, recorded_fill
            ):
                return
            sleep_fn(retry_interval_seconds)
    except Exception:
        return


def execute_approved_signal_via_ibkr_paper(
    *, ticker: str, signal: str, shares: int, order_intent_id: str,
    process_start_source_sha: str | None = None,
    strategy_parameters_sha: str | None = None,
    order_log_path: Path = Path("results/paper_orders.jsonl"),
) -> SignalExecutionResult:
    if not SETTINGS.enable_paper_trading:
        return SignalExecutionResult(False, "paper trading disabled")
    if not SETTINGS.enable_ibkr_paper:
        return SignalExecutionResult(False, "IBKR Paper disabled")

    normalized_signal = str(signal).strip().upper()
    captured_source_sha = str(
        process_start_source_sha or _BOUND_PROCESS_START_SOURCE_SHA or ""
    ).strip().lower()
    if not _SOURCE_SHA_RE.fullmatch(captured_source_sha):
        raise RuntimeError(
            "process-start strategy source SHA is unavailable; Paper order blocked"
        )
    normalized_parameters_sha = str(
        strategy_parameters_sha or _BOUND_STRATEGY_PARAMETERS_SHA or ""
    ).strip().lower()
    if not _PARAMETERS_SHA_RE.fullmatch(normalized_parameters_sha):
        raise RuntimeError(
            "effective strategy parameter identity is unavailable; Paper order blocked"
        )

    strategy_source_sha = _exact_runtime_source_sha()
    if strategy_source_sha != captured_source_sha:
        raise RuntimeError(
            "strategy checkout changed after process start; Paper order blocked"
        )
    attest_strategy_source(strategy_source_sha)
    position_guard = evaluate_broker_position_guard(
        ticker=ticker, side=normalized_signal, quantity=int(shares)
    )
    if not position_guard.allowed:
        return SignalExecutionResult(False, f"broker position guard blocked: {position_guard.reason}")

    guard_account_id = (
        str(position_guard.account.account_id).strip()
        if position_guard.account is not None and position_guard.account.account_id
        else None
    )
    if guard_account_id is None:
        return SignalExecutionResult(
            False, "broker position guard account id is unavailable; Paper order blocked"
        )

    instrument = _instrument_for_ticker(ticker)
    open_order_guard = evaluate_open_order_guard(
        ticker=ticker, symbol=instrument.symbol, expected_account_id=guard_account_id
    )
    if not open_order_guard.allowed:
        return SignalExecutionResult(False, f"broker open order guard blocked: {open_order_guard.reason}")

    broker = _connect_first_available_paper_broker(expected_account_id=guard_account_id)
    service = ExecutionService(broker=broker, account=Account(initial_cash=0.0), risk_gate=build_shared_risk_gate())
    try:
        execution = execute_signal_via_ibkr_paper(
            service=service, ticker=ticker, signal=normalized_signal, shares=shares,
            order_intent_id=order_intent_id, apply_account_fill=False,
        )
        result = execution.broker_result
        confirmed = confirmed_fill_from_broker_result(result, shares) if execution.attempted else None
        if confirmed is not None:
            confirmed_quantity, confirmed_price = confirmed
            fx_rate = _capture_account_fx_rate(
                instrument.currency,
                execution_time=_first_broker_execution_time(result),
            )
            raw_order_id = getattr(result, "order_id", None)
            recorded_fill = record_confirmed_fill(
                ticker=ticker, side=normalized_signal,
                filled_quantity=confirmed_quantity, avg_fill_price=confirmed_price,
                currency=instrument.currency, order_intent_id=order_intent_id,
                order_log_path=order_log_path, fx_to_account_rate=fx_rate,
                broker_exec_ids=_broker_exec_ids(result),
                broker_exec_fills=_broker_exec_fills(result),
                broker_order_id=int(raw_order_id) if raw_order_id is not None else None,
                strategy_source_sha=strategy_source_sha,
                strategy_parameters_sha=normalized_parameters_sha,
            )
            _best_effort_capture_broker_provenance_evidence(recorded_fill)
        return execution
    finally:
        broker.disconnect()