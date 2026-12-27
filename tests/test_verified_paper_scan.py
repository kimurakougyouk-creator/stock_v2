from types import SimpleNamespace

import ai_asset_platform.execution.verified_paper_scan as module


def _record(
    ticker="SPY",
    signal="BUY",
    price=700.0,
    source_sha="a" * 40,
    parameters_sha="b" * 64,
):
    return {
        "Ticker": ticker,
        "FinalSignal": signal,
        "Close": price,
        "StrategySourceSHA": source_sha,
        "StrategyParametersSHA": parameters_sha,
    }


def _settings(**overrides):
    values = dict(trailing_stop_percent=5.0, max_holding_days=30)
    values.update(overrides)
    return SimpleNamespace(**values)


def test_buy_uses_broker_verified_quantity_not_legacy_reference_shares(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)
    calls = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record()], "errors": []},
        execute_order=lambda *args: calls.append(args) or {"status": "FILLED"},
        settings=_settings(),
    )
    assert calls == [("SPY", "BUY", 1, 700.0, "a" * 40, "b" * 64)]
    assert result["paper_orders"][0]["status"] == "FILLED"


def test_existing_position_blocks_new_buy_before_executor(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {"SPY": 1})
    monkeypatch.setattr(module.order_manager, "update_trailing_high_price", lambda *a, **k: 700.0)
    monkeypatch.setattr(module.order_manager, "calculate_position_holding_days", lambda ticker: 1)
    monkeypatch.setattr(module.signal_runner, "evaluate_trailing_stop", lambda **kwargs: (False, 0.0))
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)
    called = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record(signal="BUY")], "errors": []},
        execute_order=lambda *args: called.append(args),
        settings=_settings(),
    )
    assert called == []
    assert result["paper_orders"] == []


def test_sell_without_position_is_skipped(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    called = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record(signal="SELL")], "errors": []},
        execute_order=lambda *args: called.append(args),
        settings=_settings(),
    )
    assert called == []
    assert result["execution_errors"] == []


def test_trailing_stop_forces_verified_sell(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {"SPY": 1})
    monkeypatch.setattr(module.order_manager, "update_trailing_high_price", lambda *a, **k: 800.0)
    monkeypatch.setattr(module.order_manager, "calculate_position_holding_days", lambda ticker: 1)
    monkeypatch.setattr(module.signal_runner, "evaluate_trailing_stop", lambda **kwargs: (True, 12.5))
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)
    calls = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record(signal="HOLD", price=700.0)], "errors": []},
        execute_order=lambda *args: calls.append(args) or {"status": "FILLED"},
        settings=_settings(),
    )
    assert calls == [("SPY", "SELL", 1, 700.0, "a" * 40, "b" * 64)]
    assert result["paper_orders"][0]["forced_exit"] is True


def test_time_stop_forces_verified_sell(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {"9432.T": 100})
    monkeypatch.setattr(module.order_manager, "update_trailing_high_price", lambda *a, **k: 160.0)
    monkeypatch.setattr(module.order_manager, "calculate_position_holding_days", lambda ticker: 31)
    monkeypatch.setattr(module.signal_runner, "evaluate_trailing_stop", lambda **kwargs: (False, 0.0))
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 100)
    calls = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record(ticker="9432.T", signal="HOLD", price=150.0)], "errors": []},
        execute_order=lambda *args: calls.append(args) or {"status": "FILLED"},
        settings=_settings(),
    )
    assert calls == [("9432.T", "SELL", 100, 150.0, "a" * 40, "b" * 64)]
    assert result["paper_orders"][0]["forced_exit"] is True


def test_unverified_symbol_never_reaches_executor(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: None)
    called = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record(ticker="MSFT")], "errors": []},
        execute_order=lambda *args: called.append(args),
        settings=_settings(),
    )
    assert called == []
    assert "not registered" in result["execution_errors"][0]["error"]


