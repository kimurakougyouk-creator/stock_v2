from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import ai_asset_platform.brokers.ibkr_live_postfill_evidence as subject
from ai_asset_platform.brokers.ibkr_live_postfill_evidence import (
    IbkrLivePostFillSnapshot,
    LiveCommissionEvidence,
    LiveExecutionEvidence,
    match_live_postfill,
    persist_live_postfill_snapshot,
    preview_ibkr_live_postfill_snapshot,
)


FP = "a" * 64


def _execution(**overrides):
    data = dict(
        exec_id="exec-1",
        order_id=77,
        perm_id=88,
        client_id=681,
        symbol="AAPL",
        sec_type="STK",
        currency="USD",
        side="BUY",
        quantity=1.0,
        price=250.0,
        time="20260907  09:31:00",
        account_fingerprint=FP,
    )
    data.update(overrides)
    return LiveExecutionEvidence(**data)


def _commission(**overrides):
    data = dict(exec_id="exec-1", commission=0.35, currency="USD", realized_pnl=None)
    data.update(overrides)
    return LiveCommissionEvidence(**data)


def _snapshot(**overrides):
    data = dict(
        attempted=True,
        connected=True,
        endpoint_port=4001,
        account_fingerprint=FP,
        executions=(_execution(),),
        commissions=(_commission(),),
    )
    data.update(overrides)
    return IbkrLivePostFillSnapshot(**data)


def test_missing_exact_readonly_confirmation_blocks_before_connection():
    result = preview_ibkr_live_postfill_snapshot(confirmation="no")
    assert result.attempted is False
    assert result.connected is False
    assert result.order_sent is False
    assert result.live_order_sent is False


def test_collection_keeps_cross_client_executions_visible(monkeypatch):
    class ReadyEvent:
        def wait(self, timeout):
            return True

    class FakeExecutionFilter:
        pass

    class FakeProbe:
        def __init__(self):
            self.connected_ready = ReadyEvent()
            self.accounts_ready = ReadyEvent()
            self.executions_ready = ReadyEvent()
            self.accounts = ["DU123"]
            self.raw_executions = []
            self.commissions = []
            self.errors = []
            self.fatal = False

        def connect(self, *args, **kwargs):
            return None

        def reqManagedAccts(self):
            return None

        def reqExecutions(self, req_id, execution_filter):
            assert req_id == 1997
            assert not hasattr(execution_filter, "clientId")

        def isConnected(self):
            return False

    monkeypatch.setattr(subject, "_LivePostFillProbe", FakeProbe)
    monkeypatch.setattr(subject, "ExecutionFilter", FakeExecutionFilter)
    monkeypatch.setattr(
        subject,
        "Thread",
        lambda *args, **kwargs: SimpleNamespace(start=lambda: None),
    )

    snapshot = subject.preview_ibkr_live_postfill_snapshot(
        confirmation=subject.CONFIRMATION_VALUE,
        expected_client_id=681,
        endpoint_port=4001,
        settle_seconds=0,
    )

    assert snapshot.ready is True
    assert snapshot.executions == ()


