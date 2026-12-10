from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from backend.config import BotSettings, aggressive_paper_settings
from backend.indicators import IndicatorSnapshot
from backend.risk_manager import RiskManager
from backend.strategies import _directional_momentum_detail


def snapshot(*, direction, price, vwap, ema9, ema21, ema50):
    bullish = direction == "call"
    return IndicatorSnapshot(
        price=price, vwap=vwap, ema9=ema9, ema21=ema21, ema50=ema50,
        rsi=60 if bullish else 40, macd=1 if bullish else -1,
        macd_signal=0.5 if bullish else -0.5, macd_histogram=0.5 if bullish else -0.5,
        atr=1, relative_volume=1.2, opening_range_high=110, opening_range_low=90,
        support=90, resistance=110, momentum=0.01 if bullish else -0.01,
        volatility_ratio=1.0,
    )


def directional_inputs(direction):
    bullish = direction == "call"
    start = datetime(2026, 11, 20, 14, 30, tzinfo=timezone.utc)
    one_prices = np.linspace(104, 105, 20) if bullish else np.linspace(96, 95, 20)
    one = pd.DataFrame({
        "timestamp": [start + timedelta(minutes=index) for index in range(20)],
        "open": one_prices - (0.03 if bullish else -0.03),
        "high": one_prices + 0.04, "low": one_prices - 0.04,
        "close": one_prices, "volume": np.full(20, 1000),
    })
    boundary = one["high"].iloc[-6:-1].max() if bullish else one["low"].iloc[-6:-1].min()
    close = boundary + 0.1 if bullish else boundary - 0.1
    one.loc[one.index[-1], "open"] = close - 0.12 if bullish else close + 0.12
    one.loc[one.index[-1], "close"] = close
    one.loc[one.index[-1], "high"] = close + 0.03
    one.loc[one.index[-1], "low"] = close - 0.03
    five_prices = np.linspace(100, 105, 20) if bullish else np.linspace(100, 95, 20)
    five = pd.DataFrame({
        "timestamp": [start + timedelta(minutes=5 * index) for index in range(20)],
        "open": five_prices, "high": five_prices + 0.05, "low": five_prices - 0.05,
        "close": five_prices, "volume": np.full(20, 1000),
    })
    i1 = snapshot(
        direction=direction, price=close, vwap=104 if bullish else 96,
        ema9=104.8 if bullish else 95.2, ema21=104.5 if bullish else 95.5,
        ema50=104 if bullish else 96,
    )
    i5 = snapshot(
        direction=direction, price=105 if bullish else 95, vwap=104 if bullish else 96,
        ema9=105 if bullish else 95, ema21=104.5 if bullish else 95.5,
        ema50=104 if bullish else 96,
    )
    return one, five, i1, i5


def evaluate(one, five, i1, i5, monkeypatch):
    monkeypatch.setattr(
        "backend.strategies.compute_indicators",
        lambda frame, opening_minutes: i1 if frame is one else i5,
    )
    return _directional_momentum_detail("SPY", one, five, 15)


@pytest.mark.parametrize("direction", ["call", "put"])
def test_directional_momentum_requires_fresh_trigger_and_allows_weighted_confirmation(
    monkeypatch, direction,
):
    one, five, i1, i5 = directional_inputs(direction)
    result = evaluate(one, five, i1, i5, monkeypatch)
    assert result.candidate is not None
    assert result.candidate.direction == direction
    assert result.candidate.strategy == "directional_momentum"
    assert result.conditions["fresh_directional_trigger"]
    assert result.conditions["weighted_confirmation"]

    i5 = IndicatorSnapshot(**{**i5.__dict__, "ema9": i5.ema21})
    imperfect = evaluate(one, five, i1, i5, monkeypatch)
    assert not imperfect.conditions["ema_confirmation"]
    assert imperfect.candidate is not None

    repeated = evaluate(one, five, i1, i5, monkeypatch)
    assert repeated.candidate.event_key == imperfect.candidate.event_key


@pytest.mark.parametrize("direction", ["call", "put"])
def test_directional_momentum_rejects_no_new_trigger_and_overextension(monkeypatch, direction):
    one, five, i1, i5 = directional_inputs(direction)
    close = float(one["close"].iloc[-2])
    one.loc[one.index[-1], ["open", "close"]] = close
    one.loc[one.index[-1], "high"] = close + 0.01
    one.loc[one.index[-1], "low"] = close - 0.01
    no_trigger = evaluate(one, five, i1, i5, monkeypatch)
    assert no_trigger.candidate is None
    assert "MOMENTUM_TRIGGER_NOT_CONFIRMED" in no_trigger.rejected

    one, five, i1, i5 = directional_inputs(direction)
    i1 = IndicatorSnapshot(**{**i1.__dict__, "vwap": 100})
    extended = evaluate(one, five, i1, i5, monkeypatch)
    assert extended.candidate is None
    assert "OVEREXTENDED_PRICE" in extended.rejected


