from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
import httpx

from radar_service.app import create_radar_service_app
from radar_service.economy.fred import FredEconomyProvider
from radar_service.economy.store import StoredEconomyProvider, refresh
from radar_service.economy.registry import SERIES
from radar_service.market_snapshots import collect, read_dashboard


def test_catalog_navigation_and_static_assets(monkeypatch):
    monkeypatch.setenv("FINCO_YIELD_ENABLED", "1")
    client = TestClient(create_radar_service_app())
    for path in ("/", "/radar", "/radar/r-live", "/radar/stocks", "/radar/tokenized",
                 "/radar/crypto", "/radar/crypto/stablecoins", "/radar/crypto/derivatives",
                 "/radar/crypto/rwa/basis", "/radar/economy", "/crypto", "/yield",
                 "/api/openapi.json", "/static/css/navigation.css",
                 "/static/css/yield.css", "/static/interaction/overview-charts.js",
                 "/radar/static/radar_terminal.js"):
        response = client.get(path)
        assert response.status_code == 200, (path, response.text[:120])
    page = client.get("/radar/tokenized").text
    assert page.count("<tr>") == 51
    assert "Next page" in page and "Previous page" in client.get("/radar/tokenized?page=2").text
    assert "Previous page" not in page
    assert "No identities match" in client.get("/radar/tokenized?q=not-a-market-identity").text
    assert client.get("/yield/monitor").status_code == 401
    monkeypatch.setenv("FINCO_ENV", "production")
    monkeypatch.delenv("FINCO_RADAR_CSRF_SECRET", raising=False)
    assert client.get("/yield").status_code == 200
    assert client.get("/crypto").status_code == 200
    assert client.get("/internal/v1/auth/introspect").status_code == 404
    assert client.get("/api/v1/radar/session-context").status_code == 401


def test_fred_refresh_retains_latest_period_and_preserves_same_period_revisions(tmp_path, monkeypatch):
    path = tmp_path / "fred.json"
    monkeypatch.setenv("FINCO_RADAR_ECONOMY_PATH", str(path))
    now = datetime.now(timezone.utc)
    metric = next(item for item in SERIES if item.source_series_id == "DGS10")
    period = (now - timedelta(days=2)).date()
    value = "4.00"
    calls = []

    def fixture(request):
        calls.append(request.url.params["series_id"])
        return httpx.Response(200, json={"observations": [{"date": period.isoformat(), "value": value}]})

    def provider():
        return FredEconomyProvider(
            api_key="fixture", now=lambda: now,
            client_factory=lambda: httpx.Client(transport=httpx.MockTransport(fixture)),
        )

    assert refresh(path, provider())["fetched"] > 0
    first = StoredEconomyProvider().read(metric)
    assert first.value == 4.0
    value = "4.25"
    assert refresh(path, provider())["fetched"] > 0
    revised = StoredEconomyProvider().read(metric)
    assert revised.period == first.period and revised.value == 4.25
    period -= timedelta(days=1)
    assert refresh(path, provider())["stale"] > 0
    last_good = StoredEconomyProvider().read(metric)
    assert last_good.reason == "FRED_OBSERVATION_PERIOD_REGRESSED"
    assert last_good.period == revised.period and last_good.value == revised.value
    assert len(calls) == 3 * (len(SERIES) + 1)


