"""Read laboratory app state; save session material locally without console disclosure."""

import argparse
import json
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", required=True, type=int)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--remote", default="127.0.0.1:27043")
    parser.add_argument("--type", type=int, default=10006)
    args = parser.parse_args()
    import frida

    java = files("frida_tools").joinpath("bridges/java.js").read_text(encoding="utf-8")
    source = (Path(__file__).parent / "frida/probe_cloud.js").read_text(encoding="utf-8")
    device = frida.get_device_manager().add_remote_device(args.remote)
    session = device.attach(args.pid)
    try:
        script = session.create_script(java + "\nglobalThis.Java = bridge;\n" + source)
        script.load()
        result = {"observed_at": datetime.now(UTC).isoformat()}
        now = datetime.now(UTC)
        for name, call in {
            "request": lambda: script.exports_sync.session(
                str(int((now - timedelta(days=7)).timestamp() * 1000)),
                str(int(now.timestamp() * 1000)),
                args.type,
            ),
            "database": lambda: script.exports_sync.tables(),
            "authentication": lambda: script.exports_sync.authentication(),
            "catalog": lambda: script.exports_sync.catalog(),
        }.items():
            try:
                result[name] = call()
            except frida.RPCException as error:
                result[name] = {"error": str(error)}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        with args.output.open("x", encoding="utf-8") as target:
            json.dump(result, target, ensure_ascii=False, indent=2)
        print("Saved local probe. Request ready:", "url" in result["request"])
        print("Database:", result["database"])
    finally:
        session.detach()


if __name__ == "__main__":
    main()
