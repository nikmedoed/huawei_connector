"""Copy installed Huawei Health APKs through ADB, without modifying the phone."""

import argparse
import hashlib
import json
import re
import subprocess
import zipfile
from datetime import UTC, datetime
from pathlib import Path


def adb(*args: str, serial: str | None = None) -> str:
    command = ["adb"]
    if serial:
        command += ["-s", serial]
    result = subprocess.run(command + list(args), capture_output=True, text=True, check=True)
    return result.stdout


def select_device(output: str, requested: str | None) -> str:
    devices = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] in {"device", "unauthorized", "offline"}:
            devices[fields[0]] = fields[1]
    if requested:
        if devices.get(requested) != "device":
            raise ValueError("Selected device is absent, offline, or awaiting USB authorization")
        return requested
    if len(devices) != 1 or next(iter(devices.values()), None) != "device":
        raise ValueError("Connect and authorize one phone, or specify --serial")
    return next(iter(devices))


def package_paths(output: str) -> list[str]:
    paths = [line.removeprefix("package:").strip() for line in output.splitlines()
             if line.startswith("package:")]
    if not paths or any(not p.startswith("/") or not p.endswith(".apk") for p in paths):
        raise ValueError("Huawei Health APK paths were not returned by Android")
    if len(paths) != len(set(paths)):
        raise ValueError("Android returned duplicate APK paths")
    return paths


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial")
    parser.add_argument("--output", type=Path, default=Path("tmp/health-reverse"))
    args = parser.parse_args()
    serial = select_device(adb("devices"), args.serial)
    paths = package_paths(adb("shell", "pm", "path", "com.huawei.health", serial=serial))
    # Each capture gets a separate directory; do not mix versions or overwrite evidence.
    capture = args.output / datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    capture.mkdir(parents=True, exist_ok=False)
    entries = []
    for index, remote in enumerate(paths):
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", remote.rsplit("/", 1)[-1])
        local = capture / f"{index:02d}-{name}"
        adb("pull", remote, str(local.resolve()), serial=serial)
        with zipfile.ZipFile(local) as archive:
            members = archive.namelist()
            if "AndroidManifest.xml" not in members:
                raise ValueError(f"Invalid APK: {local.name}")
        with local.open("rb") as apk_file:
            digest = hashlib.file_digest(apk_file, "sha256").hexdigest()
        entries.append({
            "file": local.name,
            "sha256": digest,
            "size": local.stat().st_size,
            "dex": [n for n in members if re.fullmatch(r"classes\d*\.dex", n)],
            "native_libraries": [n for n in members if n.startswith("lib/") and n.endswith(".so")],
        })
    # Save only selected version/platform fields; no account identifiers or session tokens.
    package = adb("shell", "dumpsys", "package", "com.huawei.health", serial=serial)
    versions = [line.strip() for line in package.splitlines()
                if re.match(r"\s*(versionCode=|versionName=)", line)]
    metadata = {
        "package": "com.huawei.health",
        "captured_at": datetime.now(UTC).isoformat(),
        "versions": list(dict.fromkeys(versions)),
        "android": adb("shell", "getprop", "ro.build.version.release", serial=serial).strip(),
        "abi": adb("shell", "getprop", "ro.product.cpu.abilist", serial=serial).strip(),
        "apks": entries,
    }
    (capture / "manifest.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"Captured {len(entries)} APKs: {capture.resolve()}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, subprocess.CalledProcessError, zipfile.BadZipFile) as error:
        raise SystemExit(f"Capture failed: {error}") from error
