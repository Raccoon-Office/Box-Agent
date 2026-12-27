"""Audit elapsed-time membership or grouped counts against original timestamps."""

import argparse
from collections import Counter
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def instant(text):
    if not text:
        raise ValueError("missing timestamp")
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
    excluded, included = {}, {}
    latest = earliest_excluded = None
    for key, row in starts.items():
        start = instant(row["timestamp"]).astimezone(timezone.utc)
        end = start + span
        day = start.astimezone(target).date()
        if group == "week":
            day -= timedelta(days=day.weekday())
        label = day.isoformat()[:7] if group == "month" else day.isoformat()
        if end > limit or (end == limit and not inclusive):
            excluded[label] = excluded.get(label, 0) + 1
            if earliest_excluded is None or start < earliest_excluded:
                earliest_excluded = start
            continue
        if latest is None or start > latest:
            latest = start
        included[label] = included.get(label, 0) + 1
        bucket = (label, row.get("segment", ""))
        windows[key] = (start, end, bucket)
        expected.setdefault(bucket, [0, 0])[0] += 1

    target_events = 0
    matched, at_end = set(), set()
    for event in events:
        target_events += 1
        when = instant(event["timestamp"]).astimezone(timezone.utc)
        key = event["id"]
        if not key:
            raise ValueError("empty event id")
        if key in windows:
            start, end, bucket = windows[key]
            if when == end:
                at_end.add(key)
            if start <= when < end and key not in matched:
                expected[bucket][1] += 1
                matched.add(key)  # still inspect later events at the excluded endpoint

    for row in exported:
        if not row["group"] or row["eligible"] in ("", None) or row["matched"] in ("", None):
            raise ValueError("each saved group needs both counts")
        bucket = (row["group"], row.get("segment", ""))
        if bucket in observed:
            raise ValueError(f"duplicate saved group: {bucket}")
        observed[bucket] = [int(row["eligible"]), int(row["matched"])]
    errors = sorted(k for k in expected.keys() | observed.keys() if expected.get(k) != observed.get(k))
    last = max(included, default=None)
    return {
        "ok": not errors, "errors": len(errors),
        "boundary_local": (limit - span).astimezone(target).isoformat(), "inclusive": inclusive,
        "latest_eligible_start_local": latest.astimezone(target).isoformat() if latest else None,
        "earliest_excluded_start_local": earliest_excluded.astimezone(target).isoformat() if earliest_excluded else None,
        "eligible_with_event_at_end": len(at_end),
        "additional_matches_if_end_included": len(at_end - matched),
        "last_eligible_group": {"group": last, "count": included[last]} if last else None,
        "excluded": sum(excluded.values()), "excluded_by_group": dict(sorted(excluded.items())),
        "eligible": sum(n for n, _ in expected.values()),
        "matched": sum(n for _, n in expected.values()), "target_events": target_events,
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


def require_fields(reader, fields):
    header = reader.fieldnames or []
    if len(set(fields)) != len(fields) or any(header.count(name) != 1 for name in fields):
        raise ValueError(f"expected distinct columns {fields}, found {header}")


def audit_log(stream, exported, log, counts, segment, **options):
    """Use the earliest start per ID and a second streaming pass for target events."""
    key, stamp, kind, start, target = log
    if start == target:
        raise ValueError("start and target event types must differ")
    source = csv.DictReader(stream)
    require_fields(source, [key, stamp, kind] + segment[:1])
    require_fields(exported, counts + segment[1:])
    try:
        instant(options["cutoff"])
    except ValueError as exc:
        raise ValueError("--cutoff needs an ISO timestamp with its UTC offset, e.g. "
                         "2026-03-01T00:00:00+01:00. --zone only controls grouping.") from exc
    first = {}
    for row in source:
        if not row[kind]:
            raise ValueError(f"missing event type on line {source.line_num}")
        if row[kind] == start:
            when = instant(row[stamp])
            uid = row[key]
            if uid not in first or when < first[uid]["instant"]:
                first[uid] = {
                    "id": uid, "timestamp": row[stamp], "instant": when,
                    "segment": row[segment[0]] if segment else "",
                }
    if not first:
        raise ValueError(f"no start events matching {start!r} in {kind!r}")
    stream.seek(0)
    events = ({"id": r[key], "timestamp": r[stamp]} for r in csv.DictReader(stream) if r[kind] == target)
    # A missing dimension must not suppress the independent full-window totals.
    saved = {}
    repeated = False
    for row in exported:
        group = row[counts[0]]
        sub = row[segment[1]] if segment else ""
        if not group or any(row[c] in ("", None) for c in counts[1:]):
            raise ValueError("each saved group needs both counts")
        pair = (group, sub)
        if pair in saved:
            repeated = True
        entry = saved.setdefault(pair, {"group": group, "segment": sub, "eligible": 0, "matched": 0})
        entry["eligible"] += int(row[counts[1]])
        entry["matched"] += int(row[counts[2]])
    report = audit_event_counts(first.values(), saved.values(), events, **options)
    if repeated:
        report.update(
            ok=False, errors=report["errors"] + 1,
            issue=("Duplicate saved groups. Check --segment SOURCE_COLUMN SAVED_COLUMN and key uniqueness. "
                   "Only row sums compared. Recheck groups before delivery. "
                   "Eligibility uses start + duration against cutoff, not start alone."),
            saved_row_totals={col: sum(r[col] for r in saved.values()) for col in ("eligible", "matched")},
        )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="CSV: id,timestamp[,segment] (original ISO timestamps with offsets)")
    parser.add_argument("export", type=Path, help="CSV: id,local,group or with --events: group,eligible,matched[,segment]")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--events", type=Path, help="CSV: id,timestamp for all target events, including repeats")
    mode.add_argument("--log", nargs=5, metavar=("ID", "TIME", "TYPE", "START", "TARGET"),
                      help="mixed log: three column names, then two event values (earliest start per ID)")
    parser.add_argument("--counts", nargs=3, metavar=("GROUP", "ELIGIBLE", "MATCHED"))
    parser.add_argument("--segment", nargs=2, metavar=("SOURCE", "SAVED"), default=[])
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--hours", type=float, required=True)
    parser.add_argument("--zone", required=True)
    parser.add_argument("--group", choices=["day", "week", "month"], default="day")
    parser.add_argument("--exclusive", action="store_true", help="exclude starts whose window ends exactly at cutoff")
    args = parser.parse_args()
    if (args.counts or args.segment) and not args.log:
        parser.error("--counts and --segment require --log")
    try:
        report = check_files(args, parser)
    except (OSError, ValueError, ZoneInfoNotFoundError, csv.Error) as exc:
        parser.error(str(exc))
    print(json.dumps(report, ensure_ascii=False))
    return int(not report["ok"])