def test_verified_sell_quantity_larger_than_holdings_is_blocked(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {"9432.T": 50})
    monkeypatch.setattr(module.order_manager, "update_trailing_high_price", lambda *a, **k: 150.0)
    monkeypatch.setattr(module.order_manager, "calculate_position_holding_days", lambda ticker: 1)
    monkeypatch.setattr(module.signal_runner, "evaluate_trailing_stop", lambda **kwargs: (False, 0.0))
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 100)
    called = []
    result = module.execute_verified_actions_from_scan(
        {"records": [_record(ticker="9432.T", signal="SELL", price=150.0)], "errors": []},
        execute_order=lambda *args: called.append(args),
        settings=_settings(),
    )
    assert called == []
    assert "smaller" in result["execution_errors"][0]["error"]


def test_executor_failure_is_collected_and_never_retried(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)
    calls = {"count": 0}
    def fail(*args):
        calls["count"] += 1
        raise RuntimeError("uncertain broker state")
    result = module.execute_verified_actions_from_scan(
        {"records": [_record()], "errors": []},
        execute_order=fail,
        settings=_settings(),
    )
    assert calls["count"] == 1
    assert result["paper_orders"] == []
    assert "uncertain broker state" in result["execution_errors"][0]["error"]


def test_executor_failure_carries_structured_error_codes_without_extra_keys(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)

    def fail(*args):
        exc = RuntimeError("broker rejected the order")
        exc.ibkr_error_codes = [201]
        raise exc

    result = module.execute_verified_actions_from_scan(
        {"records": [_record()], "errors": []},
        execute_order=fail,
        settings=_settings(),
    )
    assert result["execution_errors"][0]["ibkr_error_codes"] == [201]


def test_executor_failure_without_error_codes_attribute_omits_the_key(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)

    def fail(*args):
        raise RuntimeError("uncertain broker state")

    result = module.execute_verified_actions_from_scan(
        {"records": [_record()], "errors": []},
        execute_order=fail,
        settings=_settings(),
    )
    assert "ibkr_error_codes" not in result["execution_errors"][0]


def test_executor_failure_carries_structured_fill_timeout_flag(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)

    def fail(*args):
        exc = RuntimeError("IBKR PaperでFilledを確認できなかったため、注文済みとして記録しません。")
        exc.broker_fill_timed_out = True
        raise exc

    result = module.execute_verified_actions_from_scan(
        {"records": [_record()], "errors": []},
        execute_order=fail,
        settings=_settings(),
    )
    assert result["execution_errors"][0]["broker_fill_timed_out"] is True


def test_executor_failure_without_fill_timeout_attribute_omits_the_key(monkeypatch):
    monkeypatch.setattr(module.order_manager, "get_open_positions", lambda: {})
    monkeypatch.setattr(module, "verified_paper_test_quantity_for_ticker", lambda ticker: 1)

    def fail(*args):
        raise RuntimeError("uncertain broker state")

    result = module.execute_verified_actions_from_scan(
        {"records": [_record()], "errors": []},
        execute_order=fail,
        settings=_settings(),
    )
    assert "broker_fill_timed_out" not in result["execution_errors"][0]


def test_classify_paper_execution_error_market_session_blocked():
    message = (
        "verified Paper market-session guard blocked order: "
        "market closed / venue=NASDAQ / local=2026-10-29T10:00:00"
    )
    assert module.classify_paper_execution_error(message) == (
        module.EXECUTION_ERROR_CLASS_MARKET_SESSION_BLOCKED
    )


def test_classify_paper_execution_error_fx_evidence_unavailable():
    message = "USD->JPY broker FX evidence is unavailable; BUY blocked"
    assert module.classify_paper_execution_error(message) == (
        module.EXECUTION_ERROR_CLASS_FX_EVIDENCE_UNAVAILABLE
    )


