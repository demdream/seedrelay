# SeedRelay V2 — Installation, Update, and Rollback Guide (`2.0.0-beta.1`)

> **Beta Notice:** SeedRelay V2 (`2.0.0-beta.1`) is a single non-root container (`99:100`, `--read-only`, `--cap-drop=ALL`, no Docker socket). **Cleaner defaults to `dry_run=true` (audit/simulation)** and is **operational under validated controls** when `cleaner.enabled=true` and `cleaner.dry_run=false` with non-zero thresholds (qBittorrent deregistration `deleteFiles=false` with `.torrent` export + revalidated disk/pin/guard cleanup; residual TOCTOU concurrency and detection limits are explicitly documented in `docs/v2-cleaner-contract-20261203.md`). Always validate on isolated QA directories first — never point two PIM consumers at the same live queue.

For full architecture, topology rules, and French operator documentation, see `docs/v2-deployment.md` and `docs/v2-portable-configuration.md`. `production/v2/seedrelay.xml` (`<Overview>`), `Dockerfile` (`org.opencontainers.image.version`), and `production/v2/package.py` (`VERSION`) all align on `2.0.0-beta.1` (the qualification report verifies this consistency).

## 1. Prerequisites

- **Explicit mount contract (administrator responsibility, not a runtime proof):**
  - Pin directories (`/pim-pins/...`) are **inaccessible** to Radarr and Sonarr across all bind mounts.
  - Pin directories are mounted **read-only** in qBittorrent at the **exact same container paths** as in SeedRelay.
  - Downloads are mounted at the **exact same container path** (`/data` by default) in qBittorrent and SeedRelay.
  - Every physical disk/pool that holds (or may hold) downloads, media, or pins is mounted once under `/storage/<disk-or-pool>` and declared in `config.json` / `topology.json`.
- **Secrets outside Git, `/state`, and media/download shares:**
  - Store `qbit-password`, `radarr-key`, and `sonarr-key` as regular files (`0400`/`0440`, readable by UID `99:100`, single line, `<= 4096` bytes) under `/config/secrets/`.
- **Image:** Build locally from the repository or deterministic source bundle (`python3 production/v2/package.py`) until an official public image is published:
  ```sh
  docker build --platform linux/amd64 -t seedrelay:v2-local .
  ```

## 2. Clean Installation (QA First)

### Option A: Unraid (`production/v2/seedrelay.xml`)
1. Create fresh isolated host directories owned by `99:100`:
   - `/mnt/user/appdata/seedrelay/config` (mount `:ro` to `/config`)
   - `/mnt/user/appdata/seedrelay/config/secrets` (`0700`/`0750`, secret files `0400`/`0440`)
   - `/mnt/user/appdata/seedrelay/state` (mount `:rw` to `/state`)
2. Copy `production/v2/config.example.json` to `/config/config.json` (and optionally `production/v2/examples/topology.example.json` to `/config/topology.json`). Keep `pim_enabled: false`, `cleaner.enabled: false`, `cleaner.dry_run: true`, `notifications.enabled: false` initially.
3. On Unraid, run the read-only preflight share audit before enabling anything:
   ```sh
   python3 production/v2/host/unraid-share-audit.py --config /mnt/user/appdata/seedrelay/config/config.json
   ```
4. Import `production/v2/seedrelay.xml`, replace the example media/pin paths with your actual shares, and use **Add another Path** to add one `/mnt/<disk-or-pool> -> /storage/<disk-or-pool>` bind per physical disk/pool in your topology.
5. Keep hardened container parameters intact:
   `--user=99:100 --read-only --cap-drop=ALL --security-opt=no-new-privileges --stop-timeout=7200 --tmpfs=/tmp:size=16m,mode=1777 --log-driver=json-file --log-opt=max-size=10m --log-opt=max-file=3`.
   (Docker `json-file` rotation is scoped to the SeedRelay container/compose only — do not alter global daemon settings.)
6. Validate configuration and run a non-destructive audit (zero media mutations; `audit` writes the report to `/state/cleaner/latest-audit.json` while `validate` exits before writing `/state`) before starting `serve`:
   ```sh
   docker run --rm --user 99:100 --read-only --cap-drop ALL --security-opt no-new-privileges \
     -v /mnt/user/appdata/seedrelay/config:/config:ro \
     seedrelay:v2-local validate

   docker run --rm --user 99:100 --read-only --cap-drop ALL --security-opt no-new-privileges \
     <same /config, /state, logical, and /storage/* mounts> \
     seedrelay:v2-local audit
   ```
   Inspect `/state/cleaner/latest-audit.json` locally. Confirm `validate` returns `"status": "valid"`.
