# SeedRelay V2 (`2.0.0-beta.2`, Beta)

Safety and release-hardening update for the second public beta of SeedRelay V2 (`linux/amd64`).

## Changes

- Reconcile interrupted Cleaner/PIM work conservatively without deleting pending import events. Imports with incomplete or unproven paths, identities, or scope remain blocked before pending disk mutations; Sonarr series and episode identities are checked separately.
- Refuse multi-hop symlink groups and incomplete or invalid qBittorrent metadata before destructive operations. Pins require a unique compatible guard; historical adjacent pins are preserved.
- Restrict runtime packaging and Docker context to intended inputs, reject unsafe source files, and verify package inventory and checksums.
- Verify staging workflow identity, completed successful run, approved ref and source revision, exact image archive, OCI configuration and loaded image identity before promotion. Remote manifest verification is retained.

## Upgrade safety

Follow the [installation, update, and rollback guide](INSTALL-UPDATE-ROLLBACK.md).
Drain the queue, stop at a transaction boundary, verify terminal journals and the absence of a disarm latch, and back up configuration and state before changing the image.
Keep the Cleaner in simulation (`dry_run=true`) until an isolated or observed audit confirms compatibility. Retain the previous image and never run two mutators concurrently.
The external-writer race described in the [Cleaner contract](../v2-cleaner-contract-20261203.md) is not eliminated by this release.
