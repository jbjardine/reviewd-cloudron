# Cloudron catalog transition

The separate [legacy catalog](https://raw.githubusercontent.com/jbjardine/reviewd-cloudron-catalog/main/CloudronVersions.json) serves current installations. The source repository contains a copy of its nine entries, from `0.8.0-13` through `0.8.0-22`, and the matching versioned icons. The catalog and icon blobs are `90472b0615b7a817af0a450c5eb7aa1c1244ea6b` and `404e5682127e2a64f1b7ce4e1f96e5dfdb1f9b79`. Historical entries retain their original manifests, digests, publication states and icon URLs.

The planned URL in the source repository is `https://raw.githubusercontent.com/jbjardine/reviewd-cloudron/main/CloudronVersions.json`. Switch an installation to it after the qualification below. [Cloudron catalog specification](https://docs.cloudron.io/packaging/versions/)

## Prepare publication

1. Review the repository, Git history, GitHub content and artifacts for publication. Confirm distribution rights and the intended access to the exact GHCR image digest. Repository visibility and GHCR package visibility are separate settings.
2. Verify the rules on `main` and the `reviewd-catalog` environment. The legacy publisher uses its dedicated deploy key. The main catalog job has `contents: write`. Qualify the permitted write under the intended branch rules before enabling it.
3. Prepare a new package version for changes to the manifest or image. Coordinate the version and changelog before merging a manifest edit while automatic release is enabled. Published and revoked entries retain their original manifests, including the already published `0.8.0-22` manifest.
4. After authorization, set `REVIEWD_PUBLIC_RELEASE=enabled` in the canonical repository to allow its release and catalog workflows to run in public mode. `REVIEWD_AUTORELEASE` and `REVIEWD_AUTOCATALOG` control the automatic triggers. The catalog workflow checks the originating repository, event, validated candidate receipt and source ancestry.
5. Confirm that the weekly upstream workflow is active after the visibility change. Check the first scheduled run on the default branch and verify that the standard review and release controls still apply to the next real Codex update. Public repositories can have scheduled workflows disabled after 60 days without repository activity. [GitHub Actions schedule](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

## Run both catalogs during migration

1. Keep the legacy URL active. The main catalog job runs when `REVIEWD_MAIN_CATALOG=enabled` and the legacy catalog job succeeds.
2. After a validated release, compare the catalog entries, package ID and image digest with the receipt. New entries use their own versioned icon URL in each catalog. Test both catalogs and icons over HTTPS.
3. On a qualification Cloudron instance, exercise a fresh installation, reattachment from the old catalog, native update detection, an update with backup, and a rollback or restore. Confirm the application health and the digest after each change.
4. Recommend the source repository URL after qualification. Keep the legacy catalog and its historical icons accessible while installations still use them.

## Recover from a failed publication

If the main catalog job fails after the legacy job succeeds, installations on the legacy URL can continue to update. Correct the failure and rerun the catalog workflow for the same candidate and state. The handoff artifact is retained for one day. Run the full workflow when it has expired. A concurrent change causes the push to fail and can be reconciled before retrying.

Before moving clients, disabling `REVIEWD_MAIN_CATALOG` returns publication to the legacy URL. For a migrated installation, set its subscription back to the legacy URL and verify the next update. Keep historical asset URLs reachable.
