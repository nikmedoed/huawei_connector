import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

HEALTH_HOSTS = {
    "health-api.cloud.huawei.com",
    "health-api.cloud.huawei.eu",
    "health-api.cloud.huawei.cn",
}


@dataclass
class Config:
    root: Path
    timezone: str
    overlap: int
    output: Path
    state: Path
    api_base: str
    client_id: str
    client_secret: str
    redirect_uri: str
    scopes: list[str]
    streams: list[dict]
    workout_details: list[str]
    workouts: bool

    @classmethod
    def load(cls, path: Path):
        path = path.resolve()
        load_dotenv(path.parent / ".env", override=False)
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
        general = raw.get("export", {})
        base = os.getenv(
            "HUAWEI_API_BASE", "https://health-api.cloud.huawei.com/healthkit/v2"
        ).rstrip("/")
        parsed = urlparse(base)
        if (
            parsed.scheme != "https"
            or parsed.hostname not in HEALTH_HOSTS
            or parsed.path != "/healthkit/v2"
            or parsed.port not in (None, 443)
            or parsed.username
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("HUAWEI_API_BASE должен указывать на официальный Huawei Health API v2")
        timezone = general.get("timezone", "Asia/Yerevan")
        ZoneInfo(timezone)
        streams = [s for s in raw.get("streams", []) if s.get("enabled", True)]
        names = [s["name"] for s in streams]
        if len(names) != len(set(names)):
            raise ValueError("Имена streams должны быть уникальными")
        if "workouts" in names:
            raise ValueError("Имя workouts зарезервировано для тренировок")
        for s in streams:
            if s["kind"] not in ("samples", "daily", "health"):
                raise ValueError("Неизвестный kind потока")
            if not s["data_type"].startswith("com.huawei."):
                raise ValueError("Ожидается тип данных com.huawei.*")
        scopes = os.getenv("HUAWEI_SCOPES", "").split()
        history = {
            f"https://www.huawei.com/healthkit/historydata.open.{period}"
            for period in ("week", "month", "year")
        }
        if any(
            not s.startswith("https://www.huawei.com/healthkit/")
            or (not s.endswith(".read") and s not in history)
            for s in scopes
        ):
            raise ValueError("Разрешены только healthkit read scopes и доступ к истории")
        result = cls(
            path.parent,
            timezone,
            general.get("overlap_days", 3),
            path.parent / general.get("output_dir", "exports"),
            path.parent / general.get("state_dir", "data"),
            base,
            os.getenv("HUAWEI_CLIENT_ID", ""),
            os.getenv("HUAWEI_CLIENT_SECRET", ""),
            os.getenv("HUAWEI_REDIRECT_URI", "http://127.0.0.1:8765/callback"),
            scopes,
            streams,
            raw.get("workouts", {}).get("detail_types", []),
            raw.get("workouts", {}).get("enabled", True),
        )
        if result.overlap < 0 or (not streams and not result.workouts):
            raise ValueError("Нужен хотя бы один поток и overlap_days >= 0")
        return result

    def require_credentials(self):
        if not self.client_id or not self.client_secret or not self.scopes:
            raise ValueError(
                "Заполните HUAWEI_CLIENT_ID, HUAWEI_CLIENT_SECRET и HUAWEI_SCOPES в .env"
            )

    def identity(self):
        profile = [
            self.client_id,
            self.timezone,
            self.streams,
            self.workouts,
            self.workout_details,
            self.scopes,
        ]
        return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
