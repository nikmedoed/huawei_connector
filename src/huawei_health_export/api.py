import time
import uuid
from urllib.parse import urlparse

import httpx

from .config import HEALTH_HOSTS


class APIError(RuntimeError):
    pass


class TruncatedResponse(APIError):
    pass


def has_more(value):
    """Never silently accept a truncated response, including nested sample groups."""
    if isinstance(value, dict):
        if any(value.get(k) for k in ("hasMore", "hasMoreSample", "hasMoreData")):
            return True
        return any(has_more(v) for v in value.values())
    if isinstance(value, list):
        return any(has_more(v) for v in value)
    return False


class HealthAPI:
    def __init__(self, config, http, auth, sleep=time.sleep):
        self.config, self.http, self.auth, self.sleep = config, http, auth, sleep
        self.base = config.api_base

    def request(self, method, path, **kwargs):
        refreshed = False
        for attempt in range(5):
            headers = {
                "Authorization": "Bearer " + self.auth.token(),
                "Content-Type": "application/json",
                "x-client-id": self.config.client_id,
                "x-version": "0.1.0",
                "x-caller-trace-id": str(uuid.uuid4()),
            }
            try:
                response = self.http.request(method, self.base + path, headers=headers, **kwargs)
            except httpx.TransportError:
                if attempt == 4:
                    raise APIError("Сетевая ошибка Huawei после 5 попыток") from None
                self.sleep(2**attempt)
                continue
            if response.status_code == 401 and not refreshed:
                self.auth.token(force=True)
                refreshed = True
                continue
            if response.status_code == 403 and response.headers.get("Location"):
                location = urlparse(response.headers["Location"])
                if (
                    location.scheme == "https"
                    and location.hostname in HEALTH_HOSTS
                    and location.port in (None, 443)
                    and not location.username
                    and location.path == "/healthkit/v2" + path
                ):
                    new_base = f"https://{location.hostname}/healthkit/v2"
                    if new_base != self.base:
                        self.base = new_base
                        continue
            if response.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                retry = response.headers.get("Retry-After", "")
                self.sleep(min(float(retry), 60) if retry.isdigit() else 2**attempt)
                continue
            if not response.is_success:
                raise APIError(
                    f"Huawei HTTP {response.status_code} ({path}); проверьте scopes, регион и доступ к истории"
                )
            if response.headers.get("x-health-app-privacy") in ("0", "2"):
                raise APIError(
                    "Huawei Health не разрешил передачу данных; проверьте согласие в приложении"
                )
            try:
                value = response.json()
            except ValueError:
                raise APIError("Huawei вернул ответ не в формате JSON") from None
            if not isinstance(value, dict) or value.get("error") or value.get("errorCode"):
                raise APIError("Huawei вернул ошибку или неожиданный формат JSON")
            return value
        raise APIError("Huawei: исчерпан лимит повторов запроса")

    def pages(self, method, path, expected, **kwargs):
        pages, seen = [], set()
        for _ in range(10000):
            value = self.request(method, path, **kwargs)
            if not any(isinstance(value.get(key), list) for key in expected):
                raise APIError(f"Неожиданная схема {path}: отсутствует список {expected}")
            pages.append(value)
            token = value.get("nextPageToken")
            if token:
                if not isinstance(token, str) or token in seen:
                    raise APIError("Некорректная или зацикленная пагинация Huawei")
                seen.add(token)
                target = "json" if method == "POST" else "params"
                kwargs[target] = {**kwargs.get(target, {}), "pageToken": token}
            elif has_more(value):
                raise TruncatedResponse("Huawei усёк ответ без nextPageToken")
            else:
                return pages
        raise APIError("Превышен лимит страниц Huawei")

    def timed_pages(self, method, path, expected, minimum=2, depth=0, **kwargs):
        """Split dense windows if Huawei signals more data without a page cursor."""
        try:
            return self.pages(method, path, expected, **kwargs)
        except TruncatedResponse:
            key = "json" if method == "POST" else "params"
            fields = kwargs[key]
            start, end = int(fields["startTime"]), int(fields["endTime"])
            if end - start < minimum * 2 or depth >= 20 or fields.get("groupByTime"):
                raise APIError(
                    "Невозможно получить полный ответ Huawei даже после разбиения периода"
                ) from None
            mid = (start + end) // 2
            pages = []
            for left, right in ((start, mid), (mid + 1, end)):
                part = {**fields, "startTime": left, "endTime": right}
                pages.extend(
                    self.timed_pages(method, path, expected, minimum, depth + 1, **{key: part})
                )
            return pages

    def collect(self, stream, day):
        start_ms, end_ms = (
            int(day.start.timestamp() * 1000),
            int(day.end.timestamp() * 1000) - 1,
        )
        if stream["kind"] == "health":
            return self.timed_pages(
                "GET",
                "/healthRecords",
                ("healthRecords",),
                minimum=2000000,
                params={
                    "startTime": str(start_ms * 1000000),
                    "endTime": str((end_ms + 1) * 1000000 - 1),
                    "dataType": stream["data_type"],
                    "subDataType": stream.get("sub_types", []),
                },
            )
        body = {
            "startTime": start_ms,
            "endTime": end_ms,
            "polymerizeWith": [{"dataTypeName": stream["data_type"]}],
        }
        if stream["kind"] == "daily":
            body["groupByTime"] = {
                "groupPeriod": {
                    "unit": "day",
                    "value": 1,
                    "timeZone": day.start.strftime("%z"),
                }
            }
        return self.timed_pages("POST", "/sampleSet:polymerize", ("group",), json=body)

    def workouts(self, day):
        return self.timed_pages(
            "GET",
            "/activityRecords",
            ("activityRecord", "activityRecords"),
            params={
                "startTime": int(day.start.timestamp() * 1000),
                "endTime": int(day.end.timestamp() * 1000) - 1,
                "detailDataType": self.config.workout_details,
            },
        )