def test_malformed_managed_account_execution_identity_blocks_snapshot(monkeypatch):
    class ReadyEvent:
        def wait(self, timeout):
            return True

    class FakeExecutionFilter:
        pass

    valid_contract = SimpleNamespace(symbol="AAPL", secType="STK", currency="USD")
    valid_execution = SimpleNamespace(
        acctNumber="DU123",
        side="BOT",
        shares=1,
        price=250,
        orderId=77,
        permId=88,
        clientId=681,
        execId="valid",
        time="20260922 12:00:00",
    )
    malformed_execution = SimpleNamespace(
        acctNumber="DU123",
        side="BOT",
        shares=1,
        price=250,
        orderId=78,
        permId=88,
        clientId="999",
        execId="malformed",
        time="20260922 12:00:01",
    )

    class FakeProbe:
        def __init__(self):
            self.connected_ready = ReadyEvent()
            self.accounts_ready = ReadyEvent()
            self.executions_ready = ReadyEvent()
            self.accounts = ["DU123"]
            self.raw_executions = [
                (valid_contract, valid_execution),
                (valid_contract, malformed_execution),
            ]
            self.commissions = []
            self.errors = []
            self.fatal = False

        def connect(self, *args, **kwargs):
            return None

        def reqManagedAccts(self):
            return None

        def reqExecutions(self, req_id, execution_filter):
            return None

        def isConnected(self):
            return False

    monkeypatch.setattr(subject, "_LivePostFillProbe", FakeProbe)
    monkeypatch.setattr(subject, "ExecutionFilter", FakeExecutionFilter)
    monkeypatch.setattr(
        subject,
        "Thread",
        lambda *args, **kwargs: SimpleNamespace(start=lambda: None),
    )

    snapshot = subject.preview_ibkr_live_postfill_snapshot(
        confirmation=subject.CONFIRMATION_VALUE,
        expected_client_id=681,
        endpoint_port=4001,
        settle_seconds=0,
    )

    assert snapshot.ready is False
    assert snapshot.blocked_reason == "malformed Live execution evidence"
    assert tuple(row.exec_id for row in snapshot.executions) == ("valid",)


def test_mismatched_execution_account_blocks_snapshot(monkeypatch):
    class ReadyEvent:
        def wait(self, timeout):
            return True

    class FakeExecutionFilter:
        pass

    contract = SimpleNamespace(symbol="AAPL", secType="STK", currency="USD")
    selected = SimpleNamespace(
        acctNumber="DU123",
        side="BOT",
        shares=1,
        price=250,
        orderId=77,
        permId=88,
        clientId=681,
        execId="selected",
        time="20260922 12:00:00",
    )
    other_account = SimpleNamespace(
        acctNumber="DU999",
        side="BOT",
        shares=1,
        price=250,
        orderId=78,
        permId=88,
        clientId=999,
        execId="other-account-conflict",
        time="20260922 12:00:01",
    )

    class FakeProbe:
        def __init__(self):
            self.connected_ready = ReadyEvent()
            self.accounts_ready = ReadyEvent()
            self.executions_ready = ReadyEvent()
            self.accounts = ["DU123"]
            self.raw_executions = [
                (contract, selected),
                (contract, other_account),
            ]
            self.commissions = []
            self.errors = []
            self.fatal = False

        def connect(self, *args, **kwargs):
            return None

        def reqManagedAccts(self):
            return None

        def reqExecutions(self, req_id, execution_filter):
            return None

        def isConnected(self):
            return False

    monkeypatch.setattr(subject, "_LivePostFillProbe", FakeProbe)
    monkeypatch.setattr(subject, "ExecutionFilter", FakeExecutionFilter)
    monkeypatch.setattr(
        subject,
        "Thread",
        lambda *args, **kwargs: SimpleNamespace(start=lambda: None),
    )

    snapshot = subject.preview_ibkr_live_postfill_snapshot(
        confirmation=subject.CONFIRMATION_VALUE,
        expected_client_id=681,
        endpoint_port=4001,
        settle_seconds=0,
    )

    assert snapshot.ready is False
    assert snapshot.blocked_reason == "malformed Live execution evidence"
    assert tuple(row.exec_id for row in snapshot.executions) == ("selected",)


def test_execution_row_rejects_coercible_non_integer_broker_identities():
    contract = SimpleNamespace(symbol="AAPL", secType="STK", currency="USD")
    base = dict(
        acctNumber="DU123",
        side="BOT",
        shares=1,
        price=250,
        orderId=77,
        permId=88,
        clientId=681,
        execId="exec-identity",
        time="20260922 12:00:00",
    )

    for field, value in (
        ("orderId", 77.5),
        ("orderId", "77"),
        ("permId", 88.0),
        ("permId", "88"),
        ("clientId", 681.0),
        ("clientId", "681"),
        ("clientId", True),
    ):
        data = dict(base)
        data[field] = value
        execution = SimpleNamespace(**data)
        assert subject._execution_row(contract, execution, "DU123") is None


