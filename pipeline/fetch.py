#!/usr/bin/env python3
"""Build data/apps.json from Apple's public App Store APIs only.

Sources (all free, public, no auth, no scraping of any third-party
compiled dataset):
  - RSS top-charts feed: https://itunes.apple.com/{cc}/rss/topfreeapplications/...
  - Lookup API: https://itunes.apple.com/lookup?id=...
  - Per-app screenshotUrls returned by the Lookup API (each developer's own
    public App Store listing images, served by Apple).

Revenue is never scraped; it is a transparent, documented estimate derived
from chart rank + category, so it is always labeled "estimated".
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from snapshot import rating

ROOT = Path(__file__).resolve().parents[1]
SITE_DIR = ROOT / "site"
ASSETS_DIR = SITE_DIR / "assets"
STORE = "us"
CHART_LIMIT = 100
SCREENSHOTS_PER_APP = 10
USER_AGENT = "open-app-catalog/0.1 (+https://github.com/PatchworkMD/open-app-catalog)"
# Media is served from R2 by the Worker, not shipped with the deploy; the local
# copy under site/assets stays for offline development.
R2_BUCKET = os.environ.get("CATALOG_R2_BUCKET", "open-app-catalog-assets")
R2_UPLOAD_ATTEMPTS = 3
R2_UPLOAD_STDERR_LIMIT = 240
NEW_ASSETS: list[str] = []

# genre id -> (label, rough monthly-ARPU-per-rank-1 estimate in USD, used only
# as a documented, adjustable heuristic; see README "Revenue estimate" section)
GENRES = {
    "6005": ("Social Networking", 900000),
    "6012": ("Lifestyle", 400000),
    "6013": ("Health & Fitness", 500000),
    "6017": ("Education", 350000),
    "6007": ("Productivity", 450000),
    "6008": ("Photo & Video", 400000),
    "6016": ("Entertainment", 350000),
    "6002": ("Utilities", 300000),
}


def http_json(url: str, retries: int = 3) -> object:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


def http_bytes(url: str, retries: int = 3) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read()
        except (urllib.error.URLError, TimeoutError):
            if attempt == retries - 1:
                raise
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("unreachable")


class AppleFeedError(RuntimeError):
    """An Apple response did not have the shape the catalog relies on."""


def _https(value: object) -> str | None:
    return value if isinstance(value, str) and value.startswith("https://") else None


def read_chart_ids(payload: object) -> list[str]:
    """Numeric app ids from an RSS top-chart response. Entries without one are skipped."""
    feed = payload.get("feed") if isinstance(payload, dict) else None
    if not isinstance(feed, dict):
        raise AppleFeedError("Chart response has no feed object")
    entries = feed.get("entry", [])
    entries = [entries] if isinstance(entries, dict) else entries
    if not isinstance(entries, list):
        raise AppleFeedError("Chart feed entries are not a list")
    ids = []
    for entry in entries:
        app_id = entry.get("id", {}).get("attributes", {}).get("im:id") if isinstance(entry, dict) and isinstance(entry.get("id"), dict) and isinstance(entry["id"].get("attributes"), dict) else None
        if isinstance(app_id, str) and app_id.isdecimal():
            ids.append(app_id)
    return ids


def read_lookup_result(result: object) -> dict | None:
    """The Lookup API fields the catalog uses, typed; None when the listing has no id or name."""
    if not isinstance(result, dict):
        return None
    track_id = result.get("trackId")
    track_id = str(track_id) if isinstance(track_id, int) and not isinstance(track_id, bool) else track_id
    name = result.get("trackName")
    if not isinstance(track_id, str) or not track_id.isdecimal() or not isinstance(name, str) or not name.strip():
        return None
    count = result.get("userRatingCount")
    screenshots = result.get("screenshotUrls")
    return {
        "trackId": track_id,
        "trackName": name,
        "trackViewUrl": _https(result.get("trackViewUrl")),
        "screenshotUrls": [url for url in screenshots if _https(url)] if isinstance(screenshots, list) else [],
        "artworkUrl512": _https(result.get("artworkUrl512")),
        "artworkUrl100": _https(result.get("artworkUrl100")),
        "artworkUrl60": _https(result.get("artworkUrl60")),
        "averageUserRating": rating(result.get("averageUserRating")),
        "userRatingCount": count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None,
    }


def read_lookup_results(payload: object) -> list[dict]:
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, list):
        raise AppleFeedError("Lookup response has no results list")
    return [app for app in map(read_lookup_result, results) if app]


def fetch_chart_ids(genre_id: str) -> list[str]:
    url = (
        f"https://itunes.apple.com/{STORE}/rss/topfreeapplications/"
        f"limit={CHART_LIMIT}/genre={genre_id}/json"
    )
    return read_chart_ids(http_json(url))


def lookup_apps(app_ids: list[str]) -> list[dict]:
    results = []
    for i in range(0, len(app_ids), 150):
        chunk = app_ids[i : i + 150]
        url = f"https://itunes.apple.com/lookup?id={','.join(chunk)}&country={STORE}"
        results.extend(read_lookup_results(http_json(url)))
        time.sleep(1)
    return results


def estimate_revenue(rank: int, genre_label: str) -> str:
    base = next((v for label, v in GENRES.values() if label == genre_label), 200000)
    # simple documented decay curve: rank 1 = base, halves every 5 ranks
    estimate = base / (2 ** ((rank - 1) / 5))
    if estimate >= 1000:
        return f"~${estimate / 1000:.0f}K/mo (estimated)"
    return f"~${estimate:.0f}/mo (estimated)"


def save_image(url: str) -> dict | None:
    try:
        raw = http_bytes(url)
    except Exception as exc:  # noqa: BLE001 - keep pipeline running on single failures
        print(f"  image failed: {url}: {exc}", file=sys.stderr)
        return None
    digest = hashlib.sha256(raw).hexdigest()
    ext = "jpg" if url.lower().endswith((".jpg", ".jpeg")) else "png"
    path = ASSETS_DIR / f"{digest}.{ext}"
    if not path.exists():
        path.write_bytes(raw)
        NEW_ASSETS.append(path.name)
    return {"id": digest, "kind": "image", "path": f"assets/{digest}.{ext}"}


def save_screenshot(url: str) -> dict | None:
    saved = save_image(url)
    if saved and re.match(r"^https://is[0-9]+-ssl\.mzstatic\.com/image/thumb/", url):
        full = re.sub(r"/[^/]+$", "/1290x2796bb.png", url)
        saved["fullSizeUrl"] = full
    return saved


def build() -> dict:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    apps: list[dict] = []
    screens: list[dict] = []
    apps_by_id: dict[str, dict] = {}
    chart_memberships: dict[str, dict[str, int]] = {}
    category_coverage: list[dict] = []

    for genre_id, (label, _arpu) in GENRES.items():
        print(f"charts: {label}")
        feed_ids = fetch_chart_ids(genre_id)[:CHART_LIMIT]
        if not feed_ids:
            raise RuntimeError(f"Empty chart for {label}; preserving previous catalog")
        coverage = {"id": genre_id, "name": label, "chartEntries": len(feed_ids), "catalogApps": 0, "target": CHART_LIMIT}
        category_coverage.append(coverage)
        rank_by_id: dict[str, int] = {}
        for rank, app_id in enumerate(feed_ids, start=1):
            rank_by_id.setdefault(app_id, rank)
        for app_id, rank in rank_by_id.items():
            chart_memberships.setdefault(app_id, {})[label] = rank
        chart_ids = [app_id for app_id in rank_by_id if app_id not in apps_by_id]
        details = lookup_apps(chart_ids) if chart_ids else []
        if chart_ids and not details:
            raise RuntimeError(f"No app metadata for {label}; preserving previous catalog")
        for d in details:
            app_id = d["trackId"]
            if app_id not in rank_by_id or app_id in apps_by_id:
                continue
            app_chart_ranks = chart_memberships[app_id]
            category = next(iter(app_chart_ranks))
            rank = app_chart_ranks[category]
            asset_ids = []
            for shot_url in (d.get("screenshotUrls") or [])[:SCREENSHOTS_PER_APP]:
                saved = save_screenshot(shot_url)
                if not saved:
                    continue
                asset_ids.append(saved["id"])
                screens.append(
                    {
                        "id": saved["id"],
                        "title": d["trackName"],
                        "category": category,
                        "kind": "image",
                        "path": saved["path"],
                        "fullSizeUrl": saved.get("fullSizeUrl"),
                        "sourceUrl": d.get("trackViewUrl"),
                    }
                )
            icon_url = d.get("artworkUrl512") or d.get("artworkUrl100") or d.get("artworkUrl60")
            saved_icon = save_image(icon_url) if icon_url else None
            app = {
                "id": app_id,
                "name": d["trackName"],
                "nameBasis": "App Store Lookup API",
                "url": d.get("trackViewUrl"),
                "category": category,
                "categories": list(app_chart_ranks),
                "chartRank": rank,
                "chartRanks": dict(app_chart_ranks),
                "rating": d.get("averageUserRating"),
                "ratingCount": d.get("userRatingCount"),
                "assetIds": asset_ids,
                "iconPath": saved_icon["path"] if saved_icon else None,
                "revenueLabel": estimate_revenue(rank, category),
            }
            apps.append(app)
            apps_by_id[app_id] = app
        for app_id, rank in rank_by_id.items():
            app = apps_by_id.get(app_id)
            if app:
                if label not in app["categories"]:
                    app["categories"].append(label)
                app["chartRanks"][label] = rank
        time.sleep(1)

    for category in category_coverage:
        label = category["name"]
        category["catalogApps"] = sum(label in app["categories"] for app in apps)

    coverage = {
        "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "Apple iTunes Search/RSS public APIs only",
        "apps": len(apps),
        "screens": len(screens),
        "rankBasis": "original-category-feed",
        "categoryCoverage": category_coverage,
        "chartLimit": CHART_LIMIT,
        "screenshotsPerApp": SCREENSHOTS_PER_APP,
        "chartStore": STORE,
        "chartType": "topfreeapplications",
        "note": "Revenue figures are heuristic estimates from public chart rank, "
        "not verified sales. See README for the formula.",
    }
    return {"apps": apps, "screens": screens, "flows": [], "elements": [], "coverage": coverage}


_SECRET_SUBSTITUTIONS = (
    (
        re.compile(r"(?i)([\"']?(?:authorization|proxy-authorization)[\"']?\s*[:=]\s*[\"']?)[^\r\n\"']+"),
        r"\1[REDACTED]",
    ),
    (
        re.compile(r"(?i)([\"']?(?:set-)?cookie[\"']?\s*[:=]\s*[\"']?)[^\r\n\"']+"),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1[REDACTED]"),
    (
        re.compile(
            r"(?i)([\"']?[a-z0-9_-]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|account[_-]?id|credential)[a-z0-9_-]*[\"']?\s*[:=]\s*[\"']?)"
            r"(?:(?:bearer|basic)\s+)?[^\s,;\"'}\]]+"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(?i)\b(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[REDACTED]@"),
    (
        re.compile(
            r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|cf[-_][A-Za-z0-9_-]{20,})\b"
        ),
        "[REDACTED]",
    ),
    (re.compile(r"\b[A-Za-z0-9_-]{32,}\b"), "[REDACTED]"),
)


def sanitize_upload_stderr(stderr: object, limit: int = R2_UPLOAD_STDERR_LIMIT) -> str:
    """Strip likely credentials from upload output and keep a bounded excerpt."""
    text = stderr if isinstance(stderr, str) else ""
    for pattern, replacement in _SECRET_SUBSTITUTIONS:
        text = pattern.sub(replacement, text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "(no stderr)"
    if len(text) > limit:
        text = text[: max(0, limit - 3)].rstrip() + "..."
    return text


def wrangler_command() -> list[str]:
    local = ROOT / "node_modules" / ".bin" / "wrangler"
    return [str(local)] if local.is_file() else ["npx", "wrangler"]


def upload_new_assets(
    data: dict,
    previous: dict | None = None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    if os.environ.get("CATALOG_R2_UPLOAD") != "1":
        return
    names = {Path(item["path"]).name for item in data["screens"]}
    names.update(Path(app["iconPath"]).name for app in data["apps"] if app.get("iconPath"))
    missing = sorted(name for name in names if not (ASSETS_DIR / name).is_file())
    if missing:
        raise RuntimeError(f"{len(missing)} referenced assets missing")
    published = previous or {}
    existing = {Path(item['path']).name for item in published.get('screens', []) if item.get('path')}
    existing.update(Path(app['iconPath']).name for app in published.get('apps', []) if app.get('iconPath'))
    names = sorted(names - existing)
    command = wrangler_command()
    wait = sleep if sleep is not None else time.sleep

    def upload(name: str) -> None:
        for attempt in range(R2_UPLOAD_ATTEMPTS):
            result = subprocess.run(
                [*command, "r2", "object", "put",
                 f"{R2_BUCKET}/assets/{name}", "--file", str(ASSETS_DIR / name), "--remote"],
                capture_output=True, text=True, cwd=ROOT,
            )
            if result.returncode == 0:
                return
            if attempt == R2_UPLOAD_ATTEMPTS - 1:
                stderr = sanitize_upload_stderr(getattr(result, "stderr", ""))
                raise RuntimeError(
                    f"asset upload failed for {name} after {R2_UPLOAD_ATTEMPTS} attempts "
                    f"(returncode={result.returncode}): {stderr}"
                )
            wait(2 ** attempt)

    print(f"uploading {len(names)} assets to r2://{R2_BUCKET}")
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(upload, names))


def reconcile_curated_screens(data: dict, curation: dict) -> dict:
    catalog_ids = {screen["id"] for screen in data.get("screens", []) if screen.get("id")}
    for screen in curation.get("screens", []):
        if screen.get("id") in catalog_ids:
            screen.pop("curatedOnly", None)
        else:
            screen["curatedOnly"] = True
    return curation


def preserve_curated_screens(data: dict, curation: dict) -> None:
    curated_ids = {screen.get("id") for screen in curation.get("screens", []) if screen.get("id")}
    if not curated_ids:
        return
    data["screens"] = [screen for screen in data.get("screens", []) if screen.get("id") not in curated_ids]
    if isinstance(data.get("coverage"), dict):
        data["coverage"]["screens"] = len(data["screens"])


def strict_json(value: object, **options) -> str:
    """Standard JSON only: NaN or Infinity raise ValueError instead of being written as non-JSON tokens."""
    return json.dumps(value, allow_nan=False, **options)


def main() -> None:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    data = build()
    if not data["apps"] or not data["screens"]:
        raise RuntimeError("catalog build returned an empty snapshot")
    strict_json(data)
    out = SITE_DIR / "data.json"
    curation_out = SITE_DIR / "curation.json"
    previous = json.loads(out.read_text()) if out.exists() else {}
    curation = json.loads(curation_out.read_text()) if curation_out.exists() else {}
    upload_new_assets(data, previous)
    preserve_curated_screens(data, curation)
    reconcile_curated_screens(data, curation)
    old_ids = {str(app['id']) for app in previous.get('apps', [])}
    new_ids = {str(app['id']) for app in data['apps']}
    data.setdefault('coverage', {})['changes'] = {
        'addedAppIds': sorted(new_ids - old_ids),
        'removedAppIds': sorted(old_ids - new_ids),
    }
    temp = out.with_suffix(".json.tmp")
    curation_temp = curation_out.with_suffix(".json.tmp")
    payload = strict_json(data, indent=2, sort_keys=True)
    curation_payload = strict_json(curation, indent=2)
    temp.write_text(payload)
    curation_temp.write_text(curation_payload)
    temp.replace(out)
    curation_temp.replace(curation_out)
    print(f"wrote {out} ({len(data['apps'])} apps, {len(data['screens'])} screens)")


def reconcile_current_snapshot() -> None:
    snapshot = json.loads((SITE_DIR / "data.json").read_text())
    curation_path = SITE_DIR / "curation.json"
    curation = json.loads(curation_path.read_text())
    reconcile_curated_screens(snapshot, curation)
    temp = curation_path.with_suffix(".json.tmp")
    temp.write_text(strict_json(curation, indent=2))
    temp.replace(curation_path)


if __name__ == "__main__":
    if "--reconcile-only" in sys.argv[1:]:
        reconcile_current_snapshot()
    else:
        main()
