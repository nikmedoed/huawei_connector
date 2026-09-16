import uuid
from datetime import UTC, datetime, timedelta

from .periods import resolve_period
from .storage import read_json, write_json


def plan(config, since=None, until=None, now=None):
    now = now or datetime.now(UTC)
    checkpoint = read_json(config.state / "checkpoint.json", {})
    token = read_json(config.state / "tokens.json", {})
    matching = checkpoint.get("profile") == config.identity() and checkpoint.get(
        "session"
    ) == token.get("session")
    last = checkpoint.get("last_success_end") if matching else None
    period = resolve_period(now, config.timezone, since, until, last, config.overlap)
    return period, now


def export(config, api, since=None, until=None, now=None):
    period, now = plan(config, since, until, now)
    last_day = (period.end - timedelta(microseconds=1)).date()
    run_id = now.strftime("%Y%m%dT%H%M%S%fZ") + "_" + uuid.uuid4().hex[:8]
    stem = f"health_{period.start.date()}_{last_day}_{run_id}"
    output = config.output / (stem + ".json")
    document = {
        "schema_version": 1,
        "source": "huawei_health",
        "complete": False,
        "generated_at": now.isoformat(),
        "timezone": config.timezone,
        "period": period.metadata(),
        "profile": config.identity(),
        "stream_definitions": config.streams,
        "workout_detail_types": config.workout_details if config.workouts else [],
        "days": [],
    }
    active_stream = None
    active_date = None
    try:
        for day in period.days():
            active_date = day.start.date().isoformat()
            item = {
                "date": day.start.date().isoformat(),
                **day.metadata(),
                "streams": {},
            }
            document["days"].append(item)
            for stream in config.streams:
                active_stream = stream["name"]
                item["streams"][stream["name"]] = api.collect(stream, day)
            if config.workouts:
                active_stream = "workouts"
                item["streams"]["workouts"] = api.workouts(day)
        document["complete"] = True
        write_json(output, document)
    except Exception as error:
        # Only a safe error class: remote payloads may contain secrets or health data.
        document["complete"] = False
        document["error"] = {
            "type": type(error).__name__,
            "date": active_date,
            "stream": active_stream,
        }
        write_json(config.output / (stem + ".partial.json"), document)
        raise
    if since is None and until is None:
        token = read_json(config.state / "tokens.json", {})
        write_json(
            config.state / "checkpoint.json",
            {
                "profile": config.identity(),
                "session": token.get("session"),
                "last_success_end": period.end.isoformat(),
                "output": str(output),
            },
        )
    return output
