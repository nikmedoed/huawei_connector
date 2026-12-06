"""Normalize private-cloud records for the existing Cut to 90 workbook."""

import argparse
import hashlib
import json
import math
import statistics
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from filelock import FileLock

from .storage import read_json, write_json

TZ = ZoneInfo("Asia/Yerevan")
HEADERS = {
    "Вес": [
        "Дата",
        "Замеров",
        "Вес min",
        "Вес max",
        "Вес день",
        "BIA",
        "Жир %",
        "Мышцы кг",
        "Висц. жир",
        "SMI",
        "WHR",
        "BMR",
        "Вода %",
        "Примечание",
    ],
    "Активность": [
        "Дата",
        "Шаги",
        "Км",
        "Active kcal",
        "Тренировка мин",
        "Тренировок",
        "Самая длинная мин",
        "Набор м",
        "Нагрузка",
    ],
    "Тренировки": [
        "Дата",
        "Старт",
        "Тип",
        "Код",
        "Мин",
        "Км",
        "Шаги",
        "Active kcal",
        "Avg HR",
        "Max HR",
        "Набор м",
        "Спуск м",
        "Метка",
    ],
}
SPORT_NAMES = {257: "Outdoor walking", 258: "Outdoor running", 260: "Hiking"}


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def scaled(value, divisor):
    value = number(value)
    return None if value is None or value < 0 else value / divisor


def serial(day):
    return (date.fromisoformat(day) - date(1899, 12, 30)).days


def local_day(stamp):
    return datetime.fromtimestamp(int(stamp) / 1000, UTC).astimezone(TZ).date().isoformat()


def records(paths, field="detailInfos"):
    """Select the latest version per record, applying versioned deletion tombstones."""
    selected = {}
    deleted = {}
    for path in sorted(paths):
        payload = read_json(path)
        for row in payload.get("deleteInfos", []):
            key = str(row.get("recordId") or row.get("dataId") or row.get("startTime"))
            deleted[key] = max(deleted.get(key, -1), int(row.get("version", 0)))
        for row in payload.get(field, []):
            if field == "sportStat":
                key = str(
                    (
                        row["recordDay"],
                        row.get("sportType"),
                        row.get("dataSource"),
                        row.get("deviceCode"),
                    )
                )
            else:
                key = str(row.get("recordId") or row.get("dataId") or row.get("startTime"))
            rank = (int(row.get("version", 0)), int(row.get("modifiedTime", 0)))
            if key not in selected or rank > selected[key][0]:
                selected[key] = (rank, row)
    return [row for key, (rank, row) in selected.items() if rank[0] > deleted.get(key, -1)]


def workout_summary(row):
    if row.get("summaryData"):
        return json.loads(row["summaryData"])
    attribute = row.get("attribute") or ""
    marker = "&&HW_EXT_TRACK_SIMPLIFY@is"
    if marker in attribute:
        return json.loads(attribute.split(marker, 1)[1])
    raise ValueError("Workout summary is missing; do not invent detailed metrics")


