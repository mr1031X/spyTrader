"""Bounded, per-session opportunity and execution decision diagnostics."""
from __future__ import annotations

from collections import Counter
from datetime import datetime
from hashlib import sha256
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from .database import OpportunityDiagnosticRecord, OptionQuoteObservation, json_safe

ET = ZoneInfo("America/New_York")
RECENT_SCAN_LIMIT = 25


def record_scan(session, mode: str, symbol: str, now: datetime, payload: dict[str, Any]) -> None:
    day = now.astimezone(ET).date()
    item = session.scalar(select(OpportunityDiagnosticRecord).where(
        OpportunityDiagnosticRecord.day == day,
        OpportunityDiagnosticRecord.mode == mode,
        OpportunityDiagnosticRecord.underlying == symbol,
    ))
    if item is None:
        item = OpportunityDiagnosticRecord(
            day=day, mode=mode, underlying=symbol, scans=0, bullish_considered=0,
            bearish_considered=0, rejected_signals=0, qualified_signals=0,
            contracts_evaluated=0, contracts_rejected=0, raw_candidates=0,
            score_qualified=0, contract_eligible=0, risk_approved=0, orders_submitted=0,
            rejection_counts={}, recent_scans=[],
        )
        session.add(item)
    safe = json_safe(payload)
    item.scans += 1
    item.last_scan_at = now
    item.last_scan = safe
    recent = list(item.recent_scans or [])
    recent.append(safe)
    item.recent_scans = recent[-RECENT_SCAN_LIMIT:]
    directions = [
        strategy.get("direction") for strategy in safe.get("strategies", [])
        if strategy.get("direction") in {"call", "put"}
    ]
    if not directions:
        directions = [candidate.get("direction") for candidate in safe.get("candidates", [])]
    for direction in directions:
        if direction == "call":
            item.bullish_considered += 1
        elif direction == "put":
            item.bearish_considered += 1
    item.rejected_signals += int(safe.get("signals_rejected", 0))
    item.qualified_signals += int(safe.get("qualified_signals", 0))
    item.raw_candidates += int(safe.get("raw_candidates", len(safe.get("candidates", []))))
    item.score_qualified += int(safe.get("score_qualified", 0))
    item.contract_eligible += int(safe.get("contract_eligible", 0))
    item.risk_approved += int(safe.get("risk_approved", safe.get("qualified_signals", 0)))
    item.orders_submitted += int(safe.get("orders_submitted", 0))
    selections = safe.get("contract_selections") or [safe.get("contract_selection") or {}]
    for stats in selections:
        item.contracts_evaluated += int(stats.get("discovered", 0))
        item.contracts_rejected += int(stats.get("rejected", 0))
    reasons = Counter(item.rejection_counts or {})
    reasons.update(code for code in safe.get("rejection_reasons", []) if code)
    item.rejection_counts = dict(reasons.most_common(30))
    decision = safe.get("final_decision")
    if decision in {"QUALIFIED", "ORDER_SUBMITTED"}:
        item.last_qualifying_signal = safe
    if decision in {"ORDER_SUBMITTED", "ORDER_REJECTED"}:
        item.last_order_attempt = safe
    item.updated_at = now
    session.commit()


def record_option_observations(session, mode: str, candidate, snapshots) -> int:
    observations = []
    for snapshot in snapshots:
        contract = snapshot.contract
        quote = snapshot.quote
        identity = f"{contract.symbol}|{quote.provider}|{quote.timestamp.isoformat()}"
        observation_id = sha256(identity.encode()).hexdigest()
        observations.append(OptionQuoteObservation(
            id=observation_id, mode=mode, underlying=candidate.underlying,
            strategy=candidate.strategy, direction=candidate.direction, event_key=candidate.event_key,
            contract_symbol=contract.symbol, option_type=contract.option_type,
            strike=contract.strike, expiration=contract.expiration, provider=quote.provider,
            bid=quote.bid, ask=quote.ask, bid_size=quote.bid_size, ask_size=quote.ask_size,
            provider_timestamp=quote.timestamp, received_at=quote.received_at,
            delta=snapshot.delta, gamma=snapshot.gamma, theta=snapshot.theta,
            implied_volatility=snapshot.implied_volatility,
            open_interest=snapshot.open_interest, volume=snapshot.volume,
        ))
    if not observations:
        return 0
    ids = [item.id for item in observations]
    existing = set(session.scalars(select(OptionQuoteObservation.id).where(
        OptionQuoteObservation.id.in_(ids),
    )))
    added = [item for item in observations if item.id not in existing]
    session.add_all(added)
    session.commit()
    return len(added)
