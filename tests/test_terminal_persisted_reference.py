"""Public terminal reads exact, persisted reference evidence without acquiring quotes."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from finco_radar.authority.r_live_policy import AAPL_KEY, AAPL_UID
from radar_service.app import create_radar_service_app
from radar_service.rwa.r_live_snapshot_store import RLiveSnapshotStore


def test_default_terminal_reads_two_persisted_refreshes(tmp_path, monkeypatch):
    path = str(tmp_path / "r-live.sqlite")
    monkeypatch.setenv("R_LIVE_SNAPSHOT_DB_PATH", path)
    monkeypatch.delenv("FINCO_RADAR_OFFLINE_FIXTURE", raising=False)
    now = datetime.now(timezone.utc)
    observation = now - timedelta(seconds=10)
    stamp = observation.isoformat()
    data = {
        "exact_asset_key": {
            "canonical_id": AAPL_KEY.canonical_id,
            "chain_id": AAPL_KEY.chain_id,
            "contract_address": AAPL_KEY.contract_address,
        },
        "economic_asset_uid": AAPL_UID,
        "token_reference": {
            "state": "AVAILABLE",
            "price_usd_per_token": "42.125",
            "source": "UNISWAP_V3_TWAP_CHAINLINK_USDG_USD",
            "observed_at": stamp,
        },
        "freshness": {
            "block_timestamp": stamp,
            "last_pool_activity_at": stamp,
            "quote_updated_at": stamp,
        },
    }
    client = TestClient(create_radar_service_app())
    url = f"/radar/api/snapshot?asset={AAPL_UID}"
    with RLiveSnapshotStore(path=path) as store:
        for clock in (now - timedelta(seconds=2), now - timedelta(seconds=1)):
            assert store.write_batch([(AAPL_KEY.canonical_id, "AVAILABLE", data)], collected_at=clock) == 1
            resp = client.get(url)
            assert resp.status_code == 200
            body = resp.json()
            assert body["asset"]["assetUid"] == AAPL_UID
            assert body["status"] == "TERMINAL_REFERENCE_ONLY"
            assert body["marketPanel"] == []
            assert body["persistedReference"]["token_price"]["value"] == "42.125"
            assert body["persistedReference"]["token_price"]["observed_at"] == stamp
            assert body["persistedReference"]["collected_at"] == clock.isoformat()
        assert store.write_batch([(AAPL_KEY.canonical_id, "UNAVAILABLE", {})]) == 0
        assert store.write_batch([(AAPL_KEY.canonical_id, "STALE", {"token_reference": {}})]) == 0
    assert client.get(url).json()["persistedReference"]["token_price"]["observed_at"] == stamp
    assert client.get(f"/radar?asset={AAPL_UID}").status_code == 200
    assert "42.125" in client.get(f"/radar?asset={AAPL_UID}").text
    assert client.get("/radar/api/snapshot?asset=AAPL").status_code == 404


def test_stale_reference_keeps_price_and_leaves_service_live(tmp_path, monkeypatch):
    stamp = datetime.now(timezone.utc) - timedelta(days=1)
    path = str(tmp_path / "r-live.sqlite")
    monkeypatch.setenv("R_LIVE_SNAPSHOT_DB_PATH", path)
    data = {
        "exact_asset_key": {
            "canonical_id": AAPL_KEY.canonical_id,
            "chain_id": AAPL_KEY.chain_id,
            "contract_address": AAPL_KEY.contract_address,
        },
        "economic_asset_uid": AAPL_UID,
        "token_reference": {
            "state": "AVAILABLE",
            "price_usd_per_token": "42.125",
            "source": "UNISWAP_V3_TWAP_CHAINLINK_USDG_USD",
            "observed_at": stamp.isoformat(),
        },
        "freshness": {
            "block_timestamp": stamp.isoformat(),
            "last_pool_activity_at": stamp.isoformat(),
        },
    }
    with RLiveSnapshotStore(path=path) as store:
        store.write_batch([(AAPL_KEY.canonical_id, "AVAILABLE", data)], collected_at=stamp)
    client = TestClient(create_radar_service_app())
    assert client.get("/health").status_code == 200
    ready = client.get("/ready")
    assert ready.status_code == 503
    assert ready.json()["snapshot_mode"] == "LIVE_STORE_STALE"
    body = client.get(f"/radar/api/snapshot?asset={AAPL_UID}").json()
    assert body["persistedReference"]["state"] == "STALE"
    assert body["persistedReference"]["token_price"]["value"] == "42.125"
    assert body["persistedReference"]["token_price"]["observed_at"] == stamp.isoformat()
    assert body["referencePanel"]["officialReferenceBid"]["raw"] is None


def test_exact_key_api_detail_and_history_are_live_routes(monkeypatch, tmp_path):
    monkeypatch.setenv("R_LIVE_SNAPSHOT_DB_PATH", str(tmp_path / "empty.sqlite"))
    client = TestClient(create_radar_service_app())
    base = "/api/v1.1/radar/r-live"
    detail = client.get(f"{base}/{AAPL_KEY.canonical_id}")
    assert detail.status_code == 200
    assert detail.json()["state"] == "UNAVAILABLE"
    assert detail.json()["data"]["economic_asset_uid"] == AAPL_UID
    assert detail.headers["cache-control"] == "no-store"
    assert client.get(f"{base}/AAPL").status_code == 404
    assert client.get(f"{base}/{AAPL_KEY.canonical_id}/history").status_code == 200