def check_files(args, parser):
    with args.source.open(encoding="utf-8-sig", newline="") as src, args.export.open(
        encoding="utf-8-sig", newline=""
    ) as out:
        options = dict(cutoff=args.cutoff, hours=args.hours, zone=args.zone,
                       group=args.group, inclusive=not args.exclusive)
        source, exported = csv.DictReader(src), csv.DictReader(out)
        if args.log:
            counts = args.counts or ["group", "eligible", "matched"]
            return audit_log(src, exported, args.log, counts, args.segment, **options)
        require_fields(source, ["id", "timestamp"])
        if args.events:
            if not {"group", "eligible", "matched"}.issubset(exported.fieldnames or []):
                parser.error("--events requires saved group,eligible,matched counts")
            if ("segment" in (source.fieldnames or [])) != ("segment" in exported.fieldnames):
                parser.error("segment must appear in both starts and saved counts, or neither")
            with args.events.open(encoding="utf-8-sig", newline="") as stream:
                events = csv.DictReader(stream)
                if not {"id", "timestamp"}.issubset(events.fieldnames or []):
                    parser.error("--events requires an id,timestamp header")
                return audit_event_counts(source, exported, events, **options)
        require_fields(exported, ["id", "local", "group"])
        return audit(source, exported, **options)


if __name__ == "__main__":
    raise SystemExit(main())