def test_aggressive_one_contract_boost_preserves_conservative_and_caps():
    risk = RiskManager()
    conservative = risk.position_size(85, 6, 100, 10_000, 10_000, BotSettings())
    assert conservative.quantity == 0
    assert not conservative.minimum_contract_boost_applied

    settings = aggressive_paper_settings(BotSettings())
    boosted = risk.position_size(85, 6, 100, 10_000, 10_000, settings)
    assert boosted.quantity == 1
    assert boosted.capital_allocated == 600
    assert boosted.allocation_percent == pytest.approx(6)
    assert boosted.required_one_contract_allocation_percent == pytest.approx(6)
    assert boosted.minimum_contract_boost_applied
    assert boosted.intended_stop_loss == 60

    capped = risk.position_size(85, 25, 100, 10_000, 10_000, settings)
    assert capped.quantity == 0
    assert capped.required_one_contract_allocation_percent == 25
    assert capped.affordability_rejection == "MAX_ALLOCATION_EXCEEDED"

    buying_power = risk.position_size(85, 6, 100, 10_000, 500, settings)
    assert buying_power.quantity == 0
    assert buying_power.affordability_rejection == "INSUFFICIENT_BUYING_POWER"

    below_threshold = risk.position_size(69, 6, 100, 10_000, 10_000, settings)
    assert below_threshold.quantity == 0
    assert not below_threshold.minimum_contract_boost_applied


def test_aggressive_profile_never_validates_for_live():
    with pytest.raises(ValueError, match="restricted to Alpaca Paper"):
        BotSettings(
            trading_mode="live", trading_profile="aggressive_paper",
            enabled_strategies=["directional_momentum"],
        )


def test_candidate_quote_recording_is_deduplicated(session):
    from backend.broker import OptionContract
    from backend.diagnostics import record_option_observations
    from backend.market_data import OptionSnapshot, Quote
    from backend.strategies import SignalCandidate

    now = datetime.now(timezone.utc).replace(microsecond=0)
    contract = OptionContract(
        "SPY261211C00600000", "SPY", "call", 600, datetime(2026, 12, 11).date(),
    )
    snapshot = OptionSnapshot(
        contract, Quote(contract.symbol, 2, 2.04, now, "alpaca_opra", 5, 6, now),
        0.45, 0.04, -0.1, 0.3, 1000, 500,
    )
    candidate = SignalCandidate(
        "SPY", "call", "directional_momentum", "strong bullish",
        {"momentum": 1}, ["test"], 600, 1, event_key="event",
    )
    assert record_option_observations(session, "paper", candidate, [snapshot]) == 1
    assert record_option_observations(session, "paper", candidate, [snapshot]) == 0

    from sqlalchemy import select
    from backend.database import OptionQuoteObservation
    stored = session.scalar(select(OptionQuoteObservation))
    assert stored.provider_timestamp.replace(tzinfo=timezone.utc) == now
    assert stored.received_at.replace(tzinfo=timezone.utc) == now
    assert stored.delta == 0.45


def test_funnel_counters_and_execution_blocker_outcome(session):
    from backend.diagnostics import record_scan
    from backend.main import _daily_outcome

    now = datetime.now(timezone.utc)
    record_scan(session, "paper", "SPY", now, {
        "raw_candidates": 1, "score_qualified": 1, "contract_eligible": 1,
        "risk_approved": 1, "orders_submitted": 0, "final_decision": "ORDER_REJECTED",
    })
    from sqlalchemy import select
    from backend.database import OpportunityDiagnosticRecord
    item = session.scalar(select(OpportunityDiagnosticRecord))
    funnel = {
        "market_scans": item.scans, "candidates": item.raw_candidates,
        "score_qualified": item.score_qualified, "contract_eligible": item.contract_eligible,
        "risk_approved": item.risk_approved, "orders_submitted": item.orders_submitted,
        "orders_filled": 0,
    }
    assert funnel == {
        "market_scans": 1, "candidates": 1, "score_qualified": 1,
        "contract_eligible": 1, "risk_approved": 1, "orders_submitted": 0, "orders_filled": 0,
    }
    assert _daily_outcome(False, funnel)["code"] == "EXECUTION_BLOCKER"
    assert _daily_outcome(False, funnel)["execution_blocker"]


def test_diagnostic_migration_preserves_existing_rows(session):
    from backend.database import OpportunityDiagnosticRecord, SessionLocal, engine, init_db

    session.add(OpportunityDiagnosticRecord(
        day=datetime(2026, 11, 20).date(), mode="paper", underlying="SPY", scans=7,
        rejection_counts={"EXISTING": 2}, recent_scans=[{"preserved": True}],
    ))
    session.commit()
    with engine.begin() as connection:
        for name in ("raw_candidates", "score_qualified", "contract_eligible", "risk_approved", "orders_submitted"):
            connection.exec_driver_sql(f"ALTER TABLE opportunity_diagnostics DROP COLUMN {name}")
    init_db()
    with SessionLocal() as verification:
        item = verification.query(OpportunityDiagnosticRecord).one()
        assert item.scans == 7
        assert item.rejection_counts == {"EXISTING": 2}
        assert item.recent_scans == [{"preserved": True}]
        assert item.raw_candidates == 0


def test_aggressive_live_activation_is_rejected_before_broker_calls(session):
    from backend.config import Environment
    from backend.database import SessionLocal
    from backend.trading_bot import TradingBot

    bot = TradingBot(Environment(), SessionLocal)
    with pytest.raises(RuntimeError, match="cannot be activated"):
        bot.activate_live(aggressive_paper_settings(BotSettings()))