7. Start `serve`. Production procedure defaults: keep `SEEDRELAY_PIM_ENABLED=true`, `SEEDRELAY_NOTIFICATIONS_ENABLED=true`, `SEEDRELAY_CLEANER_DRY_RUN=true` (strict simulation until explicit operator sign-off), and `SEEDRELAY_LATE_CROSSSEED_ENABLED=false`. Startup logs report `version`, `commit`, effective flags, `timezone`, `next_cleaner_run`, and `api_connectivity: "unverified"`.
8. State retention defaults (`SEEDRELAY_LOG_RETENTION_DAYS=30`, `SEEDRELAY_CLEANER_REPORT_RETENTION_DAYS=90`, `SEEDRELAY_NOTIFICATION_SENT_RETENTION_DAYS=90`) prune only allowlisted expired logs/reports/sent notices (`receipts.json` preserves crash-safe notification deduplication); user data, guards, jobs, events, transactions, `DISARMED.json`, and `pending`/`processing`/`failed` notices are never removed.

### Option B: Docker Compose (`production/v2/compose.yml`)
1. Copy `production/v2/.env.example` to `production/v2/.env` and `production/v2/compose.physical.example.yml` to `production/v2/compose.physical.yml`.
2. Edit `.env`, `compose.physical.yml`, `/config/config.json`, and `/config/topology.json` to match your host disks and libraries.
3. Verify merged Compose config, run `validate` and `audit`, then bring up a single container:
   ```sh
   docker compose --env-file production/v2/.env \
     -f production/v2/compose.yml \
     -f production/v2/compose.physical.yml up -d
   ```

## 3. Safe Update Procedure

1. **Never update mid-transaction:** send `SIGTERM` (`docker stop` with a generous stop timeout — `7200s` recommended) so SeedRelay stops cleanly at a job boundary (`{"status": "stopped-at-boundary"}`).
2. **Inspect state before changing images:**
   - Confirm `/state/DISARMED.json` is absent (or investigate and resolve the recorded root cause first).
   - Confirm no job in `/state/queue/jobs/*.json` is in `RUNNING` state.
   - Confirm all journals under `/state/pim/{radarr,sonarr}/state/{transactions,transactions-v2,batches,pin-migrations}` are in a terminal phase (`done`, `committed`, or `rolled-back` with no `rollbackErrors`).
   - Confirm `/state/cleaner/transaction.json` (if present) is in phase `done`.
3. **Back up coherent `/config` and `/state`**, and retain the previous Docker image tag/digest locally for rollback.
4. **Update only the container image**, keeping identical volumes, UID/GID (`99:100`), and security flags.
5. Run `validate` against the new image, then start a single `serve` instance and monitor logs.

## 4. Rollback Procedure

1. Stop the updated container cleanly at a transaction boundary (`SIGTERM`).
2. Inspect `/state/DISARMED.json`, `/state/queue/jobs/*.json`, PIM transaction journals, and `/state/cleaner/transaction.json`.
3. **Critical recoverability rule:** **NEVER restore an older `/state` backup (queue, guards, or journals) over filesystems where newer real media/pin/qBit mutations already occurred.** Doing so can desynchronize guards from actual hardlinks and symlinks.
4. If all journals are terminal and schema-compatible with the previous image:
   - **Notification deduplication check before rolling back to a pre-retention build:** Older builds (prior to `preview.17`) ignore `/state/notifications/receipts.json` and deduplicate only against `/state/notifications/{pending,processing,sent,failed}`. If `/state/notifications/receipts.json` does **not** exist (all `sent/` files are still intact), rollback is safe as-is. If `receipts.json` **exists** (some `sent/` notices were already purged after the retention window), **do not** restart an older producer with `notifications.enabled=true` unless compatible `sent/` dedup proofs are preserved/restored — otherwise set `SEEDRELAY_NOTIFICATIONS_ENABLED=false` until reconciled.
   - Point the container back to the retained previous image tag/digest while keeping the **most recent** `/state` and compatible `/config`.
   - Start a single container instance and verify startup logs.
5. If any transaction is non-terminal, marked `manual-recovery-required`, contains `rollbackErrors`, or uses a schema incompatible with the previous version:
   - **Keep SeedRelay stopped**, preserve all `/state` journals and logs intact, and perform manual operator reconciliation before restarting any worker.
6. To disable optional modules independently without full rollback:
   - Set `SEEDRELAY_PIM_ENABLED=false` (intake-only), `SEEDRELAY_LATE_CROSSSEED_ENABLED=false`, `SEEDRELAY_CLEANER_ENABLED=false`, or `SEEDRELAY_NOTIFICATIONS_ENABLED=false`, then restart cleanly.
