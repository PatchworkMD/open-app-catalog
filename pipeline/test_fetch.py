import hashlib
import io
import subprocess
import importlib.util
import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch


MODULE_PATH = Path(__file__).with_name("fetch.py")
SPEC = importlib.util.spec_from_file_location("fetch", MODULE_PATH)
fetch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fetch)


class BuildTest(unittest.TestCase):
    def test_refresh_uploads_curated_images_and_keeps_app_assets_resolvable(self):
        image_bodies = {
            "https://is1-ssl.mzstatic.com/image/thumb/reviewed/320x480bb.png": b"fresh reviewed image",
            "https://is1-ssl.mzstatic.com/image/thumb/new/320x480bb.png": b"fresh chart image",
        }
        asset_ids = [hashlib.sha256(body).hexdigest() for body in image_bodies.values()]
        retained_id = hashlib.sha256(b"retained reviewed image").hexdigest()
        source_url = "https://apps.apple.com/us/app/catalog-fixture/id12345"
        chart = json.dumps({"feed": {"entry": [{"id": {"attributes": {"im:id": "12345"}}}]}}).encode()
        responses = {
            f"https://itunes.apple.com/{fetch.STORE}/rss/topfreeapplications/"
            f"limit={fetch.CHART_LIMIT}/genre={genre_id}/json": chart
            for genre_id in fetch.GENRES
        }
        responses[f"https://itunes.apple.com/lookup?id=12345&country={fetch.STORE}"] = json.dumps({
            "results": [{"trackId": 12345, "trackName": "Catalog fixture",
                         "trackViewUrl": source_url, "screenshotUrls": list(image_bodies)}],
        }).encode()
        responses.update(image_bodies)
        objects = {}

        def put_object(command, **kwargs):
            path = Path(command[command.index("--file") + 1])
            key = command[command.index("put") + 1].split("/", 1)[1]
            objects[key] = path.read_bytes()
            return subprocess.CompletedProcess(command, 0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data.json").write_text(json.dumps({"apps": [], "screens": []}))
            (root / "curation.json").write_text(json.dumps({"screens": [
                {"id": asset_ids[0], "path": f"assets/{asset_ids[0]}.png",
                 "sourceUrl": source_url, "curatedOnly": True},
                {"id": retained_id, "path": f"assets/{retained_id}.png", "sourceUrl": source_url},
            ]}))
            with patch.object(fetch, "SITE_DIR", root), patch.object(fetch, "ASSETS_DIR", root / "assets"), \
                 patch.object(fetch.urllib.request, "urlopen",
                              side_effect=lambda request, timeout: io.BytesIO(responses[request.full_url])), \
                 patch.object(fetch.time, "sleep"), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run", side_effect=put_object):
                fetch.main()

            data = json.loads((root / "data.json").read_text())
            curated = {screen["id"]: screen for screen in json.loads((root / "curation.json").read_text())["screens"]}
            merged = dict(curated)
            merged.update({screen["id"]: screen for screen in data["screens"]})
            self.assertEqual(data["apps"][0]["assetIds"], asset_ids)
            for asset_id, body in zip(asset_ids, image_bodies.values()):
                with self.subTest(asset=asset_id):
                    self.assertEqual(objects[merged[asset_id]["path"]], body)
            self.assertTrue(curated[asset_ids[0]]["curatedOnly"])
            self.assertTrue(curated[retained_id]["curatedOnly"])

    def test_screenshot_keeps_stable_id_and_adds_full_resolution_source(self):
        saved = {"id": "stable", "path": "assets/stable.jpg"}
        with patch.object(fetch, "save_image", return_value=saved.copy()):
            result = fetch.save_screenshot("https://is1-ssl.mzstatic.com/image/thumb/Purple/a.png/320x480bb.jpg")
        self.assertEqual(result["id"], "stable")
        self.assertTrue(result["fullSizeUrl"].endswith("/a.png/1290x2796bb.png"))
        with patch.object(fetch, "save_image", return_value=saved.copy()):
            self.assertNotIn("fullSizeUrl", fetch.save_screenshot("https://example.com/image.jpg"))

    def test_overlapping_feeds_keep_original_category_rank(self):
        feeds = {"one": ["a", "b"], "two": ["b", "c", "d"]}
        details = {
            app_id: {"trackId": app_id, "trackName": app_id}
            for app_id in ("a", "b", "c", "d")
        }

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(fetch, "GENRES", {"one": ("One", 1), "two": ("Two", 1)}), \
                 patch.object(fetch, "ASSETS_DIR", Path(tmp)), \
                 patch.object(fetch, "fetch_chart_ids", side_effect=lambda genre: feeds[genre]), \
                 patch.object(fetch, "lookup_apps", side_effect=lambda ids: [details[i] for i in ids]), \
                 patch.object(fetch, "save_screenshot", return_value=None), \
                 patch.object(fetch, "save_image", return_value=None), \
                 patch.object(fetch.time, "sleep"):
                result = fetch.build()

        self.assertEqual([(app["id"], app["chartRank"]) for app in result["apps"]],
                         [("a", 1), ("b", 2), ("c", 2), ("d", 3)])
        overlapping = next(app for app in result["apps"] if app["id"] == "b")
        self.assertEqual(overlapping["categories"], ["One", "Two"])
        self.assertEqual(overlapping["chartRanks"], {"One": 2, "Two": 1})
        self.assertEqual([item["catalogApps"] for item in result["coverage"]["categoryCoverage"]], [2, 3])
        self.assertEqual(result["coverage"]["rankBasis"], "original-category-feed")
        self.assertEqual(result["coverage"]["chartStore"], "us")
        self.assertEqual(result["coverage"]["chartType"], "topfreeapplications")

    def test_overlapping_full_charts_retain_one_hundred_apps_per_category(self):
        feeds = {"one": [str(i) for i in range(100)], "two": [str(i) for i in range(99, 199)]}
        details = {app_id: {"trackId": app_id, "trackName": app_id}
                   for app_id in {app_id for ids in feeds.values() for app_id in ids}}

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(fetch, "GENRES", {"one": ("One", 1), "two": ("Two", 1)}), \
             patch.object(fetch, "ASSETS_DIR", Path(tmp)), \
             patch.object(fetch, "fetch_chart_ids", side_effect=lambda genre: feeds[genre]), \
             patch.object(fetch, "lookup_apps", side_effect=lambda ids: [details[i] for i in ids]), \
             patch.object(fetch, "save_screenshot", return_value=None), \
             patch.object(fetch, "save_image", return_value=None), \
             patch.object(fetch.time, "sleep"):
            result = fetch.build()

        self.assertEqual(len(result["apps"]), 199)
        self.assertEqual([item["catalogApps"] for item in result["coverage"]["categoryCoverage"]], [100, 100])
        shared = next(app for app in result["apps"] if app["id"] == "99")
        self.assertEqual(shared["chartRanks"], {"One": 100, "Two": 1})

    def test_malformed_chart_feed_aborts_before_any_lookup(self):
        for payload in ({}, {"feed": []}, {"feed": {"entry": "x"}}, ["feed"]):
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp, \
                 patch.object(fetch, "GENRES", {"one": ("One", 1)}), \
                 patch.object(fetch, "ASSETS_DIR", Path(tmp)), \
                 patch.object(fetch, "http_json", return_value=payload), \
                 patch.object(fetch, "lookup_apps") as lookup:
                with self.assertRaises(fetch.AppleFeedError):
                    fetch.build()
                lookup.assert_not_called()

    def test_chart_entries_without_a_numeric_id_are_skipped(self):
        entry = lambda app_id: {"id": {"attributes": {"im:id": app_id}}}
        payload = {"feed": {"entry": [entry("123"), entry(456), entry("abc"), {"id": "x"}, None, entry("789")]}}
        self.assertEqual(fetch.read_chart_ids(payload), ["123", "789"])
        self.assertEqual(fetch.read_chart_ids({"feed": {"entry": entry("1")}}), ["1"])
        self.assertEqual(fetch.read_chart_ids({"feed": {}}), [])

    def test_lookup_results_keep_only_typed_fields_the_catalog_uses(self):
        payload = {"results": [
            {"trackId": 12, "trackName": "Kept", "screenshotUrls": ["https://a/1.png", "http://a/2.png", 3],
             "trackViewUrl": "javascript:x", "averageUserRating": "4.5", "userRatingCount": True},
            {"trackId": "x12", "trackName": "Bad id"},
            {"trackId": 13, "trackName": ["Bad name"]},
            None,
        ]}
        self.assertEqual(fetch.read_lookup_results(payload), [{
            "trackId": "12", "trackName": "Kept", "trackViewUrl": None, "screenshotUrls": ["https://a/1.png"],
            "artworkUrl512": None, "artworkUrl100": None, "artworkUrl60": None,
            "averageUserRating": None, "userRatingCount": None,
        }])
        for payload in ({}, {"results": {}}, None):
            with self.subTest(payload=payload), self.assertRaises(fetch.AppleFeedError):
                fetch.read_lookup_results(payload)

    def test_empty_category_aborts_refresh(self):
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(fetch, "GENRES", {"one": ("One", 1)}), \
             patch.object(fetch, "ASSETS_DIR", Path(tmp)), \
             patch.object(fetch, "fetch_chart_ids", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "Empty chart"):
                fetch.build()

    def test_empty_later_chart_preserves_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "data.json"
            previous = '{"prior": "snapshot"}\n'
            out.write_text(previous)
            feeds = iter([["first-app"], []])
            details = [{"trackId": "first-app", "trackName": "First app"}]
            with patch.object(fetch, "SITE_DIR", root), \
                 patch.object(fetch, "ASSETS_DIR", root / "assets"), \
                 patch.object(fetch, "GENRES", {"one": ("One", 1), "two": ("Two", 1)}), \
                 patch.object(fetch, "fetch_chart_ids", side_effect=lambda _genre: next(feeds)), \
                 patch.object(fetch, "lookup_apps", return_value=details), \
                 patch.object(fetch, "save_screenshot", return_value={"id": "screen", "path": "assets/screen.png"}), \
                 patch.object(fetch, "save_image", return_value={"path": "assets/icon.png"}), \
                 patch.object(fetch.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "Empty chart for Two"):
                    fetch.main()

            self.assertEqual(out.read_text(), previous)
            self.assertFalse(out.with_suffix(".json.tmp").exists())

    def test_refresh_keeps_all_ten_listing_screens(self):
        details = [{"trackId": "a", "trackName": "App", "screenshotUrls": [str(i) for i in range(10)]}]

        def saved_screenshot(url):
            return {
                "id": url,
                "path": f"assets/{url}.png",
                "fullSizeUrl": f"https://is1-ssl.mzstatic.com/image/thumb/Purple/{url}.png/1290x2796bb.png",
            }

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(fetch, "GENRES", {"one": ("One", 1)}), \
             patch.object(fetch, "ASSETS_DIR", Path(tmp)), \
             patch.object(fetch, "fetch_chart_ids", return_value=["a"]), \
             patch.object(fetch, "lookup_apps", return_value=details), \
             patch.object(fetch, "save_screenshot", side_effect=saved_screenshot), \
             patch.object(fetch.time, "sleep"):
            result = fetch.build()
        self.assertEqual(len(result['apps'][0]['assetIds']), 10)
        self.assertTrue(all(s['fullSizeUrl'].endswith('/1290x2796bb.png') for s in result['screens']))
        self.assertEqual(result['coverage']['categoryCoverage'][0]['chartEntries'], 1)
        self.assertEqual(result['coverage']['chartLimit'], 100)

    def test_refresh_uploads_only_media_not_in_the_published_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ['old.png','new.png']:
                (root / name).write_bytes(b'image')
            data = {'apps': [], 'screens': [{'path':'assets/old.png'}, {'path':'assets/new.png'}]}
            previous = {'apps': [], 'screens': [{'path':'assets/old.png'}]}
            with patch.object(fetch, 'ASSETS_DIR', root), \
                 patch.dict(fetch.os.environ, {'CATALOG_R2_UPLOAD':'1'}), \
                 patch.object(fetch.subprocess, 'run') as run:
                run.return_value.returncode = 0
                fetch.upload_new_assets(data, previous)
            self.assertEqual(run.call_count, 1)
            self.assertIn('open-app-catalog-assets/assets/new.png', run.call_args.args[0])

    def test_partial_lookup_keeps_earlier_category_membership_and_coverage(self):
        feeds = iter([["a", "shared"], ["shared", "b"]])
        lookups = iter([
            [{"trackId": "a", "trackName": "A"}],
            [{"trackId": "shared", "trackName": "Shared"},
             {"trackId": "b", "trackName": "B"}],
        ])
        with patch.object(fetch, "GENRES", {"one": ("One", 1), "two": ("Two", 1)}), \
             patch.object(fetch, "fetch_chart_ids", side_effect=lambda _genre: next(feeds)), \
             patch.object(fetch, "lookup_apps", side_effect=lambda _ids: next(lookups)), \
             patch.object(fetch, "save_image", return_value=None), \
             patch.object(fetch.time, "sleep"):
            result = fetch.build()

        shared = next(app for app in result["apps"] if app["id"] == "shared")
        self.assertEqual(shared["categories"], ["One", "Two"])
        self.assertEqual(shared["chartRanks"], {"One": 2, "Two": 1})
        self.assertEqual([row["catalogApps"] for row in result["coverage"]["categoryCoverage"]], [2, 2])

    def test_non_finite_metadata_never_reaches_publication(self):
        for value in (float("inf"), float("nan")):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                out = root / "data.json"
                out.write_text('{"old": true}')
                snapshot = {"apps": [{"id": "a", "rating": value}], "screens": [{"path": "assets/a.jpg"}]}
                with patch.object(fetch, "SITE_DIR", root), \
                     patch.object(fetch, "build", return_value=snapshot), \
                     patch.object(fetch, "upload_new_assets") as upload:
                    with self.assertRaises(ValueError):
                        fetch.main()
                    upload.assert_not_called()
                self.assertEqual(json.loads(out.read_text()), {"old": True})

    def test_lookup_ratings_are_finite_and_on_the_five_point_scale(self):
        base = {"trackId": 1, "trackName": "App"}
        for raw, kept in ((4.5, 4.5), (0, 0), (5, 5), (float("inf"), None), (float("nan"), None), (7, None), (-1, None), (True, None)):
            with self.subTest(raw=raw):
                self.assertEqual(fetch.read_lookup_result({**base, "averageUserRating": raw})["averageUserRating"], kept)
        self.assertIsNone(fetch.read_lookup_result({**base, "userRatingCount": -3})["userRatingCount"])
        overflow = json.loads('{"results": [{"trackId": 1, "trackName": "App", "averageUserRating": 1e999}]}')
        self.assertIsNone(fetch.read_lookup_results(overflow)[0]["averageUserRating"])
        huge = json.loads('{"results": [{"trackId": 1, "trackName": "App", "averageUserRating": 1' + '0' * 400 + '}]}')
        self.assertIsNone(fetch.read_lookup_results(huge)[0]["averageUserRating"])

    def test_upload_error_does_not_replace_dataset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "data.json"
            out.write_text('{"old": true}')
            with patch.object(fetch, "SITE_DIR", root), \
                 patch.object(fetch, "build", return_value={"apps": [{"id": "a"}], "screens": [{"path": "assets/a.jpg"}]}), \
                 patch.object(fetch, "upload_new_assets", side_effect=RuntimeError("upload failed")):
                with self.assertRaises(RuntimeError):
                    fetch.main()
            self.assertEqual(json.loads(out.read_text()), {"old": True})

    def test_missing_referenced_asset_fails_before_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = {"apps": [], "screens": [{"path": "assets/missing.jpg"}]}
            with patch.object(fetch, "ASSETS_DIR", Path(tmp)), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run") as run:
                with self.assertRaises(RuntimeError):
                    fetch.upload_new_assets(data)
            run.assert_not_called()

    def test_empty_snapshot_preserves_prior_dataset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "data.json"
            out.write_text('{"old": true}')
            with patch.object(fetch, "SITE_DIR", root), \
                 patch.object(fetch, "build", return_value={"apps": [], "screens": []}):
                with self.assertRaises(RuntimeError):
                    fetch.main()
            self.assertEqual(json.loads(out.read_text()), {"old": True})

    def test_uploads_all_present_referenced_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("screen.jpg", "icon.jpg"):
                (root / name).write_bytes(b"asset")
            data = {
                "apps": [{"iconPath": "assets/icon.jpg"}],
                "screens": [{"path": "assets/screen.jpg"}],
            }
            calls = []

            def run(command, **kwargs):
                calls.append(command[command.index("put") + 1])
                return type("Result", (), {"returncode": 0})()

            with patch.object(fetch, "ASSETS_DIR", root), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run", side_effect=run):
                fetch.upload_new_assets(data)
            self.assertEqual(set(calls), {"open-app-catalog-assets/assets/icon.jpg",
                                          "open-app-catalog-assets/assets/screen.jpg"})

    def test_upload_retries_transient_failure_and_succeeds_on_second_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            (assets / "screen.png").write_bytes(b"asset")
            data = {"apps": [], "screens": [{"path": "assets/screen.png"}]}
            attempts = []

            def run(command, **kwargs):
                attempts.append(command)
                failed = len(attempts) == 1
                return subprocess.CompletedProcess(
                    command, 1 if failed else 0, "", "HTTP 503 transient" if failed else ""
                )

            delays = []
            with patch.object(fetch, "ROOT", root), \
                 patch.object(fetch, "ASSETS_DIR", assets), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run", side_effect=run):
                fetch.upload_new_assets(data, sleep=delays.append)
            self.assertEqual(len(attempts), 2)
            self.assertEqual(delays, [1])

    def test_permanent_upload_failure_reports_sanitized_stderr_after_three_attempts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            (assets / "screen.png").write_bytes(b"asset")
            data = {"apps": [], "screens": [{"path": "assets/screen.png"}]}
            secret = "cf_supersecrettoken0123456789abcdef"
            stderr = (
                "Authorization: Bearer bearer-secret-abc\n"
                f"CLOUDFLARE_API_TOKEN={secret}\n"
                + "diagnostic detail " * 80
            )
            sanitized = fetch.sanitize_upload_stderr(stderr)
            self.assertIn("[REDACTED]", sanitized)
            self.assertNotIn(secret, sanitized)
            self.assertNotIn("bearer-secret-abc", sanitized)
            self.assertLessEqual(len(sanitized), fetch.R2_UPLOAD_STDERR_LIMIT)
            attempts = []

            def run(command, **kwargs):
                attempts.append(command)
                return subprocess.CompletedProcess(command, 42, "", stderr)

            delays = []
            with patch.object(fetch, "ROOT", root), \
                 patch.object(fetch, "ASSETS_DIR", assets), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run", side_effect=run):
                with self.assertRaises(RuntimeError) as caught:
                    fetch.upload_new_assets(data, sleep=delays.append)
            message = str(caught.exception)
            self.assertEqual(len(attempts), 3)
            self.assertEqual(delays, [1, 2])
            self.assertIn("returncode=42", message)
            self.assertIn("diagnostic detail", message)
            self.assertIn("[REDACTED]", message)
            self.assertNotIn(secret, message)
            self.assertNotIn("bearer-secret-abc", message)
            self.assertLessEqual(len(message), 320)

    def test_upload_prefers_local_wrangler_binary_when_present(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            (assets / "screen.png").write_bytes(b"asset")
            binary = root / "node_modules" / ".bin" / "wrangler"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n")
            data = {"apps": [], "screens": [{"path": "assets/screen.png"}]}
            calls = []

            def run(command, **kwargs):
                calls.append((command, kwargs))
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(fetch, "ROOT", root), \
                 patch.object(fetch, "ASSETS_DIR", assets), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run", side_effect=run):
                fetch.upload_new_assets(data)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0][0], str(binary))
            self.assertEqual(calls[0][0][1:5], [
                "r2", "object", "put", "open-app-catalog-assets/assets/screen.png"
            ])
            self.assertEqual(calls[0][1]["cwd"], root)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = root / "assets"
            assets.mkdir()
            (assets / "screen.png").write_bytes(b"asset")
            data = {"apps": [], "screens": [{"path": "assets/screen.png"}]}
            calls = []

            def run(command, **kwargs):
                calls.append(command)
                return subprocess.CompletedProcess(command, 0, "", "")

            with patch.object(fetch, "ROOT", root), \
                 patch.object(fetch, "ASSETS_DIR", assets), \
                 patch.dict(fetch.os.environ, {"CATALOG_R2_UPLOAD": "1"}), \
                 patch.object(fetch.subprocess, "run", side_effect=run):
                fetch.upload_new_assets(data)
            self.assertEqual(calls[0][:2], ["npx", "wrangler"])


if __name__ == "__main__":
    unittest.main()
