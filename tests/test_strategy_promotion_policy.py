from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import ai_asset_platform.reports.strategy_promotion_policy as promotion_module

from ai_asset_platform.reports.strategy_promotion_policy import (
    StrategyPromotionPolicy,
    evaluate_strategy_promotion,
    load_strategy_promotion_policy,
    persist_blocked_strategy_promotion_failure,
)
from ai_asset_platform.reports.strategy_profitability_evidence import (
    build_strategy_profitability_evidence,
    evidence_record,
)
from tests.test_strategy_profitability_evidence import (
    _commission,
    _commission_report,
    _fill,
    _natural_intent,
)


SOURCE_SHA = "a" * 40
STRATEGY_SHA = "c" * 40
PARAMETERS_SHA = "e" * 64
NOW = datetime(2026, 9, 23, 3, 0, tzinfo=timezone.utc)


def _policy(**overrides) -> StrategyPromotionPolicy:
    values = dict(
        schema_version=1,
        policy_version="test-v1",
        enabled=True,
        strategy_source_sha=STRATEGY_SHA,
        strategy_parameters_sha=PARAMETERS_SHA,
        minimum_closed_trades=3,
        minimum_net_profit_account_currency=100.0,
        maximum_drawdown_account_currency=500.0,
        minimum_win_rate=50.0,
        minimum_profit_factor=1.2,
        minimum_observation_span_seconds=2 * 24 * 60 * 60,
        maximum_evidence_age_seconds=7 * 24 * 60 * 60,
    )
    values.update(overrides)
    return StrategyPromotionPolicy(**values)


def _trade(day: int, *, pnl: float) -> dict:
    sold = f"2026-09-{20 + day:02d}T03:00:00+00:00"
    bought = f"2026-09-{19 + day:02d}T03:00:00+00:00"
    return {
        "ticker": "9432.T",
        "shares": 100,
        "order_intent_id": f"signal-runner:9432.T:SELL:100:bar-{day}",
        "sell_exec_ids": [f"sell-{day}"],
        "buy_contributions_weighted_average": [
            {
                "order_intent_id": f"signal-runner:9432.T:BUY:100:buy-{day}",
                "buy_exec_ids": [f"buy-{day}"],
                "created_at": bought,
            }
        ],
        "net_realized_pnl_account": pnl,
        "sold_at": sold,
    }


def _report() -> dict:
    trades = [_trade(0, pnl=150.0), _trade(1, pnl=-50.0), _trade(2, pnl=200.0)]
    return {
        "schema_version": 4,
        "evidence_status": "NET_POSITIVE_AFTER_FEES",
        "source_sha": SOURCE_SHA,
        "strategy_source_sha": STRATEGY_SHA,
        "strategy_parameters_sha": PARAMETERS_SHA,
        "generated_at": "2026-09-23T02:30:00+00:00",
        "paper_only": True,
        "broker_connection_used": True,
        "order_sent": False,
        "live_trading": "PROHIBITED",
        "fees_accounted": True,
        "fee_aware": True,
        "broker_provenance_verified": True,
        "unattributed_recovery_fill_count": 0,
        "accounting_excluded_fill_count": 0,
        "accounting_excluded_tickers": [],
        "closed_trade_count": 3,
        "net_realized_pnl": 300.0,
        "net_performance": {
            "total_trades": 3,
            "win_rate": 66.6666666667,
            "net_profit": 300.0,
            "profit_factor": 7.0,
            "profit_factor_unbounded": False,
            "maximum_drawdown": 50.0,
        },
        "realized_trades": trades,
    }


