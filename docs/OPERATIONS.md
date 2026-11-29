# Reviewd operations

The [README](../README.md) covers installation and the first review. Cloudron authentication protects the operator console. GitLab project access and Codex credentials are configured under **Settings**.

## Routine operation

- Use the **Projects** switches to start or pause monitoring for individual projects. Pausing the last project stops collection. A fresh installation starts with monitoring stopped.
- Reviewd establishes a baseline of open merge requests on the first scan. The configured interval applies across monitored projects, with at most one automatic review per interval.
- Use **Review on request** from **Home** for an open merge request. The project page contains review options, token status and the optional GitLab webhook command.
- Pause collection before changing credentials, enrolling projects or editing the polling interval. An in-flight GitLab publication may require a retry after it finishes.

## Update and restore

Use a Cloudron backup before updating, and check the app's version and health after the restart. Keep the installed image digest available in case you need a rollback.

A Cloudron restore stops automatic collection. Check the publications present in the backup and compare them with GitLab before confirming resumption from **Projects**. Connect ChatGPT again if refresh fails. Check the health endpoint and review state before starting monitoring.

## Release checks

The CI builds and tests the same Linux AMD64 image. It verifies runtime isolation, operator access, synthetic OAuth, GitLab review recovery and the vulnerability gate. Inspect the release receipt, the image digest and the SBOM before changing catalogs. The [catalog transition guide](CATALOG-MIGRATION.md) describes the qualification and rollback steps.

Run the Linux isolation probe only in a disposable offline container with synthetic data and credentials.
