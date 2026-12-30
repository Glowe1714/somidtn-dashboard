#!/usr/bin/env python3
"""Standalone daily FRED refresher for SoMidTN Dashboard.

Refreshes every `kind: "fred"` dataset listed in `data/manifest.json` directly
from FRED's public CSV endpoint (`https://fred.stlouisfed.org/graph/fredgraph.csv`)
without touching Claude-managed `kind: "file"` datasets.
"""
import csv
import datetime
import io
import json
import os
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")

# Dataset-specific transforms matching tools/build_site.py
UNITS_BY_ID = {
    "cpi_yoy": "pc1",
}


def fetch_fred_csv(series_id: str, timeout: int = 45) -> str:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    req = urllib.request.Request(url, headers={"User-Agent": "SoMidTN-Dashboard-Refresher/1.0"})
    last_err = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            if body.startswith("observation_date"):
                return body
            last_err = f"unexpected response header: {body[:60]!r}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"FRED download failed for {series_id}: {last_err}")


def parse_fred_rows(csv_text: str, limit: int, units: str | None = None) -> list[dict]:
    rows = []
    for row in list(csv.reader(io.StringIO(csv_text)))[1:]:
        if len(row) < 2:
            continue
        v = row[1].strip()
        rows.append({"date": row[0][:10], "value": None if v in ("", ".") else float(v)})

    if units == "pc1":
        by_date = {x["date"]: x["value"] for x in rows}
        out = []
        for x in rows:
            y, rest = int(x["date"][:4]), x["date"][5:]
            base = by_date.get(f"{y - 1}-{rest}")
            val = (
                None
                if x["value"] is None or not base
                else round((x["value"] / base - 1) * 100, 5)
            )
            out.append({"date": x["date"], "value": val})
        rows = [x for x in out if len(rows) > 12 and x["date"] >= rows[12]["date"]]
        # Drop trailing None observations when keeping only the latest headline point
        if limit == 1:
            non_null = [x for x in rows if x["value"] is not None]
            if non_null:
                rows = non_null

    if limit and limit > 0:
        rows = rows[-limit:]
    return list(reversed(rows))  # newest first, matching build_site.py


def main() -> int:
    with open(MANIFEST_PATH, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)

    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    updated_count = 0
    kept = []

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
            csv_text = fetch_fred_csv(series_id)
            rows = parse_fred_rows(csv_text, limit=limit, units=units)
            if not rows:
                raise RuntimeError(f"no observations returned for {series_id}")
            with open(target, "w", encoding="utf-8") as fh:
                json.dump(rows, fh, separators=(",", ":"))
            entry["fetched_at"] = now
            entry["updated_at"] = now
            entry["updated_by"] = "FRED daily GitHub Action"
            entry.pop("note", None)
            updated_count += 1
        except Exception as exc:
            kept.append(f"{ds_id} ({exc})")
            entry["note"] = f"kept previous copy: {str(exc)[:120]}"
        time.sleep(0.25)

    if updated_count == 0:
        print("ERROR: 0 FRED datasets refreshed.", file=sys.stderr)
        return 1

    manifest["fred_refreshed_at"] = now
    with open(MANIFEST_PATH, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=1, ensure_ascii=False)

    print(f"Refreshed {updated_count} FRED datasets at {now}")
    if kept:
        print("Kept previous copies for: " + "; ".join(kept))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
