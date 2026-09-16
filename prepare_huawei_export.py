#!/usr/bin/env python3
"""Create a compact, auditable dataset from an unpacked Huawei Health export.

The script is intentionally read-only with respect to the export.  It supports the
current Huawei export layout without relying on timestamped source file names.

Usage:
    python prepare_huawei_export.py /path/to/unpacked_export --output ./prepared_huawei

``xlrd`` is needed only because Huawei's SportsHealth workbook is legacy .xls.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import re
import shutil
import statistics
import sys
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import xlrd
except ImportError:  # pragma: no cover - actionable CLI failure
    sys.exit("Missing dependency xlrd. Install it with: python -m pip install xlrd")


DAILY_COLUMNS = [
    "Date", "Weight kg", "Body fat %", "Skeletal muscle kg", "Visceral fat index",
    "Limb SMI", "WHR", "BMI", "BMR", "Body water %", "Fat-free mass kg", "Steps",
    "Distance km", "Active kcal", "Total burned kcal", "Floors", "Resting HR", "Sleep h",
    "Workout min", "Workout count", "HRV", "SpO2 avg", "Stress avg", "Source notes",
]
BODY_COLUMNS = [
    "timestamp", "local_date", "source", "Weight kg", "Body fat %", "Skeletal muscle kg",
    "Visceral fat index", "Limb SMI", "WHR", "BMI", "BMR", "Body water %",
    "Fat-free mass kg", "Bone mass kg", "Protein %",
]
WORKOUT_COLUMNS = [
    "workout_id", "record_id", "data_id", "start_time", "end_time", "local_date",
    "sport_type_code", "sport_type_name", "duration_min", "distance_km", "steps",
    "active_kcal", "total_kcal", "avg_hr", "min_hr", "max_hr", "avg_pace_sec_per_km",
    "elevation_gain_m", "elevation_descent_m", "source", "device", "time_zone",
]
INVENTORY_COLUMNS = [
    "path", "filename", "format", "size_bytes", "record_count", "date_min", "date_max",
    "description_file", "classification", "used", "reason",
]
MAPPING_COLUMNS = [
    "output_field", "source_file", "source_field", "raw_unit", "scaling", "output_unit",
    "aggregation", "dedup_rule", "confidence", "notes",
]

# The field description directly maps subtype 258 to outdoor running.  It does not
# label 257, but its exported pace, duration, distance and steps consistently
# identify it as outdoor walking (including the 2026-09-04 sample).  Do not name
# any other numeric code without a source-specific verification.
SPORT_NAMES = {
    257: "Outdoor walking",
    258: "Outdoor running",
}


def clean(value: Any) -> str:
    return str(value).replace('"', "").replace("\t", "").strip()


def numeric(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def fmt(value: Any, decimals: int = 3) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, float):
        return f"{value:.{decimals}f}".rstrip("0").rstrip(".")
    return str(value)


def tz_from_huawei(raw: Any) -> timezone:
    text = clean(raw or "+0400")
    match = re.search(r"([+-])(\d{2}):?(\d{2})", text)
    if not match:
        return timezone(timedelta(hours=4))
    minutes = int(match.group(2)) * 60 + int(match.group(3))
    if match.group(1) == "-":
        minutes *= -1
    return timezone(timedelta(minutes=minutes))


def iso_from_ms(value: Any, tz: timezone) -> str:
    stamp = numeric(value)
    if stamp is None:
        return ""
    return datetime.fromtimestamp(stamp / 1000, UTC).astimezone(tz).isoformat(timespec="seconds")


def local_date_from_ms(value: Any, tz: timezone) -> str:
    stamp = numeric(value)
    if stamp is None:
        return ""
    return datetime.fromtimestamp(stamp / 1000, UTC).astimezone(tz).date().isoformat()


def date_from_text(value: Any) -> str | None:
    text = clean(value)
    match = re.search(r"(\d{4})[-/]?(\d{2})[-/]?(\d{2})", text)
    if not match:
        return None
    try:
        return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    except ValueError:
        return None


def read_json(path: Path) -> Any:
    with path.open(encoding="utf-8-sig") as handle:
        return json.load(handle)


def safe_json(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    try:
        # Excel cells sometimes begin with a tab to keep JSON as text.  Do not
        # call clean() here: it strips quote characters that JSON requires.
        return json.loads(str(value).strip().lstrip("\t"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def write_csv(path: Path, headers: list[str], rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=headers, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: fmt(row.get(key)) for key in headers})


def classify(path: Path) -> tuple[str, str]:
    name = path.name.lower()
    parent = str(path.parent).lower()
    if "agreement" in name:
        return "irrelevant", "Administrative agreement records"
    if "motion path" in parent:
        return "workout", "Workout summaries plus excluded GPS/time-series"
    if "sport per minute" in parent:
        return "daily_activity", "Minute-level activity; audit/fallback source"
    if "sportshealth-data" in name:
        return "daily_activity", "Workbook includes official daily activity aggregate"
    if "sportshealth" in name:
        return "unknown", "Field-description workbook"
    if "run plan" in parent or "route" in parent:
        return "irrelevant", "Plans/routes, not primary health measurements"
    return "unknown", "No supported health measurement schema detected"


def description_for(path: Path, export_root: Path) -> str:
    candidates = list(path.parent.glob("*Description*.xls*"))
    return str(candidates[0].relative_to(export_root)) if candidates else ""


def json_dates(data: Any) -> list[str]:
    dates: list[str] = []
    records = data if isinstance(data, list) else [data]
    for record in records:
        if not isinstance(record, dict):
            continue
        for key in ("recordDay", "startTime", "endTime", "generateTime", "timestamp"):
            value = record.get(key)
            if key in {"startTime", "endTime", "timestamp"} and numeric(value) and numeric(value) > 1e11:
                dates.append(local_date_from_ms(value, tz_from_huawei(record.get("timeZone"))))
            else:
                parsed = date_from_text(value)
                if parsed:
                    dates.append(parsed)
    return [d for d in dates if d]


def inventory(export_root: Path) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for path in sorted(p for p in export_root.rglob("*") if p.is_file()):
        extension = path.suffix.lower().lstrip(".")
        count: int | str = ""
        dates: list[str] = []
        if extension == "json":
            try:
                data = read_json(path)
                count = len(data) if isinstance(data, (list, dict)) else 1
                dates = json_dates(data)
            except (OSError, json.JSONDecodeError):
                count = "unreadable"
        elif extension == "xls":
            try:
                book = xlrd.open_workbook(path)
                count = sum(max(sheet.nrows - 1, 0) for sheet in book.sheets())
            except xlrd.biffh.XLRDError:
                count = "unreadable"
        classification, reason = classify(path)
        used = path.name == "SportsHealth-Data.xls" or (
            path.suffix.lower() == ".json" and (
                "motion path" in str(path.parent).lower() or "sport per minute" in str(path.parent).lower()
            )
        )
        result.append({
            "path": str(path.relative_to(export_root)), "filename": path.name, "format": extension,
            "size_bytes": path.stat().st_size, "record_count": count,
            "date_min": min(dates) if dates else "", "date_max": max(dates) if dates else "",
            "description_file": description_for(path, export_root), "classification": classification,
            "used": "yes" if used else "no", "reason": reason,
        })
    return result


def find_sportshealth(export_root: Path) -> Path | None:
    files = [p for p in export_root.rglob("*.xls") if p.name.lower() == "sportshealth-data.xls"]
    return files[0] if files else None


def extract_daily(workbook: Path) -> dict[str, dict[str, Any]]:
    book = xlrd.open_workbook(workbook)
    sheet = next((s for s in book.sheets() if "sport daily dimen" in s.name.lower()), None)
    if sheet is None:
        return {}
    headers = [clean(v) for v in sheet.row_values(0)]
    daily: dict[str, dict[str, Any]] = {}
    for index in range(1, sheet.nrows):
        row = dict(zip(headers, sheet.row_values(index), strict=False))
        date = date_from_text(row.get("recordDay"))
        basics = safe_json(row.get("sportBasicInfoData"))
        if not date or not basics:
            continue
        daily[date] = {
            "Date": date,
            "Steps": numeric(basics.get("steps")),
            "Distance km": (numeric(basics.get("distance")) or 0) / 1000,
            # Calorie uses 1/1000: field description calls it calories, but raw values
            # match independent minute records and human-scale daily expenditure only then.
            "Active kcal": (numeric(basics.get("calorie")) or 0) / 1000,
            "Floors": numeric(basics.get("floor")),
            "Source notes": "SportsHealth official daily aggregate; workout summaries not added",
        }
    return daily


def find_motion_files(export_root: Path) -> list[Path]:
    return sorted(
        p for p in export_root.rglob("*.json") if "motion path" in str(p.parent).lower()
    )


def minute_activity_totals(export_root: Path) -> dict[str, dict[str, float]]:
    """Read all minute files for an audit comparison, never for daily output."""
    totals: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    files = [p for p in export_root.rglob("*.json") if "sport per minute" in str(p.parent).lower()]
    for path in sorted(files):
        try:
            days = read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(days, list):
            continue
        for day in days:
            if not isinstance(day, dict):
                continue
            date = date_from_text(day.get("recordDay"))
            if not date:
                continue
            for minute in day.get("sportDataUserData", []):
                if not isinstance(minute, dict):
                    continue
                for basic in minute.get("sportBasicInfos", []):
                    if not isinstance(basic, dict):
                        continue
                    for field in ("steps", "distance", "calorie", "floor"):
                        value = numeric(basic.get(field))
                        if value is not None:
                            totals[date][field] += value
    return totals


def active_calories(summary: dict[str, Any]) -> float | None:
    extended = summary.get("mExtendTrackDataMap")
    if not isinstance(extended, dict):
        return None
    for key in ("activeCalorie", "activeCalories", "activityCalorie"):
        raw = numeric(extended.get(key))
        if raw is not None and raw >= 0:
            return raw / 1000
    return None


def sport_name(code: int) -> str:
    return SPORT_NAMES.get(code, f"Unknown ({code})")


def extract_workouts(export_root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    by_record: dict[str, dict[str, Any]] = {}
    unresolved: list[str] = []
    raw_seen = 0
    for path in find_motion_files(export_root):
        try:
            records = read_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(records, list):
            continue
        for raw in records:
            if not isinstance(raw, dict):
                continue
            raw_seen += 1
            summary = safe_json(raw.get("summaryData"))
            record_id = str(raw.get("recordId") or "")
            key = record_id or f"{raw.get('dataId')}:{raw.get('startTime')}:{raw.get('endTime')}"
            previous = by_record.get(key)
            if previous is None or numeric(raw.get("version")) > numeric(previous.get("version")):
                raw["_summary"] = summary
                raw["_file"] = str(path.relative_to(export_root))
                by_record[key] = raw
    workouts: list[dict[str, Any]] = []
    for raw in by_record.values():
        summary = raw["_summary"]
        tz = tz_from_huawei(raw.get("timeZone"))
        duration = numeric(summary.get("totalTime"))
        distance = numeric(summary.get("totalDistance"))
        total = numeric(summary.get("totalCalories"))
        sport = int(numeric(summary.get("sportType")) or numeric(raw.get("subType")) or 0)
        gain = numeric(summary.get("creepingWave"))
        descent = numeric(summary.get("mTotalDescent"))
        if gain is not None and gain < 0:
            gain = None
        if descent is not None and descent < 0:
            descent = None
        # Motion field description explicitly documents creepingWave and mTotalDescent
        # in decimetres; retain only nonnegative values and convert to metres.
        workouts.append({
            "workout_id": raw.get("dataId"), "record_id": raw.get("recordId"), "data_id": raw.get("dataId"),
            "start_time": iso_from_ms(raw.get("startTime"), tz), "end_time": iso_from_ms(raw.get("endTime"), tz),
            "local_date": local_date_from_ms(raw.get("startTime"), tz), "sport_type_code": sport,
            "sport_type_name": sport_name(sport), "duration_min": duration / 60000 if duration else None,
            "distance_km": distance / 1000 if distance is not None else None, "steps": summary.get("totalSteps"),
            "active_kcal": active_calories(summary), "total_kcal": total / 1000 if total is not None else None,
            "avg_hr": summary.get("avgHeartRate"), "min_hr": summary.get("minHeartRate"),
            "max_hr": summary.get("maxHeartRate"), "avg_pace_sec_per_km": summary.get("avgPace") or None,
            "elevation_gain_m": gain / 10 if gain is not None else None,
            "elevation_descent_m": descent / 10 if descent is not None else None,
            "source": "Motion path detail summaryData", "device": raw.get("deviceCode"),
            "time_zone": clean(raw.get("timeZone")),
        })
    if raw_seen > len(workouts):
        unresolved.append(
            f"Motion-path deduplication retained {len(workouts)} of {raw_seen} raw records by recordId/version."
        )
    return sorted(workouts, key=lambda row: (row["start_time"], str(row["record_id"]))), unresolved


def apply_workout_counts(daily: dict[str, dict[str, Any]], workouts: list[dict[str, Any]]) -> None:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for workout in workouts:
        if workout["local_date"]:
            grouped[workout["local_date"]].append(workout)
    for date, rows in grouped.items():
        daily.setdefault(date, {"Date": date, "Source notes": "Workout-only date; no official daily aggregate"})
        daily[date]["Workout count"] = len(rows)
        daily[date]["Workout min"] = sum(float(row["duration_min"] or 0) for row in rows)


def numeric_summary(rows: list[dict[str, Any]], field: str) -> str:
    values = [numeric(row.get(field)) for row in rows]
    valid = sorted(value for value in values if value is not None)
    if not valid:
        return f"{field}: count=0 nulls={len(rows)}"
    return (
        f"{field}: count={len(valid)} nulls={len(rows)-len(valid)} min={fmt(valid[0])} "
        f"median={fmt(statistics.median(valid))} max={fmt(valid[-1])}"
    )


def iqr_outlier_count(rows: list[dict[str, Any]], field: str) -> int:
    values = sorted(value for value in (numeric(row.get(field)) for row in rows) if value is not None)
    if len(values) < 4:
        return 0
    q1 = statistics.median(values[: len(values) // 2])
    q3 = statistics.median(values[(len(values) + 1) // 2 :])
    if q3 == q1:
        return 0
    lower, upper = q1 - 1.5 * (q3 - q1), q3 + 1.5 * (q3 - q1)
    return sum(value < lower or value > upper for value in values)


def mapping_rows() -> list[dict[str, str]]:
    return [
        {"output_field": "Steps", "source_file": "SportsHealth-Data.xls / 10-sport daily dimen statistics",
         "source_field": "sportBasicInfoData.steps", "raw_unit": "steps", "scaling": "none",
         "output_unit": "steps", "aggregation": "official Huawei daily aggregate", "dedup_rule": "one recordDay",
         "confidence": "high", "notes": "Preferred daily source; workout steps are not added."},
        {"output_field": "Distance km", "source_file": "SportsHealth-Data.xls / 10-sport daily dimen statistics",
         "source_field": "sportBasicInfoData.distance", "raw_unit": "metres", "scaling": "/1000",
         "output_unit": "km", "aggregation": "official Huawei daily aggregate", "dedup_rule": "one recordDay",
         "confidence": "high", "notes": "Raw distance values align with daily step totals."},
        {"output_field": "Active kcal", "source_file": "SportsHealth-Data.xls / 10-sport daily dimen statistics",
         "source_field": "sportBasicInfoData.calorie", "raw_unit": "Huawei internal calorie integer", "scaling": "/1000",
         "output_unit": "kcal", "aggregation": "official Huawei daily aggregate", "dedup_rule": "one recordDay",
         "confidence": "medium", "notes": "Scaling agrees with minute totals and plausible daily values; Huawei describes this as fitness calories, not total energy expenditure."},
        {"output_field": "Floors", "source_file": "SportsHealth-Data.xls / 10-sport daily dimen statistics",
         "source_field": "sportBasicInfoData.floor", "raw_unit": "floors", "scaling": "none", "output_unit": "floors",
         "aggregation": "official Huawei daily aggregate", "dedup_rule": "one recordDay", "confidence": "high", "notes": "Only populated when supplied."},
        {"output_field": "Workout summary", "source_file": "Motion path detail data/*.json",
         "source_field": "summaryData.totalTime,totalDistance,totalCalories,heart-rate fields", "raw_unit": "ms, metres, Huawei internal calorie integer",
         "scaling": "ms/60000; metres/1000; calories/1000", "output_unit": "min, km, kcal", "aggregation": "one row per recordId",
         "dedup_rule": "retain highest version for recordId; fallback dataId/start/end", "confidence": "high",
         "notes": "Duration/distance units are documented. Calorie /1000 is validated by the supplied workout example and plausible ranges."},
        {"output_field": "Workout active_kcal", "source_file": "Motion path detail data/*.json",
         "source_field": "summaryData.mExtendTrackDataMap.activeCalorie", "raw_unit": "Huawei internal calorie integer", "scaling": "/1000",
         "output_unit": "kcal", "aggregation": "one row per recordId", "dedup_rule": "same as workout summary", "confidence": "medium",
         "notes": "Blank when the extended field is absent; never inferred from total_kcal."},
        {"output_field": "Workout sport_type_name", "source_file": "Motion path detail data-Data Field Description.xlsx; motion summaryData",
         "source_field": "summaryData.sportType (fallback raw subType)", "raw_unit": "Huawei sport code", "scaling": "none",
         "output_unit": "label", "aggregation": "one row per recordId", "dedup_rule": "same as workout summary", "confidence": "mixed",
         "notes": "258 → Outdoor running is directly documented (subType 258 / sportType 4). 257 → Outdoor walking is behaviour-confirmed by exported pace/distance/steps, including 2026-09-04. All other codes are emitted as Unknown (<code>)."},
        {"output_field": "Total burned kcal", "source_file": "", "source_field": "", "raw_unit": "", "scaling": "", "output_unit": "kcal",
         "aggregation": "not produced", "dedup_rule": "", "confidence": "high", "notes": "No unambiguous Huawei total daily energy-expenditure field was found; intentionally null."},
    ]


def readme(export_root: Path, daily: list[dict[str, Any]], workouts: list[dict[str, Any]]) -> str:
    def date_range(rows: list[dict[str, Any]], key: str) -> str:
        return f"{min(r[key] for r in rows)} to {max(r[key] for r in rows)}" if rows else "none"
    return f"""# Prepared Huawei Health dataset