def test_exact_execution_and_commission_prove_native_cash_effect():
    result = match_live_postfill(
        _snapshot(),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is True
    assert result.execution is not None
    assert result.commission is not None
    assert result.native_cash_effect == -250.35
    assert result.filled_quantity == 1.0
    assert result.vwap_price == 250.0
    assert result.commission_total == 0.35
    assert len(result.executions) == 1
    assert len(result.commissions) == 1


def test_split_fill_aggregates_all_exec_ids_and_commissions():
    snapshot = _snapshot(
        executions=(
            _execution(exec_id="exec-1", quantity=0.4, price=250.0),
            _execution(exec_id="exec-2", quantity=0.6, price=251.0),
        ),
        commissions=(
            _commission(exec_id="exec-1", commission=0.15),
            _commission(exec_id="exec-2", commission=0.20),
        ),
    )
    result = match_live_postfill(
        snapshot,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is True
    assert result.filled_quantity == 1.0
    assert result.vwap_price == 250.6
    assert result.commission_total == 0.35
    assert result.native_cash_effect == -250.95
    assert tuple(row.exec_id for row in result.executions) == ("exec-1", "exec-2")


def test_conflicting_row_sharing_order_and_perm_id_fails_closed():
    """A broker-global permId conflict (same order_id/perm_id, different
    symbol/account/client) must fail closed instead of being silently
    excluded by the matching filter while the legitimate row still proves
    the fill."""
    snapshot = _snapshot(
        executions=(
            _execution(exec_id="exec-1"),
            _execution(
                exec_id="exec-rogue",
                symbol="TSLA",
                client_id=999,
                account_fingerprint="b" * 64,
            ),
        ),
        commissions=(_commission(exec_id="exec-1"),),
    )
    result = match_live_postfill(
        snapshot,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert result.native_cash_effect is None
    assert any(
        "conflicting symbol/sec_type/side/client_id/account row" in item
        for item in result.blockers
    )


def test_conflicting_row_fails_closed_even_with_no_legitimate_match():
    snapshot = _snapshot(
        executions=(
            _execution(exec_id="exec-rogue", symbol="TSLA", client_id=999),
        ),
        commissions=(),
    )
    result = match_live_postfill(
        snapshot,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any(
        "conflicting symbol/sec_type/side/client_id/account row" in item
        for item in result.blockers
    )
    assert any("no matching Live execution rows were found" in item for item in result.blockers)


def test_split_fill_missing_one_commission_fails_closed():
    snapshot = _snapshot(
        executions=(
            _execution(exec_id="exec-1", quantity=0.4),
            _execution(exec_id="exec-2", quantity=0.6),
        ),
        commissions=(_commission(exec_id="exec-1"),),
    )
    result = match_live_postfill(
        snapshot,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert result.native_cash_effect is None
    assert any("exec-2" in item for item in result.blockers)


def test_split_fill_under_or_over_quantity_fails_closed():
    under = _snapshot(
        executions=(
            _execution(exec_id="exec-1", quantity=0.4),
            _execution(exec_id="exec-2", quantity=0.5),
        ),
        commissions=(
            _commission(exec_id="exec-1"),
            _commission(exec_id="exec-2"),
        ),
    )
    assert match_live_postfill(
        under,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    ).ready is False

    over = _snapshot(
        executions=(
            _execution(exec_id="exec-1", quantity=0.4),
            _execution(exec_id="exec-2", quantity=0.7),
        ),
        commissions=(
            _commission(exec_id="exec-1"),
            _commission(exec_id="exec-2"),
        ),
    )
    assert match_live_postfill(
        over,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    ).ready is False


def test_duplicate_execution_or_commission_evidence_fails_closed():
    duplicate_exec = _snapshot(
        executions=(
            _execution(exec_id="exec-1", quantity=0.5),
            _execution(exec_id="exec-1", quantity=0.5),
        ),
        commissions=(_commission(exec_id="exec-1"),),
    )
    result = match_live_postfill(
        duplicate_exec,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any("duplicate exec_id" in item for item in result.blockers)

    duplicate_commission = _snapshot(
        commissions=(_commission(), _commission(commission=0.36)),
    )
    result = match_live_postfill(
        duplicate_commission,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any("found 2" in item for item in result.blockers)


def test_wrong_order_identity_fails_closed():
    result = match_live_postfill(
        _snapshot(),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=999,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert result.execution is None


def test_missing_commission_fails_closed():
    result = match_live_postfill(
        _snapshot(commissions=()),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert result.execution is not None
    assert result.commission is None


def test_wrong_account_fingerprint_fails_closed():
    result = match_live_postfill(
        _snapshot(),
        expected_account_fingerprint="b" * 64,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False


def test_commission_currency_mismatch_fails_closed():
    result = match_live_postfill(
        _snapshot(commissions=(_commission(currency="JPY"),)),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert result.native_cash_effect is None


def test_execution_currency_must_match_ticker_expected_instrument_currency():
    """AAPL is a bounded USD instrument; a JPY-labeled execution/commission pair

    must not be accepted even though execution and commission currencies agree
    with each other.
    """
    result = match_live_postfill(
        _snapshot(
            executions=(_execution(currency="JPY"),),
            commissions=(_commission(currency="JPY"),),
        ),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any(
        "execution currency does not match the ticker's expected instrument currency" in item
        for item in result.blockers
    )


def test_unbounded_ticker_has_no_instrument_currency_mapping():
    result = match_live_postfill(
        _snapshot(executions=(_execution(symbol="TSLA"),)),
        expected_account_fingerprint=FP,
        ticker="TSLA",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any(
        "no bounded instrument-currency mapping for ticker" in item for item in result.blockers
    )


def test_persisted_report_has_no_raw_account_id(tmp_path: Path):
    path = tmp_path / "postfill.json"
    persist_live_postfill_snapshot(_snapshot(), report_path=path)
    text = path.read_text(encoding="utf-8")
    assert '"raw_account_id_persisted": false' in text
    assert "DU123" not in text
    assert '"order_sent": false' in text
    assert '"live_order_sent": false' in text


def test_quantity_requires_exact_decimal_equality_not_isclose():
    """Ported PR #280 finding: math.isclose(1.0000000005, 1.0) would accept a

    real underfill/overfill. Decimal equality must reject even a tiny
    discrepancy.
    """
    result = match_live_postfill(
        _snapshot(executions=(_execution(quantity=1.0000000005),)),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any("does not equal expected total" in item for item in result.blockers)


def test_non_finite_aggregate_from_extreme_values_fails_closed_not_crashes():
    """Ported PR #280 finding: an execution price with an extreme exponent

    can overflow during Decimal multiplication; this must produce a failed
    match, not raise uncaught.
    """
    result = match_live_postfill(
        _snapshot(executions=(_execution(price="1e9999"),)),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert any(
        "non-finite" in item or "cannot be represented finitely" in item
        for item in result.blockers
    )


def test_module_contains_no_order_transport():
    source = Path(
        "src/ai_asset_platform/brokers/ibkr_live_postfill_evidence.py"
    ).read_text(encoding="utf-8")
    forbidden = (
        ".placeOrder(",
        ".cancelOrder(",
        "enable_live_trading = True",
        "whatIf=True",
    )
    for token in forbidden:
        assert token not in source



def test_match_live_postfill_requires_expected_sender_client_id():
    wrong_client = _snapshot(
        executions=(_execution(client_id=672),),
    )
    result = match_live_postfill(
        wrong_client,
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert result.ready is False
    assert "no matching Live execution rows were found" in result.blockers

    correct = match_live_postfill(
        _snapshot(),
        expected_account_fingerprint=FP,
        ticker="AAPL",
        side="BUY",
        quantity=1,
        order_id=77,
        perm_id=88,
        expected_client_id=681,
    )
    assert correct.ready is True



def test_match_live_postfill_rejects_invalid_expected_client_id():
    for bad_client_id in (None, -1, True, 681.0, "681"):
        result = match_live_postfill(
            _snapshot(),
            expected_account_fingerprint=FP,
            ticker="AAPL",
            side="BUY",
            quantity=1,
            order_id=77,
            perm_id=88,
            expected_client_id=bad_client_id,
        )
        assert result.ready is False, bad_client_id
        assert "expected_client_id must be a non-negative exact int" in result.blockers
