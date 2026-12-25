# SeedRelay V2 (`2.0.0-beta.1`, Beta)

Keep qBittorrent seeding active after Radarr/Sonarr import without duplicate storage.

SeedRelay V2 runs **PIM** (post-import hardlink pinning) and **Cleaner V2** inside a **single non-root `linux/amd64` Docker container** (`99:100`, `--read-only`, `--cap-drop=ALL`, no Docker socket, no host cron).

```text
Radarr / Sonarr -> durable import-hook -> persistent queue -> PIM (Node 24 LTS)
                                                                ↕ shared flock
                                       daily scheduler -> Cleaner V2 (Python)
                                                    single SeedRelay container
```

## Safety Defaults & Operational Contract

- **Disabled / Dry-Run by default:** `pim_enabled=false`, `cleaner.enabled=false`, `cleaner.dry_run=true`, `notifications.enabled=false`.
- **Administrator mount contract:** Pin directories (`/pim-pins/...`) must be inaccessible to Radarr/Sonarr, mounted read-only at identical container paths in qBittorrent, and backed by same-filesystem `/storage/*` mounts. This is an explicit administrator contract, not a runtime namespace proof.
- **Cleaner V2:** Defaults to `dry_run=true` (audit/simulation only). When `cleaner.enabled=true` and `cleaner.dry_run=false` with non-zero thresholds (`min_ratio > 0` or `min_seed_days > 0`), Cleaner performs qBittorrent deregistration (`deleteFiles=false` with durable `0600`+`fsync` `.torrent` export) and revalidated disk/pin/guard cleanup (`media_proof`, `Revalidator`, `st_nlink`, inode `sig`, `O_NOFOLLOW`, `remaining_references`). Residual POSIX/API TOCTOU races between final checks and `unlink` are not atomically detectable and are documented in [docs/v2-cleaner-contract-20261203.md](docs/v2-cleaner-contract-20261203.md).

## Documentation & Configuration

- [Installation, Update, and Rollback Guide (English)](docs/ca/INSTALL-UPDATE-ROLLBACK.md)
- [Community Applications (CA) Staging Dossier](docs/ca/README.md)
- [Release Notes (`2.0.0-beta.1`)](docs/ca/RELEASE-NOTES-2.0.0-beta.1.md)
- [V2 Deployment Guide](docs/v2-deployment.md)
- [Portable Configuration](docs/v2-portable-configuration.md)
- [Module Settings](docs/v2-module-settings.md)
- [Post-Import Seeding Category Retirement](docs/v2-post-import-seeding-category.md)
- [Worker Architecture](docs/v2-worker-architecture.md)
- [Late Cross-Seed Reconciliation](docs/v2-late-crossseed.md)
- [Reviewed Blocked Cleaner](docs/v2-reviewed-blocked-cleaner.md)
- [Unraid Notifications](docs/v2-unraid-notifications.md)
- [Example JSON Config](production/v2/config.example.json)
- [Unraid CA Template](production/v2/seedrelay.xml) / [Docker Compose](production/v2/compose.yml)

## Local Build & Packaging (`linux/amd64`)

```sh
docker buildx build --platform linux/amd64 --build-arg SOURCE_DATE_EPOCH=1796250718 -t seedrelay:2.0.0-beta.1 .
python3 production/v2/package.py
```

Secrets, events, queues, transaction journals, and guards live exclusively in persistent `/config` and `/state` volumes, never inside the container image.

## License

Original SeedRelay code, templates, and documentation are licensed under [MIT](LICENSE), Copyright (c) 2026 Demdream Contributors. Third-party base image components (Node.js, Debian) retain their respective licenses.
