"""Read-only Radar browser surfaces backed by standalone persisted sources."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import sqlite3
import os
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from finco_radar.authority.r_live_policy import APPROVED_BY_CANONICAL_ID, SUPPORTED_CHAIN_ID
from radar_service.economy.service import EconomyDashboardService
from radar_service.economy.store import StoredEconomyProvider
from radar_service.market_snapshots import read_dashboard
from radar_service.rwa.rwa_basis import build_rwa_basis_monitor
from finco_radar.venues.intelligence import effective_observation_state
from finco_radar.venues.models import RegistryStatus
from finco_radar.venues.registry import VenueRegistry
from finco_radar.venues.seed_loader import load_seed
from finco_radar.venues.store import VenueMarketStore
from radar_service.routers.crypto_public_router import _require_crypto_api
from radar_service.rwa.robinhood_registry_snapshot_store import RobinhoodRegistrySnapshotStore
from radar_service.terminal_reference import POLICIES_BY_UID, read_references

ROOT = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=ROOT / "templates")
router = APIRouter()


def public_origin() -> str:
    value = os.getenv("FINCO_RADAR_PUBLIC_ORIGIN", "https://radar.finco.one").strip().rstrip("/")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or parts.path or parts.query or parts.fragment or parts.username:
        raise ValueError("FINCO_RADAR_PUBLIC_ORIGIN must be an HTTPS origin")
    return value


def _page(request: Request, title: str, description: str, *, columns=(), sections=(), reason=None, status=200, pagination=None):
    return templates.TemplateResponse(
        request=request,
        name="radar/observations.html",
        context={
            "title": title, "description": description, "columns": columns, "sections": sections,
            "reason": reason, "pagination": pagination, "canonical_url": public_origin() + request.url.path,
        },
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/radar/r-live", response_class=HTMLResponse)
def r_live(request: Request):
    references = read_references(now=datetime.now(timezone.utc))
    rows = []
    for uid, policy in POLICIES_BY_UID.items():
        ref = references.get(uid)
        rows.append((policy.symbol, f"/radar/r-live/{policy.asset_key.canonical_id}", (
            ref.state if ref else "UNAVAILABLE",
            ref.token_price.value if ref else None,
            ref.token_price.source if ref else None,
            ref.token_price.observed_at if ref else None,
            ref.collected_at if ref else None,
            ref.token_price.age_seconds if ref else None,
        )))
    return _page(request, "R-LIVE", "Reviewed on-chain stock-token references. Values are indicative observations.",
                 columns=("Stock token", "State", "USD per token", "Source", "Observed (UTC)", "Collected (UTC)", "Age (s)"),
                 sections=(("Approved identities", rows),))


@router.get("/radar/r-live/{canonical_id}/evidence", include_in_schema=False)
def r_live_evidence(canonical_id: str):
    policy = APPROVED_BY_CANONICAL_ID.get(canonical_id)
    if policy is None:
        raise HTTPException(404, "UNKNOWN_RADAR_ASSET")
    return RedirectResponse(f"/radar/api/snapshot?asset={policy.economic_asset_uid}", status_code=307)


@router.get("/radar/r-live/{canonical_id}", include_in_schema=False)
def r_live_detail(canonical_id: str):
    policy = APPROVED_BY_CANONICAL_ID.get(canonical_id)
    if policy is None:
        raise HTTPException(404, "UNKNOWN_RADAR_ASSET")
    return RedirectResponse(f"/radar?asset={policy.economic_asset_uid}", status_code=307)


@router.get("/radar/stocks", response_class=HTMLResponse)
def stocks(request: Request):
    path = os.getenv("R_LIVE_REGISTRY_SNAPSHOT_DB_PATH", "").strip()
    registry = RobinhoodRegistrySnapshotStore(path).load_latest() if path else None
    if registry is None:
        return _page(request, "Robinhood Stock Tokens", "The retained official catalog has not been collected.",
                     reason="ROBINHOOD_REGISTRY_SNAPSHOT_UNAVAILABLE")
    rows = []
    for asset in registry.assets:
        key = asset.deployment_for_chain(SUPPORTED_CHAIN_ID)
        if key is None:
            continue
        approved = POLICIES_BY_UID.get(asset.asset_uid)
        href = f"/radar/r-live/{key.canonical_id}" if approved and approved.asset_key == key else None
        rows.append((asset.token_symbol, href, (asset.token_name, asset.status.name, key.chain_id,
                                                 key.contract_address, "UNAVAILABLE")))
    return _page(request, "Robinhood Stock Tokens",
                 f"Last verified {registry.source} catalog as of {registry.observed_at.isoformat()}.",
                 columns=("Token", "Name", "Catalog status", "Chain", "Contract", "Executable quote"),
                 sections=(("Retained catalog", rows),))


@lru_cache(maxsize=1)
def _catalog():
    registry = VenueRegistry.load()
    rows = {}
    for item in load_seed()["underlyings"]:
        for resolved in registry.representations_for_underlying(item["canonical_symbol"]):
            entry = resolved.entry
            if resolved.status is not RegistryStatus.ACTIVE or not entry.network or not entry.contract_address:
                continue
            key = (entry.underlying_symbol, entry.underlying_isin, *entry.identity_key)
            slug = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:32]
            rows[slug] = entry
    return dict(sorted(rows.items(), key=lambda pair: (pair[1].representation_symbol, pair[0])))


@router.get("/radar/tokenized", response_class=HTMLResponse)
@router.get("/radar/tokenized-markets", response_class=HTMLResponse, include_in_schema=False)
def tokenized(request: Request, q: str = Query("", max_length=80), page: int = Query(1, ge=1)):
    # The catalog is public identity provenance. Price evidence uses the
    # existing standalone crypto.api and tokenized.basic access decisions.
    needle = q.strip().casefold()
    matches = [
        (slug, entry) for slug, entry in _catalog().items()
        if needle in f"{entry.representation_symbol} {entry.underlying_symbol} {entry.platform}".casefold()
    ]
    first = (page - 1) * 50
    rows = [
        (entry.representation_symbol, f"/radar/tokenized/{slug}", (
            entry.underlying_symbol, entry.platform, entry.instrument_type,
            entry.network, entry.contract_address, entry.source,
        )) for slug, entry in matches[first:first + 50]
    ]
    pagination = {
        "query": q, "page": page,
        "previous": "/radar/tokenized?" + urlencode({"q": q, "page": page - 1}) if page > 1 else None,
        "next": "/radar/tokenized?" + urlencode({"q": q, "page": page + 1}) if first + 50 < len(matches) else None,
    }
    return _page(request, "Tokenized Markets", "Source-bound registry identities across venues.",
                 columns=("Instrument", "Underlying", "Venue", "Type", "Network", "Contract", "Registry source"),
                 sections=(("Representations", rows),), pagination=pagination,
                 reason=None if rows else "No identities match this page and search.")


@router.get("/radar/tokenized/{asset_id}", response_class=HTMLResponse)
@router.get("/radar/tokenized-markets/{asset_id}", response_class=HTMLResponse, include_in_schema=False)
async def tokenized_detail(request: Request, asset_id: str):
    entry = _catalog().get(asset_id)
    if entry is None:
        # Legacy Model deep links used canonical underlying IDs. Return a
        # filtered identity list instead of selecting a contract on the ticker.
        if any(row.underlying_symbol == asset_id for row in _catalog().values()):
            return RedirectResponse("/radar/tokenized?" + urlencode({"q": asset_id}), status_code=307)
        raise HTTPException(404, "UNKNOWN_TOKENIZED_IDENTITY")
    try:
        await _require_crypto_api(request, "tokenized.basic")
    except HTTPException as exc:
        return _page(request, entry.representation_symbol, "Tokenized instrument.",
                     reason="Venue observations are unavailable for this session.", status=exc.status_code)
    path = os.getenv("FINCO_VENUE_DB_PATH", "").strip()
    observation = None
    if path and Path(path).is_file() and entry.underlying_symbol:
        try:
            observation = VenueMarketStore(path, readonly=True).get_latest_for_identity(
                entry.underlying_symbol, entry.network, entry.contract_address, entry.instrument_type,
            )
        except (OSError, sqlite3.Error):
            return _page(request, entry.representation_symbol, "Tokenized instrument.",
                         reason="VENUE_STORE_UNAVAILABLE", status=503)
    now = datetime.now(timezone.utc)
    state = effective_observation_state(observation, as_of=now)
    rows = []
    if observation is not None:
        stamp = observation.ts
        age = max(0, int((now - datetime.fromisoformat(stamp)).total_seconds())) if stamp else None
        rows.append((entry.representation_symbol, None, (
            entry.network, entry.contract_address, observation.price if state in ("AVAILABLE", "STALE") else None,
            observation.source, stamp, observation.collected_at, age, state,
        )))
    return _page(request, entry.representation_symbol, "Persisted venue observations. Quotes are indicative.",
                 columns=("Instrument", "Network", "Contract", "Mid price (USD)", "Provider", "Observed (UTC)",
                          "Fetched (UTC)", "Age (s)", "State"),
                 sections=(("Venue observations", rows),) if rows else (),
                 reason=None if rows else "No persisted observation is available for this identity.")


@router.get("/radar/economy", response_class=HTMLResponse)
def economy(request: Request):
    provider = StoredEconomyProvider()
    dashboard = EconomyDashboardService(provider=provider, max_workers=1).read_dashboard()
    sections = []
    for section in dashboard["sections"]:
        items = []
        for row in section["rows"]:
            period = row["period"]
            age = (provider.now.date() - datetime.fromisoformat(period).date()).days if period else None
            items.append((row["title"], row["source_url"], (
                row["value_display"], row["unit"], row["frequency"], period, age,
                row["retrieved_at"] if period else None, row["publisher"], row["source_series_id"],
                row["state"], row["reason"],
            )))
        sections.append((section["title"], items))
    return _page(request, "Economy", "FRED observations use their published period and frequency.",
                 columns=("Series", "Value", "Unit", "Frequency", "Observation period", "Age (days)",
                          "Fetched (UTC)", "Publisher", "FRED ID", "State", "Reason"),
                 sections=sections)


def _effective_state(entry, row):
    return "STALE" if entry["status"] == "STALE" and row["state"] != "UNAVAILABLE" else row["state"]


@router.get("/radar/crypto", response_class=HTMLResponse)
def crypto_markets(request: Request):
    now = datetime.now(timezone.utc)
    entry = read_dashboard("crypto", now=now)
    sections = []
    for section in (entry["data"] or {}).get("sections", []):
        rows = []
        for row in section["rows"]:
            observed = row["observed_at"]
            age = int((now - datetime.fromisoformat(observed)).total_seconds()) if observed else None
            rows.append((row["title"], row["source_url"], (
                row["value_display"], row["unit"], row["change_24h_display"], row["source_id"],
                observed, row["retrieved_at"], age, _effective_state(entry, row),
            )))
        sections.append((section["title"], rows))
    return _page(request, "Crypto Markets", "CoinGecko USD observations for the tracked identities.",
                 columns=("Metric", "Value", "Unit", "24h change", "Provider ID", "Observed (UTC)",
                          "Fetched (UTC)", "Age (s)", "State"),
                 sections=sections, reason=entry["reason"])


@router.get("/radar/crypto/stablecoins", response_class=HTMLResponse)
def stablecoins(request: Request):
    entry = read_dashboard("stablecoins")
    data = entry["data"] or {}
    rows = [
        (row["title"], data["source_url"], (
            row["value_display"], row["price_display"], row["change_7d_display"],
            row["source_id"], data["retrieved_at"], _effective_state(entry, row),
        )) for row in data.get("summary_rows", [])
    ]
    assets = [
        (row["symbol"], data["source_url"], (row["supply_display"], row["price_display"],
           row["change_7d_display"], row["asset_id"], data["retrieved_at"], entry["status"]))
        for row in data.get("top_assets", [])
    ]
    return _page(request, "Stablecoins", "DefiLlama USD-pegged supply. The source does not supply an observation timestamp for these aggregate readings.",
                 columns=("Metric", "Value", "Price (USD)", "7d supply change", "Provider ID", "Fetched (UTC)", "State"),
                 sections=(("Supply summary", rows), ("Tracked assets", assets)) if rows else (), reason=entry["reason"])


@router.get("/radar/crypto/derivatives", response_class=HTMLResponse)
def derivatives(request: Request):
    entry = read_dashboard("derivatives")
    data = entry["data"] or {}
    rows = [
        (row["symbol"], data["source_url"], (
            row["mark_price_display"], row["oracle_price_display"], row["funding_bps_display"],
            row["basis_bps_display"], row["open_interest_usd_display"], row["day_notional_volume_usd_display"],
            row["retrieved_at"], _effective_state(entry, row),
        )) for row in data.get("assets", [])
    ]
    return _page(request, "Perpetual derivatives", "Hyperliquid perpetual context. Primary market context has a fetch time. Venue quotes and funding can change between fetches.",
                 columns=("Instrument", "Mark (USD)", "Oracle (USD)", "Hourly funding (bp)", "Basis (bp)",
                          "Open interest (USD)", "24h volume (USD)", "Fetched (UTC)", "State"),
                 sections=(("Hyperliquid market context", rows),) if rows else (), reason=entry["reason"])


@router.get("/radar/crypto/rwa", response_class=HTMLResponse)
@router.get("/radar/crypto/rwa/basis", response_class=HTMLResponse)
def rwa_basis(request: Request):
    records = build_rwa_basis_monitor()["records"]
    rows = []
    for record in records:
        token = record["tokenized_observation"]
        reference = record["reference_observation"]
        rows.append((record["display_symbol"], f'/radar?asset={record["economic_asset_uid"]}', (
            record["evaluation_status"], token["value"], token["source"], token["observed_at"],
            reference["value"], reference["source"], reference["observed_at"], record["basis"]["basis_bps"],
        )))
    return _page(request, "RWA basis", "Basis compares exact-identity references in USD per token.",
                 columns=("Stock token", "State", "Token reference", "Token source", "Token observed (UTC)",
                          "Comparison reference", "Comparison source", "Comparison observed (UTC)", "Basis (bp)"),
                 sections=(("Reviewed comparisons", rows),))
