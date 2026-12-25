# SeedRelay V2 Worker Architecture

SeedRelay V2 runs PIM and Cleaner inside a single non-root container (`99:100`, read-only rootfs, `--cap-drop=ALL`, no Docker socket, no host cron) coordinated by a Python supervisor (`production/v2/service.py`) and a shared file lock.

## Execution Model

- **Durable intake:** `import-hook.sh` writes hashed event files into `/state/queue/events` even when the worker is paused or stopped.
- **Queue ownership (`production/pim/release/worker/queue.js`):** Each tick (`production/v2/tick.js`) claims a deterministic batch, runs `production/pim/release/worker/engine.js`, and records the result.
- **Fatal error preservation:** On `FATAL` or an unhandled exception, `tick.js` does **not** call `Queue.finish`; the `txId` and batch remain owned by the `RUNNING` job, and the non-zero exit arms `/state/DISARMED.json` in `service.py` until an operator reviews the state.
- **Priority & shared lock:** PIM queue processing owns priority; Cleaner runs only at an `IDLE` boundary under the same inherited `flock`, followed by `idle_late_checkpoint` for opt-in late cross-seed reconciliation.

## Preserved Engine Protections

- **qBittorrent client (`shared/qbit-client.js`):** Fresh connections with 20s timeout, GET retries, `SID` renewal on 403, keepalive before mutations after long hashes, and reconciliation of uncertain POSTs. Destructive `torrents/delete` is removed from PIM and reserved exclusively for Cleaner V2.
- **Isolated pin policy (`shared/pin-policy.js`):** Hardlinks on the same physical filesystem under `/storage/*` with an explicit administrator mount contract (no Docker socket or host namespace broker).
- **Cleaner V2 (`production/v2/cleaning.py`, `production/cleaner/cleaner.py`):** Defaults to `dry_run=true`. When enabled with `dry_run=false` and non-zero thresholds, performs qBittorrent deregistration (`deleteFiles=false` with durable `0600`+`fsync` `.torrent` export) and revalidated disk/pin/guard cleanup under documented residual POSIX/API TOCTOU limits (`docs/v2-cleaner-contract-20261203.md`).
