"""Read-only Radar browser surfaces backed by standalone persisted sources."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from finco_radar.authority.r_live_policy import APPROVED_BY_CANONICAL_ID, SUPPORTED_CHAIN_ID
from radar_service.economy.service import EconomyDashboardService
from radar_service.economy.store import StoredEconomyProvider
from radar_service.routers.crypto_public_router import get_tokenized_asset, list_tokenized_assets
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


def _page(request: Request, title: str, description: str, *, columns=(), sections=(), reason=None, status=200):
    return templates.TemplateResponse(
        request=request,
        name="radar/observations.html",
        context={
            "title": title, "description": description, "columns": columns, "sections": sections,
            "reason": reason, "canonical_url": public_origin() + request.url.path,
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


@router.get("/radar/tokenized", response_class=HTMLResponse)
@router.get("/radar/tokenized-markets", response_class=HTMLResponse, include_in_schema=False)
async def tokenized(request: Request):
    try:
        result = json.loads((await list_tokenized_assets(request)).body)
    except HTTPException as exc:
        return _page(request, "Tokenized Markets", "Market coverage and venue identities.",
                     reason="Tokenized market data is unavailable for this session.", status=exc.status_code)
    rows = [
        (item["representation_symbol"], f'/radar/tokenized/{quote(item["underlying_symbol"], safe="")}',
         (item.get("underlying_symbol"), item.get("platform"), item.get("instrument_type")))
        for item in result["items"]
    ]
    return _page(request, "Tokenized Markets", "Registry identities. Open an instrument to see available venue observations.",
                 columns=("Instrument", "Underlying", "Venue", "Type"), sections=(("Representations", rows),))


@router.get("/radar/tokenized/{asset_id}", response_class=HTMLResponse)
@router.get("/radar/tokenized-markets/{asset_id}", response_class=HTMLResponse, include_in_schema=False)
async def tokenized_detail(request: Request, asset_id: str):
    try:
        result = json.loads((await get_tokenized_asset(request, asset_id)).body)
    except HTTPException as exc:
        return _page(request, "Tokenized Markets", "Instrument observations.",
                     reason="Tokenized market data is unavailable for this instrument or session.", status=exc.status_code)
    rows = [
        (item["instrument_id"], None, (
            item["venue_id"], item["instrument_type"], item["mid_price_usd"], item["observed_at"], item["status"],
        )) for item in result["observations"]
    ]
    return _page(request, result["underlying_symbol"], "Persisted venue observations. Quotes are indicative.",
                 columns=("Instrument", "Venue", "Type", "Mid price (USD)", "Observed (UTC)", "Source status"),
                 sections=(("Venue observations", rows),) if rows else (),
                 reason=None if rows else "No persisted venue observation is available.")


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