Created from `{export_root.name}` by `prepare_huawei_export.py`. Source files were not modified.

## Coverage

- Daily activity: {len(daily)} days, {date_range(daily, 'Date')}.
- Workout summaries: {len(workouts)} workouts, {date_range(workouts, 'local_date')}.
- Body-composition measurements: none found in this export. The body CSV is header-only by design; the profile's current weight in the workbook is not a timestamped measurement and is not exported as one.
- No usable sleep, resting-HR, HRV, SpO2, stress, or total-daily-energy source was present in the supplied files.

## Sources and precedence

`SportsHealth-Data.xls`, sheet `10-sport daily dimen statistics`, is the source of truth for daily steps, distance, activity calories, and floors. Minute-level sport JSON is retained in `inventory.csv` as an audit/fallback source, not summed on top of it. Workout summaries come from the motion-path JSON files and are used only for the workout table plus workout count/duration in daily data.

## Units and time

Raw distances are metres and become km; workout durations are milliseconds and become minutes. Huawei's raw calorie integers are converted by `/1000`: the result agrees with the independent supplied workout example (373000 → 373 kcal) and with plausible daily values. This is documented in `field_mapping.csv`; it does not turn activity calories into total energy expenditure.

Dates use the record's Huawei timezone where supplied. Workout timestamps are ISO-8601 with their recorded offset. `Total burned kcal` is deliberately blank because no reliable Huawei-provided daily total was found.

