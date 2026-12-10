# FINCO Radar deployment and rollback candidate

Radar is served by `Finco-Protocol/Radar` on `radar.finco.one`. Cloud rehearsal and the candidate files in this repository leave DNS, TLS, nginx and production services under the release operator's control. The Model rollback mounts are controlled separately on `app.finco.one` by `FINCO_MOUNT_RADAR`.

## Provisioning for the release operator

1. Build both wheels from the reviewed Radar commit and record their SHA256 digests. Install into `/opt/finco_radar/.venv` as part of the isolated release. Run `pip check` after installing the `[server]` extra.
2. Provision the dedicated `finco-radar` service user and group. Give it read access to the release and write access to `/var/lib/finco/radar` and `/var/lib/finco/yield`. Stop competing writers before migrating the existing Radar/Yield stores. Take recoverable snapshots and migrate their original files and digests before starting collectors. The Model database belongs to the separate Model service and is never referenced by Radar.
3. Populate private environment files from the examples. Use root-owned mode 0600 for systemd environment files. Use the existing approved private Model introspection address and token. Configure the Radar CSRF secret independently. Set `FINCO_ENV=production`, `FINCO_RADAR_PUBLIC_ORIGIN=https://radar.finco.one` and the separate persisted paths in `deploy/radar.env.example`. Production disables offline fixtures. Keep existing execution and entitlement activation settings.
4. Compare the candidate `deploy/nginx/radar_gateway_candidate.conf` with the active vhost. Verify DNS, certificate coverage and chain, websocket or streaming gateway requirements if applicable, and `nginx -t` before an authorized change. The HTTPS server forwards requests solely to Radar at loopback port 8010. Both HTTP and HTTPS block `/internal` and `/internal/**`. Keep the Model gateway separate.
5. Install the web unit and approved timers after confirming store paths and permissions. Enable only one writer per store. The four existing operational families remain separate. The Economy and market timers provide the new persisted public dashboards. Start each approved one-shot twice before enabling timers and compare original provider clocks, collection clocks and last-good outcomes.

| Unit | Command module | Cadence | State/authority |
| --- | --- | --- | --- |
| `finco-r-live-collector` | `radar_service.rwa.r_live_collect` | 5 minutes | Approved Robinhood Chain/Snapshot/B1.3 ledger and retained Robinhood catalog |
| `finco-tokenized-market-collector` | `radar_service.rwa.tokenized_collect` | 5 minutes | Exact tokenized venue identity and append-only observations |
| `finco-yield-collector` | `finco_yield.collect_live` | 10 minutes | Reviewed Yield adapters, snapshots and history |
| `finco-yield-alert-evaluator` | `finco_yield.evaluate_alerts` | 10 minutes | Canonical watchlist and alerts, with existing gates |
| `finco-radar-market` | `radar_service.market_snapshots` | 5 minutes | CoinGecko, DefiLlama and Hyperliquid |
| `finco-radar-economy` | `radar_service.economy.store` | Hourly | Official FRED observations |

For each approved unit use `systemctl start <unit>.service` and `systemctl status <unit>.service`, then repeat at the cadence above. Use `systemctl enable --now <unit>.timer` only at authorized activation. The units take nonblocking `flock` single-writer locks. Market request concurrency is one. The CoinGecko and Hyperliquid adapters have bounded batches. Market `429` responses preserve last-good data and persist the next eligible request time.

### Auth and entitlement

`AUTH_DOMAIN_BLOCKED`. Model emits host-only `finco_session` and `finco_demo`. A browser session on `app.finco.one` does not send its cookies to `radar.finco.one`. Radar can introspect a cookie presented on its host, but there is currently no approved process to issue it there. The owner must decide on an audited authorization-code handoff: top-level Model authentication, single-use short-lived code bound to the Radar callback and browser state, private back-channel redemption, then a host-only Secure, HttpOnly, SameSite session issued by Radar. Use an opaque Radar session identifier with server-side binding to the authoritative session and retain fail-closed entitlement introspection and CSRF. Do not copy Model's signing key or its database. Treat this as a separate review and deployment.

### Acceptance checks

- `/health` returns HTTP 200 while the web service is alive. `/ready` returns HTTP 503 with typed states when the market snapshot is absent or stale, or when production auth, CSRF or origin configuration is invalid. Inspect `current_reference_count`, `stale_reference_count` and `protected_route_cutover`. A ready reference feed does not grant protected access.
- The R-LIVE maximum block age is 120 seconds. The collector cadence is 300 seconds with a 540-second existing batch timeout. Schedule and capacity must be measured and resolved before continuous current-data acceptance. Keep the 120-second financial evidence rule intact. Quiet markets may have STALE or UNAVAILABLE evidence.
- Check settings and actual clocks for the public URLs and APIs listed in `docs/radar/RADAR01_SURFACES.md`. A seeded identity, Yield research fixture or synthetic browser fixture is evidence for its own mode only.
- Exercise logged-out `/api/v1/radar/session-context` (401), protected Yield and tokenized views, authorized access after the host issue is resolved, expired sessions, Model introspection outages (503), and CSRF rejection. Check `/internal/` through the public gateway (403).
- Test direct refresh and navigation with a fresh browser on both hosts. After an authorized cutover set Model web and API `FINCO_MOUNT_RADAR=0`, restart and confirm retired routes and assets give 404 and Model Library, Verify, API, Docs and signing keys still respond. The owner-only BESS production pilot has its own release process.

## Rollback

Restore the previous verified Radar release or temporarily withdraw the Radar vhost while preserving the dedicated hostname's routing boundary. For emergency direct legacy access, restore `FINCO_MOUNT_RADAR=1` on the Model web and API services and restart them. Verify Model's direct legacy URLs and normal navigation separately. Preserve Radar and Yield stores, observation clocks and hashes. Stop or hand over competing timer ownership before restoring a legacy writer. Retire dormant components only after soak and separate owner approval.
