# SeedRelay V2 — Local Unraid Community Applications (CA) Dossier

**Status:** Public beta staging for **`2.0.0-beta.1`** (**GitHub + GHCR release; Unraid Community Applications submission remains a later manual step**).
**Cleaner V2:** Defaults to `dry_run=true` (audit/simulation); operational under validated controls when `enabled=true` and `dry_run=false` with non-zero thresholds and explicit residual TOCTOU concurrency/detection limits ([contract](../v2-cleaner-contract-20261203.md)).

This dossier prepares the artifacts, CI workflow, and official CA procedure (`https://ca.unraid.net/submit/help` and sub-pages `repository-xml`, `repository-info-xml`, `builders`, plus GitHub GHCR docs) without publishing anything, pushing to any remote, scanning private artifacts over the network, or associating any personal identity.

---

## 1. Dossier Contents

| Artifact | Path | Status |
|---|---|---|
| Maintainer profile (root) | `ca_profile.xml` | Conforming root CA profile (`<CommunityApplications>`, non-empty `<Profile>`, `<WebPage>https://github.com/demdream/seedrelay</WebPage>`, `<Icon/>` empty) |
| Local icon asset | `docs/ca/seedrelay-icon.svg` | Local original geometric SVG (256x256, no external dependencies/attribution) |
| Single CA Docker XML template | `production/v2/seedrelay.xml` | Single `<Container version="2">` template (`<Beta>true</Beta>`, `<Privileged>false</Privileged>`, generic paths, operational Cleaner + dry-run default documented; `<Repository>ghcr.io/demdream/seedrelay:2.0.0-beta.1</Repository>`, `<Registry>https://ghcr.io</Registry>`, `<Support>https://github.com/demdream/seedrelay/issues</Support>`, `<TemplateURL>` and `<Icon>` pointing to `demdream/seedrelay` `main`) |
| Candidate release notes | `docs/ca/RELEASE-NOTES-2.0.0-beta.1.md` | Current beta release notes (`2.0.0-beta.1`, Node 24 LTS) |
| Install / Update / Rollback guide | `docs/ca/INSTALL-UPDATE-ROLLBACK.md` | Updated for `2.0.0-beta.1` and operational Cleaner controls |
| Manual staging/publish workflow | `.github/workflows/publish-v2-beta.yml` | `workflow_dispatch` only; `packages: write` restricted to `publish-ghcr` when `publish=true` |

---

## 2. Public Target Namespace & GHCR Coordinates

Per owner constraint, **do not publish under a personal GitHub login or personal repository**. The public target namespace is **`demdream/seedrelay`** and **`ghcr.io/demdream/seedrelay`**:

- **Public repo (allowlisted export, no private Git history):** `https://github.com/demdream/seedrelay`
- **Container `<Repository>`:** `ghcr.io/demdream/seedrelay:2.0.0-beta.1` *(beta tag; never `latest` until GA)*
- **Container `<Registry>`:** `https://ghcr.io`
- **Container `<TemplateURL>`:** `https://raw.githubusercontent.com/demdream/seedrelay/main/production/v2/seedrelay.xml`
- **Container `<Icon>`:** `https://raw.githubusercontent.com/demdream/seedrelay/main/docs/ca/seedrelay-icon.svg`
- **Container `<Support>`:** `https://github.com/demdream/seedrelay/issues` *(and `<WebPage>` `https://github.com/demdream/seedrelay`)*
- **Planned container `<Support>` / Profile `<WebPage>`:** `https://github.com/demdream/seedrelay/issues` *(planned; `<Forum>` only if a real, stable Unraid support thread exists)*
- **Maintainer `<Icon>` in `ca_profile.xml`:** Distinct hosted URL (recommended by `repository-info-xml`; currently empty `<Icon/>`)

---

## 3. Official CA & GHCR Submission Procedure

Verified against `https://ca.unraid.net/submit/help`, `repository-xml`, `repository-info-xml`, `builders`, and GitHub GHCR docs:

1. **Owner Decision 1 — License approved (2026-12-03):** MIT for original SeedRelay source, templates and documentation, under `Copyright (c) 2026 Demdream Contributors`. Root `LICENSE` is included in the allowlisted export, source package and runtime build. Verify rights, applicable third-party notices and redistribution obligations before external publication.
2. **Owner Decision 2 — Public Exposure & Org Setup:** The `demdream` organization and empty private repository have been created. After separate authorization, transfer only the clean allowlisted export (no private history or personal author/committer/email/signatures), then verify the repository is public and active before CA submission.
3. **Profile & Single Template:** Ensure `ca_profile.xml` at repo root has a non-empty `<Profile>` (`<CommunityApplications>` root) and `production/v2/seedrelay.xml` is the single `<Container version="2">` template with real, verified URLs (`<Repository>`, `<Registry>`, `<TemplateURL>`, `<Support>`, `<Icon>`).
4. **Publish GHCR Beta Image (Manual Workflow + Exact Artifact Promotion):**
   - Run `.github/workflows/publish-v2-beta.yml` via `workflow_dispatch` with `publish=true` and `image_tag=2.0.0-beta.1`.
   - **Identity & Auth Option (Not Created / Unverified):** A dedicated project **GitHub App** is the recommended option for authorized `workflow_dispatch` triggering and public attribution (to be verified once created), while `publish-ghcr` uses the workflow's ephemeral `GITHUB_TOKEN` (`packages: write` on `publish-ghcr` only) for GHCR login/push. Zero personal tokens, zero GitHub Apps, and zero secrets are created during local staging. Remote workflow execution and public attribution remain **unverified** until explicitly authorized.
   - `stage-and-verify` builds the `linux/amd64` image **once**, tests it, records its SHA-256 and Image ID, and uploads it as a controlled Actions artifact. `publish-ghcr` (`packages: write`) **rebuilds nothing**: it downloads that exact artifact, verifies checksum and Image ID, `docker load` / `docker tag` / `docker push` to `ghcr.io/demdream/seedrelay:2.0.0-beta.1`, and verifies the pushed digest matches the tested image.
   - Set the GHCR package visibility to **public** so `docker pull ghcr.io/demdream/seedrelay:2.0.0-beta.1` succeeds anonymously without credentials.
   - Verify the published image digest matches the workflow summary.
5. **CA Validate & Scan (`https://ca.unraid.net/submit/new`):**
   - Sign in to `https://ca.unraid.net/submit/new` (requires Unraid account auth; no anonymous offline scanner exists).
   - Enter the public GitHub repository URL and run **Validate** and **Scan**.
   - Fix any scan warnings/errors in the public repo, re-run Validate + Scan until clean, and **submit only after explicit owner authorization**.

---

## 4. Reproducible Staging & Local Verification

- **Runtime base:** `node:24.23.0-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f` (`linux/amd64` `sha256:8e12e31d005d7c14673383bdc64449a483168ec397230792c493fce5c28013e8`; Node 20 EOL 2026-04-30 per `https://nodejs.org/en/about/previous-releases`).
- **Deterministic build:** `docker buildx build --platform linux/amd64 --build-arg SOURCE_DATE_EPOCH=1796250718 -t seedrelay:2.0.0-beta.1 .`
- **SBOM & vulnerability scan:** Local `syft` / `trivy` / `grype` / `cosign` are not installed on this host (`not found`); `.github/workflows/publish-v2-beta.yml` runs `anchore/sbom-action` and `aquasecurity/trivy-action` during staging in GitHub Actions.