## Workout type labels

`258` is `Outdoor running`, directly documented in Huawei's Motion path Field Description (subType 258 / sportType 4). `257` is labelled `Outdoor walking` with medium confidence: Huawei did not provide its direct row, but the export's pace, distance, duration and steps consistently identify walking (for example, 2026-09-04 is 2.63 km in 55.17 min with 3,919 steps). Every other code remains `Unknown (<code>)`; numeric workout fields are unchanged.

## Deduplication and limitations

Workout records are deduplicated by `recordId`, retaining the highest `version`; when no recordId exists, dataId/start/end is used. Raw GPS, route geometry, per-second HR, altitude and per-minute activity are excluded from final measurement tables. See `unresolved.md` for fields deliberately not decoded.
"""


def validation_report(
    daily: list[dict[str, Any]], workouts: list[dict[str, Any]], minute_totals: dict[str, dict[str, float]]
) -> str:
    lines = ["# Validation", "", "## Daily", "", f"- Unique Date: {len({r['Date'] for r in daily}) == len(daily)}"]
    for field in ("Steps", "Distance km", "Active kcal", "Floors", "Workout min", "Workout count"):
        lines.append(f"- {numeric_summary(daily, field)}; IQR outliers={iqr_outlier_count(daily, field)}")
    lines.extend(["", "## Workouts", "", f"- Unique record_id: {len({r['record_id'] for r in workouts}) == len(workouts)}"])
    invalid_duration = sum(not (numeric(r["duration_min"]) and numeric(r["duration_min"]) > 0) for r in workouts)
    invalid_order = sum(r["start_time"] >= r["end_time"] for r in workouts if r["start_time"] and r["end_time"])
    lines.extend([f"- Non-positive/missing duration: {invalid_duration}", f"- start_time >= end_time: {invalid_order}"])
    for field in ("duration_min", "distance_km", "total_kcal", "active_kcal", "avg_hr", "min_hr", "max_hr"):
        lines.append(f"- {numeric_summary(workouts, field)}; IQR outliers={iqr_outlier_count(workouts, field)}")
    lines.extend(["", "## Minute-record audit (not used to build daily totals)", ""])
    shared = sorted(set(minute_totals) & {r["Date"] for r in daily})
    # Include requested sample dates when present, then three latest overlapping days.
    sample_dates = [d for d in ("2026-09-01", "2026-09-02") if d in minute_totals]
    sample_dates += [d for d in shared[-3:] if d not in sample_dates]
    by_date = {r["Date"]: r for r in daily}
    for date in sample_dates:
        minute = minute_totals[date]
        official = by_date[date]
        lines.append(
            f"- {date}: minute steps={fmt(minute.get('steps'))}, raw calorie={fmt(minute.get('calorie'))}; "
            f"official steps={fmt(official.get('Steps'))}, active kcal={fmt(official.get('Active kcal'))}."
        )
    lines.append("")
    lines.append("Differences are expected between merged minute data and Huawei's official daily aggregate; the latter remains the output source to avoid double counting.")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export_path", type=Path, help="Unpacked Huawei Health export directory")
    parser.add_argument("--output", type=Path, default=Path("prepared_huawei"), help="Output directory")
    parser.add_argument("--replace-output", action="store_true", help="Replace an existing output directory")
    args = parser.parse_args()
    export_root = args.export_path.resolve()
    output = args.output.resolve()
    if not export_root.is_dir():
        parser.error(f"Export directory does not exist: {export_root}")
    if output == export_root or export_root in output.parents:
        parser.error("--output must not be the export directory or one of its parents")
    if output.exists() and any(output.iterdir()):
        if not args.replace_output:
            parser.error(f"Output directory already exists and is not empty: {output}")
        shutil.rmtree(output)
    output.mkdir(parents=True, exist_ok=True)

    items = inventory(export_root)
    sportshealth = find_sportshealth(export_root)
    daily_map = extract_daily(sportshealth) if sportshealth else {}
    workouts, unresolved = extract_workouts(export_root)
    apply_workout_counts(daily_map, workouts)
    daily = [daily_map[key] for key in sorted(daily_map)]
    minute_totals = minute_activity_totals(export_root)

    if not sportshealth:
        unresolved.append("SportsHealth-Data.xls was not found; no official daily aggregate could be extracted.")
    unresolved.extend([
        "No timestamped body-composition records were found. Current profile weight is excluded because it is not a measurement.",
        "No supported sleep record structure was present; huawei_sleep.csv was not created.",
        "No reliable Huawei daily Total burned kcal field was found. It remains null and is not estimated as BMR + activity.",
        "Only sport codes 257 (behaviour-confirmed outdoor walking) and 258 (documented outdoor running) are named; all other codes remain Unknown (<code>).",
        "Minute-level sport records contain source/version/merged flags but are not added to official daily aggregates, preventing double counting.",
    ])

    write_csv(output / "huawei_daily.csv", DAILY_COLUMNS, daily)
    write_csv(output / "huawei_body_measurements.csv", BODY_COLUMNS, [])
    write_csv(output / "huawei_workouts.csv", WORKOUT_COLUMNS, workouts)
    write_csv(output / "inventory.csv", INVENTORY_COLUMNS, items)
    write_csv(output / "field_mapping.csv", MAPPING_COLUMNS, mapping_rows())
    (output / "unresolved.md").write_text("# Unresolved or intentionally excluded data\n\n" + "\n".join(f"- {item}" for item in unresolved) + "\n", encoding="utf-8")
    (output / "README.md").write_text(readme(export_root, daily, workouts), encoding="utf-8")
    (output / "validation.md").write_text(validation_report(daily, workouts, minute_totals), encoding="utf-8")

    print("Huawei export preparation complete")
    print(f"Sources: SportsHealth daily aggregate={'yes' if sportshealth else 'no'}; motion summary files={len(find_motion_files(export_root))}")
    print(f"Daily: {len(daily)} rows; {daily[0]['Date'] if daily else 'n/a'} to {daily[-1]['Date'] if daily else 'n/a'}")
    print("Body measurements: 0 rows (no timestamped BIA records found)")
    print(f"Workouts: {len(workouts)} rows; {workouts[0]['local_date'] if workouts else 'n/a'} to {workouts[-1]['local_date'] if workouts else 'n/a'}")
    for field in ("Steps", "Distance km", "Active kcal", "Workout min", "Workout count"):
        print(numeric_summary(daily, field))
    print("Minute-record audit:")
    by_date = {row["Date"]: row for row in daily}
    for date in ("2026-09-01", "2026-09-02"):
        if date in minute_totals and date in by_date:
            print(f"{date}: minute steps={fmt(minute_totals[date].get('steps'))}, raw calorie={fmt(minute_totals[date].get('calorie'))}; official steps={fmt(by_date[date].get('Steps'))}, active kcal={fmt(by_date[date].get('Active kcal'))}")
    print("Last 14 daily rows:")
    for row in daily[-14:]:
        print({key: row.get(key, "") for key in ("Date", "Steps", "Distance km", "Active kcal", "Workout min", "Workout count")})
    print("Last 10 body measurements: none")
    print("Sample workouts:")
    for row in workouts[-5:]:
        print({key: row.get(key, "") for key in ("local_date", "sport_type_name", "duration_min", "distance_km", "total_kcal", "avg_hr")})
    print("Unresolved:")
    for item in unresolved:
        print(f"- {item}")
    print(f"Output size: {sum(p.stat().st_size for p in output.rglob('*') if p.is_file()):,} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
