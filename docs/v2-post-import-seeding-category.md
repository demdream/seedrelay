# PIM -> qBittorrent: Safe Post-Import Category Retirement

## Problem Statement

When Radarr or Sonarr imports a torrent migrated by PIM, the download path is replaced by a symlink pointing to the isolated pin store (for example `/pim-pins/tv/.pim-seed-<id>.keep`). By design, `*Arr` containers do not have `/pim-pins/...` mounted, while qBittorrent mounts it read-only and continues seeding.

If the torrent remains in the `*Arr`-monitored qBittorrent category (such as `movies` or `series`), `*Arr` can repeatedly attempt to re-import it and fail because the symlink target is outside its visible mounts.

## Post-Transaction Category Retirement in PIM

`production/pim/release/shared/seed-category.js` provides `loadPolicy()` and `retire()`.
`production/pim/release/worker/engine.js` invokes this step **after** persisting `tx.phase = "done"`, only when an explicit policy with `enabled: true` is loaded.

- Example policy file: `production/v2/examples/post-import-categories.example.json` (disabled by default).
- Default lookup path: `/config/post-import-categories.json` (or `PIM_POST_IMPORT_CATEGORIES_FILE`).
- Target categories (for example `pim-movies-seeding`, `pim-series-seeding`) must **already exist in qBittorrent** with the same `savePath` as the torrent; the engine never creates categories.
- Download and pin roots come from the resolved `pins` configuration, never hardcoded host paths.

### Fail-Closed Conditions

For each migrated group:
- Transaction must be `done`, using isolated v2 pin storage, with unique hashes.
- Source symlinks must point to the transaction's pins, and each pin file must still exist as a regular file.
- qBittorrent must return the exact expected torrents with `progress === 1`, `amount_left === 0`, and `content_path` matching a proven symlink.
- Only torrents in the configured source category for that application are moved; `cross-seed-link` torrents are not relabeled.
- After each `setAutoManagement(false)` and `setCategory(...)` POST, PIM verifies category, `auto_tmm=false`, and unchanged `save_path` / `content_path`, without recheck or stop.
- On failure or uncertain network outcome, **no automatic retry** is performed; `post-import-category-review` is logged and the job is flagged `PENDING_REVIEW` (without replaying the file transaction).
- Scope is limited to single-file torrents whose `content_path` is a proven symlink.

## Manual Operator Reconciliation & Rollback

For existing torrents outside live transactions, use `operator-tools/reconcile-seeding-categories.js` (dry-run by default; requires an explicit backup receipt before `--apply` and re-verifies state after mutation).

To roll back a single torrent:
1. Verify `auto_tmm=false`, existing categories, and identical `save_path`.
2. Call `torrents/setCategory` back to the source category one hash at a time, and verify seeding and symlink integrity.
3. Do **not** blindly re-enable `auto_tmm=true`, as qBittorrent Automatic Torrent Management may move files.
