"""Read the account's private cloud using a locally captured Huawei Health session."""

import argparse
import copy
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from filelock import FileLock

from .storage import read_json, write_json

STREAMS = {
    "heart_rate": ("health/getHealthData", 7),
    "sleep_stages": ("health/getHealthData", 9),
    "stress": ("health/getHealthData", 11),
    "exercise_intensity": ("health/getHealthData", 12),
    "spo2": ("health/getHealthData", 16),
    "weight": ("health/getHealthData", 10006),
    "sleep": ("health/getHealthData", 500005),
    "hrv": ("health/getHealthData", 500044),
    "sleep_details": ("sequence/getSampleSequenceByTime", 700013),
    "rri": ("sequence/getSampleSequenceByTime", 700021),
    "arrhythmia_ppg": ("sequence/getSampleSequenceByTime", 700004),
}


def checked(response):
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict) or str(data.get("resultCode")) != "0":
        raise RuntimeError("Huawei rejected the request; no successful export was recorded")
    return data


def detail_records(data):
    # Observed for a day without sleep: Huawei returns only {resultCode: 0}.
    # Keep the original response on disk, but accept this exact empty shape.
    if set(data) == {"resultCode"} and str(data["resultCode"]) == "0":
        return []
    if not isinstance(data.get("detailInfos"), list):
        raise RuntimeError("Missing detailInfos; export was not completed")
    return data["detailInfos"]


def origin(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith((".dbankcloud.ru", ".dbankcloud.com", ".hicloud.com"))
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Unexpected Huawei endpoint")
    return f"https://{parsed.netloc}"


def export(session_path, output, days=7, client=None):
    if not 1 <= days <= 365:
        raise ValueError("days must be between 1 and 365")
    session_path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(session_path) + ".lock"):
        session = read_json(session_path)
        request = session["request"]
        auth = session["authentication"]
        base = origin(request["url"])
        refresh_url = auth["refresh_url"]
        origin(refresh_url)
        owned = client is None
        client = client or httpx.Client(timeout=60, follow_redirects=False)
        try:
            headers = dict(request["headers"])
            headers["x-ts"] = str(int(time.time() * 1000))
            refreshed = checked(
                client.post(
                    refresh_url,
                    headers=headers,
                    json={
                        "refreshToken": auth["refresh_token"],
                        "appId": auth["app_id"],
                    },
                )
            )
            request["body"]["token"] = refreshed["accessToken"]
            auth["refresh_token"] = refreshed.get("refreshToken") or auth["refresh_token"]
            auth["accessTokenExpireTime"] = refreshed.get("accessTokenExpireTime")
            # Persist rotated credentials before any subsequent request can fail.
            write_json(session_path, session)
            now = datetime.now(UTC)
            previous = read_json(output / "last-success.json", {})
            if previous.get("completed_at"):
                elapsed = (now - datetime.fromisoformat(previous["completed_at"])).days
                days = min(365, max(days, elapsed + 7))
            counts = {}
            device_codes = set()
            local_now = now.astimezone(ZoneInfo("Asia/Yerevan"))
            stats_body = copy.deepcopy(request["body"])
            for key in ("type", "queryType", "dataType"):
                stats_body.pop(key, None)
            stats_body.update(
                startTime=int((local_now - timedelta(days=days)).strftime("%Y%m%d")),
                endTime=int(local_now.strftime("%Y%m%d")),
                dataSource=2,
                ts=int(time.time() * 1000),
            )
            stats = checked(
                client.post(
                    base + "/dataQuery/sport/v2/getSportsStat", headers=headers, json=stats_body
                )
            )
            if not isinstance(stats.get("sportStat"), list):
                raise RuntimeError("Missing daily activity aggregates")
            write_json(output / "daily_stats" / f"{local_now.date()}.json", stats)
            counts["daily_stats"] = len(stats["sportStat"])
            for offset in range(days, -1, -1):
                day = (now - timedelta(days=offset)).replace(
                    hour=0, minute=0, second=0, microsecond=0
                )
                end = min(day + timedelta(days=1), now)
                for name, (endpoint, kind) in STREAMS.items():
                    body = copy.deepcopy(request["body"])
                    body.update(
                        type=kind,
                        startTime=str(int(day.timestamp() * 1000)),
                        endTime=str(int(end.timestamp() * 1000)),
                        ts=int(time.time() * 1000),
                    )
                    data = checked(
                        client.post(base + "/dataQuery/" + endpoint, headers=headers, json=body)
                    )
                    try:
                        rows = detail_records(data)
                    except RuntimeError:
                        raise RuntimeError(f"Invalid records for {name} on {day.date()}") from None
                    write_json(output / day.date().isoformat() / f"{name}.json", data)
                    counts[name] = counts.get(name, 0) + len(rows)
                body.pop("type", None)
                activity = checked(
                    client.post(
                        base + "/dataQuery/sport/getSportsDataByTime", headers=headers, json=body
                    )
                )
                if not isinstance(activity.get("detailInfos"), list):
                    raise RuntimeError("Missing activity records")
                write_json(output / day.date().isoformat() / "activity.json", activity)
                counts["activity"] = counts.get("activity", 0) + len(activity["detailInfos"])
                device_codes.update(
                    row["deviceCode"] for row in activity["detailInfos"] if "deviceCode" in row
                )
            # Paths are versioned rather than date based. Read every page, preserving deletions.
            for index, code in enumerate(sorted(device_codes)):
                version = 0
                for page in range(1000):
                    body = copy.deepcopy(request["body"])
                    for key in ("type", "queryType", "startTime", "endTime"):
                        body.pop(key, None)
                    body.update(
                        deviceCode=code,
                        version=str(version),
                        condition="all",
                        ts=int(time.time() * 1000),
                    )
                    paths = checked(
                        client.post(
                            base + "/dataQuery/path/getMotionPathByVersion",
                            headers=headers,
                            json=body,
                        )
                    )
                    # Observed terminal page: {resultCode: 0, currentVersion: 0}.
                    if "detailInfos" not in paths and str(paths.get("currentVersion")) == "0":
                        write_json(output / "workouts" / str(index) / f"{page}.json", paths)
                        break
                    if not isinstance(paths.get("detailInfos"), list):
                        raise RuntimeError("Missing workout records")
                    write_json(output / "workouts" / str(index) / f"{page}.json", paths)
                    counts["workouts"] = counts.get("workouts", 0) + len(paths["detailInfos"])
                    if not paths["detailInfos"] and not paths.get("deleteInfos"):
                        break
                    next_version = int(paths["currentVersion"])
                    if next_version <= version:
                        raise RuntimeError("Workout pagination did not advance")
                    version = next_version
                else:
                    raise RuntimeError("Workout pagination limit reached")
            write_json(
                output / "last-success.json",
                {
                    "completed_at": now.isoformat(),
                    "counts": counts,
                    "streams": list(counts),
                    "scope": "Verified streams only; other categories still under investigation",
                },
            )
            return counts
        finally:
            if owned:
                client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", type=Path, default=Path("data/private_session.json"))
    parser.add_argument("--output", type=Path, default=Path("data/private_cloud"))
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args()
    try:
        print(export(args.session, args.output, args.days))
    except RuntimeError as exc:
        parser.exit(1, f"Export failed: {exc}\n")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Export failed ({type(exc).__name__}). Check session or response locally.\n")


if __name__ == "__main__":
    main()
