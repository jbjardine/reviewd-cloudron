# Changelog

## Unreleased

## 0.8.0-25

- Update the Debian runtime util-linux, glibc and shadow packages to their security-fixed Bookworm builds (CVE-2026-53613, CVE-2026-136270, CVE-2026-150246). Enforce minimum fixed versions at build time and retain the existing HIGH/CRITICAL vulnerability gate.

## 0.8.0-24

- Update the Debian runtime zlib package to address CVE-2026-85091.

## 0.8.0-23

- Install Reviewd from Cloudron's community app dialog using the public version catalog and image. The catalog also delivers new releases to Cloudron.
- Publish the verified manifest, icon, image digest, and validation evidence as GitHub release assets.
- Include the packaging license and upstream notices in the source bundle and image.

## 0.8.0-22

- Align the OpenAI API key and GitLab instance dialogs with the Carbone layout on mobile. Focus the editable field when opening either dialog.

## 0.8.0-21

- Start or pause monitoring directly from a project switch. Internal links and settings forms update the console in place, preserving the reading position when changing an option.

## 0.8.0-20

- Configure a GitLab instance before attaching a credential. Manage Codex credentials, explicitly opt into API primary/fallback, set project review and publication options, and see measured token usage with incomplete coverage identified.

- Restore the approved Carbone layout in the operator console, including the current review, monitored projects, credential cards, icon theme selector and bilingual settings. The dashboard counts completed reviews for the current UTC day.

## 0.8.0-19

- Use the console in French or English, choose a system, light or dark theme, and read package versions on mobile. Keep an unsaved polling interval when switching languages. Keyboard users can follow focus and close expanded confirmations with Escape.
- Show uncertain GitLab publications and their recorded revisions, including after restoration. Offer retries only for eligible current history, recheck them when queued and recover interrupted collector reviews after its worker has stopped.
- Explain pending ChatGPT device authorization, expiry or failure, and when a review must finish or collection must be paused before reconnecting.
- Open the Carbone console from the Cloudron app URL. Navigate between Accueil, Projets and Configuration and use the existing operator forms. Download the one-time webhook secret as a text attachment.
- Open project cards with the GitLab origin and numeric project ID. Keep archived cards and scoped history when the operator changes the configured instance.
- Explain legacy bookmarks and history whose GitLab project cannot be verified. Reject stale project actions before changing enrollments, review requests or webhooks.
- Save the polling interval independently of GitLab enrollment and collection controls. Show the confirmed interval and reject stale saves or collection commands.
- Apply the ten-project limit to every enrollment route. Re-enroll the same GitLab project from its archived card, keep its review history and choose a group or dedicated token explicitly.
- Show selected projects separately from projects confirmed by the running poller. Keep the selection through a global pause, allow a project to be suspended from its card, and explain GitLab, ChatGPT and scan status. Renew a dedicated token on the project card and list the projects that prevent removal of the group token.

## 0.8.0-18

- Request or retry a review from the Cloudron dashboard and follow its status.
- Enable the GitLab comment command per project with a separate webhook secret.
- Select the enrolled projects to poll and see merge request links, review failure reasons, the last successful poll and GitLab token expiry warnings.
- Update the Debian zstd runtime library to the security-fixed Bookworm build.

## 0.8.0-17

- Search and browse private GitLab projects accessible to the shared token, then enroll the selected projects.

## 0.8.0-16

- Configure one shared GitLab bot token and enroll several private projects without entering the token again. Dedicated project tokens remain available.
- Recreate Codex SQLite runtime in a private temporary directory for account operations and reviews. Preserve the OAuth vault and the review activity database across backups.
- Restore ownership of regular Codex home files and directories after a Cloudron restore.

## 0.8.0-15

- Put completed, active and interrupted reviews in the operator dashboard and retain their history in SQLite.
- Poll one enrolled GitLab project or the entire explicit allowlist, with one shared review interval.
- Detect the project bot from its token and resume only after acknowledgment when restoring a backup.
- Preserve the HTTPS origin on browser form submissions while retaining origin, role and CSRF checks.

## 0.8.0-14

- Update the verified Codex CLI from 0.171.0 to 0.172.0.

## 0.8.0-13

- Add the Reviewd icon and a Cloudron operator console protected by ProxyAuth and the Cloudron administrator or app operator role.
- Connect, check, cancel and disconnect ChatGPT through official Codex device authorization. Save verified GitLab project bot tokens without redisplaying them.
- Run an explicitly enabled poller across restarts. A Cloudron restore disarms automatic polling and preserves the vault and SQLite data.
- Freeze the AMD64 image before validation, generate a CycloneDX SBOM and block publication on fixable high or critical vulnerabilities.
- Add weekly upstream checks, private GHCR candidate releases and promotion by digest to the qualification catalog.
- Update the affected Debian PAM libraries and the locked Python dependencies. Remove runtime pip and its bundled dependencies.

## 0.8.0-12 and earlier qualification builds

### Added
- Project scope, implementation contract, audit baseline and agent rules.
- M0 audit evidence and a Reviewd 0.8.0 patch for operator-only policy and the upstream lockfile version.
- M1 downstream patch for pinned GitLab diff versions, stale publication guards and local credential isolation tests.
- Idle Cloudron qualification image with FastPack v2.2.0 source packaging, pinned Reviewd and Codex CLI, persistent data layout and build-only CI.
- Experimental comparison of Codex on native Linux and under the Cloudron AppArmor profile, with a separate SSH worker prototype.
- Operator-started GitLab qualification publication with explicit P0-P3 priorities, pinned inline anchors, a resumable SQLite outbox and read-only CI test reports.

### Known limitations
- FastPack installation, update and restore passed with synthetic data on Cloudron 10.1.6. The stock Cloudron profile blocks the Codex filesystem sandbox. The restricted reviewer published reviews on two synthetic GitLab revisions using its ChatGPT Pro session.

### Fixed
- Include the pinned SQLite CLI required by Cloudron's native SQLite backup.
- Bundle the official pinned Codex CLI and the synthetic sandbox probe in one image. Remove the experimental SSH activation path and retain existing app data.
- Connect the Linux Reviewd reviewer to Codex through a bounded Unix socket. Keep GitLab configuration and the ChatGPT vault under separate Unix accounts and keep normal startup idle.
- Qualify Codex device login and token rotation against a local HTTPS fixture. Limit recorded OAuth issuers to the official ChatGPT authority in the packaged runner.
- Exercise automatic OAuth refresh before the first review request with a synthetic token inside the pinned CLI’s expiry window.
- Add an explicit operator command for one enrolled GitLab merge request in dry-run mode. Serialize runs and clean up the temporary Codex service on exit.
- Limit operator polling to one dry-run attempt per interval with no queue. Baseline existing merge requests in memory at startup and recheck the pinned revision before each review.
- Pin a restricted model catalog for Cloudron review and check tool declarations in both Responses formats. The offline fixture verifies the standard candidate exposes no generic tools.
- Expose pinned GitLab directory and text-file reads during an operator review. Allow one explicitly approved manual test job in a separate CI project and report its GitLab status.
