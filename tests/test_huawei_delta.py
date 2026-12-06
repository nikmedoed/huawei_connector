import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import process_huawei_exports as processor
from process_huawei_exports import (
    build_jsonl_records,
    canonical_record,
    changed_records,
    initialize_state,
    migrate_existing_baseline,
)


def test_jsonl_preserves_activity_body_and_workout_fields():
    date = "2026-09-23"
    payload = {"bodyWeight": 80, "proteinRate": 18, "unknown_future_field": 42}
    records = build_jsonl_records(
        [{"Date": date, "Steps": 14315, "Active kcal": 1096, "Floors": 0}],
        [{"local_date": date, "Weight kg": 80, "Height cm": 180, "BMI": 24.7,
          "raw_data_json": json.dumps(payload)}],
        [{"local_date": date, "record_id": "w1", "start_time": "start",
          "end_time": "end", "duration_min": 98, "active_kcal": 300,
          "total_kcal": 373, "min_hr": 70, "avg_hr": 100, "max_hr": 130,
          "avg_pace_sec_per_km": 600, "sport_type_code": 257,
          "sport_type_name": "Outdoor walking", "elevation_gain_m": 0,
          "elevation_descent_m": 12}],
        {date},
    )
    activity, body, workout = records
    assert activity["active_kcal"] == 1096
    assert activity["floors"] == 0
    assert activity["workout_count"] == 1
    assert activity["workout_min"] == 98
    assert activity["total_burned_kcal"] is None
    assert activity["resting_hr"] is None
    assert activity["sleep_h"] is None
    assert body["raw_data"] == payload
    assert body["height_cm"] == 180
    assert body["bmi"] == 24.7
    assert workout["end"] == "end"
    assert workout["total_kcal"] == 373
    assert workout["active_kcal"] == 300
    assert workout["min_hr"] == 70
    assert workout["avg_pace_sec_per_km"] == 600
    assert workout["elevation_gain_m"] == 0
    assert workout["elevation_loss_m"] == 12


def write_jsonl(path, records):
    path.write_text(
        "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records),
        encoding="utf-8",
    )


def test_changed_old_source_rebuilds_and_processes_new_export(tmp_path, monkeypatch):
    old = tmp_path / "Archive-Huawei-2026-10-05"
    old.mkdir()
    workbook = old / "SportsHealth-Data.xls"
    workbook.write_bytes(b"original")
    old_record = {"type": "activity", "date": "2026-10-05", "steps": 100}
    new_record = {"type": "activity", "date": "2026-10-11", "steps": 200}
    monkeypatch.setattr(sys, "argv", ["processor", "--root", str(tmp_path)])
    monkeypatch.setattr(
        processor, "prepare_export_records",
        lambda source: ([old_record] if source == old else [old_record, new_record], []),
    )
    assert processor.main() == 0
    workbook.write_bytes(b"changed old source")
    new = tmp_path / "Archive-Huawei-2026-10-11"
    new.mkdir()
    (new / "SportsHealth-Data.xls").write_bytes(b"new export")
    assert processor.main() == 0
    assert processor.load_jsonl(tmp_path / f"{old.name}.jsonl") == [old_record]
    assert processor.load_jsonl(tmp_path / f"{new.name}.jsonl") == [new_record]
    assert processor.main() == 0
    assert processor.load_jsonl(tmp_path / f"{new.name}.jsonl") == [new_record]


@pytest.mark.parametrize(
    ("weight", "fat", "hr", "expected"),
    [(99.7, 26.4205, 72, 73.2795), (80, 0, None, 80),
     (80, None, None, None), (None, 20, None, None),
     (80, "invalid", "invalid", None)],
)
def test_body_mass_and_hr_fields(weight, fat, hr, expected):
    raw = {"bodyFat": fat, "heartRate": hr}
    row = {"local_date": "2026-09-23", "Weight kg": weight,
           "raw_data_json": json.dumps(raw)}
    record = build_jsonl_records([], [row], [], set())[0]
    if expected is None:
        assert record["fat_free_mass_kg"] is None
    else:
        assert record["fat_free_mass_kg"] == pytest.approx(expected)
    assert record["body_fat_kg"] == (fat if isinstance(fat, (int, float)) else None)
    assert record["body_hr"] == (hr if isinstance(hr, int) else None)
    assert record["timestamp"] is None
    assert record["raw_data"] == raw


def test_state_recovery_applies_baseline_then_deltas(tmp_path):
    root = tmp_path / "Exports"
    root.mkdir()
    sources = []
    for name in ("Archive-Huawei-2026-09-22", "Archive-Huawei-2026-09-29"):
        source = root / name
        source.mkdir()
        (source / "SportsHealth-Data.xls").write_bytes(b"source")
        sources.append(source)

    first_day = {"type": "activity", "date": "2026-09-21", "steps": 100}
    second_day_v1 = {"type": "activity", "date": "2026-09-22", "steps": 200}
    second_day_v2 = {"type": "activity", "date": "2026-09-22", "steps": 250}
    new_workout = {"type": "workout", "date": "2026-09-23", "record_id": "w1"}
    write_jsonl(root / f"{sources[0].name}.jsonl", [first_day, second_day_v1])
    write_jsonl(root / f"{sources[1].name}.jsonl", [second_day_v2, new_workout])

    connection = sqlite3.connect(":memory:")
    initialize_state(connection)
    migrate_existing_baseline(connection, root, sources)

    rows = {
        row[0]: json.loads(row[1])
        for row in connection.execute("SELECT record_key, payload FROM records")
    }
    assert len(rows) == 3
    assert rows["activity:2026-09-21"]["steps"] == 100
    assert rows["activity:2026-09-22"]["steps"] == 250
    assert "workout:w1" in rows
    assert changed_records(connection, [second_day_v2, new_workout]) == []


def test_changed_activity_is_emitted_but_identical_record_is_not():
    connection = sqlite3.connect(":memory:")
    initialize_state(connection)
    record = {"type": "activity", "date": "2026-09-22", "steps": 250}
    assert changed_records(connection, [record]) == [record]

    fingerprint, payload = canonical_record(record)
    connection.execute(
        "INSERT INTO records VALUES (?, ?, ?, ?, ?)",
        (
            "activity:2026-09-22",
            "activity",
            "2026-09-22",
            fingerprint,
            payload,
        ),
    )
    assert changed_records(connection, [record]) == []
    assert changed_records(connection, [{**record, "steps": 251}]) == [{**record, "steps": 251}]
