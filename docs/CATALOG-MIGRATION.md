# Cloudron community distribution

Install Reviewd in Cloudron from **Add custom app → Community app**. Paste the [public catalog URL](https://raw.githubusercontent.com/jbjardine/reviewd-cloudron/main/CloudronVersions.json). Each version embeds the Cloudron manifest and points to a verified image digest. Cloudron checks that URL for subsequent versions. [Cloudron publishing guide](https://docs.cloudron.io/packaging/publishing/)

The source repository is the publication destination for new packages. The historical catalog still serves installations subscribed to its original URL. The nine historical entries preserve their original manifests, digests, publication states and icon URLs. The existing images are in the private GHCR package. New releases use the separate public package `ghcr.io/jbjardine/reviewd-cloudron-public`.

## Publish a version

1. Bump the package version in `CloudronManifest.json` and add the matching changelog entry. Published versions and image digests are immutable.
2. The release workflow runs CI, reloads the tested image archive and checks its configuration digest before pushing. It attaches the manifest, icon, receipt, SBOM, vulnerability scan and checksums to a release candidate.
3. Set the new GHCR package to public after the first tested image. The catalog workflow verifies the receipt and its main-branch provenance, pulls the image by digest with an empty credential store, and checks the pulled image ID.
4. The catalog workflow writes the version and icon to the source repository and promotes the GitHub release. `REVIEWD_PUBLIC_RELEASE`, `REVIEWD_AUTORELEASE` and `REVIEWD_AUTOCATALOG` control the automatic flow. Keep the `reviewd-catalog` environment and rules on `main` compatible with the catalog job. A prohibited write fails under those rules.

## Move an existing subscription

On a qualification Cloudron, first verify the catalog's package ID, version, public image and receipt. Test installation, automatic detection of a subsequent version, and an update with backup.

For an installation subscribed to the historical catalog, take an app backup and use a deliberate source change to the public catalog. The CLI supports `cloudron update --app APP --versions-url URL@VERSION --force`. The prompt confirms a source change. Verify the app ID, version, digest, subscription URL and health after updating. Use the saved backup and recorded source URL if a rollback is needed. [Cloudron CLI](https://docs.cloudron.io/packaging/cli/)

## Recover a publication

For a failed catalog update, confirm the image and receipt, resolve the failure and retry the same candidate and state. The verifier keeps its handoff for one day. Start the full catalog workflow when that handoff has expired. A rejected push leaves the prior catalog available.
