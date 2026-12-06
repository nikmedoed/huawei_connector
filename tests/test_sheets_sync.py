import json

import httpx
import pytest

from huawei_health_export.sheets_sync import build_payload, send, serial
from huawei_health_export.storage import read_json, write_json


def test_date_keys_units_and_duplicate_versions(tmp_path):
    day = "2026-10-06"
    timestamp = 1791230400000  # 2026-10-05 20:00 UTC = local midnight.
    weight = {
        "bodyWeight": 98,
        "bodyFatRate": 26,
        "skeletalMusclelMass": 39,
        "visceralFatLevel": 13,
        "rasm": 9,
        "waistHipRatio": 0.93,
        "basalMetabolism": 1930,
        "moistureRate": 54,
    }
    row = {
        "recordId": "weight-one",
        "startTime": timestamp,
        "version": 1,
        "samplePoints": [{"key": "WEIGHT_BODYFAT_BROAD", "value": json.dumps(weight)}],
    }
    write_json(tmp_path / "2026-10-05/weight.json", {"detailInfos": [row]})
    write_json(tmp_path / "2026-10-06/weight.json", {"detailInfos": [row]})
    summary = {
        "sportType": 257,
        "totalTime": 600000,
        "totalDistance": 1000,
        "totalSteps": 1400,
        "totalCalories": 100000,
        "mExtendTrackDataMap": {"activeCalorie": 80000},
        "creepingWave": 150,
        "mTotalDescent": 120,
        "avgHeartRate": 110,
        "maxHeartRate": 130,
    }
    workout = {
        "recordId": "workout-one",
        "version": 1,
        "startTime": timestamp,
        "attribute": "HW_EXT_TRACK_DETAIL@isprivate gps&&HW_EXT_TRACK_SIMPLIFY@is"
        + json.dumps(summary),
    }
    write_json(tmp_path / "workouts/0/0.json", {"detailInfos": [workout]})
    # Huawei merged daily totals use dataId=0 for every day: never key them by dataId.
    stats = [
        {
            "dataId": 0,
            "recordDay": day,
            "version": 1,
            "sportType": 0,
            "dataSource": 999,
            "sportBasicInfo": {"steps": 5000, "distance": 3500, "calorie": 300000},
        }
        for day in [20261006, 20261007]
    ]
    write_json(tmp_path / "daily_stats/2026-10-08.json", {"sportStat": stats})
    payload = build_payload(tmp_path, through="2026-10-07")
    rows = payload["sheets"]
    assert rows["Вес"]["rows"][0][:6] == [serial(day), 1, 98, 98, 98, 1]
    assert rows["Вес"]["rows"][0][12] == 54
    assert rows["Тренировки"]["rows"][0][4:12] == [10, 1, 1400, 80, 110, 130, 15, 12]
    assert len(rows["Активность"]["rows"]) == 2
    assert rows["Активность"]["rows"][0][1:9] == [5000, 3.5, 300, 10, 1, 10, 15, "тренировка"]
    assert "private gps" not in json.dumps(payload)


def test_delete_tombstone_and_unmerged_totals(tmp_path):
    write_json(
        tmp_path / "workouts/0/0.json",
        {
            "detailInfos": [{"recordId": "deleted", "version": 1, "startTime": 1791230400000}],
            "deleteInfos": [{"recordId": "deleted", "version": 2}],
        },
    )
    assert build_payload(tmp_path, through="2026-10-07")["sheets"]["Тренировки"]["rows"] == []
    write_json(
        tmp_path / "daily_stats/0.json",
        {"sportStat": [{"recordDay": 20261006, "sportType": 0, "dataSource": 1}]},
    )
    with pytest.raises(ValueError, match="Unmerged"):
        build_payload(tmp_path, through="2026-10-07")


def test_response_redirect_does_not_repost_credentials(tmp_path):
    config = tmp_path / "config.json"
    write_json(
        config, {"token": "private", "webhook_url": "https://script.google.com/macros/s/id/exec"}
    )
    calls = []

    def handle(request):
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(
                302,
                headers={"location": "https://script.googleusercontent.com/macros/echo?id=result"},
            )
        assert request.content == b""
        return httpx.Response(200, json={"ok": True, "counts": {}})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        send(config, tmp_path / "raw", client)
    assert [c.method for c in calls] == ["POST", "GET"]
    saved = read_json(tmp_path / "sheets-last-success.json")
    assert "private" not in json.dumps(saved)


def test_rejected_import_does_not_mark_success(tmp_path):
    config = tmp_path / "config.json"
    write_json(
        config, {"token": "private", "webhook_url": "https://script.google.com/macros/s/id/exec"}
    )
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": False}))
    ) as client, pytest.raises(RuntimeError):
        send(config, tmp_path / "raw", client)
    assert not (tmp_path / "sheets-last-success.json").exists()
