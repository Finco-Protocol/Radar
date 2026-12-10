"""One fixed-cadence collector for three independent public read dashboards."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import os
from pathlib import Path
import tempfile

import httpx

from radar_service.crypto.coingecko import CoinGeckoCryptoProvider
from radar_service.crypto.service import CryptoDashboardService
from radar_service.crypto.registry import SERIES as CRYPTO_SERIES
from radar_service.derivatives.hyperliquid import HyperliquidDerivativesProvider
from radar_service.derivatives.service import DerivativesDashboardService
from radar_service.stablecoins.defillama import DefiLlamaStablecoinProvider
from radar_service.stablecoins.service import StablecoinDashboardService

MAX_BYTES = 512 * 1024
MAX_SNAPSHOT_AGE = timedelta(minutes=15)
SCHEMA = "finco.radar.market-dashboards.v1"
_CRYPTO_TTL_SECONDS = {metric.key: metric.max_staleness_seconds for metric in CRYPTO_SERIES}
DASHBOARDS = (
    ("crypto", CoinGeckoCryptoProvider, CryptoDashboardService),
    ("stablecoins", DefiLlamaStablecoinProvider, StablecoinDashboardService),
    ("derivatives", HyperliquidDerivativesProvider, DerivativesDashboardService),
)


def _path() -> Path | None:
    configured = os.getenv("FINCO_RADAR_MARKET_SNAPSHOT_PATH", "").strip()
    return Path(configured) if configured else None


def _time(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.tzinfo is not None else None


def _load(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return {}
        data = json.loads(raw)
        if data.get("schema") == SCHEMA and isinstance(data.get("dashboards"), dict):
            return data["dashboards"]
    except (OSError, ValueError, AttributeError):
        pass
    return {}


class _ProviderBackoff:
    def __init__(self, now: datetime):
        self.now = now
        self.retry_after: datetime | None = None

    def before_request(self, request: httpx.Request) -> None:
        if self.retry_after is not None:
            raise httpx.RequestError("RATE_LIMITED", request=request)

    def after_response(self, response: httpx.Response) -> None:
        if response.status_code != 429:
            return
        value = response.headers.get("Retry-After", "")
        try:
            delay = timedelta(seconds=int(value))
        except (OverflowError, ValueError):
            try:
                delay = parsedate_to_datetime(value) - self.now
            except (TypeError, ValueError):
                delay = timedelta(minutes=5)
        self.retry_after = self.now + max(delay, timedelta(minutes=1))

    def client(self) -> httpx.Client:
        return httpx.Client(timeout=4.0, event_hooks={
            "request": [self.before_request],
            "response": [self.after_response],
        })


def collect(path: Path, *, now: datetime | None = None, dashboards=DASHBOARDS) -> dict[str, str]:
    clock = now or datetime.now(timezone.utc)
    previous = _load(path)
    entries = {}
    for key, make_provider, make_dashboard in dashboards:
        old = previous.get(key) or {}
        retry = _time(old.get("retry_after"))
        if retry and retry > clock:
            entries[key] = old
            continue
        backoff = _ProviderBackoff(clock)
        data = make_dashboard(provider=make_provider(client_factory=backoff.client)).read_dashboard()
        # A partial response may contain valid observations. For Crypto retain
        # only exact-key last-good rows for missing metrics, preserving clocks.
        old_data = old.get("data") or {}
        if key == "crypto" and data["state"] != "UNAVAILABLE":
            last_rows = {row["key"]: row for section in old_data.get("sections", []) for row in section["rows"]
                         if row["value"] is not None}
            for section in data["sections"]:
                for index, row in enumerate(section["rows"]):
                    if row["state"] == "UNAVAILABLE" and row["key"] in last_rows:
                        section["rows"][index] = {**last_rows[row["key"]], "state": "STALE", "reason": row["reason"]}
        usable = data["state"] != "UNAVAILABLE"
        reason = "PROVIDER_RATE_LIMITED" if backoff.retry_after else data.get("reason")
        if not usable:
            causes = {row["reason"] for section in data.get("sections", []) for row in section["rows"] if row["reason"]}
            reason = reason or (causes.pop() if len(causes) == 1 else "PROVIDER_OBSERVATIONS_UNAVAILABLE")
        entries[key] = {
            "data": data if usable else old.get("data"),
            "collected_at": clock.isoformat() if usable else old.get("collected_at"),
            "status": data["state"] if usable else "STALE" if old.get("data") else "UNAVAILABLE",
            "reason": reason,
            "retry_after": backoff.retry_after.isoformat() if backoff.retry_after else None,
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump({"schema": SCHEMA, "dashboards": entries}, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return {key: entry["status"] for key, entry in entries.items()}



def _rows(data, name, keys):
    rows = data.get(name)
    return isinstance(rows, list) and all(isinstance(row, dict) and keys.issubset(row) for row in rows)


def _valid_dashboard(key, data):
    if not isinstance(data, dict):
        return False
    if key == "crypto":
        keys = {"key", "title", "source_url", "value_display", "unit", "change_24h_display",
                "source_id", "observed_at", "retrieved_at", "state", "reason"}
        return _rows(data, "sections", {"title", "rows"}) and all(
            _rows(section, "rows", keys) and all(isinstance(row["key"], str) and row["key"] in _CRYPTO_TTL_SECONDS for row in section["rows"])
            for section in data["sections"]
        )
    if not {"source_url", "retrieved_at"}.issubset(data):
        return False
    if key == "stablecoins":
        return _rows(data, "summary_rows", {"title", "value_display", "price_display", "change_7d_display",
                                          "source_id", "state"}) and _rows(
            data, "top_assets", {"symbol", "supply_display", "price_display", "change_7d_display", "asset_id"}
        )
    return key == "derivatives" and _rows(data, "assets", {
        "symbol", "mark_price_display", "oracle_price_display", "funding_bps_display", "basis_bps_display",
        "open_interest_usd_display", "day_notional_volume_usd_display", "retrieved_at", "state",
    })

def read_dashboard(key: str, *, now: datetime | None = None) -> dict:
    entry = _load(_path()).get(key)
    if not isinstance(entry, dict) or not {"data", "status", "reason", "collected_at"}.issubset(entry):
        return {"data": None, "status": "UNAVAILABLE", "reason": "MARKET_SNAPSHOT_UNAVAILABLE"}
    clock = now or datetime.now(timezone.utc)
    collected = _time(entry["collected_at"])
    if collected is None or collected > clock:
        return {"data": None, "status": "UNAVAILABLE", "reason": entry["reason"] or "INVALID_COLLECTION_TIME"}
    data = entry["data"]
    if not _valid_dashboard(key, data):
        return {"data": None, "status": "UNAVAILABLE", "reason": "MARKET_SNAPSHOT_INVALID"}
    if key == "crypto":
        for section in data["sections"]:
            for row in section["rows"]:
                stamp = _time(row["observed_at"])
                if row["state"] == "UNAVAILABLE" or stamp is None or stamp > clock:
                    reason = row["reason"] if row["state"] == "UNAVAILABLE" else "INVALID_PROVIDER_TIME"
                    row.update(state="UNAVAILABLE", value=None, value_display="—", change_24h=None,
                               change_24h_display="—", observed_at=None, reason=reason)
                elif (clock - stamp).total_seconds() > _CRYPTO_TTL_SECONDS[row["key"]]:
                    row.update(state="STALE", reason=row["reason"] or "PROVIDER_OBSERVATION_STALE")
    if clock - collected > MAX_SNAPSHOT_AGE:
        return {**entry, "status": "STALE", "reason": entry["reason"] or "MARKET_SNAPSHOT_STALE"}
    return entry


def main() -> int:
    path = _path()
    if path is None:
        print("MARKET_SNAPSHOT_PATH_NOT_CONFIGURED")
        return 2
    statuses = collect(path)
    print(json.dumps(statuses))
    return 0 if any(status in ("FRESH", "AVAILABLE", "PARTIAL") for status in statuses.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