def build_payload(root, since="2026-10-06", through=None):
    through = through or (datetime.now(TZ).date() - timedelta(days=1)).isoformat()
    weight_by_day = defaultdict(list)
    for row in records(root.glob("*/weight.json")):
        day = local_day(row["startTime"])
        if not since <= day <= through:
            continue
        for point in row.get("samplePoints", []):
            if point.get("key") == "WEIGHT_BODYFAT_BROAD":
                data = json.loads(point["value"])
                weight = number(data.get("bodyWeight"))
                if weight is not None and weight > 0:
                    weight_by_day[day].append(data)
    weights = []
    for day, readings in sorted(weight_by_day.items()):
        values = [number(r["bodyWeight"]) for r in readings]
        bia = [r for r in readings if (number(r.get("bodyFatRate")) or 0) > 0]
        metrics = []
        for key in [
            "bodyFatRate",
            "skeletalMusclelMass",
            "visceralFatLevel",
            "rasm",
            "waistHipRatio",
            "basalMetabolism",
            "moistureRate",
        ]:
            valid = [v for r in bia if (v := number(r.get(key))) is not None and v > 0]
            metrics.append(statistics.mean(valid) if valid else None)
        note = "Huawei cloud; " + ("без BIA" if not bia else "среднее BIA")
        day_weight = (min(values) + max(values)) / 2
        weights.append(
            [
                serial(day),
                len(values),
                min(values),
                max(values),
                day_weight,
                len(bia),
                *metrics,
                note,
            ]
        )
    workouts = []
    workouts_by_day = defaultdict(list)
    for row in records(root.glob("workouts/*/*.json")):
        day = local_day(row["startTime"])
        if not since <= day <= through:
            continue
        summary = workout_summary(row)
        if summary.get("mDuplicated") or summary.get("abnormalTrack"):
            continue
        code = int(summary["sportType"])
        active = summary.get("mExtendTrackDataMap", {}).get("activeCalorie")
        start = datetime.fromtimestamp(int(row["startTime"]) / 1000, UTC).astimezone(TZ)
        values = [
            serial(day),
            start.isoformat(timespec="seconds"),
            SPORT_NAMES.get(code, f"Unknown ({code})"),
            code,
            scaled(summary.get("totalTime"), 60000),
            scaled(summary.get("totalDistance"), 1000),
            number(summary.get("totalSteps")),
            scaled(active, 1000),
            number(summary.get("avgHeartRate")),
            number(summary.get("maxHeartRate")),
            scaled(summary.get("creepingWave"), 10),
            scaled(summary.get("mTotalDescent"), 10),
            "",
        ]
        workouts.append(values)
        workouts_by_day[day].append(values)
    workouts.sort(key=lambda r: r[1])
    # Request dataSource=2 returns the merged daily record (dataSource=999), sportType=0.
    daily = {}
    for row in records(root.glob("daily_stats/*.json"), "sportStat"):
        raw_day = str(row["recordDay"])
        day = f"{raw_day[:4]}-{raw_day[4:6]}-{raw_day[6:8]}"
        if since <= day <= through and int(row.get("sportType", -1)) == 0:
            if int(row.get("dataSource", -1)) != 999:
                raise ValueError("Unmerged daily totals must not be summed across devices")
            previous = daily.get(day)
            if previous is None or int(row.get("version", 0)) > int(previous.get("version", 0)):
                daily[day] = row
    activities = []
    for day in sorted(set(daily) | set(workouts_by_day)):
        basics = daily.get(day, {}).get("sportBasicInfo", {})
        sessions = workouts_by_day[day]
        durations = [r[4] for r in sessions if r[4] is not None]
        gains = [r[10] for r in sessions if r[10] is not None]
        activities.append(
            [
                serial(day),
                number(basics.get("steps")),
                scaled(basics.get("distance"), 1000),
                scaled(basics.get("calorie"), 1000),
                sum(durations),
                len(sessions),
                max(durations, default=0),
                sum(gains) if len(gains) == len(sessions) else None,
                "тренировка" if sessions else "",
            ]
        )
    return {
        "schema": 1,
        "since": since,
        "through": through,
        "sheets": {
            "Вес": {"headers": HEADERS["Вес"], "rows": weights},
            "Активность": {"headers": HEADERS["Активность"], "rows": activities},
            "Тренировки": {"headers": HEADERS["Тренировки"], "rows": workouts},
        },
    }


def send(config_path, root, client=None):
    config = read_json(config_path)
    url = config["webhook_url"]
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != "script.google.com"
        or not parsed.path.endswith("/exec")
    ):
        raise ValueError("Expected the deployed Google Apps Script endpoint")
    payload = build_payload(root, config.get("since", "2026-10-06"))
    owned = client is None
    client = client or httpx.Client(timeout=180, follow_redirects=False)
    try:
        counts = {name: {"inserted": 0, "updated": 0} for name in HEADERS}
        maximum = max(len(spec["rows"]) for spec in payload["sheets"].values())
        for offset in range(0, max(maximum, 1), 200):
            batch = {
                **payload,
                "timestamp": int(time.time()),
                "token": config["token"],
                "sheets": {
                    name: {**spec, "rows": spec["rows"][offset : offset + 200]}
                    for name, spec in payload["sheets"].items()
                },
            }
            response = client.post(url, json=batch)
            # Follow the response with GET only; never resend credentials on a redirect.
            if response.status_code in (302, 303):
                target = response.headers.get("location", "")
                redirect = urlsplit(target)
                if (
                    redirect.scheme != "https"
                    or redirect.hostname != "script.googleusercontent.com"
                ):
                    raise RuntimeError("Unexpected webhook redirect")
                response = client.get(target)
            response.raise_for_status()
            result = response.json()
            if result.get("ok") is not True:
                raise RuntimeError("Sheet receiver rejected the import")
            for name, spec in batch["sheets"].items():
                ack = result.get("counts", {}).get(name, {"inserted": 0, "updated": 0})
                if ack["inserted"] + ack["updated"] != len(spec["rows"]):
                    raise RuntimeError("Receiver did not acknowledge every row")
                for operation in ("inserted", "updated"):
                    counts[name][operation] += ack[operation]
        result = {"ok": True, "counts": counts}
        write_json(
            root.parent / "sheets-last-success.json",
            {
                "completed_at": datetime.now(UTC).isoformat(),
                "result": result,
                "payload_hash": hashlib.sha256(
                    json.dumps(payload["sheets"], sort_keys=True).encode()
                ).hexdigest(),
            },
        )
        return result
    finally:
        if owned:
            client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("data/sheets_config.json"))
    parser.add_argument("--input", type=Path, default=Path("data/private_cloud"))
    parser.add_argument(
        "--prepare", type=Path, help="Write a credential-free preview instead of sending"
    )
    args = parser.parse_args()
    with FileLock(str(args.config) + ".lock"):
        if args.prepare:
            payload = build_payload(args.input)
            write_json(args.prepare, payload)
            print({name: len(sheet["rows"]) for name, sheet in payload["sheets"].items()})
        else:
            print(send(args.config, args.input))


if __name__ == "__main__":
    main()
