# SeedRelay V2 (`2.0.0-beta.1`, Beta)

First public beta release of SeedRelay V2 (`linux/amd64`), based on the validated `2.0.0-preview.23` soak baseline.

## Highlights

- **Single non-root container (`99:100`):** Runs PIM (Node 24 LTS) and Cleaner V2 (Python 3.11) under `--read-only`, `--cap-drop=ALL`, `no-new-privileges`, and zero Docker socket or host cron dependencies.
- **Safe defaults:** `pim_enabled=false`, `cleaner.enabled=false`, `cleaner.dry_run=true`, `late_crossseed.enabled=false`, and `notifications.enabled=false` by default.
- **PIM hardlink pinning & recovery:** Supports nested/multi-folder Sonarr season packs with exact path matching, strict qBittorrent recheck verification before symlink swap, bounded queue/journal validation (`64,000,000` bytes transaction cap, `1 MiB` job/event cap), and SHA-256 torrent structure digests.
- **Cleaner V2 (`dry_run=true` default, operational under validated controls):** When `cleaner.enabled=true` and `cleaner.dry_run=false` with non-zero thresholds (`ZERO_RETENTION_LIVE_FORBIDDEN` blocks `0/0` live mode), Cleaner performs qBittorrent deregistration (`deleteFiles=false` with durable `0600`+`fsync` `.torrent` export) and revalidated disk/pin/guard cleanup (`media_proof`, `Revalidator`, `st_nlink`, inode `sig`, `O_NOFOLLOW`, `remaining_references`, reboot-safe guard validation). Residual POSIX/API TOCTOU races between final checks and `unlink` are documented in `docs/v2-cleaner-contract-20261203.md`.
- **Structured logging, bounded retention & Unraid notifications:** JSONL daily logs, bounded `/state` retention (`30` days logs, `90` days Cleaner reports and sent notices with `receipts.json` deduplication), and optional host relay for Unraid notifications.
- **Opt-in late cross-seed reconciliation:** Disabled by default (`late_crossseed.enabled=false`); intended for explicit opt-in with `dry_run=true` validation first.

## Upgrade & Rollback

1. Drain the PIM queue and stop the container cleanly at a transaction boundary (`SIGTERM` / `--stop-timeout=7200`).
2. Verify `/state/DISARMED.json` is absent and all PIM/Cleaner journals are in a terminal phase (`done`, `committed`, or `rolled-back`).
3. Back up `/config` and `/state` coherently and retain the previous container image tag/digest.
4. Never restore an older `/state` backup over filesystems where newer media, pin, or qBittorrent mutations occurred, and never run two PIM/Cleaner mutators concurrently.
