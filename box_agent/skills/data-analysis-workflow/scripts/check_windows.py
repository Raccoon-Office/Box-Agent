"""Audit an elapsed-time cohort using source rows and the actual membership export."""

import argparse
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


def audit_event_counts(source, exported, events, *, cutoff, hours, zone, group="day", inclusive=True):
    """Compare saved grouped counts to distinct IDs with a raw event in [start, end)."""
    starts = keyed(source)
    if not starts or hours < 0:
        raise ValueError("supply source rows and a nonnegative window")
    target = ZoneInfo(zone)
    limit = instant(cutoff).astimezone(timezone.utc)
    span = timedelta(hours=hours)
    windows, expected, observed = {}, {}, {}
    for key, row in starts.items():
        start = instant(row["timestamp"]).astimezone(timezone.utc)
        end = start + span
        if end > limit or (end == limit and not inclusive):
            continue
        day = start.astimezone(target).date()
        if group == "week":
            day -= timedelta(days=day.weekday())
        label = day.isoformat()[:7] if group == "month" else day.isoformat()
        bucket = (label, row.get("segment", ""))
        windows[key] = (start, end, bucket)
        expected.setdefault(bucket, [0, 0])[0] += 1

    for event in events:
        when = instant(event["timestamp"]).astimezone(timezone.utc)
        key = event["id"]
        if not key:
            raise ValueError("empty event id")
        if key in windows:
            start, end, bucket = windows[key]
            if start <= when < end:
                expected[bucket][1] += 1
                del windows[key]  # count each ID once, even with unsorted events

    for row in exported:
        bucket = (row["group"], row.get("segment", ""))
        if bucket in observed:
            raise ValueError(f"duplicate saved group: {bucket}")
        observed[bucket] = [int(row["eligible"]), int(row["matched"])]
    errors = sorted(k for k in expected.keys() | observed.keys() if expected.get(k) != observed.get(k))
    return {
        "ok": not errors, "errors": len(errors),
        "eligible": sum(n for n, _ in expected.values()),
        "matched": sum(n for _, n in expected.values()),
        "examples": [{"group": k[0], "segment": k[1], "expected": expected.get(k), "saved": observed.get(k)}
                     for k in errors[:10]],
    }


def audit(source, exported, *, cutoff, hours, zone, group="day", inclusive=True):
    """Source id,timestamp; export id,local,group. Week keys use the Monday ISO date."""
    rows, observed = keyed(source), keyed(exported)
    if not rows or hours < 0:
        raise ValueError("supply source rows and a nonnegative window")
    target = ZoneInfo(zone)
    boundary = instant(cutoff).astimezone(timezone.utc) - timedelta(hours=hours)
    issues, eligible, total = [], 0, 0
    for key in sorted(rows.keys() | observed.keys()):
        reason = None
        if key not in rows:
            reason = "unknown id"
        else:
            utc = instant(rows[key]["timestamp"]).astimezone(timezone.utc)
            inside = utc <= boundary if inclusive else utc < boundary
            eligible += inside
            if inside != (key in observed):
                reason = "missing" if inside else "outside window"
            elif inside:
                local = utc.astimezone(target)
                actual = instant(observed[key]["local"])
                day = local.date()
                if group == "week":
                    day -= timedelta(days=day.weekday())
                label = day.isoformat()[:7] if group == "month" else day.isoformat()
                if actual.astimezone(timezone.utc) != utc or actual.utcoffset() != local.utcoffset():
                    reason = "changed instant or wrong timezone"
                elif observed[key]["group"] != label:
                    reason = "wrong group"
        if reason:
            total += 1
            if len(issues) < 10:
                issues.append({"id": key, "issue": reason})
    return {"ok": total == 0, "eligible": eligible, "exported": len(observed),
            "last_start_utc": boundary.isoformat(), "errors": total, "examples": issues}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="CSV: id,timestamp[,segment] (original ISO timestamps with offsets)")
    parser.add_argument("export", type=Path, help="CSV: id,local,group or with --events: group,eligible,matched[,segment]")
    parser.add_argument("--events", type=Path, help="CSV: id,timestamp for all target events, including repeats")
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--hours", type=float, required=True)
    parser.add_argument("--zone", required=True)
    parser.add_argument("--group", choices=["day", "week", "month"], default="day")
    parser.add_argument("--exclusive", action="store_true", help="exclude starts whose window ends exactly at cutoff")
    args = parser.parse_args()
    with args.source.open(encoding="utf-8-sig", newline="") as src, args.export.open(
        encoding="utf-8-sig", newline=""
    ) as out:
        options = dict(cutoff=args.cutoff, hours=args.hours, zone=args.zone,
                       group=args.group, inclusive=not args.exclusive)
        source, exported = csv.DictReader(src), csv.DictReader(out)
        if args.events:
            if not {"group", "eligible", "matched"}.issubset(exported.fieldnames or []):
                parser.error("--events requires saved group,eligible,matched counts")
            if ("segment" in (source.fieldnames or [])) != ("segment" in exported.fieldnames):
                parser.error("segment must appear in both starts and saved counts, or neither")
            with args.events.open(encoding="utf-8-sig", newline="") as stream:
                events = csv.DictReader(stream)
                if not {"id", "timestamp"}.issubset(events.fieldnames or []):
                    parser.error("--events requires an id,timestamp header")
                report = audit_event_counts(source, exported, events, **options)
        else:
            report = audit(source, exported, **options)
    print(json.dumps(report, ensure_ascii=False))
    return int(not report["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