def test_market_collection_respects_retry_after_across_cycles(tmp_path, monkeypatch):
    path = Path(tmp_path / "markets.json")
    monkeypatch.setenv("FINCO_RADAR_MARKET_SNAPSHOT_PATH", str(path))
    calls = []
    statuses = iter((200, 429, 200))

    create_client = httpx.Client

    class Provider:
        def __init__(self, *, client_factory):
            self.client = client_factory()

        @staticmethod
        def response(request):
            calls.append(request.url.path)
            return httpx.Response(next(statuses), headers={"Retry-After": "600"})

    class Dashboard:
        def __init__(self, *, provider):
            self.provider = provider

        def read_dashboard(self):
            with self.provider.client as client:
                response = client.get("https://example.test/observations")
            return {"state": "AVAILABLE" if response.status_code == 200 else "UNAVAILABLE",
                    "source_url": "https://example.test", "retrieved_at": clock.isoformat(),
                    "summary_rows": [], "top_assets": []}

    def mock_client(**options):
        return create_client(transport=httpx.MockTransport(Provider.response), trust_env=False, **options)

    monkeypatch.setattr("radar_service.market_snapshots.httpx.Client", mock_client)
    clock = datetime.now(timezone.utc)
    dashboards = (("stablecoins", Provider, Dashboard),)
    assert collect(path, now=clock, dashboards=dashboards) == {"stablecoins": "AVAILABLE"}
    assert collect(path, now=clock + timedelta(minutes=5), dashboards=dashboards) == {"stablecoins": "STALE"}
    assert collect(path, now=clock + timedelta(minutes=10), dashboards=dashboards) == {"stablecoins": "STALE"}
    saved = read_dashboard("stablecoins", now=clock + timedelta(minutes=10))
    assert saved["collected_at"] == clock.isoformat()
    assert saved["reason"] == "PROVIDER_RATE_LIMITED"
    assert calls == ["/observations", "/observations"]
    assert collect(path, now=clock + timedelta(minutes=15), dashboards=dashboards) == {"stablecoins": "AVAILABLE"}
    assert len(calls) == 3


def test_coingecko_invalid_or_missing_companion_leg_does_not_spoil_valid_prices():
    from radar_service.crypto.coingecko import CoinGeckoCryptoProvider
    from radar_service.crypto.registry import SERIES as CRYPTO_SERIES

    now = datetime.now(timezone.utc)
    payload = {"bitcoin": {"usd": 42, "last_updated_at": int(now.timestamp())}}
    provider = CoinGeckoCryptoProvider(
        api_key="fixture", now=lambda: now,
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json=payload))),
    )
    definitions = tuple(d for d in CRYPTO_SERIES if d.source_endpoint == "/simple/price")
    readings = {reading.key: reading for reading in provider.read_all(definitions)}
    assert readings["btc_price_usd"].value == 42
    assert readings["eth_btc_ratio"].value is None

    payload["ethereum"] = {"usd": 2, "last_updated_at": int(now.timestamp())}
    payload["bitcoin"]["last_updated_at"] += 86_400
    readings = {reading.key: reading for reading in provider.read_all(definitions)}
    assert readings["btc_price_usd"].value is None
    assert readings["btc_price_usd"].reason == "COINGECKO_FUTURE_OBSERVATION"
    assert readings["eth_price_usd"].value == 2
    assert readings["eth_btc_ratio"].value is None


def test_malformed_market_snapshot_does_not_return_server_error(tmp_path, monkeypatch):
    snapshot = tmp_path / "markets.json"
    snapshot.write_text('{"schema":"finco.radar.market-dashboards.v1","dashboards":{"crypto":{}}}')
    monkeypatch.setenv("FINCO_RADAR_MARKET_SNAPSHOT_PATH", str(snapshot))
    client = TestClient(create_radar_service_app())
    response = client.get("/radar/crypto")
    assert response.status_code == 200
    assert "MARKET_SNAPSHOT_UNAVAILABLE" in response.text


def test_unavailable_market_row_clears_an_invalid_clock_and_price(tmp_path, monkeypatch):
    import json

    path = tmp_path / "markets.json"
    monkeypatch.setenv("FINCO_RADAR_MARKET_SNAPSHOT_PATH", str(path))
    stamp = datetime.now(timezone.utc).isoformat()
    row = {
        "key": "btc_price_usd", "title": "BTC", "source_url": "https://www.coingecko.com/",
        "value_display": "42", "unit": "USD", "change_24h_display": "—", "source_id": "bitcoin",
        "observed_at": "bad-clock", "retrieved_at": stamp, "state": "UNAVAILABLE", "reason": "SOURCE_FAILURE",
    }
    path.write_text(json.dumps({
        "schema": "finco.radar.market-dashboards.v1", "dashboards": {"crypto": {
            "data": {"sections": [{"title": "Major assets", "rows": [row]}]},
            "status": "PARTIAL", "reason": None, "collected_at": stamp,
        }},
    }))
    result = read_dashboard("crypto")["data"]["sections"][0]["rows"][0]
    assert result["observed_at"] is None
    assert result["value_display"] == "—"
    assert result["reason"] == "SOURCE_FAILURE"
    assert TestClient(create_radar_service_app()).get("/radar/crypto").status_code == 200
