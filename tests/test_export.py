import json
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from huawei_health_export.api import APIError, HealthAPI
from huawei_health_export.auth import Auth
from huawei_health_export.config import Config
from huawei_health_export.exporter import export, plan
from huawei_health_export.periods import resolve_period
from huawei_health_export.storage import read_json, write_json

NOW = datetime(2026, 9, 16, 12, tzinfo=UTC)


@pytest.fixture
def config(tmp_path):
    return Config(
        tmp_path,
        "Asia/Yerevan",
        3,
        tmp_path / "exports",
        tmp_path / "data",
        "https://health-api.cloud.huawei.com/healthkit/v2",
        "client",
        "secret",
        "http://127.0.0.1:8765/callback",
        ["https://www.huawei.com/healthkit/step.read"],
        [
            {
                "name": "steps",
                "kind": "samples",
                "data_type": "com.huawei.continuous.steps.delta",
            }
        ],
        ["com.huawei.instantaneous.exercise_heart_rate"],
        True,
    )


def test_first_run_seven_full_days_plus_today():
    period = resolve_period(NOW, "Asia/Yerevan")
    days = list(period.days())
    assert len(days) == 8
    assert days[0].start.isoformat() == "2026-09-09T00:00:00+04:00"
    assert days[-1].end.isoformat() == "2026-09-16T16:00:00+04:00"


def test_explicit_inclusive_range_and_since():
    period = resolve_period(NOW, "Asia/Yerevan", "2026-09-01", "2026-09-02")
    assert len(list(period.days())) == 2
    assert period.end.isoformat() == "2026-09-03T00:00:00+04:00"
    assert len(list(resolve_period(NOW, "Asia/Yerevan", "2026-09-15").days())) == 2


@pytest.mark.parametrize(
    "start,end",
    [
        (None, "2026-09-10"),
        ("2026-09-17", None),
        ("2026-09-05", "2026-09-04"),
        ("bad", None),
        ("2013-12-31", None),
    ],
)
def test_bad_period(start, end):
    with pytest.raises(ValueError):
        resolve_period(NOW, "Asia/Yerevan", start, end)


@pytest.mark.parametrize("day,hours", [("2026-03-29", 23), ("2026-10-25", 25)])
def test_dst_calendar_days(day, hours):
    period = resolve_period(datetime(2026, 12, 1, tzinfo=UTC), "Europe/Berlin", day, day)
    assert (period.end.timestamp() - period.start.timestamp()) / 3600 == hours


class FakeAPI:
    def collect(self, stream, day):
        return [
            {
                "group": [
                    {
                        "startTime": int(day.start.timestamp() * 1000),
                        "sampleSet": [
                            {
                                "samplePoints": [
                                    {"value": [{"fieldName": "steps", "integerValue": 123}]}
                                ]
                            }
                        ],
                    }
                ]
            }
        ]

    def workouts(self, day):
        return [{"activityRecord": [{"id": "workout-1", "unknownFutureField": {"keep": True}}]}]


def test_success_checkpoint_and_raw_fields(config):
    path = export(config, FakeAPI(), now=NOW)
    data = read_json(path)
    assert data["complete"] is True
    assert "health_2026-09-09_2026-09-16_" in path.name
    assert data["days"][0]["streams"]["workouts"][0]["activityRecord"][0]["unknownFutureField"] == {
        "keep": True
    }
    checkpoint = read_json(config.state / "checkpoint.json")
    assert checkpoint["last_success_end"] == "2026-09-16T16:00:00+04:00"
    next_period, _ = plan(config, now=datetime(2026, 9, 18, 12, tzinfo=UTC))
    assert str(next_period.start.date()) == "2026-09-13"


def test_manual_export_does_not_skip_pending_days(config):
    export(config, FakeAPI(), now=NOW)
    old = read_json(config.state / "checkpoint.json")
    export(config, FakeAPI(), since="2026-09-01", until="2026-09-02", now=NOW)
    assert read_json(config.state / "checkpoint.json") == old


def test_failed_export_keeps_checkpoint_and_partial(config):
    export(config, FakeAPI(), now=NOW)
    old = read_json(config.state / "checkpoint.json")

    class Broken(FakeAPI):
        def workouts(self, day):
            raise APIError("denied")

    with pytest.raises(APIError):
        export(config, Broken(), now=NOW)
    assert read_json(config.state / "checkpoint.json") == old
    partial = list(config.output.glob("*.partial.json"))
    assert len(partial) == 1
    assert read_json(partial[0])["complete"] is False
    assert read_json(partial[0])["days"][0]["streams"]["steps"]


def test_profile_change_and_reauth_reset_cursor(config):
    write_json(config.state / "tokens.json", {"session": "old"})
    export(config, FakeAPI(), now=NOW)
    write_json(config.state / "tokens.json", {"session": "new"})
    assert str(plan(config, now=NOW)[0].start.date()) == "2026-09-09"
    config.timezone = "UTC"
    assert str(plan(config, now=NOW)[0].start.date()) == "2026-09-09"


class FakeAuth:
    def __init__(self):
        self.refreshed = False

    def token(self, force=False):
        if force:
            self.refreshed = True
        return "new" if self.refreshed else "old"


