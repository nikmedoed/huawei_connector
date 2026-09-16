import json
import subprocess
import sys

from filelock import FileLock


def invoke(tmp_path, *args):
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "huawei_health_export.cli",
            "--config",
            str(tmp_path / "config.toml"),
            *args,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=clean_env(),
        check=False,
    )


def clean_env():
    import os

    return {
        **{k: v for k, v in os.environ.items() if not k.startswith("HUAWEI_")},
        "PYTHONIOENCODING": "utf-8",
    }


def setup_config(tmp_path):
    (tmp_path / "config.toml").write_text("[workouts]\nenabled = true\n", encoding="utf-8")


def test_cli_dry_run_no_credentials_no_writes(tmp_path):
    setup_config(tmp_path)
    result = invoke(tmp_path, "export", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert len(json.loads(result.stdout)["days"]) == 8
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "exports").exists()


def test_cli_missing_credentials(tmp_path):
    setup_config(tmp_path)
    result = invoke(tmp_path, "export")
    assert result.returncode == 1
    assert "HUAWEI_CLIENT_ID" in result.stderr
    assert not (tmp_path / "data").exists()


def test_cli_bad_range(tmp_path):
    setup_config(tmp_path)
    assert invoke(tmp_path, "export", "--to", "2026-09-01", "--dry-run").returncode == 1


def test_cli_concurrent_run(tmp_path):
    setup_config(tmp_path)
    (tmp_path / ".env").write_text(
        "HUAWEI_CLIENT_ID=test\nHUAWEI_CLIENT_SECRET=test\n"
        "HUAWEI_SCOPES=https://www.huawei.com/healthkit/activityrecord.read\n",
        encoding="utf-8",
    )
    (tmp_path / "data").mkdir()
    with FileLock(tmp_path / "data" / "sync.lock"):
        result = invoke(tmp_path, "export")
    assert result.returncode == 3
    assert not (tmp_path / "exports").exists()