def test_classify_paper_execution_error_preflight_blocked():
    assert module.classify_paper_execution_error(
        "verified Paper preflight blocked order: allocation limit"
    ) == module.EXECUTION_ERROR_CLASS_PREFLIGHT_BLOCKED
    assert module.classify_paper_execution_error(
        "verified Paper preflight failed: bad evidence"
    ) == module.EXECUTION_ERROR_CLASS_PREFLIGHT_BLOCKED


def test_classify_paper_execution_error_quantity_not_registered():
    assert module.classify_paper_execution_error(
        "broker-verified Paper quantity is not registered"
    ) == module.EXECUTION_ERROR_CLASS_QUANTITY_NOT_REGISTERED
    assert module.classify_paper_execution_error(
        "broker-verified Paper quantity is invalid"
    ) == module.EXECUTION_ERROR_CLASS_QUANTITY_NOT_REGISTERED


def test_classify_paper_execution_error_negative_position():
    assert module.classify_paper_execution_error(
        "confirmed ledger contains a negative position; execution blocked"
    ) == module.EXECUTION_ERROR_CLASS_NEGATIVE_POSITION


def test_classify_paper_execution_error_insufficient_holdings():
    assert module.classify_paper_execution_error(
        "confirmed holdings are smaller than the broker-verified Paper SELL quantity"
    ) == module.EXECUTION_ERROR_CLASS_INSUFFICIENT_HOLDINGS


def test_classify_paper_execution_error_invalid_reference_price():
    assert module.classify_paper_execution_error(
        "actionable signal has no positive reference price"
    ) == module.EXECUTION_ERROR_CLASS_INVALID_REFERENCE_PRICE


def test_classify_paper_execution_error_holding_age_error():
    assert module.classify_paper_execution_error(
        "confirmed holding age cannot be reconstructed safely: KeyError('x')"
    ) == module.EXECUTION_ERROR_CLASS_HOLDING_AGE_ERROR


def test_classify_paper_execution_error_broker_fill_unconfirmed():
    assert module.classify_paper_execution_error(
        "IBKR PaperでFilledを確認できなかったため、注文済みとして記録しません。status=NOT_SENT"
    ) == module.EXECUTION_ERROR_CLASS_BROKER_FILL_UNCONFIRMED


def test_classify_paper_execution_error_execution_not_attempted():
    assert module.classify_paper_execution_error(
        "IBKR Paper注文は送信前に停止しました: risk blocked"
    ) == module.EXECUTION_ERROR_CLASS_EXECUTION_NOT_ATTEMPTED


def test_classify_paper_execution_error_broker_result_missing():
    assert module.classify_paper_execution_error(
        "IBKR Paper注文結果を取得できませんでした。注文済みとして記録しません。"
    ) == module.EXECUTION_ERROR_CLASS_BROKER_RESULT_MISSING


def test_classify_paper_execution_error_paper_account_not_confirmed():
    label = module.classify_paper_execution_error(
        "IBKR Paperへ接続できません: port=4002: connected account is not confirmed Paper "
        "(managed account count=1)"
    )
    assert label == module.EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_NOT_CONFIRMED


def test_classify_paper_execution_error_paper_account_mismatch():
    label = module.classify_paper_execution_error(
        "IBKR Paperへ接続できません: port=4002: order-connection account does not match "
        "the account verified by the pre-order position guard"
    )
    assert label == module.EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_MISMATCH


def test_classify_paper_execution_error_position_guard_account_id_unavailable():
    label = module.classify_paper_execution_error(
        "broker position guard account id is unavailable; Paper order blocked"
    )
    assert label == module.EXECUTION_ERROR_CLASS_PAPER_ACCOUNT_NOT_CONFIRMED


def test_classify_paper_execution_error_open_order_already_exists():
    label = module.classify_paper_execution_error(
        "broker open order guard blocked: an open order already exists at the broker "
        "for this symbol (order_id=[7])"
    )
    assert label == module.EXECUTION_ERROR_CLASS_OPEN_ORDER_ALREADY_EXISTS
    assert "order_id" not in label


