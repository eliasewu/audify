#!/usr/bin/env python3
"""Export all activity data from Audify SQLite DBs to CSV."""
import csv
import sqlite3
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent
DATA_DIR = REPO_ROOT / "data"
OUTPUT_DIR = REPO_ROOT / "reports"
OUTPUT_DIR.mkdir(exist_ok=True)

PLATFORMS = {
    "facebook": DATA_DIR / "facebook" / "activity.db",
    "x": DATA_DIR / "x" / "activity.db",
    "linkedin": DATA_DIR / "linkedin" / "activity.db",
}

# Columns to export (consistent order across all platforms)
COLUMNS = [
    "id", "platform", "source", "activity_type", "title", "body",
    "actor", "target", "url", "created_at", "updated_at",
]

all_rows = []

for platform_name, db_path in PLATFORMS.items():
    if not db_path.exists():
        print(f"[SKIP] {platform_name}: no database at {db_path}")
        continue

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    # Get all columns that exist in this DB's activities table
    cursor = conn.execute("PRAGMA table_info(activities)")
    db_columns = {row["name"] for row in cursor.fetchall()}

    rows = conn.execute(
        "SELECT * FROM activities ORDER BY created_at DESC"
    ).fetchall()

    for row in rows:
        d = dict(row)
        d["platform"] = platform_name
        all_rows.append(d)

    conn.close()
    print(f"[OK]  {platform_name}: {len(rows)} activities")

# ── Write per-platform CSVs ──────────────────────────────────────────
for platform_name in PLATFORMS:
    platform_rows = [r for r in all_rows if r["platform"] == platform_name]
    if not platform_rows:
        continue

    csv_path = OUTPUT_DIR / f"activities_{platform_name}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(platform_rows)
    print(f"[CSV] {csv_path} ({len(platform_rows)} rows)")

# ── Write combined CSV ───────────────────────────────────────────────
csv_path = OUTPUT_DIR / "activities_all.csv"
with open(csv_path, "w", newline="", encoding="utf-8") as f:
    writer = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(all_rows)
print(f"[CSV] {csv_path} ({len(all_rows)} rows)")

print(f"\nDone! {len(all_rows)} total activities exported to {OUTPUT_DIR}/")