def test_disabled_checked_in_policy_fails_closed_without_thresholds(tmp_path: Path):
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "policy_version": "draft",
                "enabled": False,
                "minimum_closed_trades": None,
            }
        ),
        encoding="utf-8",
    )
    policy = load_strategy_promotion_policy(path)
    decision = evaluate_strategy_promotion(
        _report(),
        policy,
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.status == "PROMOTION_POLICY_BLOCKED"
    assert decision.promotion_policy_passed is False
    assert decision.normal_live_strategy_deployment_allowed is False
    assert "disabled" in " ".join(decision.blockers)


def test_complete_enabled_policy_can_pass_but_never_authorizes_live():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.status == "PROMOTION_POLICY_PASS"
    assert decision.promotion_policy_passed is True
    assert decision.normal_live_strategy_deployment_allowed is False
    assert decision.blockers == ()


def test_trades_within_declared_evaluation_scope_still_pass():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(
            evaluation_scope_tickers=("9432.T",),
            evaluation_scope_start="2026-09-01T00:00:00+00:00",
        ),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.status == "PROMOTION_POLICY_PASS"
    assert decision.promotion_policy_passed is True
    assert decision.blockers == ()


def test_trade_outside_declared_scope_ticker_blocks():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(evaluation_scope_tickers=("AAPL",)),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any(
        "outside the policy's declared evaluation_scope_tickers" in blocker
        for blocker in decision.blockers
    )


def test_trade_before_declared_scope_start_blocks():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(evaluation_scope_start="2026-12-01T00:00:00+00:00"),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any(
        "before the policy's declared evaluation_scope_start" in blocker
        for blocker in decision.blockers
    )


def test_missing_fee_accounting_blocks():
    report = _report()
    report["fees_accounted"] = False

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("fees_accounted" in blocker for blocker in decision.blockers)




def test_unauthenticated_raw_ledger_provenance_blocks_even_when_metrics_pass():
    report = _report()
    report["broker_provenance_verified"] = False

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("provenance" in blocker for blocker in decision.blockers)


def test_report_claiming_no_broker_connection_blocks_even_when_metrics_pass():
    # Regression for Codex P1 finding on PR #350: broker_provenance_verified
    # can only ever be True if a broker connection was actually used (see
    # ai_asset_platform.execution.strategy_broker_provenance), so a report
    # claiming True provenance while denying any broker connection is
    # self-contradictory and must never pass.
    report = _report()
    report["broker_connection_used"] = False

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("broker connection" in blocker for blocker in decision.blockers)


def test_unattributed_broker_recovery_fill_blocks_promotion():
    report = _report()
    report["unattributed_recovery_fill_count"] = 1

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("broker-recovery" in blocker for blocker in decision.blockers)


def test_minimum_closed_trades_blocks():
    report = _report()
    report["closed_trade_count"] = 2
    report["realized_trades"] = report["realized_trades"][:2]
    report["net_realized_pnl"] = 100.0
    report["net_performance"].update(
        total_trades=2,
        win_rate=50.0,
        net_profit=100.0,
        profit_factor=3.0,
        profit_factor_unbounded=False,
        maximum_drawdown=50.0,
    )

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("closed trades" in blocker for blocker in decision.blockers)


def test_maximum_drawdown_blocks():
    report = _report()

    decision = evaluate_strategy_promotion(
        report,
        _policy(maximum_drawdown_account_currency=49.0),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("maximum drawdown" in blocker for blocker in decision.blockers)


def test_stale_latest_trade_blocks():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(maximum_evidence_age_seconds=60),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("evidence age" in blocker for blocker in decision.blockers)




def test_fresh_regenerated_report_cannot_refresh_old_trade_evidence():
    report = _report()
    report["generated_at"] = "2026-09-23T02:59:30+00:00"

    decision = evaluate_strategy_promotion(
        report,
        _policy(maximum_evidence_age_seconds=60),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert decision.observed_evidence_age_seconds == 24 * 60 * 60
    assert any("evidence age" in blocker for blocker in decision.blockers)


def test_minimum_observation_span_blocks():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(minimum_observation_span_seconds=10 * 24 * 60 * 60),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("observation span" in blocker for blocker in decision.blockers)


def test_invalid_source_sha_blocks_even_when_metrics_pass():
    decision = evaluate_strategy_promotion(
        _report(),
        _policy(),
        source_sha="not-a-sha",
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("source_sha" in blocker for blocker in decision.blockers)


def test_profitability_evidence_must_be_bound_to_same_source_sha():
    report = _report()
    report["source_sha"] = "b" * 40

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("does not match" in blocker for blocker in decision.blockers)


def test_strategy_fill_source_must_match_policy_target():
    report = _report()
    report["strategy_source_sha"] = "d" * 40

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("policy target" in blocker for blocker in decision.blockers)




def test_strategy_parameter_identity_must_match_policy_target():
    report = _report()
    report["strategy_parameters_sha"] = "f" * 64

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("strategy_parameters_sha" in blocker for blocker in decision.blockers)


def test_missing_strategy_parameter_identity_blocks():
    report = _report()
    report["strategy_parameters_sha"] = None

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("strategy_parameters_sha" in blocker for blocker in decision.blockers)


def test_missing_strategy_source_evidence_blocks():
    report = _report()
    report["strategy_source_sha"] = None

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("strategy_source_sha" in blocker for blocker in decision.blockers)


def test_inconsistent_summary_metrics_fail_closed():
    report = _report()
    report["net_realized_pnl"] = 999999.0
    report["net_performance"]["net_profit"] = 999999.0

    decision = evaluate_strategy_promotion(
        report,
        _policy(),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is False
    assert any("inconsistent" in blocker for blocker in decision.blockers)


def test_blocked_failure_overwrites_stale_pass_artifact(tmp_path: Path):
    path = tmp_path / "decision.json"
    path.write_text(
        json.dumps(
            {
                "status": "PROMOTION_POLICY_PASS",
                "promotion_policy_passed": True,
                "normal_live_strategy_deployment_allowed": False,
            }
        ),
        encoding="utf-8",
    )

    persist_blocked_strategy_promotion_failure(
        "current input unreadable",
        report_path=path,
    )

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["status"] == "PROMOTION_POLICY_BLOCKED"
    assert payload["promotion_policy_passed"] is False
    assert payload["normal_live_strategy_deployment_allowed"] is False
    assert payload["live_trading"] == "PROHIBITED"
    assert "current input unreadable" in payload["blockers"]


def test_unbounded_profit_factor_can_satisfy_minimum():
    report = _report()
    report["realized_trades"][0]["net_realized_pnl_account"] = 100.0
    report["realized_trades"][1]["net_realized_pnl_account"] = 200.0
    report["realized_trades"][2]["net_realized_pnl_account"] = 300.0
    report["net_realized_pnl"] = 600.0
    report["net_performance"].update(
        total_trades=3,
        win_rate=100.0,
        net_profit=600.0,
        profit_factor=None,
        profit_factor_unbounded=True,
        maximum_drawdown=0.0,
    )

    decision = evaluate_strategy_promotion(
        report,
        _policy(minimum_profit_factor=99.0),
        source_sha=SOURCE_SHA,
        now=NOW,
    )

    assert decision.promotion_policy_passed is True
    assert decision.observed_profit_factor is None


def test_enabled_policy_requires_all_mandatory_numeric_thresholds(tmp_path: Path):
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "policy_version": "broken",
                "enabled": True,
                "strategy_source_sha": STRATEGY_SHA,
                "strategy_parameters_sha": PARAMETERS_SHA,
                "minimum_closed_trades": None,
            }
        ),
        encoding="utf-8",
    )

    try:
        load_strategy_promotion_policy(path)
    except ValueError as exc:
        assert "minimum_closed_trades" in str(exc)
    else:
        raise AssertionError("enabled policy must fail closed when thresholds are missing")


def _build_clean_and_excluded_scenario(*, include_unresolvable_aapl_fill: bool):
    """Shared fixture: three real clean 9432.T round trips, optionally
    alongside one real unresolvable AAPL fill (missing fx_to_account_rate),
    run through the actual build_strategy_profitability_evidence() +
    evidence_record() + evaluate_strategy_promotion() chain used by
    strategy_promotion_policy.py main().
    """
    strategy_source_sha = "b" * 40
    strategy_parameters_sha = "1" * 64

    records = []
    if include_unresolvable_aapl_fill:
        records.append(
            _fill(
                intent=_natural_intent(ticker="AAPL", side="BUY", shares=1),
                side="BUY",
                price=100.0,
                ticker="AAPL",
                shares=1,
                currency="USD",
                fx=None,
                strategy_source_sha=strategy_source_sha,
                strategy_parameters_sha=strategy_parameters_sha,
            ),
        )
    for day in range(3):
        buy_day = 1 + day * 2
        sell_day = buy_day + 1
        records.append(
            _fill(
                intent=_natural_intent(
                    ticker="9432.T",
                    side="BUY",
                    shares=100,
                    bar_key=f"2026-09-{buy_day:02d}T10:00:00+09:00",
                ),
                side="BUY",
                price=150.0,
                exec_ids=[f"buy-{day}"],
                strategy_source_sha=strategy_source_sha,
                strategy_parameters_sha=strategy_parameters_sha,
            )
        )
        records[-1]["created_at"] = f"2026-09-{buy_day:02d}T10:00:00+09:00"
        records.append(
            _fill(
                intent=_natural_intent(
                    ticker="9432.T",
                    side="SELL",
                    shares=100,
                    bar_key=f"2026-09-{sell_day:02d}T10:00:00+09:00",
                ),
                side="SELL",
                price=160.0,
                exec_ids=[f"sell-{day}"],
                strategy_source_sha=strategy_source_sha,
                strategy_parameters_sha=strategy_parameters_sha,
            )
        )
        records[-1]["created_at"] = f"2026-09-{sell_day:02d}T10:00:00+09:00"

    commissions = _commission_report(
        *[_commission(f"buy-{day}", 5.0, "JPY") for day in range(3)],
        *[_commission(f"sell-{day}", 5.0, "JPY") for day in range(3)],
    )

    result = build_strategy_profitability_evidence(
        records,
        account_currency="JPY",
        commission_report=commissions,
        broker_provenance_verified=True,
    )
    if include_unresolvable_aapl_fill:
        assert result.accounting_excluded_tickers == ("AAPL",)
    else:
        assert result.accounting_excluded_tickers == ()
    assert result.closed_trade_count == 3
    assert result.strategy_source_sha == strategy_source_sha
    assert result.strategy_parameters_sha == strategy_parameters_sha

    source_sha = "a" * 40
    profitability = evidence_record(
        result,
        source_sha=source_sha,
        generated_at=datetime(2026, 9, 10, 0, 0, tzinfo=timezone.utc),
        broker_connection_used=True,
    )

    policy = StrategyPromotionPolicy(
        schema_version=1,
        policy_version="integration-test-v1",
        enabled=True,
        strategy_source_sha=strategy_source_sha,
        strategy_parameters_sha=strategy_parameters_sha,
        minimum_closed_trades=3,
        minimum_net_profit_account_currency=1.0,
        maximum_drawdown_account_currency=1_000_000.0,
        minimum_observation_span_seconds=1,
        maximum_evidence_age_seconds=365 * 24 * 60 * 60,
    )

    decision = evaluate_strategy_promotion(
        profitability,
        policy,
        source_sha=source_sha,
        now=datetime(2026, 9, 10, 1, 0, tzinfo=timezone.utc),
    )
    return result, decision


def test_unresolvable_ticker_blocks_final_promotion_pass_even_for_an_otherwise_clean_ticker():
    """End-to-end integration, not just the evidence layer in isolation: a
    real unresolvable fill (AAPL, missing fx_to_account_rate) coexists with
    three real clean 9432.T round trips, run through the actual
    build_strategy_profitability_evidence() + evidence_record() +
    evaluate_strategy_promotion() chain used by strategy_promotion_policy.py
    main(). Per-ticker isolation in the evidence layer keeps the *report*
    honest (9432.T's own numbers are not corrupted by AAPL's problem), but
    the formal PROMOTION_POLICY_PASS decision must still refuse to pass
    while ANY fill anywhere was excluded for unresolvable accounting --
    excluding a problem ticker from the report must never be mistaken for
    having resolved it.
    """
    result, decision = _build_clean_and_excluded_scenario(
        include_unresolvable_aapl_fill=True
    )
    assert result.accounting_excluded_tickers == ("AAPL",)

    assert decision.status == "PROMOTION_POLICY_BLOCKED", decision.blockers
    assert decision.promotion_policy_passed is False
    assert decision.normal_live_strategy_deployment_allowed is False
    assert any(
        "accounting_excluded_fill_count" in blocker for blocker in decision.blockers
    )


def test_no_exclusion_and_all_conditions_met_reaches_final_promotion_pass():
    """Same real end-to-end chain as above, minus the unresolvable AAPL
    fill: with accounting_excluded_fill_count == 0 and every other policy
    condition satisfied, PROMOTION_POLICY_PASS must still be reachable --
    the new exclusion blocker must not itself become an unconditional block.
    """
    result, decision = _build_clean_and_excluded_scenario(
        include_unresolvable_aapl_fill=False
    )
    assert result.accounting_excluded_tickers == ()

    assert decision.status == "PROMOTION_POLICY_PASS", decision.blockers
    assert decision.promotion_policy_passed is True
    assert decision.normal_live_strategy_deployment_allowed is False
    assert decision.observed_closed_trades == 3


def test_module_contains_no_broker_mutation_api_calls():
    source_path = (
        Path(__file__).parents[1]
        / "src"
        / "ai_asset_platform"
        / "reports"
        / "strategy_promotion_policy.py"
    )
    source = source_path.read_text(encoding="utf-8")

    for forbidden in (
        "placeOrder(",
        "cancelOrder(",
        "reqOpenOrders(",
        "reqAllOpenOrders(",
        "enable_live_trading=True",
        "live_trading_unlocked=True",
    ):
        assert forbidden not in source

def test_main_regenerates_profitability_from_raw_ledgers_instead_of_loading_mutable_report(
    monkeypatch,
):
    raw_result = object()
    canonical_report = {"canonical_from_raw_ledgers": True}
    observed = {}

    monkeypatch.setattr(
        promotion_module,
        "load_strategy_promotion_policy",
        lambda path: _policy(),
    )
    monkeypatch.setattr(promotion_module, "_git_head", lambda: SOURCE_SHA)
    monkeypatch.setattr(
        promotion_module,
        "_load_json_object",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("mutable profitability JSON must not be promotion authority")
        ),
    )
    fake_provenance = SimpleNamespace(verified=True)
    monkeypatch.setattr(
        promotion_module,
        "audit_strategy_profitability_evidence_with_broker_provenance",
        lambda: (raw_result, fake_provenance),
    )

    def _persist_raw(result, *, source_sha, broker_connection_used):
        observed["persisted_result"] = result
        observed["persisted_source_sha"] = source_sha
        observed["persisted_broker_connection_used"] = broker_connection_used

    monkeypatch.setattr(
        promotion_module,
        "persist_strategy_profitability_evidence",
        _persist_raw,
    )

    def _canonical_record(result, *, source_sha, broker_connection_used):
        assert result is raw_result
        assert source_sha == SOURCE_SHA
        observed["evidence_record_broker_connection_used"] = broker_connection_used
        return canonical_report

    monkeypatch.setattr(
        promotion_module,
        "profitability_evidence_record",
        _canonical_record,
    )

    def _evaluate(report, policy, *, source_sha):
        observed["evaluated_report"] = report
        observed["evaluated_source_sha"] = source_sha
        return SimpleNamespace(
            status="PROMOTION_POLICY_PASS",
            policy_version=policy.policy_version,
            source_sha=source_sha,
            promotion_policy_passed=True,
            normal_live_strategy_deployment_allowed=False,
            blockers=(),
        )

    monkeypatch.setattr(promotion_module, "evaluate_strategy_promotion", _evaluate)
    monkeypatch.setattr(
        promotion_module,
        "persist_strategy_promotion_decision",
        lambda decision: observed.setdefault("decision", decision),
    )

    assert promotion_module.main() == 0
    assert observed["persisted_result"] is raw_result
    assert observed["persisted_source_sha"] == SOURCE_SHA
    assert observed["evaluated_report"] is canonical_report
    assert observed["evaluated_source_sha"] == SOURCE_SHA
    assert observed["decision"].normal_live_strategy_deployment_allowed is False
    # Regression for Codex P1 finding on PR #350: main() must propagate the
    # actual broker-connection-used state (derived from whether a
    # BrokerProvenanceResult was produced at all) into both the persisted
    # evidence and the record handed to the evaluator, instead of silently
    # defaulting both to False regardless of what the broker-provenance
    # audit actually did.
    assert observed["persisted_broker_connection_used"] is True
    assert observed["evidence_record_broker_connection_used"] is True
