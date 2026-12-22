"""
Safe, non-destructive property location migration & audit script.

Usage:
  python migrate_property_locations.py            # Dry-run report only (default)
  python migrate_property_locations.py --apply    # Backup JSON + apply safe updates
"""
import argparse
import json
import os
import sys
from datetime import datetime

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from database import SessionLocal, engine  # noqa: E402
from models import Property  # noqa: E402
import app as backend_app  # noqa: E402

INDIA_STATES = {
    "andhra pradesh", "arunachal pradesh", "assam", "bihar", "chhattisgarh",
    "goa", "gujarat", "haryana", "himachal pradesh", "jharkhand",
    "karnataka", "kerala", "madhya pradesh", "maharashtra", "manipur",
    "meghalaya", "mizoram", "nagaland", "odisha", "punjab", "rajasthan",
    "sikkim", "tamil nadu", "telangana", "tripura", "uttar pradesh",
    "uttarakhand", "west bengal", "andaman and nicobar islands", "chandigarh",
    "dadra and nagar haveli and daman and diu", "delhi", "jammu and kashmir",
    "ladakh", "lakshadweep", "puducherry",
}

STATE_COUNTRY_CODES = {
    "IN": "in", "AE": "ae", "US": "us", "UK": "uk", "GB": "uk",
    "CA": "ca", "AU": "au", "SG": "sg", "FR": "fr", "DE": "de",
    "CH": "ch", "JP": "jp",
}

EXPLICIT_SUBNATIONAL_MAP = {
    "FL": "us", "TX": "us", "NY": "us", "CALIFORNIA": "us",
    "NEW YORK": "us", "FLORIDA": "us", "TEXAS": "us", "COLORADO": "us",
    "GRAUBÜNDEN": "ch",
}


def compute_safe_updates(prop):
    """Return dict of safe non-destructive location normalizations without guessing."""
    changes = {}
    cur_country = backend_app._normalize_country_code(prop.country)
    raw_state = (prop.state or "").strip()
    state_up = raw_state.upper()
    state_lo = raw_state.lower()

    if prop.country and cur_country and prop.country != cur_country:
        changes["country"] = cur_country

    if not cur_country and raw_state:
        if state_up in STATE_COUNTRY_CODES:
            changes["country"] = STATE_COUNTRY_CODES[state_up]
        elif state_lo in INDIA_STATES:
            changes["country"] = "in"
            if raw_state != raw_state.title():
                changes["state"] = raw_state.title()
        elif state_up in EXPLICIT_SUBNATIONAL_MAP:
            changes["country"] = EXPLICIT_SUBNATIONAL_MAP[state_up]

    # Trim whitespace without deleting or inventing values
    for field in ("city", "state", "zip_code", "address", "locality"):
        val = getattr(prop, field, None)
        if isinstance(val, str):
            trimmed = val.strip()
            if trimmed != val and trimmed:
                changes[field] = trimmed

    return changes


def main():
    parser = argparse.ArgumentParser(description="Audit and safely migrate Property location fields.")
    parser.add_argument("--apply", action="store_true", help="Write backup and apply safe updates (default is dry-run).")
    args = parser.parse_args()

    backend_app._ensure_property_office_columns(engine)
    db = SessionLocal()
    try:
        props = db.query(Property).order_by(Property.id.asc()).all()
        report = []
        backup_rows = []
        for p in props:
            backup_rows.append({
                "id": p.id,
                "title": p.title,
                "country": p.country,
                "state": p.state,
                "city": p.city,
                "locality": p.locality,
                "zip_code": p.zip_code,
                "address": p.address,
            })
            upd = compute_safe_updates(p)
            if upd:
                report.append({"id": p.id, "title": p.title, "updates": upd})

        print(f"Total properties inspected: {len(props)}")
        print(f"Properties with safe updates: {len(report)}")
        for item in report:
            print(f"  - ID {item['id']} ({item['title']}): {item['updates']}")

        if not args.apply:
            print("[DRY-RUN] No database changes were written. Re-run with --apply to backup and apply.")
            return

        backup_dir = os.path.join(BACKEND_DIR, "backups")
        os.makedirs(backup_dir, exist_ok=True)
        stamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
        backup_path = os.path.join(backup_dir, f"properties_location_backup_{stamp}.json")
        with open(backup_path, "w", encoding="utf-8") as f:
            json.dump(backup_rows, f, indent=2, ensure_ascii=False)
        print(f"[BACKUP] Saved pre-migration snapshot to {backup_path}")

        prop_map = {p.id: p for p in props}
        for item in report:
            p = prop_map[item["id"]]
            for k, v in item["updates"].items():
                setattr(p, k, v)
        db.commit()
        backend_app._invalidate_property_caches()
        print(f"[APPLIED] Updated {len(report)} properties cleanly.")
    finally:
        db.close()


if __name__ == "__main__":
    main()
