"""Offline tests for catalog promotion and the legacy-to-main transition."""

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from catalog import add_candidate, mirror_legacy  # noqa: E402

LEGACY = "https://example.test/legacy"
MAIN = "https://example.test/main"
NOW = "Sun, 29 Nov 2026 10:00:00 GMT"
LATER = "Sun, 29 Nov 2026 11:00:00 GMT"


def candidate(version="0.8.0-23", digit="a"):
    return (
        {"id": "io.github.jbjardine.reviewd-cloudron", "version": version,
         "tags": ["git"], "changelog": "Synthetic candidate"},
        {"version": version, "image": "ghcr.io/jbjardine/reviewd-cloudron@sha256:" + digit * 64},
    )


def empty():
    return {"stable": False, "versions": {}}


def versioned_catalog(base=LEGACY, state="published", version="0.8.0-23"):
    catalog = empty()
    manifest, receipt = candidate(version)
    add_candidate(catalog, manifest, receipt, base, "testing", NOW)
    if state == "published":
        add_candidate(catalog, manifest, receipt, base, state, LATER)
    return catalog


class CatalogPromotionTests(unittest.TestCase):
    def test_public_registry_candidate_preserves_the_exact_digest(self):
        manifest, receipt = candidate()
        receipt["image"] = receipt["image"].replace("reviewd-cloudron@", "reviewd-cloudron-public@")
        catalog = empty()

        add_candidate(catalog, manifest, receipt, MAIN, "testing", NOW)
        add_candidate(catalog, manifest, receipt, MAIN, "published", LATER)
        entry = catalog["versions"][receipt["version"]]
        self.assertEqual(receipt["image"], entry["manifest"]["dockerImage"])
        self.assertEqual(MAIN + "/icons/0.8.0-23.png", entry["manifest"]["iconUrl"])

        other = {**receipt, "image": receipt["image"].replace("-public@", "-untrusted@")}
        with self.assertRaisesRegex(ValueError, "do not match"):
            add_candidate(empty(), manifest, other, MAIN, "testing", NOW)

    def test_testing_then_published_is_idempotent(self):
        catalog = empty()
        manifest, receipt = candidate()
        with self.assertRaisesRegex(ValueError, "Qualify"):
            add_candidate(catalog, manifest, receipt, LEGACY, "published", NOW)
        add_candidate(catalog, manifest, receipt, LEGACY, "testing", NOW)
        add_candidate(catalog, manifest, receipt, LEGACY, "published", LATER)
        snapshot = copy.deepcopy(catalog)
        add_candidate(catalog, manifest, receipt, LEGACY, "published", NOW)
        self.assertEqual(snapshot, catalog)
        self.assertTrue(catalog["stable"])
        self.assertEqual(NOW, catalog["versions"][receipt["version"]]["creationDate"])
        with self.assertRaisesRegex(ValueError, "cannot return"):
            add_candidate(catalog, manifest, receipt, LEGACY, "testing", NOW)

    def test_existing_digest_and_revocation_are_immutable(self):
        catalog = versioned_catalog()
        manifest, receipt = candidate(digit="b")
        with self.assertRaisesRegex(ValueError, "immutable"):
            add_candidate(catalog, manifest, receipt, LEGACY, "published", NOW)
        catalog["versions"][receipt["version"]]["publishState"] = "revoked"
        manifest, receipt = candidate()
        with self.assertRaisesRegex(ValueError, "immutable"):
            add_candidate(catalog, manifest, receipt, LEGACY, "published", NOW)

    def test_promoting_imported_entry_preserves_original_icon(self):
        catalog = versioned_catalog(state="testing")
        manifest, receipt = candidate()
        add_candidate(catalog, manifest, receipt, MAIN, "published", LATER, (LEGACY,))
        entry = catalog["versions"][receipt["version"]]
        self.assertEqual(LEGACY + "/icons/0.8.0-23.png", entry["manifest"]["iconUrl"])
        self.assertEqual("published", entry["publishState"])

    def test_candidate_metadata_and_https_are_required(self):
        manifest, receipt = candidate()
        for base in ("http://example.test", "https://user@example.test", "https://example.test/?x=y"):
            with self.subTest(base=base), self.assertRaises(ValueError):
                add_candidate(empty(), manifest, receipt, base, "testing", NOW)
        for invalid in ({**manifest, "id": "other"}, {**manifest, "version": "0.8.0-24"}):
            with self.subTest(manifest=invalid), self.assertRaises(ValueError):
                add_candidate(empty(), invalid, receipt, LEGACY, "testing", NOW)