def test_api_retry_and_refresh(config):
    statuses = iter([429, 401, 200])
    requests, sleeps = [], []

    def handler(request):
        requests.append(request)
        status = next(statuses)
        return httpx.Response(status, json={"group": []}, headers={"Retry-After": "1"})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = HealthAPI(config, client, FakeAuth(), sleep=sleeps.append)
        assert api.request("POST", "/sampleSet:polymerize", json={}) == {"group": []}
    assert sleeps == [1.0]
    assert requests[-1].headers["Authorization"] == "Bearer new"


@pytest.mark.parametrize(
    "location,success",
    [
        ("https://health-api.cloud.huawei.eu/healthkit/v2/activityRecords", True),
        ("https://attacker.example/healthkit/v2/activityRecords", False),
        (
            "https://health-api.cloud.huawei.eu.attacker.example/healthkit/v2/activityRecords",
            False,
        ),
    ],
)
def test_regional_routing_allowlist(config, location, success):
    seen = []

    def handler(request):
        seen.append(request.url.host)
        if len(seen) == 1:
            return httpx.Response(403, headers={"Location": location})
        return httpx.Response(200, json={"activityRecord": []})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = HealthAPI(config, client, FakeAuth())
        if success:
            api.request("GET", "/activityRecords")
            assert seen == ["health-api.cloud.huawei.com", "health-api.cloud.huawei.eu"]
        else:
            with pytest.raises(APIError):
                api.request("GET", "/activityRecords")
            assert len(seen) == 1


def test_dense_response_split_without_gaps(config):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        start, end = body["startTime"], body["endTime"]
        seen.append((start, end))
        return httpx.Response(200, json={"group": [], "hasMoreData": end - start > 50})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = HealthAPI(config, client, FakeAuth())
        pages = api.timed_pages(
            "POST",
            "/sampleSet:polymerize",
            ("group",),
            json={"startTime": 0, "endTime": 100},
        )
    assert seen == [(0, 100), (0, 50), (51, 100)]
    assert len(pages) == 2


def test_page_token(config):
    seen = []

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(
            200,
            json={
                "activityRecord": [],
                **({"nextPageToken": "next"} if len(seen) == 1 else {}),
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = HealthAPI(config, client, FakeAuth())
        assert (
            len(
                api.pages(
                    "GET",
                    "/activityRecords",
                    ("activityRecord",),
                    params={"startTime": 1},
                )
            )
            == 2
        )
    assert seen[-1]["pageToken"] == "next"
    assert seen[-1]["startTime"] == "1"


def test_time_units_and_daily_timezone(config):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"group": [], "healthRecords": []})

    day = next(resolve_period(NOW, "Asia/Yerevan", "2026-09-15", "2026-09-15").days())
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = HealthAPI(config, client, FakeAuth())
        api.collect({"kind": "health", "data_type": "com.huawei.health.record.sleep"}, day)
        api.collect({"kind": "daily", "data_type": "com.huawei.continuous.steps.delta"}, day)
    assert int(requests[0].url.params["startTime"]) == int(day.start.timestamp()) * 10**9
    assert int(requests[0].url.params["endTime"]) == int(day.end.timestamp()) * 10**9 - 1
    assert json.loads(requests[1].content)["groupByTime"]["groupPeriod"]["timeZone"] == "+0400"


@pytest.mark.parametrize(
    "body,headers",
    [
        ({"error": {"code": 1}}, {}),
        ({}, {"x-health-app-privacy": "2"}),
        ({"unexpected": []}, {}),
    ],
)
def test_bad_or_unauthorized_response(config, body, headers):
    with (
        httpx.Client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body, headers=headers))
        ) as client,
        pytest.raises(APIError),
    ):
        HealthAPI(config, client, FakeAuth()).pages("GET", "/activityRecords", ("activityRecord",))


def test_oauth_state_and_rotation(config):
    calls = []

    def handler(request):
        calls.append(parse_qs(request.content.decode()))
        return httpx.Response(
            200,
            json={
                "access_token": "access",
                "refresh_token": f"refresh-{len(calls)}",
                "expires_in": 3600,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        auth = Auth(config, client)
        url = auth.start()
        args = parse_qs(urlparse(url).query)
        assert args["access_type"] == ["offline"]
        with pytest.raises(ValueError):
            auth.finish(config.redirect_uri + "?code=code&state=bad")
        assert not calls
        auth.finish(config.redirect_uri + "?code=code&state=" + args["state"][0])
        session = read_json(auth.path)["session"]
        auth.token(force=True)
        assert read_json(auth.path)["refresh_token"] == "refresh-2"
        assert read_json(auth.path)["session"] == session
        assert calls[-1]["refresh_token"] == ["refresh-1"]
        with pytest.raises(ValueError):
            auth.finish(config.redirect_uri + "?code=code&state=" + args["state"][0])


def test_atomic_write_failure_preserves_previous(tmp_path):
    path = tmp_path / "file.json"
    write_json(path, {"old": True})
    with pytest.raises(ValueError):
        write_json(path, {"bad": float("nan")})
    assert read_json(path) == {"old": True}
    assert len(list(tmp_path.iterdir())) == 1


def test_config_accepts_history_but_rejects_write(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text("[workouts]\nenabled = true\n", encoding="utf-8")
    monkeypatch.setenv("HUAWEI_SCOPES", "https://www.huawei.com/healthkit/historydata.open.year")
    assert Config.load(path).scopes
    monkeypatch.setenv("HUAWEI_SCOPES", "https://www.huawei.com/healthkit/step.write")
    with pytest.raises(ValueError):
        Config.load(path)
