"""Audit an elapsed-time cohort using source rows and the actual membership export."""

import argparse
from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo


def instant(text):
    stamp = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if stamp.utcoffset() is None:
        raise ValueError("timestamps must include an offset")
    return stamp


def keyed(rows):
    result = {}
    for row in rows:
        key = row["id"]
        if not key or key in result:
            raise ValueError(f"empty or duplicate id: {key}")
        result[key] = row
    return result


def audit(source, exported, *, cutoff, hours, zone, group="day", inclusive=True):
    """Source id,timestamp; export id,local,group. Week keys use the Monday ISO date."""
    rows, observed = keyed(source), keyed(exported)
    if not rows or hours < 0:
        raise ValueError("supply source rows and a nonnegative window")
    target = ZoneInfo(zone)
    boundary = instant(cutoff).astimezone(timezone.utc) - timedelta(hours=hours)
    groups = Counter()
    issues, eligible, total = [], 0, 0
    for key in sorted(rows.keys() | observed.keys()):
        reason = None
        if key not in rows:
            reason = "unknown id"
        else:
            utc = instant(rows[key]["timestamp"]).astimezone(timezone.utc)
            inside = utc <= boundary if inclusive else utc < boundary
            eligible += inside
            if inside:
                local = utc.astimezone(target)
                day = local.date()
                if group == "week":
                    day -= timedelta(days=day.weekday())
                label = day.isoformat()[:7] if group == "month" else day.isoformat()
                groups[label] += 1
            if inside != (key in observed):
                reason = "missing" if inside else "outside window"
            elif inside:
                actual = instant(observed[key]["local"])
                if actual.astimezone(timezone.utc) != utc or actual.utcoffset() != local.utcoffset():
                    reason = "changed instant or wrong timezone"
                elif observed[key]["group"] != label:
                    reason = "wrong group"
        if reason:
            total += 1
            if len(issues) < 10:
                issues.append({"id": key, "issue": reason})
    last = max(groups, default=None)
    return {"ok": total == 0, "eligible": eligible, "exported": len(observed),
            "boundary_local": boundary.astimezone(target).isoformat(), "inclusive": inclusive,
            "last_eligible_group": {"group": last, "count": groups[last]} if last else None,
            "last_start_utc": boundary.isoformat(), "errors": total, "examples": issues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="CSV: id,timestamp (original ISO timestamps with offsets)")
    parser.add_argument("export", type=Path, help="CSV: id,local (ISO with offset),group (ISO date or month)")
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--hours", type=float, required=True)
    parser.add_argument("--zone", required=True)
    parser.add_argument("--group", choices=["day", "week", "month"], default="day")
    parser.add_argument("--exclusive", action="store_true", help="exclude exact equality at the boundary")
    args = parser.parse_args()
    with args.source.open(encoding="utf-8-sig", newline="") as src, args.export.open(
        encoding="utf-8-sig", newline=""
    ) as out:
        report = audit(csv.DictReader(src), csv.DictReader(out), cutoff=args.cutoff, hours=args.hours,
                       zone=args.zone, group=args.group, inclusive=not args.exclusive)
    print(json.dumps(report, ensure_ascii=False))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
