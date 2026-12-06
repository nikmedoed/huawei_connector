"""Process unpacked Huawei Health archives into a full JSONL baseline and deltas."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import statistics
import sys
import tempfile
from collections import defaultdict
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import xlrd
    from openpyxl import load_workbook
except ImportError:
    sys.exit("Missing dependency. Install required readers with: python -m pip install xlrd openpyxl")

# 258 is documented; 257 is identified from exported pace, distance and steps.
SPORT_NAMES = {257: "Outdoor walking", 258: "Outdoor running"}
JSONL_PROCESSOR_VERSION = 3
SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_EXPORTS = SCRIPT_DIR / "Exports"
DEFAULT_STATE = DEFAULT_EXPORTS / ".huawei_export_state.sqlite3"
SUPPORTED_SOURCE_FILES = {"sportshealth-data.xls", "huawei_famcare-data.xlsx"}



def clean(value: Any) -> str:
    return str(value).replace('"', "").replace("\t", "").strip()


def numeric(value: Any) -> float | None:
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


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
        distance = numeric(basics.get("distance"))
        calorie = numeric(basics.get("calorie"))
        daily[date] = {
            "Date": date,
            "Steps": numeric(basics.get("steps")),
            "Distance km": distance / 1000 if distance is not None else None,
            # Calorie uses 1/1000: field description calls it calories, but raw values
            # match independent minute records and human-scale daily expenditure only then.
            "Active kcal": calorie / 1000 if calorie is not None else None,
            "Floors": numeric(basics.get("floor")),
            "Source notes": "SportsHealth official daily aggregate; workout summaries not added",
        }
    return daily


def extract_body_measurements(
    export_root: Path,
) -> tuple[list[dict[str, Any]], list[str], dict[str, dict[str, Any]]]:
    """Extract date-stamped body records from the FamCare workbook."""
    sources = [p for p in export_root.rglob("*.xlsx") if "famcare-data.xlsx" in p.name.lower()]
    if not sources:
        return [], ["No FamCare Health Detail Data workbook was found."], {}
    book = load_workbook(sources[0], data_only=True, read_only=True)
    sheet = next((s for s in book.worksheets if s.title.lower() == "health detail data"), None)
    if sheet is None:
        return [], ["FamCare workbook has no Health Detail Data sheet."], {}
    headers = [clean(value) for value in next(sheet.iter_rows(min_row=1, max_row=1, values_only=True))]
    records: list[tuple[int, str, dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    exact_duplicates = 0
    account_ids: set[str] = set()
    for row_index, values in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
        row = dict(zip(headers, values, strict=False))
        if clean(row.get("type")) != "10006":
            continue
        account_id = clean(row.get("childHuid"))
        if account_id and account_id.lower() not in {"none", "no data/无数据"}:
            account_ids.add(account_id)
        date = date_from_text(row.get("date"))
        if not date:
            continue
        try:
            payloads = json.loads(str(row.get("data") or ""))
        except (json.JSONDecodeError, TypeError):
            continue
        for payload in payloads if isinstance(payloads, list) else [payloads]:
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError:
                    continue
            if not isinstance(payload, dict) or numeric(payload.get("bodyWeight")) is None:
                continue
            signature = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            if (date, signature) in seen:
                exact_duplicates += 1
                continue
            seen.add((date, signature))
            records.append((row_index, date, payload))
    records.sort(key=lambda item: (item[1], item[0]))
    weights = [float(payload["bodyWeight"]) for _, _, payload in records]
    median_weight = statistics.median(weights) if weights else None
    body: list[dict[str, Any]] = []
    dashboard: dict[str, dict[str, Any]] = {}
    date_indices: dict[str, int] = defaultdict(int)
    for _, date, payload in records:
        date_indices[date] += 1
        weight = numeric(payload.get("bodyWeight"))
        quality_note = ""
        if median_weight is not None and abs(weight - median_weight) > 20:
            quality_note = "Review: >20 kg from export median; may be conflicting or another person's reading"
        body.append({
            "timestamp": "", "local_date": date, "measurement_index": date_indices[date],
            "source": "HUAWEI_FAMCARE-Data.xlsx / Health Detail Data / type 10006",
            "Weight kg": weight, "Height cm": numeric(payload.get("height")), "BMI": numeric(payload.get("bmi")),
            "bodyFatRate_raw": payload.get("bodyFatRate"), "bodyFat_raw": payload.get("bodyFat"),
            "skeletalMusclelMass_raw": payload.get("skeletalMusclelMass"), "muscleMass_raw": payload.get("muscleMass"),
            "visceralFatLevel_raw": payload.get("visceralFatLevel"), "rasm_raw": payload.get("rasm"),
            "waistHipRatio_raw": payload.get("waistHipRatio"), "basalMetabolism_raw": payload.get("basalMetabolism"),
            "moistureRate_raw": payload.get("moistureRate"), "proteinRate_raw": payload.get("proteinRate"),
            "boneSalt_raw": payload.get("boneSalt"), "heartRate_raw": payload.get("heartRate"),
            "conflictFlag": payload.get("conflictFlag"), "pole": payload.get("pole"),
            "weightDivision": payload.get("weightDivision"), "quality_note": quality_note,
            "raw_data_json": json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        })
        if not quality_note:
            dashboard[date] = {
                "Weight kg": weight, "BMI": numeric(payload.get("bmi")),
                "Body fat %": numeric(payload.get("bodyFatRate")),
                "Skeletal muscle kg": numeric(payload.get("skeletalMusclelMass")),
                "Visceral fat index": numeric(payload.get("visceralFatLevel")),
                "Limb SMI kg/m²": numeric(payload.get("rasm")),
                "WHR": numeric(payload.get("waistHipRatio")),
                "BMR kcal/d": numeric(payload.get("basalMetabolism")),
                "Body water %": numeric(payload.get("moistureRate")),
                "Fat-free mass kg": (
                    weight * (1 - numeric(payload.get("bodyFatRate")) / 100)
                    if weight is not None and numeric(payload.get("bodyFatRate")) is not None else None
                ),
                "Source notes": "FamCare dated body record; other BIA values kept raw; no within-day timestamp",
            }
    notes = [
        f"FamCare type 10006 contains {len(body)} distinct body records; {exact_duplicates} exact duplicate payloads were removed.",
        "FamCare stores these records under a childHuid account label, but its child profile and manager-relation sheets contain no mapping to a person's name. The measurements resemble the main profile, but the export does not formally identify the subject." if account_ids else "FamCare body records have no account identifier.",
        "Body readings have calendar dates but no individual weighing times. Timestamp is blank. When a date has multiple valid distinct readings, daily fields use the final source-order reading.",
        "Huawei's Field Description explicitly defines bodyWeight, height and BMI. Other BIA values are retained in raw_data_json and raw columns; their units/scaling are not documented in this export.",
        "Readings more than 20 kg from the export's bodyWeight median are preserved and flagged for review; those records are excluded from daily dashboard values.",
    ]
    return body, notes, dashboard


def find_motion_files(export_root: Path) -> list[Path]:
    return sorted(
        p for p in export_root.rglob("*.json") if "motion path" in str(p.parent).lower()
    )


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
            if previous is None or (numeric(raw.get("version")) or 0) > (numeric(previous.get("version")) or 0):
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
            "time_zone": clean(raw.get("timeZone")), "label": raw.get("label"),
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


def json_number(value: Any, *, integer: bool = False) -> int | float | None:
    result = numeric(value)
    if result is None:
        return None
    if integer and result.is_integer():
        return int(result)
    return result


def build_jsonl_records(
    daily: list[dict[str, Any]], body: list[dict[str, Any]], workouts: list[dict[str, Any]],
    official_daily_dates: set[str],
) -> list[dict[str, Any]]:
    """Build the stable, typed JSONL interchange schema."""
    daily_by_date = {row["Date"]: row for row in daily if row.get("Date")}
    grouped_workouts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for workout in workouts:
        if workout.get("local_date"):
            grouped_workouts[workout["local_date"]].append(workout)

    records: list[dict[str, Any]] = []
    activity_dates = sorted(official_daily_dates | set(grouped_workouts))
    for date in activity_dates:
        source = daily_by_date.get(date, {})
        day_workouts = grouped_workouts.get(date, [])
        records.append({
            "type": "activity", "date": date,
            "steps": json_number(source.get("Steps"), integer=True),
            "distance_km": json_number(source.get("Distance km")),
            "active_kcal": json_number(source.get("Active kcal")),
            "total_burned_kcal": json_number(source.get("Total burned kcal")),
            "floors": json_number(source.get("Floors"), integer=True),
            "resting_hr": json_number(source.get("Resting HR"), integer=True),
            "sleep_h": json_number(source.get("Sleep h")),
            "workout_min": json_number(sum(json_number(row.get("duration_min")) or 0 for row in day_workouts)),
            "workout_count": len(day_workouts),
        })

    for row in body:
        date = row.get("local_date")
        raw_payload = row.get("raw_data_json") or "{}"
        raw_data = json.loads(raw_payload)
        weight = json_number(row.get("Weight kg"))
        body_fat = json_number(raw_data.get("bodyFat"))
        digest = hashlib.sha256(raw_payload.encode("utf-8")).hexdigest()[:20]
        records.append({
            "type": "body", "date": date, "measurement_id": f"body_{date}_{digest}",
            "weight_kg": weight,
            "body_fat_kg": body_fat,
            "fat_free_mass_kg": (
                weight - body_fat if weight is not None and body_fat is not None else None
            ),
            "body_hr": json_number(raw_data.get("heartRate"), integer=True),
            "timestamp": row.get("timestamp") or None,
            "height_cm": json_number(row.get("Height cm")),
            "bmi": json_number(row.get("BMI")),
            "body_fat_pct": json_number(row.get("bodyFatRate_raw")),
            "skeletal_muscle_kg": json_number(row.get("skeletalMusclelMass_raw")),
            "visceral_fat_index": json_number(row.get("visceralFatLevel_raw"), integer=True),
            "limb_smi": json_number(row.get("rasm_raw")),
            "whr": json_number(row.get("waistHipRatio_raw")),
            "bmr_kcal": json_number(row.get("basalMetabolism_raw"), integer=True),
            "body_water_pct": json_number(row.get("moistureRate_raw")),
            "raw_data": raw_data,
            "quality": row.get("quality_note") or None,
        })

    for row in workouts:
        records.append({
            "type": "workout", "record_id": str(row.get("record_id") or "") or None,
            "date": row.get("local_date") or None, "start": row.get("start_time") or None,
            "end": row.get("end_time") or None,
            "data_id": row.get("data_id"),
            "device": row.get("device") or None,
            "time_zone": row.get("time_zone") or None,
            "label": row.get("label"),
            "sport_type": json_number(row.get("sport_type_code"), integer=True),
            "sport_name": row.get("sport_type_name"),
            "duration_min": json_number(row.get("duration_min")),
            "distance_km": json_number(row.get("distance_km")),
            "steps": json_number(row.get("steps"), integer=True),
            "active_kcal": json_number(row.get("active_kcal")),
            "total_kcal": json_number(row.get("total_kcal")),
            "avg_hr": json_number(row.get("avg_hr"), integer=True),
            "min_hr": json_number(row.get("min_hr"), integer=True),
            "max_hr": json_number(row.get("max_hr"), integer=True),
            "avg_pace_sec_per_km": json_number(row.get("avg_pace_sec_per_km")),
            "elevation_gain_m": json_number(row.get("elevation_gain_m")),
            "elevation_loss_m": json_number(row.get("elevation_descent_m")),
        })

    type_order = {"activity": 0, "body": 1, "workout": 2}
    return sorted(records, key=lambda row: (
        row.get("date") or "", type_order[row["type"]],
        row.get("start") or row.get("measurement_id") or "",
    ))


def prepare_export_records(export_root: Path) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Normalize one complete export snapshot without writing an intermediate file."""
    sportshealth = find_sportshealth(export_root)
    daily_map = extract_daily(sportshealth) if sportshealth else {}
    official_daily_dates = set(daily_map)
    workouts, _ = extract_workouts(export_root)
    body, _, body_daily = extract_body_measurements(export_root)
    for date, values in body_daily.items():
        daily_map.setdefault(date, {"Date": date, "Source notes": "FamCare dated health record"})
        daily_map[date].update(values)
    apply_workout_counts(daily_map, workouts)
    daily = [daily_map[key] for key in sorted(daily_map)]
    records = build_jsonl_records(daily, body, workouts, official_daily_dates)
    counts = {
        "activity": sum(row["type"] == "activity" for row in records),
        "body": sum(row["type"] == "body" for row in records),
        "workout": sum(row["type"] == "workout" for row in records),
    }
    return records, counts


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_EXPORTS, help="Folder containing unpacked exports")
    parser.add_argument("--state", type=Path, default=None, help="SQLite state file (default: Exports/.huawei_export_state.sqlite3)")
    parser.add_argument("--dry-run", action="store_true", help="Show actions without writing JSONL or updating state")
    parser.add_argument("--force", action="store_true", help="Reprocess sources even when their files are unchanged")
    parser.add_argument("--full", action="store_true", help="Write complete records instead of a delta")
    args = parser.parse_args()

    root = args.root.resolve()
    if not root.is_dir():
        parser.error(f"Exports directory does not exist: {root}")
    sources = export_sources(root)
    if not sources:
        print(f"No unpacked Huawei export folders found under {root}")
        return 0
    state_path = (args.state or (root / ".huawei_export_state.sqlite3")).resolve()
    if state_path == root or root in state_path.parents and state_path.suffix.lower() != ".sqlite3":
        parser.error("State path must be a SQLite file, not the Exports directory")
    state_path.parent.mkdir(parents=True, exist_ok=True)

    processed = skipped = empty = failures = 0
    print(f"Found {len(sources)} export folder(s)")
    with sqlite3.connect(state_path) as connection:
        initialize_state(connection)
        version = connection.execute(
            "SELECT value FROM metadata WHERE key = 'processor_version'"
        ).fetchone()
        schema_changed = version is None or version[0] != str(JSONL_PROCESSOR_VERSION)
        rebuild = args.force or args.full or schema_changed
        if schema_changed:
            print("JSONL schema updated; rebuilding exports chronologically")
        if not rebuild:
            migrate_existing_baseline(connection, root, sources)

        source_hashes = {source: source_fingerprint(source) for source in sources}
        previous_hashes = {
            row[0]: row[1]
            for row in connection.execute("SELECT source_name, fingerprint FROM processed_sources")
        }
        changed_existing = [
            source.name for source in sources
            if source.name in previous_hashes and previous_hashes[source.name] != source_hashes[source]
        ]
        if changed_existing and not rebuild:
            print(
                "Previously processed source folder(s) changed: "
                + ", ".join(changed_existing)
                + ". Rebuilding exports chronologically."
            )
            rebuild = True

        prepared: dict[Path, list[dict[str, Any]]] = {}
        if rebuild and not args.dry_run:
            try:
                for source in sources:
                    records, _ = prepare_export_records(source)
                    if source_fingerprint(source) != source_hashes[source]:
                        raise RuntimeError(f"Source changed while it was being read: {source.name}")
                    prepared[source] = records
            except Exception as error:
                print(f"FAILED to prepare rebuild; prior state and outputs were left untouched: {error}")
                return 1
            connection.execute("DELETE FROM records")
            connection.execute("DELETE FROM processed_sources")
            connection.commit()

        for source in sources:
            output = root / f"{source.name}.jsonl"
            source_hash = source_hashes[source]
            prior = connection.execute(
                "SELECT fingerprint FROM processed_sources WHERE source_name = ?", (source.name,)
            ).fetchone()
            if not rebuild and prior and prior[0] == source_hash:
                print(f"Unchanged source: {source.name}")
                skipped += 1
                continue
            if args.dry_run:
                print(f"Would compare: {source.name} -> {output.name}")
                continue

            try:
                records = prepared[source] if rebuild else prepare_export_records(source)[0]
                delta = records if args.full else changed_records(connection, records)
                if not delta:
                    if rebuild and output.is_file():
                        output.unlink()
                    mark_source_processed(connection, source, source_hash)
                    print(f"{source.name}: 0 changed records; no file created")
                    empty += 1
                    continue
                save_records_and_state(connection, output, source, source_hash, delta)
                mode = "full" if args.full else "delta"
                print(f"Ready: {output.name} ({len(delta)} {mode} records)")
                processed += 1
            except Exception as error:
                print(f"FAILED: {source.name}: {error}")
                failures += 1

        if not args.dry_run and not failures:
            connection.execute(
                "INSERT OR REPLACE INTO metadata VALUES ('processor_version', ?)",
                (str(JSONL_PROCESSOR_VERSION),),
            )
            connection.commit()

    print(f"Done: files={processed}, unchanged={skipped}, zero-delta={empty}, failed={failures}")
    return 1 if failures else 0


