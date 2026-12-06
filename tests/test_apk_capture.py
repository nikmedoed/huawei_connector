import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "apk_capture", Path(__file__).parents[1] / "tools" / "collect_health_apk.py"
)
capture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture)


def test_requires_authorized_unambiguous_device():
    for output in ("List of devices attached\n", "a unauthorized\n", "a device\nb device"):
        with pytest.raises(ValueError):
            capture.select_device(output, None)
    assert capture.select_device("a device\nb device", "b") == "b"
    with pytest.raises(ValueError):
        capture.select_device("a unauthorized", "a")


def test_keeps_every_split_apk():
    assert capture.package_paths(
        "package:/data/app/a/base.apk\npackage:/data/app/a/split_config.arm64.apk\n"
    ) == ["/data/app/a/base.apk", "/data/app/a/split_config.arm64.apk"]


def test_rejects_missing_or_invalid_package():
    for output in ("", "package:../../base.apk", "package:/data/app/a/file.txt",
                   "package:/a.apk\npackage:/a.apk"):
        with pytest.raises(ValueError):
            capture.package_paths(output)
