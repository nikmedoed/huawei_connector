import json
from pathlib import Path

import httpx
import pytest

from huawei_health_export.private_cloud import STREAMS, detail_records, export, origin
from huawei_health_export.storage import read_json, write_json


def seed(path: Path):
    write_json(
        path,
        {
            "request": {
                "url": "https://sportdata-drru.things.dbankcloud.ru/dataQuery/health/getHealthData",
                "headers": {},
                "body": {"token": "old", "queryType": 2, "dataType": 2},
            },
            "authentication": {
                "refresh_url": "https://healthcommon-drru.things.dbankcloud.ru/commonAbility/userAccessToken/refresh",
                "refresh_token": "old-refresh",
                "app_id": "10414141",
            },
        },
    )


def test_refresh_rotation_survives_failed_export(tmp_path):
    session = tmp_path / "session.json"
    seed(session)

    def handle(request):
        if request.url.path.endswith("refresh"):
            return httpx.Response(
                200, json={"resultCode": 0, "accessToken": "new", "refreshToken": "rotated"}
            )
        assert json.loads(request.content)["token"] == "new"
        return httpx.Response(200, json={"resultCode": 1001})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client, pytest.raises(RuntimeError):
        export(session, tmp_path / "out", 1, client)
    assert read_json(session)["authentication"]["refresh_token"] == "rotated"
    assert not (tmp_path / "out/last-success.json").exists()


def test_complete_raw_fields_preserved(tmp_path):
    session = tmp_path / "session.json"
    seed(session)
    row = {"samplePoints": [{"value": '{"leftArmFatMass": 0.5}'}], "unknown": [1, 2]}

    def handle(request):
        if request.url.path.endswith("refresh"):
            return httpx.Response(200, json={"resultCode": 0, "accessToken": "new"})
        if request.url.path.endswith("getSportsStat"):
            return httpx.Response(200, json={"resultCode": 0, "sportStat": [row]})
        return httpx.Response(200, json={"resultCode": 0, "detailInfos": [row]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        counts = export(session, tmp_path / "out", 1, client)
    assert counts == {**dict.fromkeys([*STREAMS, "activity"], 2), "daily_stats": 1}
    for path in (tmp_path / "out").glob("*/weight.json"):
        assert read_json(path)["detailInfos"] == [row]


def test_untrusted_origin_rejected():
    with pytest.raises(ValueError):
        origin("https://dbankcloud.ru.attacker.example/path")


def test_explicit_empty_success_without_details(tmp_path):
    session = tmp_path / "session.json"
    seed(session)

    def handle(request):
        if request.url.path.endswith("refresh"):
            return httpx.Response(200, json={"resultCode": 0, "accessToken": "new"})
        if request.url.path.endswith("getSportsStat"):
            return httpx.Response(200, json={"resultCode": 0, "sportStat": []})
        if request.url.path.endswith("getSportsDataByTime"):
            return httpx.Response(200, json={"resultCode": 0, "detailInfos": []})
        return httpx.Response(200, json={"resultCode": 0})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        counts = export(session, tmp_path / "out", 1, client)
    assert all(count == 0 for count in counts.values())
    assert (tmp_path / "out/last-success.json").exists()
    assert all(read_json(p) == {"resultCode": 0} for p in (tmp_path / "out").glob("*/sleep.json"))


@pytest.mark.parametrize("data", [{}, {"resultCode": 1}, {"resultCode": 0, "detailInfos": None},
                                  {"resultCode": 0, "unexpected": True}])
def test_missing_details_in_other_shapes_rejected(data):
    with pytest.raises(RuntimeError):
        detail_records(data)


@pytest.mark.parametrize("terminal", [True, False])
def test_workout_pagination(tmp_path, terminal):
    session = tmp_path / "session.json"
    seed(session)
    pages = []

    def handle(request):
        if request.url.path.endswith("refresh"):
            return httpx.Response(200, json={"resultCode": 0, "accessToken": "new"})
        if request.url.path.endswith("getSportsStat"):
            return httpx.Response(200, json={"resultCode": 0, "sportStat": []})
        if "/path/" in request.url.path:
            version = json.loads(request.content)["version"]
            pages.append(version)
            if version == "0":
                return httpx.Response(
                    200,
                    json={
                        "resultCode": 0,
                        "currentVersion": 10,
                        "detailInfos": [{"dataId": "workout"}],
                    },
                )
            if terminal:
                return httpx.Response(200, json={"resultCode": 0, "currentVersion": 0})
            return httpx.Response(
                200,
                json={
                    "resultCode": 0,
                    "currentVersion": 10,
                    "detailInfos": [{"dataId": "workout"}],
                },
            )
        return httpx.Response(200, json={"resultCode": 0, "detailInfos": [{"deviceCode": "1"}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        if terminal:
            assert export(session, tmp_path / "out", 1, client)["workouts"] == 1
        else:
            with pytest.raises(RuntimeError, match="did not advance"):
                export(session, tmp_path / "out", 1, client)
            assert not (tmp_path / "out/last-success.json").exists()
    assert pages == ["0", "10"]
