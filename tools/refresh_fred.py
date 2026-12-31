#!/usr/bin/env python3
"""Standalone daily FRED refresher for SoMidTN Dashboard.

Refreshes every `kind: "fred"` dataset listed in `data/manifest.json` from the
official FRED API (`https://api.stlouisfed.org/fred/series/observations`)
without touching Claude-managed `kind: "file"` datasets.

Needs the FRED_API_KEY environment variable (a GitHub Actions secret). The key is
never printed, and it is stripped from any error text before that is logged or saved.
"""
import datetime
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")
API_URL = "https://api.stlouisfed.org/fred/series/observations"
API_KEY = os.environ.get("FRED_API_KEY", "").strip()

ATTEMPTS = 3
TIMEOUT_SECONDS = 20
MAX_CONSECUTIVE_FAILURES = 3  # stop early when FRED is down instead of waiting on every dataset

# Dataset-specific transforms matching tools/build_site.py
UNITS_BY_ID = {
    "cpi_yoy": "pc1",  # percent change from a year ago, calculated by FRED
}


class FredKeyError(RuntimeError):
    """FRED rejected the API key, so no other series can succeed either."""


def redact(text) -> str:
    text = str(text)
    return text.replace(API_KEY, "[key hidden]") if API_KEY else text


def fetch_fred_rows(series_id: str, limit: int, units: str | None = None) -> list[dict]:
    """Return the newest `limit` observations, newest first."""
    # A single headline value should be the latest published one, so look back past blanks.
    skip_blanks = limit == 1 and units == "pc1"
    params = {
        "series_id": series_id,
        "api_key": API_KEY,
        "file_type": "json",
        "sort_order": "desc",
        "limit": 13 if skip_blanks else limit,
    }
    if units:
        params["units"] = units
    req = urllib.request.Request(
        API_URL + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": "SoMidTN-Dashboard-Refresher/2.0"},
    )
    last_err = None
    for attempt in range(ATTEMPTS):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                observations = json.load(resp)["observations"]
            break
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("error_message", "")
            except Exception:
                detail = ""
            last_err = redact(f"HTTP {exc.code} {detail}".strip())
            if "api_key" in detail:
                raise FredKeyError(last_err) from None
            if exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"{series_id}: {last_err}") from None
        except Exception as exc:
            last_err = redact(f"{type(exc).__name__}: {exc}")
        if attempt < ATTEMPTS - 1:
            time.sleep(2 * (attempt + 1))
    else:
        raise RuntimeError(f"{series_id}: {last_err}")

    rows = [
        {"date": o["date"], "value": None if o["value"] in ("", ".") else float(o["value"])}
        for o in observations
    ]
    if skip_blanks:
        rows = [r for r in rows if r["value"] is not None] or rows
    return rows[:limit]


def main() -> int:
    if not API_KEY:
        print("::error::FRED_API_KEY is not set. Add it under Settings > Secrets and variables > Actions.")
        return 1

    with open(MANIFEST_PATH, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)

    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_count = 0
    kept = []
    failures_in_a_row = 0
    stopped = None

    for entry in manifest.get("datasets", []):
        if entry.get("kind") != "fred":
            continue
        ds_id = entry["id"]
        series_id = entry.get("series_id")
        if not series_id:
            continue
        target = os.path.join(DATA_DIR, f"{ds_id}.json")
        prev_rows = []
        if os.path.exists(target):
            with open(target, "r", encoding="utf-8") as fh:
                prev_rows = json.load(fh)
        limit = len(prev_rows) if prev_rows else 25
        units = UNITS_BY_ID.get(ds_id)
        try:
            rows = fetch_fred_rows(series_id, limit=limit, units=units)
            if not rows:
                raise RuntimeError(f"no observations returned for {series_id}")
            with open(target, "w", encoding="utf-8") as fh:
                json.dump(rows, fh, separators=(",", ":"))
            entry["fetched_at"] = now
            entry["updated_at"] = now
            entry["updated_by"] = "FRED daily GitHub Action"
            entry.pop("note", None)
            updated_count += 1
            failures_in_a_row = 0
        except FredKeyError as exc:
            stopped = f"FRED rejected the API key: {exc}"
            break
        except Exception as exc:
            message = redact(exc)
            print(f"FAILED {ds_id}: {message}", flush=True)
            kept.append(ds_id)
            entry["note"] = f"kept previous copy: {message[:120]}"
            failures_in_a_row += 1
            if failures_in_a_row >= MAX_CONSECUTIVE_FAILURES:
                stopped = f"stopped early after {failures_in_a_row} failures in a row; last: {message}"
                break
        time.sleep(0.6)  # stay under FRED's request limit

    if stopped:
        print(f"::error::{stopped}")
    if updated_count == 0:
        print("::error::0 FRED datasets refreshed. Existing data files were left as they were.")
        return 1

    manifest["fred_refreshed_at"] = now
    with open(MANIFEST_PATH, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1, ensure_ascii=False)

    print(f"Refreshed {updated_count} FRED datasets at {now}")
    if kept:
        print(f"::warning::Kept previous copies for {len(kept)}: " + ", ".join(kept))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