class CatalogMirrorTests(unittest.TestCase):
    def test_preserves_historical_entries_and_copies_missing_ones(self):
        legacy = versioned_catalog(version="0.8.0-20")
        extra = versioned_catalog(version="0.8.0-21")
        legacy["versions"].update(extra["versions"])
        main = versioned_catalog(version="0.8.0-20")
        original = copy.deepcopy(main["versions"]["0.8.0-20"])
        mirror_legacy(main, legacy, MAIN, LEGACY, "0.8.0-23")
        self.assertEqual(original, main["versions"]["0.8.0-20"])
        self.assertEqual(legacy["versions"]["0.8.0-21"], main["versions"]["0.8.0-21"])

    def test_advances_state_without_changing_the_main_icon(self):
        legacy = versioned_catalog()
        main = versioned_catalog(base=MAIN, state="testing")
        original_creation = main["versions"]["0.8.0-23"]["creationDate"]
        mirror_legacy(main, legacy, MAIN, LEGACY, "0.8.0-24")
        entry = main["versions"]["0.8.0-23"]
        self.assertEqual("published", entry["publishState"])
        self.assertEqual(MAIN + "/icons/0.8.0-23.png", entry["manifest"]["iconUrl"])
        self.assertEqual(original_creation, entry["creationDate"])
        self.assertEqual(LATER, entry["ts"])
        legacy["versions"]["0.8.0-23"]["publishState"] = "revoked"
        mirror_legacy(main, legacy, MAIN, LEGACY, "0.8.0-24")
        self.assertEqual("revoked", entry["publishState"])

    def test_rejects_digest_changes_state_reversal_and_unknown_versions(self):
        legacy = versioned_catalog()
        main = copy.deepcopy(legacy)
        main["versions"]["0.8.0-23"]["manifest"]["dockerImage"] += "different"
        with self.assertRaisesRegex(ValueError, "immutable"):
            mirror_legacy(main, legacy, MAIN, LEGACY, "0.8.0-24")
        main = versioned_catalog()
        legacy["versions"]["0.8.0-23"]["publishState"] = "testing"
        with self.assertRaisesRegex(ValueError, "reverse"):
            mirror_legacy(main, legacy, MAIN, LEGACY, "0.8.0-24")
        with self.assertRaisesRegex(ValueError, "missing"):
            mirror_legacy(main, empty(), MAIN, LEGACY, "0.8.0-24")

    def test_rejects_different_artwork_outside_the_two_locations(self):
        legacy = versioned_catalog()
        main = versioned_catalog(base=MAIN)
        entry = main["versions"]["0.8.0-23"]["manifest"]
        entry["iconUrl"] = "https://other.test/0.8.0-23.png"
        entry["mediaLinks"] = [entry["iconUrl"]]
        with self.assertRaisesRegex(ValueError, "artwork"):
            mirror_legacy(main, legacy, MAIN, LEGACY, "0.8.0-24")

    def test_cli_catches_up_and_adds_new_main_candidate(self):
        previous = versioned_catalog(version="0.8.0-20")
        legacy = copy.deepcopy(previous)
        manifest, receipt = candidate()
        add_candidate(legacy, manifest, receipt, LEGACY, "testing", NOW)
        add_candidate(legacy, manifest, receipt, LEGACY, "published", LATER)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            main_path = directory / "main.json"
            legacy_path = directory / "legacy.json"
            bundle = directory / "candidate"
            bundle.mkdir()
            main_path.write_text(json.dumps(previous))
            legacy_path.write_text(json.dumps(legacy))
            (bundle / "CloudronManifest.json").write_text(json.dumps(manifest))
            (bundle / "receipt.json").write_text(json.dumps(receipt))
            command = [sys.executable, str(ROOT / "scripts/catalog.py"), str(main_path), str(bundle),
                       "--base-url", MAIN, "--mirror-legacy", str(legacy_path),
                       "--legacy-base-url", LEGACY, "--state", "published"]
            subprocess.run(command, check=True, capture_output=True, text=True)
            result = json.loads(main_path.read_text())
            self.assertEqual(previous["versions"]["0.8.0-20"], result["versions"]["0.8.0-20"])
            entry = result["versions"]["0.8.0-23"]
            self.assertEqual("published", entry["publishState"])
            self.assertEqual(receipt["image"], entry["manifest"]["dockerImage"])
            self.assertEqual(MAIN + "/icons/0.8.0-23.png", entry["manifest"]["iconUrl"])
            subprocess.run(command, check=True, capture_output=True, text=True)
            self.assertEqual(result, json.loads(main_path.read_text()))
            legacy["versions"]["0.8.0-23"]["manifest"]["dockerImage"] += "bad"
            legacy_path.write_text(json.dumps(legacy))
            completed = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(0, completed.returncode)
            self.assertEqual(result, json.loads(main_path.read_text()))


if __name__ == "__main__":
    unittest.main()
