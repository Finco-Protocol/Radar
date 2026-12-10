"""Runnable standalone FINCO Radar / Crypto / Yield FastAPI service host (Option B).

Mounts:
- GET /health, GET /ready (honest dependency, template, registry, and snapshot-mode readiness)
- Authentic finco_radar.terminal.web R6 terminal (/radar, /radar/api/snapshot, /radar/static/*)
- Authentic finco_yield.web router (/yield, /yield/* — all 14 Yield web & API routes)
- Authentic R-LIVE public API (/api/v1.1/radar/r-live/*)
- Authentic RWA-Basis public API (/api/v1.1/radar/rwa-basis*)
- Authentic Crypto Tokenized & Yield APIs (/api/v1/crypto/tokenized*, /api/v1/crypto/yield*)
- GET /api/v1/radar/session-context (strict typed fail-closed Model host introspection;
  cookies match FincoProtocol app/auth.py: finco_session + finco_demo)
- GET /api/v1.1/radar/bridge-contract & GET /api/v1.1/radar/bridge/model-keys (read-only bridge)
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Callable, Optional

from fastapi import Cookie, FastAPI, HTTPException
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from finco_protocol.verification.envelope import build_evidence_envelope
from finco_radar.terminal.contracts import (
    AssetHeader,
    CandidateAuditEntry,
    DisplayValue,
    HistoryPanel,
    LiquidityPanel,
    ReferencePanel,
    SignalPanel,
    TerminalSnapshot,
    TerminalStatus,
)
from finco_radar.terminal.presenter import reconstruct_terminal_digest
from finco_radar.terminal.web import ROOT as TERMINAL_ROOT, create_radar_app
from finco_yield.registry import load_bundled_registry
from finco_yield.web import router as yield_web_router
from radar_service.catalog_web import public_origin, router as catalog_router, templates as catalog_templates
from radar_service.auth_client import (
    COOKIE_NAME,
    DEMO_COOKIE_NAME,
    IntrospectFn,
    IntrospectionUnavailableError,
    introspect_with_model_host,
)
from radar_service.bridge_contract import (
    BRIDGE_CONTRACT_V1,
    BridgeUnavailableError,
    fetch_model_public_keys,
)
from radar_service.routers.crypto_public_router import router as crypto_public_router
from radar_service.routers.r_live_public_router import router as r_live_public_router
from radar_service.routers.rwa_basis_public_router import router as rwa_basis_public_router
from radar_service.terminal_reference import POLICIES_BY_UID, PersistedReference, read_references

TEMPLATES_ROOT = Path(__file__).resolve().parent / "templates"


def _is_staging_or_prod() -> bool:
    return os.getenv("FINCO_ENV", "").strip().lower() in ("prod", "production", "staging")


def _is_offline_fixture_mode() -> bool:
    if _is_staging_or_prod():
        return False
    return os.getenv("FINCO_RADAR_OFFLINE_FIXTURE", "0").strip().lower() in ("1", "true", "yes", "on")


def _offline_fixture_snapshot() -> TerminalSnapshot:
    """Explicit offline test fixture snapshot (used ONLY when FINCO_RADAR_OFFLINE_FIXTURE=1)."""
    v = DisplayValue("0", "0.00")
    snap = TerminalSnapshot(
        TerminalStatus.TERMINAL_OK,
        datetime(2026, 11, 22, 0, 0, 0, tzinfo=timezone.utc),
        AssetHeader("OFFLINE_FIXTURE", "Offline Test Fixture Asset", "offline-fixture", 1, "0x0", "1:0x0", "fixture"),
        ReferencePanel(
            v, v, v, v, v, "2026-11-22T00:00:00+00:00", v,
            "FIXTURE", "NOT_HALTED", "CURRENT", "UNRESOLVED", "NONE", "CURRENT",
            True, (), "Explicit offline fixture mode (FINCO_RADAR_OFFLINE_FIXTURE=1)",
        ),
        (), (),
        LiquidityPanel(
            v, v, v, "WITHIN_POLICY", "WITHIN_POLICY", v, v,
            False, False, "fixture", "fixture", "fixture", "fixture",
            "COST_INCLUSION_UNRESOLVED", "Provider cost inclusion is unresolved.",
        ),
        SignalPanel(False, "SIGNALS SUPPRESSED", ("OFFLINE_FIXTURE_MODE",), (), "NO MATERIAL SIGNAL"),
        HistoryPanel(False, "No previous comparable observation available", (), "fixture"),
        (CandidateAuditEntry("OFFLINE_FIXTURE", "SELECTED"),),
        "fixture", "", "offline-fixture",
    )
    return replace(snap, terminal_snapshot_digest=reconstruct_terminal_digest(snap))


def _reduced_live_snapshot(policy, reference: PersistedReference | None, now: datetime) -> TerminalSnapshot:
    """Keep R4/R5 and executable metrics unavailable without independent evidence."""
    missing = DisplayValue(None, "—")
    key = policy.asset_key
    state = reference.state if reference else "UNAVAILABLE"
    reason = "R6_EXECUTION_EVIDENCE_UNAVAILABLE" if reference else "NO_PERSISTED_SNAPSHOT"
    snapshot = TerminalSnapshot(
        TerminalStatus.TERMINAL_REFERENCE_ONLY if reference else TerminalStatus.TERMINAL_INPUT_INVALID,
        now,
        AssetHeader(policy.symbol, "Robinhood Stock Token", policy.economic_asset_uid,
                    key.chain_id, key.contract_address, key.canonical_id, policy.economic_asset_uid),
        ReferencePanel(
            missing, missing, missing, missing, missing, "", missing,
            "UNRESOLVED", "UNRESOLVED", state, "UNRESOLVED", "UNRESOLVED", "UNRESOLVED",
            False, (reason,), "R4 bid, ask and session evidence are unavailable.",
        ),
        (), (),
        LiquidityPanel(
            missing, missing, missing, "UNAVAILABLE", "UNAVAILABLE", missing, missing,
            False, False, "—", "—", "—", "—",
            "COST_INCLUSION_UNRESOLVED", "No amount-specific quotes are present.",
        ),
        SignalPanel(False, "SIGNALS SUPPRESSED", (reason,), (), "UNAVAILABLE"),
        HistoryPanel(False, "No comparable R5 observation available.", (), ""),
        (CandidateAuditEntry(policy.symbol, state, reason),),
        "", "", "",
        persisted_reference=reference.to_dict() if reference else None,
    )
    return replace(snapshot, terminal_snapshot_digest=reconstruct_terminal_digest(snapshot))


def _default_runtime_snapshot(asset: str | None = None) -> TerminalSnapshot:
    if asset is None and _is_offline_fixture_mode():
        return _offline_fixture_snapshot()
    if asset is not None and asset not in POLICIES_BY_UID:
        raise HTTPException(status_code=404, detail="UNKNOWN_RADAR_ASSET")
    now = datetime.now(timezone.utc)
    references = read_references(now=now)
    uid = asset or next(
        (uid for uid, reference in references.items() if reference.state == "AVAILABLE"),
        next(iter(references), next(iter(POLICIES_BY_UID))),
    )
    return _reduced_live_snapshot(POLICIES_BY_UID[uid], references.get(uid), now)


def create_radar_service_app(
    *,
    snapshot_provider: Optional[Callable[[], TerminalSnapshot]] = None,
    introspector: Optional[IntrospectFn] = None,
) -> FastAPI:
    provider = snapshot_provider or _default_runtime_snapshot
    auth_fn = introspector or introspect_with_model_host

    app = create_radar_app(
        provider,
        asset_provider=_default_runtime_snapshot if snapshot_provider is None else None,
        navigation=catalog_templates.get_template("partials/_radar_navigation.html").render(),
    )
    app.mount("/static", StaticFiles(directory=TEMPLATES_ROOT.parent / "static"), name="radar-service-static")
    app.title = "FINCO Radar Standalone Service"
    app.version = "0.2.0"
    app.state.introspector = auth_fn

    # Mount full standalone Radar / R-LIVE / RWA-Basis / Crypto / Yield routers
    app.include_router(catalog_router)
    app.include_router(yield_web_router)
    app.include_router(r_live_public_router, prefix="/api/v1.1")
    app.include_router(rwa_basis_public_router, prefix="/api/v1.1")
    app.include_router(crypto_public_router)

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/radar", status_code=302)

    @app.get("/api/openapi.json", include_in_schema=False)
    def openapi():
        return app.openapi()

    @app.get("/health")
    def health():
        return {
            "status": "ok",
            "service": "finco-radar",
            "version": app.version,
            "mode": "offline_fixture" if _is_offline_fixture_mode() else "live_store",
        }

    @app.get("/ready")
    def ready():
        import sqlite3
        from contextlib import closing

        required_files = [
            TERMINAL_ROOT / "templates" / "radar_terminal.html",
            TERMINAL_ROOT / "static" / "radar_terminal.js",
            TERMINAL_ROOT / "static" / "radar_terminal.css",
            TEMPLATES_ROOT / "yield" / "explore.html",
            TEMPLATES_ROOT / "yield" / "base.html",
            TEMPLATES_ROOT.parent / "static" / "css" / "yield.css",
            TEMPLATES_ROOT.parent / "static" / "interaction" / "overview-charts.js",
        ]
        missing = [p.name for p in required_files if not p.is_file()]
        if missing:
            raise HTTPException(status_code=503, detail=f"Missing packaged assets: {missing}")

        env_probe = build_evidence_envelope(surface="radar", evidence_type="readiness_probe", payload={"probe": "ready"})
        yield_count = len(load_bundled_registry().all())
        auth_configured = bool(
            os.getenv("FINCO_MODEL_INTERNAL_AUTH_URL", "").strip()
            and os.getenv("FINCO_INTERNAL_AUTH_INTROSPECT_TOKEN", "").strip()
        )
        r_live_db = os.getenv("R_LIVE_SNAPSHOT_DB_PATH", "").strip()
        current_count = stale_count = 0
        if _is_offline_fixture_mode():
            snapshot_mode = "OFFLINE_FIXTURE"
        else:
            if r_live_db and Path(r_live_db).is_file():
                try:
                    uri = Path(r_live_db).resolve().as_uri() + "?mode=ro"
                    with closing(sqlite3.connect(uri, uri=True, timeout=1)) as conn:
                        conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
                except (sqlite3.DatabaseError, OSError):
                    raise HTTPException(503, detail="LIVE_STORE_CORRUPT") from None
            references = read_references(now=datetime.now(timezone.utc))
            current_count = sum(ref.state == "AVAILABLE" for ref in references.values())
            stale_count = len(references) - current_count
            if current_count:
                snapshot_mode = "LIVE_STORE_AVAILABLE"
            elif stale_count:
                snapshot_mode = "LIVE_STORE_STALE"
            else:
                snapshot_mode = "LIVE_STORE_UNPOPULATED"

        csrf_configured = len(os.getenv("FINCO_RADAR_CSRF_SECRET", "").strip()) >= 16
        try:
            origin_configured = bool(public_origin())
        except ValueError:
            origin_configured = False
        dependencies_ready = not _is_staging_or_prod() or (auth_configured and csrf_configured and origin_configured)
        ready = dependencies_ready and snapshot_mode in ("OFFLINE_FIXTURE", "LIVE_STORE_AVAILABLE")
        return JSONResponse({
            "status": "ready" if ready else "degraded",
            "service": "finco-radar",
            "envelope_schema": env_probe.schema,
            "yield_registry_count": yield_count,
            "persisted_snapshot_count": current_count + stale_count,
            "current_reference_count": current_count,
            "stale_reference_count": stale_count,
            "auth_authority_configured": auth_configured,
            "snapshot_mode": snapshot_mode,
            "csrf_configured": csrf_configured,
            "public_origin_valid": origin_configured,
            "protected_route_cutover": "AUTH_DOMAIN_BLOCKED",
        }, status_code=200 if ready else 503)

    @app.get("/api/v1/radar/assets")
    def list_radar_assets():
        from finco_radar.authority.r_live_policy import APPROVED_RLIVE_ASSETS
        items = [
            {
                "economic_asset_uid": p.economic_asset_uid,
                "canonical_id": p.asset_key.canonical_id,
                "symbol": p.symbol,
                "authority_version": p.authority_version,
            }
            for p in APPROVED_RLIVE_ASSETS.values()
        ]
        return JSONResponse({"schema": "finco.radar.assets.v1", "count": len(items), "items": items})

    @app.get("/api/v1/radar/assets/{economic_asset_uid}")
    def get_radar_asset(economic_asset_uid: str):
        from finco_radar.authority.r_live_policy import APPROVED_RLIVE_ASSETS
        for p in APPROVED_RLIVE_ASSETS.values():
            if p.economic_asset_uid == economic_asset_uid or p.symbol.lower() == economic_asset_uid.lower():
                return JSONResponse({
                    "schema": "finco.radar.asset.detail.v1",
                    "economic_asset_uid": p.economic_asset_uid,
                    "canonical_id": p.asset_key.canonical_id,
                    "symbol": p.symbol,
                    "authority_version": p.authority_version,
                })
        raise HTTPException(status_code=404, detail="Unknown Radar economic asset")

    @app.get("/api/v1/radar/session-context")
    def session_context(
        finco_session: Optional[str] = Cookie(default=None, alias=COOKIE_NAME),
        finco_demo: Optional[str] = Cookie(default=None, alias=DEMO_COOKIE_NAME),
    ):
        if not finco_session and not finco_demo:
            raise HTTPException(status_code=401, detail="Authentication required")
        try:
            verdict = auth_fn(finco_session, finco_demo)
        except IntrospectionUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        if not verdict.authenticated:
            raise HTTPException(status_code=401, detail="Invalid or expired session")
        return JSONResponse({
            "authenticated": True,
            "session_kind": verdict.session_kind,
            "user_id": verdict.user_id,
            "tenant_id": verdict.tenant_id,
            "entitlements": list(verdict.entitlements),
            "entitlement_decisions": verdict.entitlement_decisions,
            "wallet_verified": verdict.wallet_verified,
            "wallet_address": verdict.wallet_address,
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/v1.1/radar/bridge-contract")
    def bridge_contract():
        return JSONResponse(BRIDGE_CONTRACT_V1)

    @app.get("/api/v1.1/radar/bridge/model-keys")
    def bridge_model_keys():
        try:
            keys = fetch_model_public_keys()
        except BridgeUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return JSONResponse({
            "schema": "finco.radar.bridge.model_keys.v1",
            "mode": "READ_ONLY",
            "keys": keys,
        })

    return app


app = create_radar_service_app()
