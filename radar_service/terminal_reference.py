"""Verified R-LIVE references for the public terminal, with their original clocks."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

from finco_radar.authority.r_live_policy import APPROVED_BY_CANONICAL_ID, RLiveAssetPolicy
from radar_service.rwa.r_live_snapshot_store import read_snapshots_readonly
from radar_service.rwa.r_live_snapshot_view import (
    HISTORY_SOURCE,
    STATE_AVAILABLE,
    STATE_STALE,
    build_snapshot_view,
    reevaluate_snapshot_row,
)

POLICIES_BY_UID = {policy.economic_asset_uid: policy for policy in APPROVED_BY_CANONICAL_ID.values()}


def _clock(value, now):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None or stamp > now:
        return None
    return stamp


@dataclass(frozen=True)
class ReferenceMetric:
    value: str
    unit: str
    source: str
    observed_at: str
    age_seconds: int


@dataclass(frozen=True)
class PersistedReference:
    state: str
    source: str
    collected_at: str
    collection_age_seconds: int
    evidence_digest: str
    token_price: ReferenceMetric
    robinhood_basis: ReferenceMetric | None

    def to_dict(self):
        return asdict(self)


def _metric(row, now):
    if not isinstance(row, dict) or row.get("state") != STATE_AVAILABLE:
        return None
    value = row.get("price_usd_per_token")
    try:
        price = Decimal(value) if isinstance(value, str) else None
    except InvalidOperation:
        return None
    observed = _clock(row.get("observed_at"), now)
    source = row.get("source")
    if price is None or not price.is_finite() or price <= 0 or observed is None or not isinstance(source, str) or not source:
        return None
    return ReferenceMetric(value, "USD per token", source, row["observed_at"], int((now - observed).total_seconds()))


def _reference(row: dict, policy: RLiveAssetPolicy, now: datetime):
    data = row.get("data") or {}
    key = policy.asset_key
    if data.get("economic_asset_uid") != policy.economic_asset_uid or data.get("exact_asset_key") != {
        "canonical_id": key.canonical_id,
        "chain_id": key.chain_id,
        "contract_address": key.contract_address,
    }:
        return None
    token = _metric(data.get("token_reference"), now)
    snapshot = row["snapshot"]
    collected = _clock(snapshot["collected_at"], now)
    digest = snapshot["evidence_digest"]
    if token is None or collected is None or not digest:
        return None
    basis = _metric(data.get("robinhood_basis"), now)
    state = row["state"]
    if row["source"] == HISTORY_SOURCE:
        # The timer publishes the exact-key B1.3 ledger. Apply the same
        # evidence-clock policy as the latest snapshot to those observations.
        evaluated = reevaluate_snapshot_row({
            "canonical_id": row["canonical_id"],
            "state": STATE_AVAILABLE,
            "payload": {"data": data},
            "collected_at": snapshot["collected_at"],
            "evidence_digest": digest,
        }, now=now)
        state = STATE_AVAILABLE if evaluated["state"] == STATE_AVAILABLE else STATE_STALE
    return PersistedReference(
        state,
        row["source"], snapshot["collected_at"], int((now - collected).total_seconds()),
        digest, token, basis,
    )


def read_references(*, now: datetime, path: str | None = None):
    rows = build_snapshot_view(now=now, path=path)["rows"]
    references = {}
    for row in rows:
        policy = APPROVED_BY_CANONICAL_ID[row["canonical_id"]]
        if row["state"] == STATE_AVAILABLE and (reference := _reference(row, policy, now)):
            references[policy.economic_asset_uid] = reference
    if len(references) < len(POLICIES_BY_UID):
        for stored in read_snapshots_readonly(path=path):
            policy = APPROVED_BY_CANONICAL_ID.get(stored["canonical_id"])
            if policy is None or policy.economic_asset_uid in references or stored["state"] != STATE_AVAILABLE:
                continue
            row = reevaluate_snapshot_row(stored, now=now)
            if row["state"] == STATE_STALE and (reference := _reference(row, policy, now)):
                references[policy.economic_asset_uid] = reference
    return references
