from types import SimpleNamespace

import ai_asset_platform.brokers.ibkr_execution_snapshot as module


def test_exec_details_normalizes_broker_side_and_preserves_evidence():
    probe = module._ExecutionSnapshotProbe()
    contract = SimpleNamespace(
        symbol="spy",
        secType="STK",
        currency="USD",
        primaryExchange="ARCA",
        exchange="SMART",
    )
    execution = SimpleNamespace(
        execId="abc.1",
        orderId=3,
        permId=77,
        side="BOT",
        shares=1,
        price=765.45,
        exchange="OVERNIGHT",
        time="20260822  20:01:00 America/New_York",
        acctNumber="DU123",
    )

    probe.execDetails(992, contract, execution)

    assert probe.executions == [
        module.IbkrExecutionEvidence(
            exec_id="abc.1",
            order_id=3,
            perm_id=77,
            symbol="SPY",
            sec_type="STK",
            currency="USD",
            exchange="OVERNIGHT",
            side="BUY",
            quantity=1.0,
            price=765.45,
            time="20260822  20:01:00 America/New_York",
            account="DU123",
        )
    ]


def test_exec_details_captures_order_ref_when_ibkr_returns_one():
    probe = module._ExecutionSnapshotProbe()
    contract = SimpleNamespace(symbol="AAPL", secType="STK", currency="USD", exchange="SMART")
    execution = SimpleNamespace(
        execId="abc.2",
        orderId=4,
        permId=88,
        side="SLD",
        shares=1,
        price=250.0,
        time="20261214 23:40:58",
        acctNumber="DU123",
        orderRef="signal-runner:AAPL:SELL:1:2026-12-14T23:40:58+09:00",
    )

    probe.execDetails(993, contract, execution)

    assert probe.executions[0].order_ref == (
        "signal-runner:AAPL:SELL:1:2026-12-14T23:40:58+09:00"
    )


def test_exec_details_order_ref_is_none_when_ibkr_returns_none():
    probe = module._ExecutionSnapshotProbe()
    contract = SimpleNamespace(symbol="AAPL", secType="STK", currency="USD", exchange="SMART")
    execution = SimpleNamespace(
        execId="abc.3",
        orderId=5,
        permId=89,
        side="SLD",
        shares=1,
        price=250.0,
        time="20261214 23:40:58",
        acctNumber="DU123",
        orderRef="",
    )

    probe.execDetails(993, contract, execution)

    assert probe.executions[0].order_ref is None


def test_exec_details_rejects_malformed_or_nonpositive_rows():
    probe = module._ExecutionSnapshotProbe()
    contract = SimpleNamespace(symbol="SPY", secType="STK", currency="USD", exchange="SMART")
    probe.execDetails(
        992,
        contract,
        SimpleNamespace(execId="x", orderId=1, permId=2, side="BOT", shares=0, price=1),
    )
    probe.execDetails(
        992,
        contract,
        SimpleNamespace(execId="y", orderId=1, permId=2, side="UNKNOWN", shares=1, price=1),
    )
    assert probe.executions == []


def test_snapshot_ready_never_implies_order_transmission():
    snapshot = module.IbkrPaperExecutionSnapshot(
        connected=True,
        endpoint_port=4002,
        executions=(),
        order_sent=False,
        errors=(),
    )
    assert snapshot.ready is True
    assert snapshot.order_sent is False


def test_preview_connects_with_the_commission_and_completed_order_clientid_offset(monkeypatch):
    """ibkr_execution_snapshot must use the same +273 clientId offset as
    ibkr_commission_snapshot.py and ibkr_completed_order_evidence.py so a
    single Paper Gateway Master Client ID can authorize all three existing,
    unmodified read-only collectors without requiring the order-placing
    clientId (0) or any live broker connection.
    """
    captured_client_ids: list[int] = []

    def fake_connect(self, host, port, client_id):
        captured_client_ids.append(client_id)
        raise OSError("no gateway available in this test")

    monkeypatch.setattr(module._ExecutionSnapshotProbe, "connect", fake_connect)

    result = module.preview_ibkr_paper_execution_snapshot(timeout=0.1)

    assert captured_client_ids == [273, 273]
    assert result.connected is False
    assert result.order_sent is False