def source_files(folder: Path) -> list[Path]:
    return sorted((path for path in folder.rglob("*") if path.is_file()), key=lambda p: p.as_posix().casefold())


def is_export_folder(folder: Path) -> bool:
    return any(path.name.casefold() in SUPPORTED_SOURCE_FILES for path in folder.rglob("*"))


def export_sources(root: Path) -> list[Path]:
    sources = [
        folder for folder in root.iterdir()
        if folder.is_dir() and not folder.name.casefold().startswith("prepared") and is_export_folder(folder)
    ]
    return sorted(sources, key=lambda path: path.name.casefold())


def source_fingerprint(folder: Path) -> str:
    entries = []
    for path in source_files(folder):
        stat = path.stat()
        entries.append((path.relative_to(folder).as_posix(), stat.st_size, stat.st_mtime_ns))
    payload = json.dumps(entries, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_key(record: dict[str, Any]) -> str:
    kind = record["type"]
    if kind == "activity":
        identity = record["date"]
    elif kind == "body":
        identity = record.get("measurement_id")
    else:
        identity = record.get("record_id") or "|".join(
            str(record.get(field) or "") for field in ("date", "start", "sport_type")
        )
    if not identity:
        raise ValueError(f"Cannot identify {kind} record: {record}")
    return f"{kind}:{identity}"


def canonical_record(record: dict[str, Any]) -> tuple[str, str]:
    payload = json.dumps(record, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return digest, payload


def initialize_state(connection: sqlite3.Connection) -> None:
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS records (
            record_key TEXT PRIMARY KEY,
            record_type TEXT NOT NULL,
            record_date TEXT,
            fingerprint TEXT NOT NULL,
            payload TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS processed_sources (
            source_name TEXT PRIMARY KEY,
            fingerprint TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS metadata (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with path.open(encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            record = json.loads(line)
            if not isinstance(record, dict) or record.get("type") not in {"activity", "body", "workout"}:
                raise ValueError(f"Invalid JSONL record in {path.name}:{line_number}")
            rows.append(record)
    return rows


def migrate_existing_baseline(connection: sqlite3.Connection, root: Path, sources: list[Path]) -> None:
    """Rebuild cumulative state by applying existing full exports and deltas in order."""
    if connection.execute("SELECT 1 FROM records LIMIT 1").fetchone():
        return
    candidates = []
    for source in sources:
        output = root / f"{source.name}.jsonl"
        if output.is_file():
            candidates.append((source, output))
    if not candidates:
        return

    candidates.sort(key=lambda item: item[0].name.casefold())
    connection.execute("BEGIN IMMEDIATE")
    loaded_files = 0
    loaded_rows = 0
    valid_sources: set[str] = set()
    for source_folder, output in candidates:
        try:
            rows = load_jsonl(output)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            print(f"Skipping invalid prior output {output.name}: {error}")
            continue
        for record in rows:
            record_id = record_key(record)
            digest, payload = canonical_record(record)
            connection.execute(
                "INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?)",
                (record_id, record["type"], record.get("date"), digest, payload),
            )
        loaded_files += 1
        loaded_rows += len(rows)
        valid_sources.add(source_folder.name)

    for source_folder, output in candidates:
        if source_folder.name not in valid_sources:
            continue
        latest_source = max((path.stat().st_mtime_ns for path in source_files(source_folder)), default=0)
        if output.stat().st_mtime_ns >= latest_source:
            connection.execute(
                "INSERT OR REPLACE INTO processed_sources VALUES (?, ?)",
                (source_folder.name, source_fingerprint(source_folder)),
            )
    connection.commit()
    cumulative = connection.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    print(
        f"Rebuilt state from {loaded_files} existing JSONL file(s): "
        f"{loaded_rows} rows applied, {cumulative} cumulative records"
    )


def changed_records(connection: sqlite3.Connection, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    changed = []
    for record in records:
        key = record_key(record)
        digest, _ = canonical_record(record)
        previous = connection.execute(
            "SELECT fingerprint FROM records WHERE record_key = ?", (key,)
        ).fetchone()
        if previous is None or previous[0] != digest:
            changed.append(record)
    return changed


def save_records_and_state(
    connection: sqlite3.Connection,
    output: Path,
    source: Path,
    source_hash: str,
    records: list[dict[str, Any]],
) -> None:
    """Write the JSONL atomically, then upsert its records and source fingerprint."""
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=output.parent,
            prefix=f".{output.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary_path = Path(handle.name)
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
                handle.write("\n")
        temporary_path.replace(output)
        connection.execute("BEGIN IMMEDIATE")
        for record in records:
            key = record_key(record)
            digest, payload = canonical_record(record)
            connection.execute(
                "INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?, ?)",
                (key, record["type"], record.get("date"), digest, payload),
            )
        connection.execute(
            "INSERT OR REPLACE INTO processed_sources VALUES (?, ?)", (source.name, source_hash)
        )
        connection.commit()
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


def mark_source_processed(connection: sqlite3.Connection, source: Path, source_hash: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO processed_sources VALUES (?, ?)", (source.name, source_hash)
    )
    connection.commit()


if __name__ == "__main__":
    raise SystemExit(main())