def test_classify_paper_execution_error_open_order_snapshot_not_ready():
    label = module.classify_paper_execution_error(
        "broker open order guard blocked: broker open-order snapshot is not ready"
    )
    assert label == module.EXECUTION_ERROR_CLASS_OPEN_ORDER_ALREADY_EXISTS


def test_classify_paper_execution_error_connection_failed_keeps_error_codes():
    label = module.classify_paper_execution_error(
        "IBKR Paperへ接続できません: port=4002: connect returned False "
        "(ibkr_error_codes=[326]) | port=7497: connect returned False "
        "(ibkr_error_codes=[502])"
    )
    assert label == "BROKER_CONNECTION_FAILED(ibkr_error_codes=[326, 502])"
    assert "port=4002" not in label


def test_classify_paper_execution_error_connection_failed_without_codes_is_still_labeled():
    # Regression: previously a connection failure with no extractable IBKR
    # error code fell all the way through to the generic UNKNOWN_ERROR,
    # making it indistinguishable from a true unclassified error (the exact
    # ambiguity this fix removes -- see the 2026-12-22 9432.T UNKNOWN_ERROR
    # investigation). It must now still be labeled BROKER_CONNECTION_FAILED.
    label = module.classify_paper_execution_error(
        "IBKR Paperへ接続できません: port=4002: Connection refused | port=7497: Connection refused"
    )
    assert label == module.EXECUTION_ERROR_CLASS_BROKER_CONNECTION_FAILED


def test_classify_paper_execution_error_pre_send_disconnect_is_connection_failed():
    # Codex review finding: ExecutionService.execute_ibkr_paper_order()'s own
    # pre-send connection check (service.py) raises the distinct message
    # "IBKRへ接続されていません" when the broker connection is found to be
    # down right before placing the order -- a different message from the
    # initial broker-selection loop's "IBKR Paperへ接続できません". This was
    # previously unmatched and fell through to the generic UNKNOWN_ERROR.
    label = module.classify_paper_execution_error("IBKRへ接続されていません")
    assert label == module.EXECUTION_ERROR_CLASS_BROKER_CONNECTION_FAILED


def test_classify_paper_execution_error_broker_fill_confirmation_timeout():
    message = (
        "IBKR PaperでFilledを確認できなかったため、注文済みとして記録しません。"
        "status=PendingSubmit"
    )
    # Without the structured timeout signal, this stays the existing label.
    assert module.classify_paper_execution_error(message) == (
        module.EXECUTION_ERROR_CLASS_BROKER_FILL_UNCONFIRMED
    )
    assert module.classify_paper_execution_error(
        message, fill_confirmation_timed_out=False
    ) == module.EXECUTION_ERROR_CLASS_BROKER_FILL_UNCONFIRMED
    # The structured (never text-derived) timeout flag selects the more
    # specific label.
    assert module.classify_paper_execution_error(
        message, fill_confirmation_timed_out=True
    ) == module.EXECUTION_ERROR_CLASS_BROKER_FILL_CONFIRMATION_TIMEOUT


def test_classify_paper_execution_error_timeout_flag_is_ignored_for_other_labels():
    # fill_confirmation_timed_out must only ever affect the
    # BROKER_FILL_UNCONFIRMED branch -- passing it alongside an unrelated
    # message must not leak into, or change, any other label.
    label = module.classify_paper_execution_error(
        "verified Paper preflight blocked order: allocation limit",
        fill_confirmation_timed_out=True,
    )
    assert label == module.EXECUTION_ERROR_CLASS_PREFLIGHT_BLOCKED


def test_classify_paper_execution_error_unknown_falls_back_without_leaking_text():
    label = module.classify_paper_execution_error("No security definition has been found")
    assert label == module.EXECUTION_ERROR_CLASS_UNKNOWN_ERROR
    assert "No security definition" not in label
