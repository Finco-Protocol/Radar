"""Atomic, read-only-for-web FRED observations with last verified values."""
from __future__ import annotations

from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile

from .contracts import EconomyObservation, EconomyState
from .fred import FredEconomyProvider
from .registry import SERIES

MAX_FILE_BYTES = 256 * 1024
MAX_FETCH_AGE = timedelta(hours=4)


def store_path() -> Path | None:
    configured = os.getenv("FINCO_RADAR_ECONOMY_PATH", "").strip()
    return Path(configured) if configured else None


def _read(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_FILE_BYTES + 1)
        if len(raw) > MAX_FILE_BYTES:
            return {}
        data = json.loads(raw)
        if data.get("schema") == "finco.radar.economy.v1" and isinstance(data.get("series"), dict):
            return data
    except (OSError, ValueError, AttributeError):
        pass
    return {}


def _observation(row: dict) -> EconomyObservation:
    return EconomyObservation(
        **{**row, "state": EconomyState(row["state"]),
           "period": date.fromisoformat(row["period"]) if row["period"] else None,
           "retrieved_at": datetime.fromisoformat(row["retrieved_at"])},
    )


def _serialized(row: EconomyObservation) -> dict:
    return {**asdict(row), "period": row.period.isoformat() if row.period else None,
            "retrieved_at": row.retrieved_at.isoformat()}


def _trusted(row, definition, now) -> EconomyObservation | None:
    try:
        observation = _observation(row)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if (
        observation.key != definition.key or observation.source_series_id != definition.source_series_id
        or observation.publisher != definition.publisher or observation.transport != definition.transport
        or observation.retrieved_at > now or (observation.period and observation.period > now.date())
    ):
        return None
    return observation


class StoredEconomyProvider:
    def __init__(self):
        self.now = datetime.now(timezone.utc)
        self.rows = _read(store_path()).get("series", {})

    def read(self, definition):
        observation = _trusted(self.rows.get(definition.key), definition, self.now)
        if observation is None:
            return EconomyObservation(
                key=definition.key, state=EconomyState.UNAVAILABLE, value=None, previous=None, period=None,
                retrieved_at=self.now, source_series_id=definition.source_series_id, publisher=definition.publisher,
                transport=definition.transport, reason="FRED_SNAPSHOT_UNAVAILABLE",
            )
        if observation.period is not None and (
            self.now - observation.retrieved_at > MAX_FETCH_AGE
            or (self.now.date() - observation.period).days > definition.max_staleness_days
        ):
            return replace(observation, state=EconomyState.STALE, reason=observation.reason or "FRED_OBSERVATION_STALE")
        return observation


def refresh(path: Path, provider: FredEconomyProvider) -> dict[str, int]:
    """Publish a complete file in one replace. The systemd unit holds the writer lock."""
    previous = _read(path)
    old_series = previous.get("series", {})
    rows = {}
    counts = {"fetched": 0, "stale": 0, "unavailable": 0}
    try:
        retry_after = datetime.fromisoformat(previous["retry_after"])
        if retry_after.tzinfo is not None and retry_after > provider.now():
            return {"fetched": 0, "stale": sum(isinstance(row, dict) and row.get("state") == "STALE" for row in old_series.values()),
                    "unavailable": sum(isinstance(row, dict) and row.get("state") == "UNAVAILABLE" for row in old_series.values())}
    except (KeyError, TypeError, ValueError):
        pass
    from finco_yield.treasury import TREASURY_SERIES

    for definition in (*SERIES, TREASURY_SERIES):
        observation = provider.read(definition)
        last_good = _trusted(old_series.get(definition.key), definition, observation.retrieved_at)
        if last_good and last_good.period and observation.period and observation.period < last_good.period:
            observation = replace(last_good, state=EconomyState.STALE, reason="FRED_OBSERVATION_PERIOD_REGRESSED")
            counts["stale"] += 1
        elif observation.state is EconomyState.UNAVAILABLE:
            if last_good is not None and last_good.value is not None:
                observation = replace(last_good, state=EconomyState.STALE, reason=observation.reason)
                counts["stale"] += 1
            else:
                counts["unavailable"] += 1
        else:
            counts["fetched"] += 1
        rows[definition.key] = _serialized(observation)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            json.dump({
                "schema": "finco.radar.economy.v1",
                "series": rows,
                "retry_after": provider.retry_after.isoformat() if provider.retry_after else None,
            }, handle, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return counts


def main() -> int:
    path = store_path()
    if path is None:
        print("FRED_STORE_PATH_NOT_CONFIGURED")
        return 2
    counts = refresh(path, FredEconomyProvider())
    print(json.dumps(counts))
    return 0 if counts["fetched"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
